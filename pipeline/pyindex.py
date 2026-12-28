"""pyindex.py — what the Python sources say about names, read with the stdlib `ast`.

The extractor records, for each file, the names it declares, the imports at the top of
the module and the callee text of each call. That is enough to draw a map of any
language, and not enough to say *which* `run` a call reaches when the name was imported
inside a function, re-exported by a package `__init__`, inherited from a base class or
held in a variable. This module reads the same files the extraction lists, from the
target repository, and answers those questions for Python:

  imports()        every file-to-file import, at any depth, through `__init__` re-exports
  calls()          every resolved call and reference, by qualified symbol
  declarations()   classes, methods and functions, also inside a top-level `if` / `try`
  resolve_expr()   what a name or a dotted expression of a module refers to

Nothing is executed and nothing is guessed from a bare name: an expression that cannot be
tied to a declaration of the extraction yields no edge. A file `ast` cannot parse is
reported and left to the extractor's own data.

Reference: docs/data-contract.md, section 8.1.
"""
import ast
import configparser
import os
import posixpath
import re
import sys

try:
    from _common import warn
except ImportError:  # imported as part of the package
    from pipeline._common import warn

# The caller of code that runs when the module is imported, outside any declaration.
MODULE_CALLER = '<module>'

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)

# How many names one answer may be followed through (`a` imported from b, where it is
# imported from c, ...). Cycles end by themselves, since a name being resolved is never
# entered again; this only keeps an absurdly long chain inside the interpreter's recursion
# limit, and `PyIndex.interrupted` counts the times it was reached.
MAX_CHAIN = 60

# The names of the standard library. An import of one of them is Python's own module
# unless a file of the project stands ahead of the library on the import path.
STDLIB = frozenset(getattr(sys, 'stdlib_module_names', ()))
# Loaded, or built in, before Python looks at any file of a project: nothing takes these.
PRELOADED = frozenset((
    'sys', 'builtins', 'abc', 'codecs', 'encodings', 'io', 'marshal', 'time', 'zipimport',
    'os', 'site', 'stat', 'genericpath', 'itertools', 'gc', 'errno', 'atexit',
    'faulthandler'))


class Entity:
    """What an expression refers to.

    `kind` is 'module', 'class', 'function', 'method', 'instance', 'external' or 'super'.
    `path` is the file that declares it, `name` the class or function, `method` the method
    name and `owner` the (path, class) the method was looked up on when it is inherited;
    for a `super(...)` in a method of `name`, the class the search starts past.
    `rest` lists the attributes left over after the last one that could be resolved:
    `Task.delay` on a class with no `delay` of its own is the class with rest ('delay',).
    `typed` marks an instance known by an annotation alone: the object may be of any
    subclass, where one made in sight (`Book()`) is of that class and no other.
    """

    __slots__ = ('kind', 'path', 'name', 'method', 'owner', 'rest', 'typed')

    def __init__(self, kind, path=None, name=None, method=None, owner=None, rest=(),
                 typed=False):
        self.kind, self.path, self.name = kind, path, name
        self.method, self.owner, self.rest, self.typed = method, owner, tuple(rest), typed

    @property
    def key(self):
        return (self.kind, self.path, self.name, self.method)

    @property
    def symbol(self):
        return f'{self.name}.{self.method}' if self.method else self.name

    def with_rest(self, *names):
        return Entity(self.kind, self.path, self.name, self.method, self.owner,
                      self.rest + names, self.typed)


class ClassInfo:
    """A class as its body leaves it.

    `methods` holds the methods the class has once its body has run. A name the body deletes
    is in neither `methods` nor `attrs`, so the class it inherits from answers for it; a
    method the body replaces with another value is in `attrs` alone.
    """

    def __init__(self, name, node, flow=None):
        self.name, self.node = name, node
        self.bases = node.bases
        self.methods, self.attrs = {}, {}
        for stmt in flat_body(node.body):
            if isinstance(stmt, FUNCTIONS):
                self.methods[stmt.name] = stmt
            else:
                for target, value in assignments(stmt):
                    if isinstance(target, ast.Name):
                        self.attrs.setdefault(target.id, []).append(value)
        end = flow.ends.get(id(node)) if flow is not None else None
        for method in list(self.methods) if end is not None else ():
            declared = [d for d in behind(flow, method, end.get(method, ()))[0]
                        if isinstance(d, FUNCTIONS)]
            if declared:
                self.methods[method] = declared[-1]
            else:
                del self.methods[method]
                self.attrs.setdefault(method, [])
        for attr in list(self.attrs) if end is not None else ():
            held = end.get(attr, ())
            if held and all(isinstance(b.node, ast.Delete) for b in held):
                del self.attrs[attr]
        # `self.x = ...` in any method, and `self.x: T`
        self.self_attrs, self.self_types = {}, {}
        for method in self.methods.values():
            for stmt in ast.walk(method):
                for target, value in assignments(stmt):
                    if is_self_attr(target):
                        self.self_attrs.setdefault(target.attr, []).append((method, value))
                if isinstance(stmt, ast.AnnAssign) and is_self_attr(stmt.target):
                    self.self_types[stmt.target.attr] = stmt.annotation
        for stmt in flat_body(node.body):
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                self.self_types.setdefault(stmt.target.id, stmt.annotation)


class Module:
    def __init__(self, path, tree):
        self.path, self.tree = path, tree
        self.classes, self.functions, self.values = {}, {}, {}
        self.imports, self.stars = {}, []       # name -> (module text, name | None)
        self.import_nodes = []                  # every import statement, at any depth
        self.flow, self._parents = Flow(tree), None
        for stmt in flat_body(tree.body):
            if isinstance(stmt, ast.ClassDef):
                self.classes[stmt.name] = ClassInfo(stmt.name, stmt, self.flow)
            elif isinstance(stmt, FUNCTIONS):
                self.functions[stmt.name] = stmt
            elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                bind_import(stmt, self.imports, self.stars)
            else:
                for target, value in assignments(stmt):
                    if isinstance(target, ast.Name):
                        self.values.setdefault(target.id, []).append(value)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                self.import_nodes.append(node)

    def declared(self, name):
        """(declarations, statements) behind a module-level name once the module has run."""
        return behind(self.flow, name, self.flow.at_end(name))

    def classes_named(self, name):
        """The ClassInfo of every class the name may still mean once the module has run."""
        known = self.classes.get(name)
        return [known if known is not None and known.node is node
                else ClassInfo(name, node, self.flow)
                for node in self.declared(name)[0] if isinstance(node, ast.ClassDef)]

    def method(self, owner, name):
        """(bindings, statements) of `owner.name` once the module has run.

        What the body of the class left, unless a later statement of the module wrote to
        the attribute or deleted it (`del A.run`, `A.run = None`). Nothing when the name
        of the class no longer means a class.
        """
        held = self.flow.final.get(f'{owner}.{name}', NOWHERE) \
            if self.classes_named(owner) else NOWHERE
        return held, behind(self.flow, name, held)[1]

    def around(self, node):
        """[(compound statement, the field of it that leads to `node`)], innermost first."""
        if self._parents is None:
            self._parents = {id(child): (parent, field) for parent in ast.walk(self.tree)
                             for field, value in ast.iter_fields(parent)
                             for child in (value if isinstance(value, list) else [value])
                             if isinstance(child, ast.AST)}
        path = []
        while id(node) in self._parents:
            node, field = self._parents[id(node)]
            path.append((node, field))
        return path

    def exports(self, name):
        """Whether `from module import *` brings `name`, going by `__all__` if it is literal."""
        listed = self.values.get('__all__', [])
        if len(listed) == 1 and isinstance(listed[0], (ast.List, ast.Tuple)):
            return any(isinstance(e, ast.Constant) and e.value == name for e in listed[0].elts)
        return not name.startswith('_')


