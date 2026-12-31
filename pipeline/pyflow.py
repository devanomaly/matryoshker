"""pyflow.py — which bindings each name of a module may have where it is read.

One file at a time and by the rules of the language alone: its scopes (module, class
body, function, comprehension), the order its statements run in and the branches of `if`,
`try`, `match` and loops. Nothing here says what a binding stands for; `pyindex.py` does,
from what a `Flow` leaves:

  reads      {id of a name node: the bindings it may have there}
  final      the bindings of each module-level name once the module has run (`at_end`)
  ends       the same for the body of each class, by the id of its statement
  early      {id of an attribute read while the module is imported, when the module writes
             to an attribute of that name: {"Class.name": its bindings at that line}}
  owners     the class each call of the built-in `super` is written in

Reference: docs/data-contract.md, section 8.2.
"""
import ast

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def bind_import(node, names, stars):
    """Record the names one import statement binds, as (module text, attribute)."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.asname:
                names[alias.asname] = (alias.name, None)
            else:
                names[alias.name.split('.')[0]] = (alias.name.split('.')[0], None)
        return
    base = '.' * node.level + (node.module or '')
    for alias in node.names:
        if alias.name == '*':
            stars.append(base)
        else:
            names[alias.asname or alias.name] = (base, alias.name)


class Binding:
    """One place that gives a name its value.

    `kind` is 'import' (value: module text and name), 'declared' (a class or function of the
    module), 'value' (an expression), 'self' (the first parameter of a method), 'star' (an
    `import *`, which may or may not bind the name; `before` is what held until then) or
    'opaque' (a parameter, a loop variable: bound to something the source does not say).
    `annotations` is the {name: annotation} of the scope the name belongs to, and `node` the
    statement (or parameter, handler, pattern) that binds it: a `del` is an 'opaque' binding
    whose node is the `ast.Delete`.
    """

    __slots__ = ('kind', 'value', 'before', 'annotations', 'order', 'node')

    def __init__(self, kind, value=None, before=(), annotations=None):
        self.kind, self.value, self.before = kind, value, before
        self.annotations = {} if annotations is None else annotations
        self.order, self.node = 0, None


NOWHERE = frozenset()
UNKNOWN_NAME = frozenset([Binding('opaque')])


class Block:
    """A scope being read: the module, a class body or a function."""

    def __init__(self, kind, parent=None, owner=None, names=(), closure=None, shadow=NOWHERE):
        self.kind, self.parent, self.owner = kind, parent, owner
        self.names = set(names)             # what a function binds, wherever it does
        self.closure = closure              # what the enclosing scopes held at the `def`
        self.shadow = shadow                # targets of the comprehensions around it
        self.annotations, self.bound, self.deferred, self.loops = {}, {}, {}, []


class Flow:
    """Which bindings can reach each place a name is read, in evaluation order.

    `reads` maps the id of a name node to the set of its possible bindings. One binding is
    an answer; several are one only when they all mean the same thing. `if`, `try`, `match`
    and loops keep every branch that can still be running at the end of it. The body of a
    function reads its module as it is once the module has run. `ends` maps the id of a
    class statement to the bindings its body leaves, by name.
    """

    def __init__(self, tree):
        self.reads, self.owners, self._made, self.ends, self.early = {}, {}, {}, {}, {}
        # the attribute names the module itself writes to or deletes (`A.run = ...`)
        self._written = {node.attr for node in own_nodes(tree)
                         if isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load)}
        # names some function binds in a scope that is not its own: whatever they held may
        # have been replaced by the time they are read
        self._global, self._nonlocal = rebound_names(tree)
        module = Block('module')
        end = self._body(tree.body, module, {})
        self.final = end if end is not None else {
            name: frozenset(found) for name, found in module.bound.items()}
        for name in self._global:
            self.final[name] = self.final.get(name, NOWHERE) | UNKNOWN_NAME
        self._finish(module)

    def at_end(self, name):
        """The bindings a module-level name has once the module has run."""
        return self.final.get(name, self.final.get('*', NOWHERE))

    # ------------------------------------------------------------ scopes

    def _defer(self, node, block, env, owner=None):
        """Read a function body later, once the scope around it is complete."""
        if id(node) in block.deferred:
            kept = block.deferred[id(node)]
            block.deferred[id(node)] = kept[:2] + (merge([kept[2], env]),) + kept[3:]
        else:
            block.deferred[id(node)] = (node, owner, dict(env), len(self._made), block.shadow)

    def _finish(self, block):
        for node, owner, env, order, shadow in list(block.deferred.values()):
            closure = {}
            if block.kind != 'module':
                closure = dict(env)
                for name, found in block.bound.items():
                    later = frozenset(b for b in found if b.order > order)
                    if later:
                        closure[name] = closure.get(name, NOWHERE) | later
            self._function(node, block, owner, closure, shadow)

    def _function(self, node, parent, owner, closure, shadow):
        args = node.args
        every = args.posonlyargs + args.args + args.kwonlyargs + \
            [a for a in (args.vararg, args.kwarg) if a]
        names = {a.arg for a in every}
        outer = set()
        for child in own_nodes(node):
            names |= bound_names(child)
            if isinstance(child, (ast.Global, ast.Nonlocal)):
                outer |= set(child.names)
        block = Block('function', parent, owner or parent.owner, names - outer, closure,
                      shadow - names)
        env = {}
        for arg in every:
            if arg.annotation is not None:
                block.annotations[arg.arg] = arg.annotation
            env[arg.arg] = self._bind(arg, arg.arg, block, 'opaque')
        first = (args.posonlyargs + args.args)[:1]
        if owner and first and not decorated(node, 'staticmethod'):
            kind = 'class' if decorated(node, 'classmethod') or node.name in (
                '__new__', '__init_subclass__', '__class_getitem__') else 'instance'
            env[first[0].arg] = frozenset([Binding('self', (kind, owner))])
        if isinstance(node, ast.Lambda):
            self._expression(node.body, block, env)
        else:
            self._body(node.body, block, env)
        self._finish(block)

    # ------------------------------------------------------------ names

    def _bind(self, node, name, block, kind, value=None, before=()):
        key = (id(node), name, kind, before)
        if key not in self._made:
            made = Binding(kind, value, before, block.annotations)
            self._made[key] = frozenset([made])
            made.order, made.node = len(self._made), node
            block.bound.setdefault(name, set()).add(made)
        return self._made[key]

    def _held(self, name, block, env):
        """The bindings a name has here, looking outwards the way Python does."""
        if name in block.shadow:
            return UNKNOWN_NAME
        if block.kind == 'function' and name in block.names:
            held = env.get(name) or UNKNOWN_NAME
            return held | UNKNOWN_NAME if name in self._nonlocal else held
        if block.kind == 'class' and name in env:
            return env[name]
        if block.kind == 'module':
            held = env.get(name, env.get('*', NOWHERE))
            return held | UNKNOWN_NAME if name in self._global else held
        return self._outside(name, block)

    def _outside(self, name, block):
        """A name a function or a class body does not bind itself."""
        parent = block.parent
        if block.kind == 'class':               # runs in place: the scope around it, now
            return self._held(name, parent, block.closure)
        if parent.kind == 'module':
            return self.at_end(name)
        if name in parent.shadow:
            return UNKNOWN_NAME
        if name in parent.names:
            held = block.closure.get(name) or UNKNOWN_NAME
            return held | UNKNOWN_NAME if name in self._nonlocal else held
        return self._outside(name, parent)

    # ------------------------------------------------------------ expressions

    def _expression(self, node, block, env):
        if node is None:
            return
        if isinstance(node, ast.Name):
            held = self._held(node.id, block, env)
            self.reads[id(node)] = self.reads.get(id(node), NOWHERE) | held
        elif isinstance(node, ast.NamedExpr):
            self._expression(node.value, block, env)
            env[node.target.id] = self._values(node, node.target.id, block, node.value)
        elif isinstance(node, ast.Lambda):
            for default in node.args.defaults + [d for d in node.args.kw_defaults if d]:
                self._expression(default, block, env)
            self._defer(node, block, env)
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            # the first iterable is read at once; the rest runs no time, or many
            first, outer, start = node.generators[0], block.shadow, env
            self._expression(first.iter, block, env)
            loose = binds_inside(node)
            for _ in range(2 if loose else 1):
                here = dict(start) if loose else env
                for generator in node.generators:
                    if generator is not first:
                        self._expression(generator.iter, block, here)
                    block.shadow = block.shadow | stored_names(generator.target)
                    for test in generator.ifs:
                        self._expression(test, block, here)
                for part in ([node.key, node.value] if isinstance(node, ast.DictComp)
                             else [node.elt]):
                    self._expression(part, block, here)
                block.shadow = outer
                if loose:
                    start = merge([start, here])
            if loose:
                env.update(start)
        elif isinstance(node, ast.BoolOp) and binds_inside(node):
            self._in_turn(node.values, block, env)
        elif isinstance(node, ast.Compare) and binds_inside(node):
            self._expression(node.left, block, env)
            self._in_turn(node.comparators, block, env)
        elif isinstance(node, ast.IfExp) and binds_inside(node):
            sides = [dict(side) for side in self._tested(node.test, block, env)]
            self._expression(node.body, block, sides[0])
            self._expression(node.orelse, block, sides[1])
            env.update(merge(sides))
        else:
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                    and node.func.id == 'super' and block.owner \
                    and pythons_own('super', self._held('super', block, env)):
                self.owners[id(node)] = block.owner
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                    and f'{node.value.id}.{node.attr}' in env:
                self.reads[id(node)] = env[f'{node.value.id}.{node.attr}']
            if isinstance(node, ast.Attribute) and node.attr in self._written \
                    and block.kind != 'function' and (block.parent or block).kind == 'module':
                # in the module, or in the body of one of its classes, which runs in place
                self.early[id(node)] = {
                    name: held for name, held in (block.closure or env).items()
                    if name.endswith('.' + node.attr)}
            for child in ast.iter_child_nodes(node):
                self._expression(child, block, env)

    def _in_turn(self, nodes, block, env):
        """Read the operands of `and`, `or` or a chained comparison.

        The first always runs and each of the others only when the one before let it, so
        what they bind may or may not be there afterwards. Returns the names as they are
        when every operand ran.
        """
        self._expression(nodes[0], block, env)
        here, ends = dict(env), [dict(env)]
        for node in nodes[1:]:
            self._expression(node, block, here)
            ends.append(dict(here))
        env.update(merge(ends))
        return here

    def _tested(self, test, block, env):
        """Read a test: (the names when it holds, the names when it does not).

        `a and b` holds only when both ran, and `a or b` fails only when both did.
        """
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            return self._tested(test.operand, block, env)[::-1]
        if isinstance(test, ast.BoolOp) and binds_inside(test):
            ran = self._in_turn(test.values, block, env)
            return (ran, env) if isinstance(test.op, ast.And) else (env, ran)
        self._expression(test, block, env)
        return env, env

    def _values(self, node, name, block, value):
        """The bindings of a name given an expression: one for each thing it may be."""
        if value is None:
            return self._bind(node, name, block, 'opaque')
        found = NOWHERE
        for one in alternatives(value):
            found |= self._bind(node if one is value else one, name, block, 'value', one)
        return found

    def _target(self, stmt, target, value, block, env):
        """Bind what one assignment target names; `value` is None when it is not known."""
        if isinstance(target, ast.Name):
            env[target.id] = self._values(stmt, target.id, block, value)
        elif isinstance(target, (ast.Tuple, ast.List)):
            pairs = value.elts if isinstance(value, (ast.Tuple, ast.List)) \
                and len(value.elts) == len(target.elts) and not any(
                    isinstance(e, ast.Starred) for e in value.elts + target.elts) \
                else [None] * len(target.elts)
            for part, held in zip(target.elts, pairs):
                self._target(stmt, part, held, block, env)
        elif isinstance(target, ast.Starred):
            self._target(stmt, target.value, None, block, env)
        else:
            self._expression(target, block, env)
            if block.kind == 'module' and isinstance(target, ast.Attribute) \
                    and isinstance(target.value, ast.Name) \
                    and (value is not None or not isinstance(stmt, ast.AnnAssign)):
                # `A.run = ...` and `del A.run`, kept under the name "A.run"
                name = f'{target.value.id}.{target.attr}'
                env[name] = self._values(stmt, name, block, value)

    # ------------------------------------------------------------ statements

    def _body(self, body, block, env):
        """Read statements in order. The names they leave, or None when they never end."""
        for stmt in body:
            after = self._statement(stmt, block, {} if env is None else env)
            env = None if env is None else after
        return env

    def _statement(self, stmt, block, env):
        if isinstance(stmt, FUNCTIONS):
            for part in stmt.decorator_list + stmt.args.defaults + \
                    [d for d in stmt.args.kw_defaults if d]:
                self._expression(part, block, env)
            self._defer(stmt, block, env, block.owner if block.kind == 'class' else None)
            kind = 'declared' if block.kind == 'module' else 'opaque'
            env[stmt.name] = self._bind(stmt, stmt.name, block, kind, 'function')
        elif isinstance(stmt, ast.ClassDef):
            for part in stmt.decorator_list + stmt.bases + [k.value for k in stmt.keywords]:
                self._expression(part, block, env)
            owner = stmt.name if block.kind == 'module' else None
            inner = Block('class', block, owner, closure=env, shadow=block.shadow)
            end = self._body(stmt.body, inner, {})
            self.ends[id(stmt)] = end if end is not None else {
                name: frozenset(found) for name, found in inner.bound.items()}
            for key, (node, own, held, order, shadow) in inner.deferred.items():
                # a method sees the scopes around the class, not the class body
                block.deferred[key] = (node, own, dict(env), order, shadow)
            kind = 'declared' if block.kind == 'module' else 'opaque'
            env[stmt.name] = self._bind(stmt, stmt.name, block, kind, 'class')
            if block.kind == 'module':
                # "A.run" is what the body left, until the module writes to the attribute
                for name in [n for n in env if n.startswith(stmt.name + '.')]:
                    del env[name]
                env.update({f'{stmt.name}.{name}': held
                            for name, held in self.ends[id(stmt)].items()})
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            names, stars = {}, []
            bind_import(stmt, names, stars)
            for name, source in names.items():
                env[name] = self._bind(stmt, name, block, 'import', source)
            for text in stars:
                for name in [n for n in env if '.' not in n] + ['*']:
                    env[name] = self._bind(stmt, name, block, 'star', text,
                                           env.get(name, NOWHERE))
        elif isinstance(stmt, ast.Assign):
            self._expression(stmt.value, block, env)
            for target in stmt.targets:
                self._target(stmt, target, stmt.value, block, env)
        elif isinstance(stmt, ast.AnnAssign):
            self._expression(stmt.value, block, env)
            if isinstance(stmt.target, ast.Name):
                block.annotations[stmt.target.id] = stmt.annotation
            if stmt.value is not None or not isinstance(stmt.target, ast.Name):
                self._target(stmt, stmt.target, stmt.value, block, env)
        elif isinstance(stmt, ast.AugAssign):
            self._expression(stmt.value, block, env)
            self._target(stmt, stmt.target, None, block, env)
        elif isinstance(stmt, ast.Delete):
            for target in stmt.targets:
                self._target(stmt, target, None, block, env)
        elif isinstance(stmt, ast.If):
            holds, fails = self._tested(stmt.test, block, env)
            ends = [self._body(stmt.body, block, dict(holds)),
                    self._body(stmt.orelse, block, dict(fails))]
            if isinstance(stmt.test, ast.Constant):     # a literal: one branch never runs
                return ends[not stmt.test.value]
            return merge(ends)
        elif isinstance(stmt, ast.Assert):
            # `python -O` leaves it out, and its message is read only on the way out
            tested = dict(env)
            self._expression(stmt.test, block, tested)
            self._expression(stmt.msg, block, dict(tested))
            return merge([env, tested])
        elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            return self._loop(stmt, block, env)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                self._expression(item.context_expr, block, env)
                if item.optional_vars is not None:
                    self._target(stmt, item.optional_vars, None, block, env)
            return self._body(stmt.body, block, env)
        elif isinstance(stmt, ast.Try) or type(stmt).__name__ == 'TryStar':
            return self._try(stmt, block, env)
        elif isinstance(stmt, ast.Match):
            self._expression(stmt.subject, block, env)
            ends = []
            for case in stmt.cases:
                here = dict(env)
                for name in captured_names(case.pattern):
                    here[name] = self._bind(case.pattern, name, block, 'opaque')
                if case.guard is not None:
                    # read only when the pattern matches; when it then fails, what it
                    # bound goes on to the next case
                    self._expression(case.guard, block, here)
                    env = merge([env, here])
                ends.append(self._body(case.body, block, here))
            return merge([env] + ends)
        elif isinstance(stmt, (ast.Break, ast.Continue)):
            if block.loops:
                block.loops[-1][isinstance(stmt, ast.Continue)].append(env)
            return None
        else:
            for child in ast.iter_child_nodes(stmt):
                self._expression(child, block, env)
            if isinstance(stmt, (ast.Return, ast.Raise)):
                return None
        return env

    def _loop(self, stmt, block, env):
        """A loop body is read twice, so that what it binds reaches its own start."""
        self._expression(getattr(stmt, 'iter', None), block, env)
        start, left = env, []
        for _ in range(2):
            block.loops.append(([], []))
            here = dict(start)
            if isinstance(stmt, ast.While):
                here = dict(self._tested(stmt.test, block, here)[0])
            else:
                self._target(stmt, stmt.target, None, block, here)
            end = self._body(stmt.body, block, here)
            broken, again = block.loops.pop()
            left += broken
            start = merge([start, end] + again)
        start = dict(start)
        if isinstance(stmt, ast.While):
            start = dict(self._tested(stmt.test, block, start)[1])  # the loop ends on its test
        return merge([self._body(stmt.orelse, block, start)] + left)

    def _try(self, stmt, block, env):
        seen = {name: set(found) for name, found in block.bound.items()}

        def left():
            """The names when the statement is left from anywhere inside it, by an exception
            or a `return`: all it bound up to here may be there."""
            held = dict(env)
            for name, found in block.bound.items():
                new = found - seen.get(name, set())
                if new:
                    held[name] = held.get(name, NOWHERE) | frozenset(new)
            return held
        ends = [self._body(stmt.body, block, dict(env))]
        raised = left()
        if ends[0] is not None and stmt.orelse:
            ends = [self._body(stmt.orelse, block, ends[0])]
        for handler in stmt.handlers:
            here = dict(raised)
            self._expression(handler.type, block, here)
            if handler.name:
                here[handler.name] = self._bind(handler, handler.name, block, 'opaque')
            ends.append(self._body(handler.body, block, here))
        end = merge(ends)
        if not stmt.finalbody:
            return end
        # `finally` runs on every way out, and what follows it only after the way that ends
        self._body(stmt.finalbody, block, left())
        return None if end is None else self._body(stmt.finalbody, block, end)


def rebound_names(tree):
    """({names bound through `global`}, {names bound through `nonlocal`}) of a module."""
    found = {ast.Global: set(), ast.Nonlocal: set()}
    for function in ast.walk(tree):
        if isinstance(function, FUNCTIONS):
            own = list(own_nodes(function))
            bound = set().union(*(bound_names(node) for node in own))
            for node in own:
                if isinstance(node, (ast.Global, ast.Nonlocal)):
                    found[type(node)] |= bound & set(node.names)
    return found[ast.Global], found[ast.Nonlocal]


def merge(envs):
    """The names after several branches: all that each may hold. None: no branch ends."""
    envs = [env for env in envs if env is not None]
    if len(envs) < 2:
        return envs[0] if envs else None
    return {name: frozenset().union(*(env.get(name, env.get('*', NOWHERE)) for env in envs))
            for name in set().union(*envs)}


def pythons_own(name, held):
    """Whether a name that has these bindings where it is read is still the built-in.

    It is when nothing gave it a value: an `import *` is taken not to, and an import of
    the name from `builtins` is the built-in itself.
    """
    return all(b.kind == 'star' and pythons_own(name, b.before)
               or b.kind == 'import' and b.value == ('builtins', name) for b in held)


def binds_inside(node):
    """Whether evaluating an expression can bind a name: only `:=` does."""
    return any(isinstance(part, ast.NamedExpr) for part in ast.walk(node))


def alternatives(node):
    """The expressions one of which is the value of `node`.

    Both sides of a conditional expression and every operand of `and` / `or`; which one
    depends on values the source does not give.
    """
    if isinstance(node, ast.IfExp):
        return alternatives(node.body) + alternatives(node.orelse)
    if isinstance(node, ast.BoolOp):
        return [one for value in node.values for one in alternatives(value)]
    if isinstance(node, ast.NamedExpr):
        return alternatives(node.value)
    return [node]


def stored_names(node):
    return frozenset(n.id for n in ast.walk(node)
                     if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)))


def captured_names(pattern):
    """The names a `case` pattern binds."""
    return [name for node in ast.walk(pattern)
            for name in (getattr(node, 'name', None), getattr(node, 'rest', None))
            if isinstance(name, str)]


def bound_names(node):
    """The names one node of a function body binds, itself only."""
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        names = {}
        bind_import(node, names, [])
        return set(names)
    if isinstance(node, FUNCTIONS + (ast.ClassDef,)) or (
            isinstance(node, ast.ExceptHandler) and node.name):
        return {node.name}
    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return {node.id}
    if isinstance(node, ast.Match):
        return {name for case in node.cases for name in captured_names(case.pattern)}
    return set()


def own_nodes(function):
    """Every node of a function body, without entering what has a scope of its own.

    The target of a comprehension belongs to the comprehension, so it is left out too.
    """
    stack = [function.body] if isinstance(function, ast.Lambda) else \
        list(reversed(function.body))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, ast.comprehension):
            stack.extend(reversed(node.ifs + [node.iter]))
        elif not isinstance(node, FUNCTIONS + (ast.ClassDef, ast.Lambda)):
            stack.extend(reversed(list(ast.iter_child_nodes(node))))


def decorated(node, *names):
    """Whether a function carries one of these decorators, bare or as an attribute."""
    return any(getattr(d, 'id', getattr(d, 'attr', '')) in names
               for d in getattr(node, 'decorator_list', ()))
