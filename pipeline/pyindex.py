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
import os

try:
    from _common import warn
except ImportError:  # imported as part of the package
    from pipeline._common import warn

# The caller of code that runs when the module is imported, outside any declaration.
MODULE_CALLER = '<module>'

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)

# A bound on every walk that follows names from file to file, so that a cycle of
# re-exports or of assignments ends instead of recursing.
MAX_DEPTH = 24


class Entity:
    """What an expression refers to.

    `kind` is 'module', 'class', 'function', 'method', 'instance' or 'external'. `path`
    is the file that declares it, `name` the class or function, `method` the method name
    and `owner` the (path, class) the method was looked up on when it is inherited.
    `rest` lists the attributes left over after the last one that could be resolved:
    `Task.delay` on a class with no `delay` of its own is the class with rest ('delay',).
    """

    __slots__ = ('kind', 'path', 'name', 'method', 'owner', 'rest')

    def __init__(self, kind, path=None, name=None, method=None, owner=None, rest=()):
        self.kind, self.path, self.name = kind, path, name
        self.method, self.owner, self.rest = method, owner, tuple(rest)

    @property
    def key(self):
        return (self.kind, self.path, self.name, self.method)

    @property
    def symbol(self):
        return f'{self.name}.{self.method}' if self.method else self.name

    def with_rest(self, *names):
        return Entity(self.kind, self.path, self.name, self.method, self.owner,
                      self.rest + names)


class ClassInfo:
    def __init__(self, name, node):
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
        for stmt in flat_body(tree.body):
            if isinstance(stmt, ast.ClassDef):
                self.classes[stmt.name] = ClassInfo(stmt.name, stmt)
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


def flat_body(body):
    """The statements of a body, looking through `if`, `try` and `with`.

    A class declared under `if settings.DEBUG:` or `try: ... except ImportError:` is a
    declaration of the module like any other.
    """
    for stmt in body:
        if isinstance(stmt, ast.If):
            yield from flat_body(stmt.body)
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