def behind(flow, name, bindings):
    """(declarations, statements) a name still stands for, given the bindings it may have.

    A `def` or a `class` is a declaration. A statement that makes the value of the name
    out of what the name held (`run = cache(run)`, `@run.setter`, `A.run = cache(A.run)`)
    keeps what was behind it, and any other one hides it. With several bindings (the
    branches of an `if`) each counts. `statements` lists every statement met on the way,
    the declarations among them, and both are in source order.
    """
    declared, statements, todo, seen = [], {}, list(bindings), set()
    while todo:
        binding = todo.pop()
        node = binding.node
        if id(binding) in seen or node is None:
            continue
        seen.add(id(binding))
        statements[id(node)] = node
        if binding.kind == 'star':                  # it may or may not bind the name
            todo += binding.before
            continue
        if isinstance(node, FUNCTIONS + (ast.ClassDef,)):
            declared.append(node)
            parts = node.decorator_list
        elif binding.kind == 'value' and binding.value is not None:
            parts = [binding.value]
        else:
            continue
        for part in parts:
            for read in ast.walk(part):
                if getattr(read, 'id', getattr(read, 'attr', None)) == name:
                    todo += flow.reads.get(id(read), ())
    if not declared:
        return [], []
    place = lambda node: (node.lineno, node.col_offset)
    return sorted(declared, key=place), sorted(statements.values(), key=place)


def covered(module, statements):
    """The source behind a name, as [(first line, last line, indentation, branches)].

    Each statement from its first decorator and, before it, the header of every `if`,
    `try`, `except`, `with`, `match`, `case` and loop around it: what decides whether a
    declaration is made is part of what was read. `branches` names the `else`, `except`
    or `finally` it is under. A literal test decides nothing, since the branch it rules
    out is not read. A `case` has no place of its own in the tree: it starts at its
    pattern, indented under its `match`.
    """
    spans = set()
    for node in statements:
        around = [(outer, field) for outer, field in module.around(node)
                  if isinstance(outer, (ast.stmt, ast.excepthandler, ast.match_case))
                  and not isinstance(outer, FUNCTIONS + (ast.ClassDef,))
                  and not (isinstance(outer, ast.If) and isinstance(outer.test, ast.Constant))]
        for (outer, _), (above, _) in zip(around, around[1:] + [(None, None)]):
            at = outer.pattern if isinstance(outer, ast.match_case) else outer
            inside = outer.cases[0].pattern if isinstance(outer, ast.Match) else outer.body[0]
            spans.add((at.lineno, max(at.lineno, inside.lineno - 1),
                       (above if at is not outer else outer).col_offset, ()))
        first = min([node.lineno] + [d.lineno for d in getattr(node, 'decorator_list', ())])
        spans.add((first, node.end_lineno, node.col_offset,
                   tuple(field for _, field in around if field != 'body')))
    return sorted(spans)


def declaration(index, path, symbol, whole=None):
    """(file, qualified name, what it covers) of what a citation names, or None.

    The name must still mean a class, a function or a method once its module has run
    (`behind`), and all that stands behind it is what it covers (`covered`). A bare name is
    looked for at module level, then as a method of the one class that declares it. A
    method the class does not declare, or no longer has, is the one Python would run: the
    file and class that declare it, found in `whole()`, the index of every file, when the
    one given holds this file alone. One that was given another value is none.
    """
    module = index.modules.get(path)
    if module is None:
        return None
    owner, _, name = symbol.rpartition('.')
    if not owner:
        statements = module.declared(name)[1]
        if statements:
            return path, name, covered(module, statements)
        owners = method_owners(module, name)
        if len(owners) != 1:
            return None
        owner = owners[0]
    if not module.classes_named(owner):
        return None
    at = (path, owner)
    while at is not None:
        held, statements = index.modules[at[0]].method(at[1], name)
        if statements:
            return at[0], f'{at[1]}.{name}', covered(index.modules[at[0]], statements)
        if any(not isinstance(binding.node, ast.Delete) for binding in held):
            return None
        index = whole() if whole is not None else index
        at, whole = index.find_method(path, owner, name, after=at), None
    return None


def method_owners(module, name):
    """The classes of a module that declare a method of this name, in source order."""
    return [owner for owner in module.classes if module.method(owner, name)[1]]


def flat_body(body):
    """The statements of a body, looking through `if`, `try` and `with`.

    A class declared under `if settings.DEBUG:` or `try: ... except ImportError:` is a
    declaration of the module like any other.
    """
    for stmt in body:
        if isinstance(stmt, ast.If):
            # a literal test rules one branch out
            if not isinstance(stmt.test, ast.Constant) or stmt.test.value:
                yield from flat_body(stmt.body)
            if not isinstance(stmt.test, ast.Constant) or not stmt.test.value:
                yield from flat_body(stmt.orelse)
        elif isinstance(stmt, ast.Try):
            yield from flat_body(stmt.body)
            for handler in stmt.handlers:
                yield from flat_body(handler.body)
            yield from flat_body(stmt.orelse)
            yield from flat_body(stmt.finalbody)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            yield from flat_body(stmt.body)
        else:
            yield stmt


def assignments(stmt):
    """(target, value) pairs of a statement; empty when it assigns nothing."""
    if isinstance(stmt, ast.Assign):
        return [(target, stmt.value) for target in stmt.targets]
    if isinstance(stmt, (ast.AnnAssign, ast.NamedExpr)) and stmt.value is not None:
        return [(stmt.target, stmt.value)]
    return []


def is_self_attr(node):
    return (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            and node.value.id == 'self')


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


OPAQUE = Binding('opaque')
NOWHERE = frozenset()
UNKNOWN_NAME = frozenset([OPAQUE])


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
        self.reads, self.owners, self._made, self.ends = {}, {}, {}, {}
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
        body = [node.body] if isinstance(node, ast.Lambda) else node.body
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
            self._expression(body[0], block, env)
        else:
            self._body(body, block, env)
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
                    and node.func.id == 'super' and block.owner:
                self.owners[id(node)] = block.owner
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                    and f'{node.value.id}.{node.attr}' in env:
                self.reads[id(node)] = env[f'{node.value.id}.{node.attr}']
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
        ends = [self._body(stmt.body, block, dict(env))]
        # an exception may come from anywhere in the body: all it bound may be there
        raised = dict(env)
        for name, found in block.bound.items():
            new = found - seen.get(name, set())
            if new:
                raised[name] = raised.get(name, NOWHERE) | frozenset(new)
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
        after = self._body(stmt.finalbody, block, dict(raised) if end is None else end)
        return None if end is None else after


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


def past(order, after):
    """The part of a resolution order a search goes through: all of it, or what comes
    after a class, which is nothing when the class is not in it."""
    if after is None:
        return order
    return order[order.index(after) + 1:] if after in order else []


def own_object(flow, node, depth=0):
    """The class whose object a name stands for in one of its methods: `self`, `cls`, or a
    name that was given one of them. None for anything else."""
    held = flow.reads.get(id(node), NOWHERE) if isinstance(node, ast.Name) else NOWHERE
    found = {b.value[1] if b.kind == 'self' else
             own_object(flow, b.value, depth + 1) if b.kind == 'value' and depth < 9 else None
             for b in held}
    return found.pop() if len(found) == 1 else None


# What a queue's decorator adds to a function to have it run, there or elsewhere.
HANDS_OVER = {'delay', 'apply_async', 'apply', 's', 'si', 'signature', 'subtask', 'map',
              'starmap', 'chunks', 'run', 'send', 'send_with_options', 'enqueue',
              'aenqueue', 'defer', 'defer_async', 'schedule', 'call_local', 'kiq',
              'remote', 'spawn', 'submit'}
# Python's own attributes that run the function they are read from,
RUNS_IT = {'__call__', '__wrapped__', '__func__'}
# and its own functions that call what they are given.
CALLS_GIVEN = {'sorted', 'min', 'max', 'map', 'filter'}
# Django's own way to say "run this once what I wrote is saved", as {(module, name)}.
ON_COMMIT = {('django.db', 'transaction'), ('django.db.transaction', 'on_commit')}


def runs_through(attr, function):
    """Whether calling an attribute of a function runs the function."""
    return attr in RUNS_IT or attr in HANDS_OVER and bool(getattr(function, 'decorator_list', ()))


def inner_functions(flow, node, depth=0):
    """The nested functions and lambdas an expression may stand for: the lambda written
    there, or a name that was given one."""
    if isinstance(node, ast.Lambda):
        return [node]
    found = []
    for binding in flow.reads.get(id(node), ()) if isinstance(node, ast.Name) and depth < 9 else ():
        if binding.kind == 'value':
            found += inner_functions(flow, binding.value, depth + 1)
        elif binding.kind == 'opaque' and isinstance(binding.node, FUNCTIONS):
            found.append(binding.node)
    return found