class PyIndex:
    """The parsed Python modules of one extraction."""

    def __init__(self, repo_root, paths, quiet=False):
        self.modules, self.failed, self.missing = {}, [], []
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
        self._packages = {p.rsplit('/', 1)[0] if '/' in p else ''
                          for p in self.paths if p.split('/')[-1] == '__init__.py'}
        self._roots = self._source_roots()
        self._dirs = set()
        for path in self.paths:
            parts = path.split('/')[:-1]
            for n in range(1, len(parts) + 1):
                self._dirs.add('/'.join(parts[:n]))
        self._mro, self._scopes, self._held_cache = {}, {}, {}

    # ------------------------------------------------------------ module names

    def _source_roots(self):
        """Directories an absolute import may start from, the repository root first.

        A directory qualifies when it holds Python and is not itself inside a package:
        `src/` in a src layout, `services/api/` in a monorepo.
        """
        roots = {''}
        for path in self.paths:
            folder = path.rsplit('/', 1)[0] if '/' in path else ''
            while folder in self._packages:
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
        own = [r for r in self._roots if not r or importer.startswith(r + '/')]
        hits = [self._module_at(r, dotted) for r in own]
        files = [h for h in hits if h and not h.endswith('/')]
        if files:
            return files[0]
        # a root the importer is not under (tests/ importing src/): only when unambiguous
        others = {h for h in (self._module_at(r, dotted) for r in self._roots if r not in own)
                  if h and not h.endswith('/')}
        if len(others) == 1:
            return others.pop()
        return next((h for h in hits if h), None)

    # ------------------------------------------------------------ names

    def _member(self, module_path, name, depth=0):
        """The entity `name` of a module (a file, or a namespace directory), or None."""
        if depth > MAX_DEPTH:
            return None
        if not module_path.endswith('/'):
            entity = self.lookup(module_path, name, None, depth + 1)
            if entity is not None:
                return entity
            if module_path.split('/')[-1] != '__init__.py':
                return None
            folder = module_path.rsplit('/', 1)[0] if '/' in module_path else ''
        else:
            folder = module_path[:-1]
        submodule = self._module_at(folder, name)
        return Entity('module', submodule) if submodule else None

    def _imported(self, binding, importer, depth):
        """The entity an import binding stands for."""
        text, name = binding
        module_path = self.find_module(text, importer)
        if module_path is None:
            return Entity('external', name=text + ('.' + name if name else ''))
        if name is None:
            return Entity('module', module_path)
        entity = self._member(module_path, name, depth + 1)
        # `from pkg import CONSTANT`: the name exists there but is not a declaration.
        # Anything reached through it hangs off the module that holds it.
        return entity or Entity('module', module_path, rest=(name,))

    def lookup(self, path, name, scope=None, depth=0):
        """The entity a bare name refers to in a module, `scope` being local bindings."""
        if depth > MAX_DEPTH:
            return None
        if scope is not None:
            hit = scope.lookup(name, depth)
            if hit is not None:
                return hit if hit.kind != 'unknown' else None
        module = self.modules.get(path)
        if module is None:
            return None
        if name in module.classes:
            return Entity('class', path, name)
        if name in module.functions:
            return Entity('function', path, name)
        if name in module.imports:
            return self._imported(module.imports[name], path, depth + 1)
        if name in module.values:
            return self._one([self.resolve_expr(path, v, None, depth + 1)
                              for v in module.values[name]
                              if not is_none(v)])
        for text in module.stars:
            target = self.find_module(text, path)
            if target and target != path:
                entity = self._member(target, name, depth + 1)
                if entity is not None:
                    return entity
        return None

    @staticmethod
    def _one(entities):
        """The single entity a set of assignments agrees on, or None."""
        found = {}
        for entity in entities:
            if entity is None or entity.rest:
                return None
            found[entity.key] = entity
        return next(iter(found.values())) if len(found) == 1 else None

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
        """The class of the MRO that declares `method`; `after` starts past a class."""
        order = self.mro(path, name)
        if after is not None and after in order:
            order = order[order.index(after) + 1:]
        for owner in order:
            info = self.class_info(*owner)
            if info and method in info.methods:
                return owner
        return None

    def runs(self, path, name, method, outside=lambda _method: ()):
        """[(path, 'Class.method')] that calling `method` on an instance runs on that object.

        The method itself comes first, wherever the MRO declares it, then every method it
        reaches through `self` or `super()`, each looked up from the class of the instance.
        `outside(method)` names what a method declared outside the extraction calls.
        """
        found, todo, seen = [], [(method, None)], set()
        for called, after in todo:                  # grows while it is walked
            if (called, after) in seen:
                continue
            seen.add((called, after))
            owner = self.find_method(path, name, called, after)
            if owner is None:
                todo += [(other, None) for other in outside(called)]
                continue
            found.append((owner[0], f'{owner[1]}.{called}'))
            for node in ast.walk(self.class_info(*owner).methods[called]):
                if is_self_attr(node):
                    todo.append((node.attr, None))
                elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Call) \
                        and getattr(node.value.func, 'id', '') == 'super':
                    todo.append((node.attr, owner))
        return found

    def class_values(self, path, name, attr):
        """The values assigned to a class attribute, by the nearest class of the MRO."""
        for owner in self.mro(path, name):
            info = self.class_info(*owner)
            if info and attr in info.attrs:
                return owner, info.attrs[attr]
        return None, []

    # ------------------------------------------------------------ expressions

    def _annotation(self, path, node, depth):
        """The class an annotation names, as an instance: X, 'X', Optional[X], X | None."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                node = ast.parse(node.value, mode='eval').body
            except SyntaxError:
                return None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            sides = [s for s in (node.left, node.right) if not is_none(s)]
            return self._annotation(path, sides[0], depth) if len(sides) == 1 else None
        if isinstance(node, ast.Subscript):
            head = node.value.attr if isinstance(node.value, ast.Attribute) else \
                getattr(node.value, 'id', '')
            return self._annotation(path, node.slice, depth) if head == 'Optional' else None
        if not isinstance(node, (ast.Name, ast.Attribute)):
            return None
        entity = self.resolve_expr(path, node, None, depth + 1)
        if entity is not None and entity.kind == 'class' and not entity.rest:
            return Entity('instance', entity.path, entity.name)
        return None

    def _attribute(self, entity, attr, depth):
        """`entity.attr`."""
        if entity.rest:
            return entity.with_rest(attr)
        if entity.kind == 'external':
            return Entity('external', name=f'{entity.name}.{attr}')
        if entity.kind == 'module':
            return self._member(entity.path, attr, depth + 1) or entity.with_rest(attr)
        if entity.kind in ('class', 'instance'):
            owner = self.find_method(entity.path, entity.name, attr)
            if owner is not None:
                here = (entity.path, entity.name)
                node = self.class_info(*owner).methods[attr]
                if any(getattr(d, 'id', getattr(d, 'attr', '')) in ('property',
                                                                    'cached_property')
                       for d in node.decorator_list):
                    typed = node.returns and self._annotation(owner[0], node.returns, depth + 1)
                    return typed or entity.with_rest(attr)
                return Entity('method', owner[0], owner[1], attr,
                              here if owner != here else None)
            held = self._held(entity, attr, depth + 1)
            return held if held is not None else entity.with_rest(attr)
        return entity.with_rest(attr)               # function.delay, method.__name__

    def scope_of(self, path, node, owner=None, parent=None):
        """The Scope of a function node, built once."""
        if id(node) not in self._scopes:
            self._scopes[id(node)] = Scope(self, path, node, owner, parent)
        return self._scopes[id(node)]

    def _held(self, entity, attr, depth):
        """What an attribute of a class or an instance holds, by assignment or annotation."""
        key = (entity.path, entity.name, attr)
        if key not in self._held_cache:
            self._held_cache[key] = None            # an attribute defined through itself
            self._held_cache[key] = self._find_held(entity, attr, depth)
        return self._held_cache[key]

    def _find_held(self, entity, attr, depth):
        if depth > MAX_DEPTH:
            return None
        for path, name in self.mro(entity.path, entity.name):
            info = self.class_info(path, name)
            if info is None:
                continue
            values = [self.resolve_expr(path, v, None, depth + 1)
                      for v in info.attrs.get(attr, []) if not is_none(v)]
            for method, value in info.self_attrs.get(attr, []):
                if not is_none(value):
                    scope = self.scope_of(path, method, (path, name))
                    values.append(self.resolve_expr(path, value, scope, depth + 1))
            hit = self._one(values) if values else None
            if hit is None and attr in info.self_types:
                hit = self._annotation(path, info.self_types[attr], depth + 1)
            if hit is not None:
                return hit
            if values:
                return None
        return None

    def resolve_expr(self, path, node, scope=None, depth=0):
        """What an expression of a module refers to, or None when that is not known."""
        if depth > MAX_DEPTH:
            return None
        if isinstance(node, ast.Name):
            return self.lookup(path, node.id, scope, depth + 1)
        if isinstance(node, ast.Attribute):
            base = self.resolve_expr(path, node.value, scope, depth + 1)
            return self._attribute(base, node.attr, depth + 1) if base is not None else None
        if isinstance(node, ast.Await):
            return self.resolve_expr(path, node.value, scope, depth + 1)
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == 'super' and scope:
                return scope.super_entity()
            called = self.resolve_expr(path, node.func, scope, depth + 1)
            if called is None or called.kind == 'external':
                return called and Entity('external', name=f'{called.name}()')
            if called.rest:
                return called.with_rest('()')
            if called.kind == 'class':
                return Entity('instance', called.path, called.name)
            if called.kind in ('function', 'method'):
                fn = self.function_node(called)
                typed = fn is not None and fn.returns is not None and \
                    self._annotation(called.path, fn.returns, depth + 1)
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
        """
        module = self.modules.get(path)
        if module is None:
            return []
        collector = CallCollector(self, path)
        for stmt in module.tree.body:
            collector.visit_top(stmt)
        return collector.edges