def after_commit(flow, func):
    """Whether a call is one of Django's `transaction.on_commit`."""
    if isinstance(func, ast.Attribute) and func.attr == 'on_commit':
        func = func.value
    held = flow.reads.get(id(func), ()) if isinstance(func, ast.Name) else ()
    return bool(held) and all(b.kind == 'import' and b.value in ON_COMMIT for b in held)


def run_by(flow, call):
    """The nested functions and lambdas a call runs.

    The one it calls, the one an attribute of its own runs (`inner.delay()`, as for any
    function) and those given to Python's `sorted`, `min`, `max`, `map` or `filter`, or to
    Django's `transaction.on_commit`. One that is returned, kept or handed to anything else
    is named there and not run.
    """
    func = call.func
    if after_commit(flow, func):
        given = call.args[:1] + [k.value for k in call.keywords if k.arg == 'func']
        return [fn for node in given for fn in inner_functions(flow, node)]
    if isinstance(func, ast.Attribute):
        return [fn for fn in inner_functions(flow, func.value) if runs_through(func.attr, fn)]
    given = [func]
    if isinstance(func, ast.Name) and func.id in CALLS_GIVEN and not flow.reads.get(id(func)):
        given = call.args + [keyword.value for keyword in call.keywords]
    return [fn for node in given for fn in inner_functions(flow, node)]


def run_with(flow, function):
    """A function, or a module, and the nested functions and lambdas that run when it does."""
    found = [function]
    for one in found:                               # grows while it is walked
        for node in own_nodes(one):
            if isinstance(node, ast.Call):
                found += [fn for fn in run_by(flow, node) if fn not in found]
    return found


def decorated(node, *names):
    """Whether a function carries one of these decorators, bare or as an attribute."""
    return any(getattr(d, 'id', getattr(d, 'attr', '')) in names
               for d in getattr(node, 'decorator_list', ()))


class PyIndex:
    """The parsed Python modules of one extraction."""

    def __init__(self, repo_root, paths, quiet=False, roots=(), carried=None):
        self.modules, self.failed, self.missing = {}, [], []
        self.quiet = quiet
        self.paths = {p for p in paths if p.endswith('.py')}
        for path in paths:
            if path not in self.paths:
                continue
            absolute = os.path.join(repo_root, *path.split('/'))
            try:
                with open(absolute, 'rb') as fh:
                    self.modules[path] = Module(path, ast.parse(fh.read(), filename=path))
            except (FileNotFoundError, NotADirectoryError):
                self.missing.append(path)
            except (SyntaxError, ValueError, RecursionError) as exc:
                self.failed.append(path)
                if not quiet:
                    warn(f'warning: {path}: not parsed ({type(exc).__name__}); '
                         'its calls come from the extractor alone')
        if self.missing and not quiet:
            warn(f'warning: {len(self.missing)} extracted Python files are not in --repo '
                 f'(first: {self.missing[0]}); their calls come from the extractor alone')
        self._packages = {p.rsplit('/', 1)[0] for p in self.paths if p.endswith('/__init__.py')}
        self._roots = self._source_roots()
        self._dirs = set()
        for path in self.paths:
            parts = path.split('/')[:-1]
            for n in range(1, len(parts) + 1):
                self._dirs.add('/'.join(parts[:n]))
        # folders Python looks in besides those that hold the importer: the ones the
        # config lists (`roots`), then what the project's own metadata says
        self._installed, self._ahead = declared_roots(repo_root, self._dirs, carried)
        self._given = [r for r in (folder_under('', root) for root in roots) if r is not None]
        # imports left without a target although files of that name exist, as
        # {(importer, module text): [(folder it would be found from, file)]}
        self.unrooted, self._scripts = {}, {}
        self._mro, self._children = {}, None
        self._settled, self._busy, self._cut = {}, set(), 0
        # where an answer was withheld: names with several possible meanings, as
        # {(file, line, name): [the declarations it may be]}, and chains too long to follow
        self.ambiguous, self.interrupted = {}, 0

    # ------------------------------------------------------------ module names

    def _source_roots(self):
        """Directories an absolute import may start from, the repository root first.

        A directory qualifies when it holds Python and is not itself inside a package:
        `src/` in a src layout, `services/api/` in a monorepo. Which of them an importer
        may use is for `find_module` to say.
        """
        roots = {''}
        for path in self.paths:
            folder = path.rsplit('/', 1)[0] if '/' in path else ''
            while folder in self._packages:     # never the repository root itself
                folder = folder.rsplit('/', 1)[0] if '/' in folder else ''
            roots.add(folder)
        return sorted(roots, key=lambda r: (r.count('/') if r else -1, r))

    def _module_at(self, base, dotted):
        """The file of a dotted name under a directory, or None.

        A directory without `__init__.py` (a namespace package) is returned as the
        directory itself, so that `from pkg import module` can go on from it.
        """
        path = '/'.join(p for p in [base] + dotted.split('.') if p)
        for candidate in (f'{path}/__init__.py' if path else '__init__.py', f'{path}.py'):
            if candidate in self.paths:
                return candidate
        return path + '/' if path in self._dirs else None

    def find_module(self, text, importer):
        """Resolve the module text of an import (`a.b`, `..c`) seen in file `importer`."""
        level = len(text) - len(text.lstrip('.'))
        dotted = text[level:]
        folder = importer.rsplit('/', 1)[0] if '/' in importer else ''
        if level:
            for _ in range(level - 1):
                if not folder:
                    return None
                folder = folder.rsplit('/', 1)[0] if '/' in folder else ''
            return self._module_at(folder, dotted)
        top = dotted.split('.')[0]
        if top in PRELOADED:
            return None
        # The folders that hold the importer, nearest first: its own, or the one above its
        # outermost package, then each one above that holds Python. The program is started
        # in one of them, and that one comes first on the path. A file made to be run
        # inside a package may be started in its own folder too.
        starts = [r for r in reversed(self._roots) if not r or importer.startswith(r + '/')]
        if top not in STDLIB and folder not in starts and self._is_script(importer):
            starts.append(folder)
        # Which one is known for a file pytest runs, and for a file under a folder the
        # config lists: the nearest. Then come the folders of the config and, for pytest
        # alone, its `pythonpath`.
        tested = re.search(r'(^|/)(test_[^/]*|[^/]*_test|conftest)\.py$', importer) is not None
        known = starts[:1] if tested else [r for r in sorted(self._given, key=len, reverse=True)
                                           if not r or importer.startswith(r + '/')][:1]
        after = self._given + [root for at, roots in self._ahead.items()
                               if tested and (not at or importer.startswith(at + '/'))
                               for root in roots]
        # What the project's metadata installs is importable wherever the importer is, as
        # long as one folder only answers. A name of the library is taken only by a file or
        # a package that stands ahead of it: not by a bare folder, nor by what is installed.
        installed = {h for h in (self._along([r], dotted) for r in self._installed)
                     if h and not h.endswith('/')}

        def found_from(start):
            path = [start] + after
            return self._along(path, dotted, True) or top not in STDLIB and (
                next(iter(installed)) if len(installed) == 1 else self._along(path, dotted))
        hits = []
        for folders in (known, [r for r in starts if r not in known]):
            hits = hits or [(r, hit) for r in folders for hit in [found_from(r)] if hit]
        if len({hit for _, hit in hits}) == 1:
            return hits[0][1]
        if not hits and top not in STDLIB:
            # A file of that name in a folder nothing puts on the path is not the target:
            # it is said, with the folder that would have to be one.
            hits = [(r, h) for r in self._roots for h in [self._module_at(r, dotted)]
                    if h and not h.endswith('/')]
        if hits:
            # so is one that depends on where the program starts, which the source does
            # not say: no target, and the files it may be
            self.unrooted[importer, text] = hits
        return None

    def _along(self, path, dotted, whole=False):
        """The module of a dotted name along a list of folders, the way Python walks them.

        The first folder that has the first name as a file or a package with `__init__`
        answers for the rest of the name. Folders that have it as a bare directory come
        after those, each adding its part; with `whole` they do not count.
        """
        top, parts = dotted.split('.')[0], []
        for root in path:
            head = self._module_at(root, top)
            if head and not head.endswith('/'):
                return self._module_at(root, dotted)
            if head and not whole:
                parts.append(self._module_at(root, dotted))
        return next((h for h in parts if h and not h.endswith('/')), None) or \
            next((h for h in parts if h), None)

    def _is_script(self, path):
        """Whether a file says it is run by itself: `if __name__ == '__main__':`."""
        if path not in self._scripts:
            module = self.modules.get(path)
            tests = [stmt.test for stmt in (module.tree.body if module else ())
                     if isinstance(stmt, ast.If)]
            self._scripts[path] = any(
                isinstance(test, ast.Compare) and len(test.comparators) == 1
                and {getattr(side, 'id', getattr(side, 'value', None))
                     for side in (test.left, test.comparators[0])} == {'__name__', '__main__'}
                for test in tests)
        return self._scripts[path]

    def report_imports(self):
        """Say which imports have a file of their name in the repository and no edge."""
        if not self.unrooted:
            return
        spots = [f'{importer} {text} ({" or ".join(sorted(file for _, file in found))})'
                 for (importer, text), found in sorted(self.unrooted.items())]
        folders = sorted({root or '.' for found in self.unrooted.values() for root, _ in found})
        rest = f', +{len(spots) - 5}' if len(spots) > 5 else ''
        warn(f'imports: {len(spots)} imports name a module the repository has in a folder '
             f'that may not be on the import path of the file, so they have no edge: '
             f'{", ".join(spots[:5])}{rest}; where Python looks depends on how the program '
             f'is started: list the folder in "python_roots" of the config '
             f'({", ".join(folders)})')

    # ------------------------------------------------------------ names

    def _member(self, module_path, name):
        """The entity `name` of a module (a file, or a namespace directory), or None."""
        if not module_path.endswith('/'):
            entity = self.lookup(module_path, name)
            if entity is not None:
                return entity
            if module_path.split('/')[-1] != '__init__.py':
                return None
            module = self.modules.get(module_path)
            if module and any(b.kind != 'import' for b in module.flow.at_end(name)
                              if not is_none(b.value)):
                return None                     # the package gives the name another meaning
            folder = module_path.rsplit('/', 1)[0] if '/' in module_path else ''
        else:
            folder = module_path[:-1]
        submodule = self._module_at(folder, name)
        return Entity('module', submodule) if submodule else None

    def _imported(self, source, importer):
        """The entity an import stands for."""
        text, name = source
        module_path = self.find_module(text, importer)
        if module_path is None:
            return Entity('external', name=text + ('.' + name if name else ''))
        if name is None:
            return Entity('module', module_path)
        # `from pkg import CONSTANT`: the name exists there but is not a declaration.
        # Anything reached through it hangs off the module that holds it.
        return self._member(module_path, name) or Entity('module', module_path, rest=(name,))

    def lookup(self, path, name):
        """The entity a module-level name stands for once the module has run, or None."""
        module = self.modules.get(path)
        return self._settle(path, name, module.flow.at_end(name)) if module else None

    def _settle(self, path, name, bindings, node=None):
        """The one entity a set of bindings agrees on, or None."""
        live = [b for b in bindings if not (b.kind == 'value' and is_none(b.value))]
        found = []
        for binding in sorted(live, key=lambda b: b.order):
            entity = self._bound(path, name, binding)
            if entity is None or (entity.rest and len(live) > 1):
                return None
            found.append(entity)
        return self._agreed(found, path, node, name)

    def _agreed(self, entities, path, node, text):
        """The one thing several answers mean, or None; a disagreement is put on record."""
        found = {}
        for entity in entities:
            if entity.key not in found or entity.typed:     # the less sure of two that agree
                found[entity.key] = entity
        if len(found) > 1 and node is not None and any(e.path for e in found.values()):
            self.ambiguous[path, node.lineno, text] = [
                f'{e.path}:{e.symbol}' if e.path else e.name for e in found.values()]
        return next(iter(found.values())) if len(found) == 1 else None

    def _once(self, key, answer):
        """`answer()`, remembered. None while it is being worked out: a cycle ends there."""
        if key in self._settled:
            return self._settled[key]
        if key in self._busy:
            self._cut += 1
            return None
        if len(self._busy) > MAX_CHAIN:
            self._cut += 1
            self.interrupted += 1
            return None
        self._busy.add(key)
        before = self._cut
        try:
            found = answer()
        finally:
            self._busy.discard(key)
        # An answer cut short by a cycle holds only for whoever is inside that cycle.
        if found is not None or self._cut == before or not self._busy:
            self._settled[key] = found
        return found

    def _bound(self, path, name, binding):
        """The entity one binding gives a name, or None when the source does not say."""
        return self._once((id(binding), name), lambda: self._read_binding(path, name, binding))

    def _read_binding(self, path, name, binding):
        kind, value = binding.kind, binding.value
        if kind == 'declared':
            return Entity(value, path, name)
        if kind == 'import':
            return self._imported(value, path)
        if kind == 'self':
            return Entity(value[0], path, value[1])
        if kind == 'star':
            target = self.find_module(value, path)
            module = self.modules.get(target)
            if module is None:                  # it may well bind the name: no way to tell
                return None
            if module.exports(name):
                entity = self._member(target, name)
                if entity is not None or module.flow.at_end(name):
                    return entity
            return self._settle(path, name, binding.before)
        entity = self._or_declared(self.resolve_expr(path, value) if kind == 'value' else None,
                                   path, binding.annotations.get(name))
        return entity if entity is not None and not entity.rest else None

    def _or_declared(self, entity, path, annotation):
        """What a name or an attribute holds: the value it was given or, when that is not an
        object made in sight, what it is annotated as.

        `obj: Base = Child()` is a Child. An annotation speaks for a value the source does
        not show, one that comes from outside, and one known by an annotation itself. It
        also does when the two disagree and the class is a factory: `book: Book = BookFactory()`.
        """
        if annotation is not None and (
                entity is None or entity.rest or entity.typed or entity.kind == 'external'):
            return self._annotation(path, annotation) or entity
        if annotation is not None and entity.kind == 'instance' and \
                self._may_make_another(entity.path, entity.name):
            declared = self._annotation(path, annotation)
            if declared is not None and \
                    (declared.path, declared.name) not in self.mro(entity.path, entity.name) \
                    and not self._is_protocol(declared.path, declared.name):
                return declared
        return entity

    def _may_make_another(self, path, name):
        """Whether calling a class may give an object of another one: a factory whose
        `__new__` or metaclass, or a base the project does not declare, decides it."""
        plain = ('object', 'ABC', 'Generic', 'Protocol')
        return any(base.split('.')[-1] not in plain for base in self.external_bases(path, name)) \
            or any('__new__' in info.methods or any(k.arg == 'metaclass' and getattr(
                k.value, 'attr', getattr(k.value, 'id', '')) != 'ABCMeta' for k in info.node.keywords)
                for info in (self.class_info(*owner) for owner in self.mro(path, name)) if info)

    def _is_protocol(self, path, name):
        return any(base.split('.')[-1] == 'Protocol' for base in self.external_bases(path, name))

    # ------------------------------------------------------------ classes

    def class_info(self, path, name):
        module = self.modules.get(path)
        return module.classes.get(name) if module else None

    def bases(self, path, name):
        """The direct bases of a class, as entities (external ones included)."""
        info = self.class_info(path, name)
        out = []
        for base in (info.bases if info else ()):
            if isinstance(base, ast.Subscript):     # Generic[T], Repository[Book]
                base = base.value
            entity = self.resolve_expr(path, base)
            if entity is not None:
                out.append(entity)
        return out

    def mro(self, path, name):
        """(path, class) in method resolution order: C3, else depth first."""
        key = (path, name)
        if key in self._mro:
            return self._mro[key]
        self._mro[key] = [key]                      # a cycle stops here
        parents = [(b.path, b.name) for b in self.bases(path, name)
                   if b.kind == 'class' and not b.rest and (b.path, b.name) != key]
        merged = c3_merge([list(self.mro(*p)) for p in parents] + [parents])
        if merged is None:
            merged = []
            for parent in parents:
                merged += [k for k in self.mro(*parent) if k not in merged]
        self._mro[key] = [key] + [k for k in merged if k != key]
        return self._mro[key]

    def external_bases(self, path, name):
        """Dotted names of the bases declared outside the extraction, over the MRO."""
        out = []
        for owner in self.mro(path, name):
            for base in self.bases(*owner):
                if base.kind == 'external' or base.rest:
                    dotted = '.'.join((base.name or '',) + base.rest).strip('.')
                    if dotted and dotted not in out:
                        out.append(dotted)
        return out

    def find_method(self, path, name, method, after=None):
        """The class of the MRO that declares `method`; `after` starts past a class.

        None as well when a nearer class gives the name another value (`save = None`).
        """
        for owner in past(self.mro(path, name), after):
            info = self.class_info(*owner)
            if info and method in info.methods:
                return owner
            if info and method in info.attrs:
                return None
        return None

    def descendants(self, path, name):
        """Every class of the project that inherits from this one, at any distance."""
        if self._children is None:
            self._children = {}
            for file, module in self.modules.items():
                for cls in module.classes:
                    for owner in self.mro(file, cls)[1:]:
                        self._children.setdefault(owner, []).append((file, cls))
        return self._children.get((path, name), [])

    def own_read(self, path, node, args=(), depth=0):
        """(method name, where its search starts) when `node` is a method read on the object
        its own method runs on; None when it is read on anything else.

        The start is (base, after): the MRO searched is that of `base`, or of the class of
        the object when `base` is None, past the class `after`, or from its first class
        when `after` is None.

            self.go(), cls.go()          (None, None)
            super().go()                 (None, the class the code is in)
            super(Class, self).go()      (None, Class)
            Base.go(self)                (Base, None), `args` being those of the call

        A `super(...)` whose class the source does not settle is read on nothing (`_super`).
        """
        flow = self.modules[path].flow
        if isinstance(node, ast.Name) and depth < 9:
            # go = self.go; go(): the name stands for what it was given
            given = {self.own_read(path, b.value, (), depth + 1) if b.kind == 'value' else None
                     for b in flow.reads.get(id(node), NOWHERE)}
            return given.pop() if len(given) == 1 else None
        if not isinstance(node, ast.Attribute):
            return None
        if isinstance(node.value, ast.Call) and id(node.value) in flow.owners:
            held = self.resolve_expr(path, node.value)
            return held and (node.attr, (None, held.owner))
        if own_object(flow, node.value):
            return node.attr, (None, None)
        own = own_object(flow, args[0]) if args else None
        named = self.resolve_expr(path, node.value) if own else None
        if named is not None and named.kind == 'class' and not named.rest \
                and (named.path, named.name) in self.mro(path, own):
            return node.attr, ((named.path, named.name), None)
        return None

    def _super(self, path, call):
        """What a `super(...)` in a method stands for, with the class it starts past.

        That is the class the code is in, or the one named first when the second argument
        is the method's own object. Anything else (`super(type(self), self)`) is not in
        the source: None, and the classes it may start past are put on record.
        """
        flow = self.modules[path].flow
        own, named = flow.owners[id(call)], None
        if not call.args:
            named = Entity('class', path, own)
        elif len(call.args) == 2 and own_object(flow, call.args[1]) == own:
            named = self.resolve_expr(path, call.args[0])
        if named is not None and named.kind == 'class' and not named.rest:
            return Entity('super', path, own, owner=(named.path, named.name))
        self.ambiguous[path, call.lineno, source_text(call)] = [
            f'{file}:{cls}' for file, cls in self.mro(path, own)]
        return None

    def own_targets(self, own, start, method):
        """{declaring class: [classes of the object]} of a method read in the code of `own`
        on the object it runs on, its search starting where `start` says (`own_read`).

        Which method that is depends on the object: in `class D(B, C)`, the `super()` of B
        goes to C. So every class that inherits the code is asked, the class itself first.
        The list is empty when all of them find the method in that class.
        """
        base, after = start
        found, asked = {}, [own] + self.descendants(*own)
        for receiver in asked:
            owner = self.find_method(*(base or receiver), method, after)
            if owner is not None:
                found.setdefault(owner, []).append(receiver)
        return {owner: [] if len(classes) == len(asked) else classes
                for owner, classes in found.items()}

    def runs(self, path, name, method, outside=lambda _base, _method: None):
        """[(path, 'Class.method')] that calling `method` on an instance runs on that object.

        The method itself comes first, wherever the MRO declares it, then every method it
        calls through `self` or `super()`, each looked up from the class of the instance. A
        method that is only named (`on_commit(self.notify)`) is not run here; a property is.
        `outside(base, method)` lists what `method` calls on the object when `base`, a class
        declared outside the extraction, has it, and None when it does not.
        """
        found, todo, seen = [], [(method, (None, None))], set()
        order = self.full_mro(path, name)
        for called, start in todo:                  # grows while it is walked
            if (called, start) in seen:
                continue
            seen.add((called, start))
            base, after = start
            for owner in past(self.full_mro(*base) if base else order, after):
                if owner[0] is None:                # a base the project does not declare
                    calls = outside(owner[1], called)
                    if calls is None:
                        continue
                    todo += [(other, (None, None)) for other in calls]
                    break
                info = self.class_info(*owner)
                if info and called in info.methods:
                    found.append((owner[0], f'{owner[1]}.{called}'))
                    todo += self._self_calls(owner, info.methods[called], path, name)
                    break
                if info and called in info.attrs:
                    break
        return found

    def _self_calls(self, owner, node, path, name):
        """(method, where its search starts) of what a method calls on its own object."""
        flow = self.modules[owner[0]].flow
        parts = [part for function in run_with(flow, node) for part in own_nodes(function)]
        out, called = [], {id(n.func) for n in parts if isinstance(n, ast.Call)}
        for part in parts:
            if isinstance(part, ast.Call):
                read = self.own_read(owner[0], part.func, part.args)
            else:
                # read and not called there: only a property runs
                read = self.own_read(owner[0], part) if isinstance(part, ast.Attribute) \
                    and isinstance(part.ctx, ast.Load) and id(part) not in called else None
                if read:
                    attr, (base, after) = read
                    found = self.find_method(*(base or (path, name)), attr, after)
                    if found is None or not decorated(self.class_info(*found).methods[attr],
                                                      'property', 'cached_property'):
                        continue
            if read:
                out.append(read)
        return out

    def full_mro(self, path, name):
        """The MRO with the bases declared outside the extraction in their place.

        Those are (None, dotted name); what they inherit from is not known here.
        """
        def order(owner, around):
            parents = []
            for base in self.bases(*owner):
                if base.kind == 'class' and not base.rest:
                    if (base.path, base.name) not in around:
                        parents.append((base.path, base.name))
                elif base.kind == 'external' or base.rest:
                    parents.append((None, '.'.join((base.name or '',) + base.rest).strip('.')))
            above = [order(p, around | {p}) if p[0] is not None else [p] for p in parents]
            merged = c3_merge(above + [parents])
            if merged is None:
                merged = list(dict.fromkeys(k for one in above for k in one))
            return [owner] + merged
        return order((path, name), {(path, name)})

    def class_values(self, path, name, attr):
        """The values assigned to a class attribute, by the nearest class of the MRO."""
        for owner in self.mro(path, name):
            info = self.class_info(*owner)
            if info and attr in info.attrs:
                return owner, info.attrs[attr]
        return None, []

    # ------------------------------------------------------------ expressions

    def _annotation(self, path, node):
        """The class an annotation names, as an instance: X, 'X', Optional[X], X | None."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                node = ast.parse(node.value, mode='eval').body
            except SyntaxError:
                return None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            sides = [s for s in (node.left, node.right) if not is_none(s)]
            return self._annotation(path, sides[0]) if len(sides) == 1 else None
        if isinstance(node, ast.Subscript):
            head = node.value.attr if isinstance(node.value, ast.Attribute) else \
                getattr(node.value, 'id', '')
            return self._annotation(path, node.slice) if head == 'Optional' else None
        if not isinstance(node, (ast.Name, ast.Attribute)):
            return None
        entity = self.resolve_expr(path, node)
        if entity is not None and entity.kind == 'class' and not entity.rest:
            return Entity('instance', entity.path, entity.name, typed=True)
        return None

    def _attribute(self, entity, attr):
        """`entity.attr`."""
        if entity.rest:
            return entity.with_rest(attr)
        if entity.kind == 'external':
            return Entity('external', name=f'{entity.name}.{attr}')
        if entity.kind == 'module':
            return self._member(entity.path, attr) or entity.with_rest(attr)
        if entity.kind == 'super':
            # one method, whatever the object: a mixin's `super()` may reach it in one class
            # that uses the mixin and leave the project in another
            found = self.own_targets((entity.path, entity.name), (None, entity.owner), attr)
            return Entity('method', *next(iter(found)), attr) if list(found.values()) == [[]] \
                else entity.with_rest(attr)
        if entity.kind in ('class', 'instance'):
            owner = self.find_method(entity.path, entity.name, attr)
            if owner is not None:
                here = (entity.path, entity.name)
                node = self.class_info(*owner).methods[attr]
                if decorated(node, 'property', 'cached_property'):
                    typed = node.returns and self._annotation(owner[0], node.returns)
                    return typed or entity.with_rest(attr)
                return Entity('method', owner[0], owner[1], attr,
                              here if owner != here else None)
            held = self._once((entity.path, entity.name, attr),
                              lambda: self._find_held(entity, attr))
            return held if held is not None else entity.with_rest(attr)
        return entity.with_rest(attr)               # function.delay, method.__name__

    def _find_held(self, entity, attr):
        """What an attribute of a class or an instance holds, by assignment or annotation."""
        for path, name in self.mro(entity.path, entity.name):
            info = self.class_info(path, name)
            if info is None:
                continue
            values = [v for v in info.attrs.get(attr, []) +
                      [value for _, value in info.self_attrs.get(attr, [])] if not is_none(v)]
            hit = self._one([self.resolve_expr(path, v) for v in values]) if values else None
            hit = self._or_declared(hit, path, info.self_types.get(attr))
            if hit is not None or values:
                return hit
        return None

    @staticmethod
    def _one(entities):
        """The single entity a set of assignments agrees on, or None."""
        found = {}
        for entity in entities:
            if entity is None or entity.rest:
                return None
            if entity.key not in found or entity.typed:
                found[entity.key] = entity
        return next(iter(found.values())) if len(found) == 1 else None

    def _dispatched(self, base, found, path, node):
        """`found`, what an attribute of `base` is, unless the object decides.

        An object known by its annotation may be of a subclass. When one of those gives
        the name a meaning of its own, which one holds is not in the source: the answer is
        the object with the attribute left over, and the candidates are put on record.
        With a single implementation the annotation is as good as the object.
        """
        if not (base.typed and base.kind == 'instance') or base.rest or found.rest:
            return found
        holders = []
        for cls in [(base.path, base.name)] + self.descendants(base.path, base.name):
            holder = self._holder(*cls, node.attr)
            if holder is not None and holder not in holders:
                holders.append(holder)
        if len(holders) < 2:
            return found
        self.ambiguous[path, node.lineno, source_text(node)] = [
            f'{file}:{cls}.{node.attr}' for file, cls in holders]
        return base.with_rest(node.attr)

    def _holder(self, path, name, attr):
        """The nearest class of the MRO that says what `attr` is, in any way."""
        for owner in self.mro(path, name):
            info = self.class_info(*owner)
            if info and any(attr in said for said in (
                    info.methods, info.attrs, info.self_attrs, info.self_types)):
                return owner
        return None

    def resolve_expr(self, path, node):
        """What an expression of a module refers to, or None when that is not known.

        A name read somewhere in the module means what it holds at that place; any other
        name, such as one inside a string annotation, what it holds once the module has run.
        """
        if isinstance(node, ast.Name):
            module = self.modules.get(path)
            held = module.flow.reads.get(id(node)) if module else None
            return self.lookup(path, node.id) if held is None \
                else self._settle(path, node.id, held, node)
        if isinstance(node, ast.Attribute):
            base = self.resolve_expr(path, node.value)
            return self._dispatched(base, self._attribute(base, node.attr), path, node) \
                if base is not None else None
        if isinstance(node, ast.Await):
            return self.resolve_expr(path, node.value)
        if isinstance(node, (ast.IfExp, ast.BoolOp, ast.NamedExpr)):
            # one of several expressions: an answer only when they all mean the same
            found = [self.resolve_expr(path, one) for one in alternatives(node)
                     if not is_none(one)]
            if any(entity is None or entity.rest for entity in found):
                return None
            return self._agreed(found, path, node, source_text(node))
        if isinstance(node, ast.Call):
            if path in self.modules and id(node) in self.modules[path].flow.owners:
                return self._super(path, node)
            called = self.resolve_expr(path, node.func)
            if called is None or called.kind == 'external':
                return called and Entity('external', name=f'{called.name}()')
            if called.rest:
                return called.with_rest('()')
            if called.kind == 'class':
                return Entity('instance', called.path, called.name)
            if called.kind in ('function', 'method'):
                fn = self.function_node(called)
                typed = fn is not None and fn.returns is not None and \
                    self._annotation(called.path, fn.returns)
                return typed or called.with_rest('()')
        return None

    def function_node(self, entity):
        if entity.kind == 'function':
            return self.modules[entity.path].functions.get(entity.name)
        info = self.class_info(entity.path, entity.name)
        return info.methods.get(entity.method) if info else None

    # ------------------------------------------------------------ what the pipeline asks

    def imports(self):
        """{file: [imported files]} in source order, from imports at any depth.

        `from pkg import Name` counts both the package `__init__` and the file that
        declares Name, because both run and only the second says what is used.
        """
        out = {}
        for path, module in self.modules.items():
            targets = []

            def add(target):
                if target and not target.endswith('/') and target != path \
                        and target not in targets:
                    targets.append(target)

            for node in module.import_nodes:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        add(self.find_module(alias.name, path))
                    continue
                text = '.' * node.level + (node.module or '')
                source = self.find_module(text, path)
                add(source)
                if source is None:
                    continue
                for alias in node.names:
                    entity = None if alias.name == '*' else self._member(source, alias.name)
                    if entity is not None and entity.kind != 'external':
                        add(entity.path)
            out[path] = targets
        if not self.quiet:
            self.report_imports()
        return out

    def declarations(self, path):
        """(classes, functions) of a file in the extractor's shape."""
        module = self.modules.get(path)
        if module is None:
            return [], []
        classes = [{'name': c.name, 'startLine': c.node.lineno, 'endLine': c.node.end_lineno,
                    'methods': list(c.methods), 'properties': []}
                   for c in module.classes.values()]
        functions = [{'name': n, 'startLine': f.lineno, 'endLine': f.end_lineno}
                     for n, f in module.functions.items()]
        return classes, functions

    def calls(self, path):
        """[(caller, target path, target symbol, line, extra)] of one file, in source order.

        `caller` is `Class.method`, a function, a class (for its body) or `<module>`.
        `extra` is {} for a plain call; `k: 'ref'` says the target is named but never
        called there (passed as an argument, listed in a class attribute), and `via` lists
        what was reached through it (`delay` on a task class that inherits it from
        outside, or the inherited method when the edge goes to the class that was used).
        `self` says the call is made on the caller's own object, and `on` lists the classes
        of the object for which the call leads there, each as (file, class).
        """
        module = self.modules.get(path)
        if module is None:
            return []
        collector = CallCollector(self, path)
        for stmt in module.tree.body:
            collector.visit_top(stmt)
        collector.settle_receivers()
        return collector.edges