def is_none(node):
    return isinstance(node, ast.Constant) and node.value is None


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


class Scope:
    """Names a function binds: parameters, local assignments and local imports."""

    def __init__(self, index, path, node, owner=None, parent=None):
        self.index, self.path, self.node = index, path, node
        self.owner, self.parent = owner, parent
        self.imports, self.stars, self.values, self.opaque = {}, [], {}, set()
        self.annotations, self._hits = {}, {}
        args = node.args
        every = args.posonlyargs + args.args + args.kwonlyargs
        self.self_name = None
        if owner and not parent and args.args and not any(
                getattr(d, 'id', '') == 'staticmethod' for d in node.decorator_list):
            self.self_name = (args.posonlyargs + args.args)[0].arg
            self.is_class = any(getattr(d, 'id', '') == 'classmethod'
                                for d in node.decorator_list)
        for arg in every + [a for a in (args.vararg, args.kwarg) if a]:
            self.opaque.add(arg.arg)
            if arg.annotation is not None:
                self.annotations[arg.arg] = arg.annotation
        for child in own_nodes(node):
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                bind_import(child, self.imports, self.stars)
            elif isinstance(child, FUNCTIONS + (ast.ClassDef,)):
                self.opaque.add(child.name)
            elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                self.opaque.add(child.id)
            if isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
                self.annotations[child.target.id] = child.annotation
            for target, value in assignments(child):
                if isinstance(target, ast.Name):
                    self.values.setdefault(target.id, []).append(value)

    def super_entity(self):
        """`super()`: the class itself, looked up past its own methods."""
        return Entity('super', *self.owner) if self.owner else None

    def lookup(self, name, depth):
        if name not in self._hits:
            self._hits[name] = None                 # `x = x.next()` stops here
            self._hits[name] = self._find(name, depth)
        return self._hits[name]

    def _find(self, name, depth):
        index = self.index
        if name == self.self_name:
            return Entity('class' if self.is_class else 'instance', *self.owner)
        if name in self.imports:
            return index._imported(self.imports[name], self.path, depth + 1)
        if name in self.annotations:
            hit = index._annotation(self.path, self.annotations[name], depth + 1)
            if hit is not None:
                return hit
        if name in self.values:
            hit = index._one([index.resolve_expr(self.path, v, self, depth + 1)
                              for v in self.values[name] if not is_none(v)])
            return hit or Entity('unknown')
        if name in self.opaque:
            return Entity('unknown')            # bound here to something not followed
        return self.parent.lookup(name, depth + 1) if self.parent else None