def folder_under(base, name):
    """A folder named in a file that lies in `base`, from the repository root; None when
    it is not inside the repository."""
    if not isinstance(name, str) or name.startswith(('/', '\\')) or ':' in name:
        return None
    path = posixpath.normpath(posixpath.join(base, name.replace('\\', '/')))
    return None if path == '..' or path.startswith('../') else '' if path == '.' else path


def toml_values(text):
    """{(table, key): value text} of a TOML file, read just far enough to find the
    folders a project file names: tables, keys, and values that go on to the next lines."""
    out, table, key, held, fence = {}, '', None, '', None
    for line in text.splitlines():
        line = re.sub(r'\s+#.*$|^#.*$', '', line).strip()
        if key is None:
            header = re.match(r'\[\[?\s*([^\[\]]+?)\s*\]\]?$', line)
            pair = re.match(r'("[^"]*"|\'[^\']*\'|[\w.-]+)\s*=\s*(.*)$', line)
            if header:
                table = header.group(1)
            if not pair or header:
                continue
            key, held = pair.group(1).strip('"\''), pair.group(2)
            fence = held[:3] if held[:3] in ('"""', "'''") else None
        else:
            held += ' ' + line
        if fence and fence not in held[3:]:
            continue                            # a text over several lines is not read
        if fence or held.count('[') + held.count('{') <= held.count(']') + held.count('}'):
            out[table, key] = out.get((table, key), '') + ' ' + held
            key = None
    return out


QUOTED = re.compile(r'"([^"]*)"|\'([^\']*)\'')
# The tables of `pyproject.toml` that make a folder a project to install.
PACKAGERS = ('tool.poetry', 'tool.setuptools', 'tool.hatch', 'tool.flit', 'tool.pdm')


def quoted(text):
    return [a or b for a, b in QUOTED.findall(text or '')]


def project_folders(read):
    """(folders a project installs from, folders pytest puts ahead), as its files name them.

    `read(name)` gives the text of a file of the project's folder, '' when it is not
    there. setuptools (`package-dir`, `packages.find.where`, in any of its three files),
    Poetry (`packages`, `from`) and Hatch (`packages`, `sources`) are read. A project file
    with none of those keys stands for `src/` when there is one, else for its own folder:
    that is the None in the first list. pytest's `pythonpath` is the second.
    """
    named, ahead = [], []
    toml = toml_values(read('pyproject.toml'))
    is_project = any(table in ('project', 'build-system') or table.startswith(PACKAGERS)
                     for table, _ in toml)
    named += quoted(toml.get(('tool.setuptools.packages.find', 'where')))
    named += quoted(toml.get(('tool.setuptools.package-dir', '')))
    named += re.findall(r'(?:""|\'\')\s*=\s*["\']([^"\']*)["\']',
                        toml.get(('tool.setuptools', 'package-dir'), ''))
    named += re.findall(r'\bfrom\s*=\s*["\']([^"\']*)["\']',
                        toml.get(('tool.poetry', 'packages'), ''))
    named += quoted(toml.get(('tool.poetry.packages', 'from')))
    named += [posixpath.dirname(package) for package in
              quoted(toml.get(('tool.hatch.build.targets.wheel', 'packages')))]
    for table in ('tool.hatch.build', 'tool.hatch.build.targets.wheel'):
        named += quoted(toml.get((table, 'sources')))
    ahead += [one for text in quoted(toml.get(('tool.pytest.ini_options', 'pythonpath')))
              for one in text.split()]

    for name, section in (('setup.cfg', 'tool:pytest'), ('pytest.ini', 'pytest'),
                          ('tox.ini', 'pytest')):
        ini = configparser.RawConfigParser()
        try:
            ini.read_string(read(name))
        except configparser.Error:
            continue
        ahead += ini.get(section, 'pythonpath', fallback='').split()
        if name == 'setup.cfg':
            is_project = is_project or ini.has_section('metadata') or ini.has_section('options')
            named += ini.get('options.packages.find', 'where', fallback='').split()
            named += [line.partition('=')[2].strip() for line in
                      ini.get('options', 'package_dir', fallback='').splitlines()
                      if not line.partition('=')[0].strip() and '=' in line]

    setup = read('setup.py')
    try:
        calls = [node for node in ast.walk(ast.parse(setup)) if isinstance(node, ast.Call)]
    except (SyntaxError, ValueError):
        calls = []
    for node in calls:
        if getattr(node.func, 'id', getattr(node.func, 'attr', '')) in (
                'find_packages', 'find_namespace_packages'):
            named += [a.value for a in node.args[:1] + [k.value for k in node.keywords
                                                        if k.arg == 'where']
                      if isinstance(a, ast.Constant) and isinstance(a.value, str)]
        for keyword in node.keywords:
            if keyword.arg == 'package_dir' and isinstance(keyword.value, ast.Dict):
                named += [v.value for k, v in zip(keyword.value.keys, keyword.value.values)
                          if isinstance(k, ast.Constant) and k.value == ''
                          and isinstance(v, ast.Constant) and isinstance(v.value, str)]
    return (named or [None]) if is_project or setup.strip() else [], ahead