def own_nodes(function):
    """Every node of a function body, without entering nested functions or classes."""
    stack = list(reversed(function.body))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, FUNCTIONS + (ast.ClassDef, ast.Lambda)):
            stack.extend(reversed(list(ast.iter_child_nodes(node))))


class CallCollector:
    """Walks one module and records its resolved calls and references."""

    # Calls whose class arguments are type tests, not uses.
    TYPE_TESTS = {'isinstance', 'issubclass', 'cast'}

    def __init__(self, index, path):
        self.index, self.path = index, path
        self.edges, self.at = [], {}

    def visit_top(self, stmt):
        self._statement(stmt, MODULE_CALLER, None, None)

    def _statement(self, node, caller, scope, owner):
        """Dispatch a node; declarations open a new caller, the rest is an expression."""
        if isinstance(node, ast.ClassDef):
            top = scope is None and caller == MODULE_CALLER
            name = node.name if top else caller
            for decorator in node.decorator_list:
                self._statement(decorator, name, scope, owner)
            for stmt in node.body:
                self._statement(stmt, name, scope, (self.path, node.name) if top else None)
        elif isinstance(node, FUNCTIONS):
            if scope is not None:
                name = caller                       # a nested function belongs to its host
                inner = self.index.scope_of(self.path, node, None, scope)
                inner.owner = scope.owner
            else:
                name = f'{owner[1]}.{node.name}' if owner else (
                    node.name if caller == MODULE_CALLER else caller)
                inner = self.index.scope_of(self.path, node, owner)
            for decorator in node.decorator_list:
                self._statement(decorator, name, scope, owner)
            for default in node.args.defaults + [d for d in node.args.kw_defaults if d]:
                self._statement(default, name, scope, owner)
            for stmt in node.body:
                self._statement(stmt, name, inner, None)
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None:
                self._statement(node.value, caller, scope, owner)
        elif isinstance(node, ast.ExceptHandler):
            for stmt in node.body:
                self._statement(stmt, caller, scope, owner)
        elif isinstance(node, ast.Call):
            self._call(node, caller, scope, owner)
        elif isinstance(node, (ast.Name, ast.Attribute)):
            self._reference(node, caller, scope, owner)
        elif not isinstance(node, (ast.Import, ast.ImportFrom)):
            for child in ast.iter_child_nodes(node):
                self._statement(child, caller, scope, owner)

    def _call(self, node, caller, scope, owner):
        func = node.func
        entity = self._resolve(func, scope)
        root, through = self._root_class(func, scope)
        if root is not None and entity is not None and entity.key != root.key \
                and (entity.path, entity.name) != (root.path, root.name) \
                and entity.owner != (root.path, root.name):
            # Book.objects.overdue(): the call lands on the manager, and Book is what the
            # line is about. With nothing found past Book, Book alone is the answer.
            self._add(caller, root.path, root.name, node.lineno, None, through)
            if entity.rest:
                entity = None
        if entity is not None:
            self._emit(caller, entity, node.lineno, None, scope)
        if not isinstance(func, ast.Name):
            # `A().b(x)` and `f(x).c()`: the inner call is a call of its own
            inner = func
            while isinstance(inner, ast.Attribute):
                inner = inner.value
            if not isinstance(inner, ast.Name):
                self._statement(inner, caller, scope, owner)
        type_test = isinstance(func, ast.Name) and func.id in self.TYPE_TESTS
        for arg in node.args[:1] if type_test and func.id != 'cast' else (
                node.args[1:] if type_test else node.args):
            self._statement(arg, caller, scope, owner)
        for keyword in node.keywords:
            self._statement(keyword.value, caller, scope, owner)

    def _reference(self, node, caller, scope, owner):
        if isinstance(getattr(node, 'ctx', None), ast.Load):
            entity = self._resolve(node, scope)
            # an instance passed around is not a mention of its class
            if entity is not None and not entity.rest and \
                    entity.kind in ('class', 'function', 'method'):
                # a local alias (`task = SolveTask`) was already recorded where it was made
                if not (isinstance(node, ast.Name) and scope is not None
                        and node.id in scope.values):
                    self._emit(caller, entity, node.lineno, 'ref', scope)
                return
        if isinstance(node, ast.Attribute):
            inner = node.value
            while isinstance(inner, ast.Attribute):
                inner = inner.value
            if not isinstance(inner, ast.Name):
                self._statement(inner, caller, scope, owner)

    def _resolve(self, node, scope):
        entity = self.index.resolve_expr(self.path, node, scope)
        return self._through_super(node, scope) or entity

    def _root_class(self, node, scope):
        """(class entity, attribute path) when a dotted callee starts at a named class."""
        names = []
        while isinstance(node, ast.Attribute):
            names.append(node.attr)
            node = node.value
            entity = self._resolve(node, scope)
            if entity is not None and entity.kind == 'class' and not entity.rest:
                own = scope.owner if scope is not None else None
                if (entity.path, entity.name) == own:
                    return None, ''
                return entity, '.'.join(reversed(names))
        return None, ''

    def _through_super(self, node, scope):
        """`super().m` — the next class of the MRO that declares m."""
        if not (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name) and node.value.func.id == 'super'
                and scope is not None and scope.owner):
            return None
        owner = self.index.find_method(*scope.owner, node.attr, after=scope.owner)
        return Entity('method', owner[0], owner[1], node.attr) if owner else None

    def _emit(self, caller, entity, line, kind, scope):
        if entity.kind not in ('class', 'function', 'method', 'instance'):
            return
        via = '.'.join(r for r in entity.rest if r != '()')
        if entity.kind == 'instance' and not via:
            return                                  # calling an instance: __call__ unknown
        own = scope.owner if scope is not None else None
        if entity.kind == 'instance' and own == (entity.path, entity.name):
            return                                  # self.<attribute nothing declares>
        self._add(caller, entity.path, entity.symbol, line, kind, via)
        if entity.owner is not None and entity.owner != own:
            # Book().save() where save is inherited: the call reaches Base.save, and the
            # class that was used is Book. Both ends must be able to say so.
            self._add(caller, entity.owner[0], entity.owner[1], line, kind, entity.method)

    def _add(self, caller, path, symbol, line, kind, via):
        """One edge per (caller, target): the first line, and all it was reached for."""
        if path == self.path and symbol == caller:
            return
        key = (caller, path, symbol)
        if key not in self.at:
            self.at[key] = len(self.edges)
            self.edges.append((caller, path, symbol, line, {'k': kind} if kind else {}))
        extra = self.edges[self.at[key]][4]
        if not kind:
            extra.pop('k', None)                    # called somewhere: not a mere mention
        if via and via not in extra.get('via', []):
            extra.setdefault('via', []).append(via)