def declared_roots(repo_root, folders, carried=None):
    """(installed, {folder: put ahead}): where the project's own files say imports start.

    Packaging metadata makes its packages importable from anywhere once installed, after
    the standard library. pytest's `pythonpath` goes ahead of it, for the code under the
    file that sets it. Only folders that hold Python of the extraction count. `carried`,
    when given, lists the files that may be read: what is not in the commit says nothing.
    """
    def text_of(folder, name):
        if carried is not None and (f'{folder}/{name}' if folder else name) not in carried:
            return ''
        try:
            with open(os.path.join(repo_root, *folder.split('/'), name), encoding='utf-8',
                      errors='replace') as fh:
                return fh.read()
        except OSError:
            return ''

    installed, ahead = [], {}
    for folder in sorted(set(folders) | {''}):
        named, first = project_folders(lambda name: text_of(folder, name))
        for name in named:
            if name is None:                    # no key says: `src/` when there is one
                src = folder_under(folder, 'src')
                name = 'src' if src in folders else '.'
            root = folder_under(folder, name)
            if (root == '' or root in folders) and root not in installed:
                installed.append(root)
        first = [r for r in (folder_under(folder, name) for name in first)
                 if r == '' or r in folders]
        if first:
            ahead[folder] = first
    return installed, ahead


def is_none(node):
    return isinstance(node, ast.Constant) and node.value is None


def source_text(node, limit=60):
    """An expression as it would be written, cut short: what a report calls it."""
    text = ast.unparse(node)
    return text if len(text) <= limit else text[:limit - 3] + '...'


def c3_merge(sequences):
    """The C3 merge of Python's method resolution order, or None when it has none."""
    out, sequences = [], [list(s) for s in sequences if s]
    while sequences:
        for sequence in sequences:
            head = sequence[0]
            if not any(head in other[1:] for other in sequences):
                break
        else:
            return None
        out.append(head)
        sequences = [rest for rest in ([k for k in s if k != head] for s in sequences) if rest]
    return out


class CallCollector:
    """Walks one module and records its resolved calls and references."""

    # Calls whose class arguments are type tests, not uses.
    TYPE_TESTS = {'isinstance', 'issubclass', 'cast'}
    # Python's own attributes that only say something about a class or an object.
    ABOUT_IT = {'__name__', '__qualname__', '__doc__', '__module__', '__dict__', '__class__',
                '__annotations__', '__mro__', '__bases__', '__subclasses__', '__slots__'}

    def __init__(self, index, path):
        self.index, self.path = index, path
        self.edges, self.at, self.how = [], {}, {}
        self.flow = index.modules[path].flow
        # the nested functions and lambdas that run when the declaration being read does,
        # and whether what is being read is not one of them: what it calls is only named
        self.live, self.named = set(map(id, run_with(self.flow, index.modules[path].tree))), False

    def visit_top(self, stmt):
        self._statement(stmt, MODULE_CALLER, None, False)

    def _statement(self, node, caller, owner, inside):
        """Dispatch a node; declarations open a new caller, the rest is an expression.

        `owner` is the class whose body or method this is and `inside` says whether a
        function is being read: a function declared there belongs to its host.
        """
        if isinstance(node, ast.ClassDef):
            top = not inside and caller == MODULE_CALLER
            name = node.name if top else caller
            for part in node.decorator_list:
                self._statement(part, name, owner, inside)
            for stmt in node.body:
                self._statement(stmt, name, (self.path, node.name) if top else owner, inside)
        elif isinstance(node, FUNCTIONS + (ast.Lambda,)):
            name, body = caller, node.body
            if isinstance(node, ast.Lambda):
                body = [body]
            elif not inside and caller == MODULE_CALLER:
                name = node.name
            elif not inside and owner and caller == owner[1]:
                name = f'{owner[1]}.{node.name}'
            # decorators and defaults run where the function is declared, its body when
            # it is called: by itself for a declaration, with its host for a nested one
            for part in getattr(node, 'decorator_list', []) + node.args.defaults + \
                    [d for d in node.args.kw_defaults if d]:
                self._statement(part, name, owner, inside)
            held = self.live, self.named
            if name != caller:
                self.live = set(map(id, run_with(self.flow, node)))
            self.named = self.named or id(node) not in self.live
            for stmt in body:
                self._statement(stmt, name, owner, True)
            self.live, self.named = held
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None:
                self._statement(node.value, caller, owner, inside)
        elif isinstance(node, ast.ExceptHandler):
            for stmt in node.body:
                self._statement(stmt, caller, owner, inside)
        elif isinstance(node, ast.Call):
            self._call(node, caller, owner, inside)
        elif isinstance(node, (ast.Name, ast.Attribute)):
            self._reference(node, caller, owner, inside)
        elif not isinstance(node, (ast.Import, ast.ImportFrom)):
            for child in ast.iter_child_nodes(node):
                self._statement(child, caller, owner, inside)

    def _call(self, node, caller, owner, inside):
        func = node.func
        own = owner if inside else None
        entity = self.index.resolve_expr(self.path, func)
        root, through = self._root_class(func, own)
        if root is not None and entity is not None and entity.key != root.key \
                and (entity.path, entity.name) != (root.path, root.name) \
                and entity.owner != (root.path, root.name):
            # Book.objects.overdue(): the call lands on the manager, and Book is what the
            # line is about. With nothing found past Book, Book alone is the answer.
            self._add(caller, root.path, root.name, node.lineno, None, through)
            if entity.rest:
                entity = None
        if entity is not None:
            self._emit(caller, entity, node.lineno, self._unproven(entity), own,
                       self.index.own_read(self.path, func, node.args))
        if not isinstance(func, ast.Name):
            # `A().b(x)` and `f(x).c()`: the inner call is a call of its own
            inner = func
            while isinstance(inner, ast.Attribute):
                inner = inner.value
            if not isinstance(inner, ast.Name):
                self._statement(inner, caller, owner, inside)
        type_test = isinstance(func, ast.Name) and func.id in self.TYPE_TESTS
        for arg in node.args[:1] if type_test and func.id != 'cast' else (
                node.args[1:] if type_test else node.args):
            self._statement(arg, caller, owner, inside)
        for keyword in node.keywords:
            self._statement(keyword.value, caller, owner, inside)

    def _unproven(self, entity):
        """'ref' when a call ends on an attribute that does not run what it hangs from.

        `target.__name__.upper()` runs `str.upper`: `target` is named there and no more. A
        function is run through an attribute only by Python's own (`__call__`) or, when
        it has a decorator, by what a queue adds to it (`task.delay()`). A class stays
        called through anything but Python's data about it. `f().x()` did call `f`. An
        object known by its annotation, asked for something its classes declare and the
        source does not settle, is named too: `via` keeps what was asked of it.
        """
        first = entity.rest[0] if entity.rest else '()'
        if entity.kind in ('function', 'method') and first != '()':
            if '()' not in entity.rest[1:2] and len(entity.rest) > 1:
                return 'ref'                        # an attribute of the attribute
            return None if runs_through(first, self.index.function_node(entity)) else 'ref'
        if entity.kind in ('class', 'instance') and first in self.ABOUT_IT:
            return 'ref'
        if entity.kind == 'instance' and entity.typed and entity.rest and \
                self.index._holder(entity.path, entity.name, first) is not None:
            return 'ref'                            # which class answers is not known
        return None

    def _reference(self, node, caller, owner, inside):
        if isinstance(getattr(node, 'ctx', None), ast.Load):
            entity = self.index.resolve_expr(self.path, node)
            # an instance passed around is not a mention of its class
            if entity is not None and not entity.rest and \
                    entity.kind in ('class', 'function', 'method'):
                # a local alias (`task = SolveTask`) was already recorded where it was made
                if not (inside and isinstance(node, ast.Name) and self._is_alias(node)):
                    self._emit(caller, entity, node.lineno, 'ref', owner if inside else None,
                               self.index.own_read(self.path, node))
                return
        if isinstance(node, ast.Attribute):
            inner = node.value
            while isinstance(inner, ast.Attribute):
                inner = inner.value
            if not isinstance(inner, ast.Name):
                self._statement(inner, caller, owner, inside)

    def _is_alias(self, node):
        held = self.flow.reads.get(id(node), NOWHERE)
        return bool(held) and not held & self.flow.at_end(node.id) \
            and all(b.kind == 'value' for b in held)

    def _root_class(self, node, own):
        """(class entity, attribute path) when a dotted callee starts at a named class."""
        names = []
        while isinstance(node, ast.Attribute):
            names.append(node.attr)
            node = node.value
            entity = self.index.resolve_expr(self.path, node)
            if entity is not None and entity.kind == 'class' and not entity.rest:
                if (entity.path, entity.name) == own:
                    return None, ''
                return entity, '.'.join(reversed(names))
        return None, ''

    def _emit(self, caller, entity, line, kind, own, mine=None):
        if mine and own and (entity.kind in ('method', 'super')
                             or entity.rest and own == (entity.path, entity.name)):
            # self.go(), super().go(): what runs is the `go` the class of the object finds,
            # so there is one edge per method it may be, each saying for which classes
            attr, start = mine
            for target, classes in self.index.own_targets(own, start, attr).items():
                if not decorated(self.index.class_info(*target).methods[attr],
                                 'property', 'cached_property'):
                    self._add(caller, target[0], f'{target[1]}.{attr}', line, kind, '', classes,
                              'super' if any(start) else 'self')
            return
        if entity.kind not in ('class', 'function', 'method', 'instance'):
            return
        via = '.'.join(r for r in entity.rest if r != '()')
        if entity.kind == 'instance' and not via:
            return                                  # calling an instance: __call__ unknown
        if entity.kind == 'instance' and own == (entity.path, entity.name):
            return                                  # self.<attribute nothing declares>
        if entity.kind == 'method' and not via:
            # the class of the object it is called on
            self._add(caller, entity.path, entity.symbol, line, kind, via,
                      [entity.owner or (entity.path, entity.name)])
        else:
            self._add(caller, entity.path, entity.symbol, line, kind, via)
        if entity.owner is not None and entity.owner != own:
            # Book().save() where save is inherited: the call reaches Base.save, and the
            # class that was used is Book. Both ends must be able to say so.
            self._add(caller, entity.owner[0], entity.owner[1], line, kind, entity.method)

    def _add(self, caller, path, symbol, line, kind, via, on=(), mine=''):
        """One edge per (caller, target): the first line, and all it was reached for."""
        if path == self.path and symbol == caller:
            return
        kind = 'ref' if self.named else kind
        key = (caller, path, symbol)
        if key not in self.at:
            self.at[key] = len(self.edges)
            self.edges.append((caller, path, symbol, line, {'k': kind} if kind else {}))
        extra = self.edges[self.at[key]][4]
        if not kind:
            extra.pop('k', None)                    # called somewhere: not a mere mention
        if via and via not in extra.get('via', []):
            extra.setdefault('via', []).append(via)
        self.how.setdefault(key, []).append((kind, mine, list(on)))

    def settle_receivers(self):
        """Say on each edge which object it is about, now that all its calls are known.

        `self` when every call is made on the caller's own object, `"super"` when one of
        them goes through `super()`, and then `on` lists the classes of that object for
        which it leads there, unless it does for all of them. On another object, `on` lists
        its classes when one of them inherits the method. A class is (file, name).
        """
        for key, at in self.at.items():
            extra = self.edges[at][4]
            said = [(mine, on) for kind, mine, on in self.how[key] if kind == extra.get('k')]
            names = list(dict.fromkeys(name for _, on in said for name in on))
            if all(mine for mine, _ in said):
                extra['self'] = 'super' if any(mine == 'super' for mine, _ in said) else True
                if all(on for _, on in said):
                    extra['on'] = names
            elif not any(mine for mine, _ in said) and \
                    names not in ([], [(key[1], key[2].split('.')[0])]):
                extra['on'] = names
