"""django_drf.py — entry-point parser for Django and Django REST framework.

It walks the url configuration the way Django does, on the syntax tree (`ast`, never by
importing the project), and gives one entry point per route a request can reach:

    path("health/", HealthView.as_view())       GET /health/            HealthView.get
    path("ping/", ping)                         /ping/                  ping
    router.register("books", BookViewSet)       GET /books              BookViewSet.list
                                                GET /books/<pk>         BookViewSet.retrieve
    @action(detail=True, methods=["post"])      POST /books/<pk>/borrow BookViewSet.borrow

A class-based view also keeps one entry for the class itself, labelled with its mount
(`/books`). `include()` is followed into other modules, lists and routers, so a route
carries the prefix it is really served under.

What is specific to the framework is the three tables below and the names `path`,
`include`, `register`, `as_view` and `action`; resolving a name to its declaration is
`pyindex.py`, which knows nothing about Django.

Options (from the same config entry): `route_prefix` (default "", for a file whose mount
point is not found) and `ignore_views` (default []).

Reference: docs/data-contract.md, section 6.4.
"""
import ast
import os
import re

try:
    from _common import norm_path, warn
    from pyindex import FUNCTIONS, PyIndex, flat_body
except ImportError:  # imported as part of the package
    from pipeline._common import norm_path, warn
    from pipeline.pyindex import FUNCTIONS, PyIndex, flat_body

NAME = 'django-drf'

# prep_extra.py hands the shared PyIndex and the repo root to parsers that say so.
USES_INDEX = True

# Options this parser understands; anything else is reported and ignored.
OPTIONS = ('route_prefix', 'ignore_views')

# The routes a DRF router builds for a viewset: action -> (HTTP method, on one object?).
ROUTER_ACTIONS = {'list': ('GET', False), 'create': ('POST', False),
                  'retrieve': ('GET', True), 'update': ('PUT', True),
                  'partial_update': ('PATCH', True), 'destroy': ('DELETE', True)}

HTTP_METHODS = ('get', 'post', 'put', 'patch', 'delete', 'head', 'options')

# What a framework base class serves without the project writing a method: router actions
# for viewsets, HTTP methods for the others. `head` and `options` are left out.
FRAMEWORK_BASES = {
    'ModelViewSet': tuple(ROUTER_ACTIONS), 'ReadOnlyModelViewSet': ('list', 'retrieve'),
    'ListModelMixin': ('list',), 'CreateModelMixin': ('create',),
    'RetrieveModelMixin': ('retrieve',), 'UpdateModelMixin': ('update', 'partial_update'),
    'DestroyModelMixin': ('destroy',),
    'ListAPIView': ('get',), 'CreateAPIView': ('post',), 'RetrieveAPIView': ('get',),
    'DestroyAPIView': ('delete',), 'UpdateAPIView': ('put', 'patch'),
    'ListCreateAPIView': ('get', 'post'), 'RetrieveUpdateAPIView': ('get', 'put', 'patch'),
    'RetrieveDestroyAPIView': ('get', 'delete'),
    'RetrieveUpdateDestroyAPIView': ('get', 'put', 'patch', 'delete'),
    'TemplateView': ('get',), 'ListView': ('get',), 'DetailView': ('get',),
    'RedirectView': ('get',), 'FormView': ('get', 'post'), 'CreateView': ('get', 'post'),
    'UpdateView': ('get', 'post'), 'DeleteView': ('get', 'post'),
}

# The methods a framework method calls on `self`, so that an inherited route leads to the
# hooks the project wrote. Read off mixins.py and generics.py of the REST framework and
# django/views/generic; one name stands for the method in every base that has it.
FRAMEWORK_CALLS = {
    'list': ('get_queryset', 'filter_queryset', 'paginate_queryset', 'get_serializer',
             'get_paginated_response'),
    'create': ('get_serializer', 'perform_create', 'get_success_headers'),
    'retrieve': ('get_object', 'get_serializer'),
    'update': ('get_object', 'get_serializer', 'perform_update'),
    'partial_update': ('update',),
    'destroy': ('get_object', 'perform_destroy'),
    'get_object': ('get_queryset', 'filter_queryset', 'check_object_permissions'),
    'get_serializer': ('get_serializer_class', 'get_serializer_context'),
    'get': ('list', 'retrieve', 'get_object', 'get_queryset', 'get_context_data',
            'render_to_response', 'get_redirect_url'),
    'post': ('create', 'get_object', 'get_form', 'form_valid', 'form_invalid'),
    'put': ('update',), 'patch': ('partial_update',), 'delete': ('destroy',),
    'get_context_data': ('get_form', 'paginate_queryset'),
    'get_form': ('get_form_class', 'get_form_kwargs'),
    'get_form_kwargs': ('get_initial',),
    'form_valid': ('get_success_url',), 'form_invalid': ('get_context_data',),
    'render_to_response': ('get_template_names',),
}

MAX_INCLUDES = 24


def callee(node):
    """The last name of a call's function: `a.b.path(...)` -> 'path'."""
    func = node.func if isinstance(node, ast.Call) else node
    return getattr(func, 'attr', getattr(func, 'id', ''))


def argument(call, position, *names):
    """A call argument by position or by any of its keyword names."""
    for keyword in call.keywords:
        if keyword.arg in names:
            return keyword.value
    return call.args[position] if len(call.args) > position else None


def clean_regex(pattern):
    """A readable route for a `re_path` pattern: `^b/(?P<pk>[0-9]+)/$` -> `b/<pk>/`."""
    out, at = [], 0
    while at < len(pattern):
        char = pattern[at]
        if char == '(':
            depth, end = 1, at + 1
            while end < len(pattern) and depth:
                if pattern[end] == chr(92):
                    end += 1
                elif pattern[end] in '()':
                    depth += 1 if pattern[end] == '(' else -1
                end += 1
            group = pattern[at:end]
            named = re.match(r'\(\?P<(\w+)>', group)
            if named:
                out.append(f'<{named.group(1)}>')
            elif not group.startswith('(?'):
                out.append('<arg>')
            at = end
            continue
        if char == chr(92) and at + 1 < len(pattern):
            if pattern[at + 1] not in 'AZbB':
                out.append(pattern[at + 1])
            at += 2
            continue
        if char not in '^$?':
            out.append(char)
        at += 1
    return ''.join(out)


class Urls:
    """One pass over the url modules of a project."""

    def __init__(self, index, class_file, ignore_views, drop):
        self.index, self.class_file, self.drop = index, class_file, drop
        self.ignore_views = ignore_views
        self.entries, self.external = [], []
        self.reached = {}                     # url module -> modules it was included from
        self.visited = set()                  # id() of every path()/register() call used
        self.registrations = self._registrations()

    # ------------------------------------------------------------ statements

    def _statements(self, body, env):
        """(statement, names bound by the loops around it) at module level."""
        for stmt in flat_body(body):
            if isinstance(stmt, ast.For):
                for item in self._literal_items(stmt.iter, env):
                    bound = dict(env)
                    pairs = zip(stmt.target.elts, getattr(item, 'elts', [])) \
                        if isinstance(stmt.target, (ast.Tuple, ast.List)) \
                        else [(stmt.target, item)]
                    for target, value in pairs:
                        if isinstance(target, ast.Name):
                            bound[target.id] = value
                    yield from self._statements(stmt.body, bound)
            else:
                yield stmt, env

    @staticmethod
    def _literal_items(node, env):
        module = env['']
        if isinstance(node, ast.Name):
            values = module.values.get(node.id, [])
            node = values[-1] if values else None
        if isinstance(node, ast.Dict):
            return []
        if isinstance(node, ast.Call) and callee(node) == 'items' \
                and isinstance(node.func, ast.Attribute):
            held = node.func.value
            if isinstance(held, ast.Name):
                values = module.values.get(held.id, [])
                held = values[-1] if values else None
            if isinstance(held, ast.Dict):
                return [ast.Tuple(elts=[k, v], ctx=ast.Load())
                        for k, v in zip(held.keys, held.values) if k is not None]
        return list(getattr(node, 'elts', []))

    def _variable(self, path, node, depth=0):
        """(module, name) of a module-level variable an expression names, or None."""
        module = self.index.modules.get(path)
        if isinstance(node, ast.Name) and module and node.id in module.values:
            return path, node.id
        if isinstance(node, ast.Name) and module and node.id in module.imports and depth < 10:
            text, name = module.imports[node.id]     # from shop.api import router
            holder = self.index.find_module(text, path) if name else None
            if holder and holder != path:
                return self._variable(holder, ast.Name(id=name, ctx=ast.Load()), depth + 1)
        entity = self.index.resolve_expr(path, node)
        if entity is not None and entity.kind == 'module' and len(entity.rest) == 1:
            holder = self.index.modules.get(entity.path)
            if holder and entity.rest[0] in holder.values:
                return entity.path, entity.rest[0]
            if holder and entity.rest[0] in holder.imports:
                return self._variable(entity.path, ast.Name(id=entity.rest[0], ctx=ast.Load()),
                                      depth + 1)
        return None

    def _registrations(self):
        """{router variable: [(module, call, env)]} over the whole project."""
        found = {}
        for path, module in self.index.modules.items():
            for stmt, env in self._statements(module.tree.body, {'': module}):
                call = getattr(stmt, 'value', None)
                if not (isinstance(stmt, ast.Expr) and isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Attribute)):
                    continue
                target = call.func.value
                if call.func.attr == 'extend' and callee(target) == 'registry':
                    target = target.value       # router.registry.extend(other.registry)
                elif call.func.attr != 'register':
                    continue
                router = self._variable(path, target)
                if router is not None:
                    found.setdefault(router, []).append((path, call, env))
        return found

    # ------------------------------------------------------------ text

    def _text(self, path, node, env):
        """The text of a route expression; a part that is not literal becomes `{name}`."""
        if isinstance(node, ast.Name) and node.id in env:
            node = env[node.id]
        if isinstance(node, ast.Constant):
            return str(node.value)
        if isinstance(node, ast.JoinedStr):
            return ''.join(self._text(path, v.value if isinstance(v, ast.FormattedValue) else v,
                                      env) for v in node.values)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self._text(path, node.left, env) + self._text(path, node.right, env)
        if isinstance(node, ast.Call) and node.args:        # _("books/"), str(...)
            return self._text(path, node.args[0], env)
        variable = self._variable(path, node) if node is not None else None
        if variable is not None:
            values = self.index.modules[variable[0]].values[variable[1]]
            if len(values) == 1 and isinstance(values[0], (ast.Constant, ast.JoinedStr,
                                                           ast.BinOp)):
                return self._text(variable[0], values[0], {'': None})
        return '{' + (callee(node) if node is not None else '') + '}'

    # ------------------------------------------------------------ url patterns

    def module(self, path, prefix, chain=()):
        """Every pattern of the `urlpatterns` of a module, mounted at `prefix`."""
        module = self.index.modules.get(path)
        if module is None or path in chain or len(chain) > MAX_INCLUDES:
            return
        self.reached.setdefault(path, set()).update(chain)
        self._list_variable(path, 'urlpatterns', prefix, chain + (path,))

    def _list_variable(self, path, name, prefix, chain):
        """Everything put into a module-level list: `=`, `+=`, `.append`, `.extend`."""
        module = self.index.modules[path]
        for stmt, env in self._statements(module.tree.body, {'': module}):
            if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                if stmt.value is not None and any(
                        isinstance(t, ast.Name) and t.id == name for t in targets):
                    self.patterns(path, stmt.value, prefix, chain, env)
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                func = stmt.value.func
                if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                        and func.value.id == name and func.attr in ('append', 'extend'):
                    for arg in stmt.value.args:
                        self.patterns(path, arg, prefix, chain, env)

    def patterns(self, path, node, prefix, chain, env):
        """The url patterns an expression evaluates to."""
        if isinstance(node, (ast.List, ast.Tuple)):
            for item in node.elts:
                self.patterns(path, item, prefix, chain, env)
        elif isinstance(node, ast.Starred):
            self.patterns(path, node.value, prefix, chain, env)
        elif isinstance(node, ast.BinOp):
            self.patterns(path, node.left, prefix, chain, env)
            self.patterns(path, node.right, prefix, chain, env)
        elif isinstance(node, ast.IfExp):
            self.patterns(path, node.body, prefix, chain, env)
            self.patterns(path, node.orelse, prefix, chain, env)
        elif isinstance(node, ast.ListComp) and len(node.generators) == 1:
            generator = node.generators[0]
            loop = ast.For(target=generator.target, iter=generator.iter,
                           body=[ast.Expr(value=node.elt)], orelse=[])
            for stmt, bound in self._statements([loop], env):
                self.patterns(path, stmt.value, prefix, chain, bound)
        elif isinstance(node, ast.Name) and node.id in env:
            self.patterns(path, env[node.id], prefix, chain, {'': env['']})
        elif isinstance(node, ast.Attribute) and node.attr in ('urls', 'registry'):
            router = self._variable(path, node.value)
            if router is not None:
                self.router(router, prefix, chain)
            else:
                self._outside(path, node, prefix)
        elif isinstance(node, (ast.Name, ast.Attribute)):
            variable = self._variable(path, node)
            if variable is not None and len(chain) <= MAX_INCLUDES:
                self._list_variable(*variable, prefix, chain + (variable[0],))
        elif isinstance(node, ast.Call):
            name = callee(node)
            if name in ('path', 're_path', 'url'):
                self._pattern(path, node, prefix, chain, env, regex=name != 'path')
            elif name == 'include':
                self._include(path, node, prefix, chain, env)
            else:                             # format_suffix_patterns([...]), i18n_patterns(...)
                for arg in node.args:
                    if not isinstance(arg, ast.Constant):
                        self.patterns(path, arg, prefix, chain, env)

    def loose(self, path, prefix):
        """The routes of a module that no `urlpatterns` or mounted router was seen using.

        A router mounted through code this parser does not follow is still a router: its
        routes are kept, at `prefix`, instead of vanishing from the map.
        """
        module = self.index.modules.get(path)
        for stmt, env in self._statements(module.tree.body, {'': module}) if module else ():
            if isinstance(stmt, FUNCTIONS + (ast.ClassDef,)):
                continue
            for call in ast.walk(stmt):
                if not isinstance(call, ast.Call) or id(call) in self.visited:
                    continue
                func = call.func
                if callee(call) in ('path', 're_path', 'url') and len(call.args) > 1:
                    self._pattern(path, call, prefix, (path,), env, callee(call) != 'path')
                elif isinstance(func, ast.Attribute) and func.attr == 'register' \
                        and isinstance(func.value, ast.Name) and len(call.args) > 1:
                    held = self.index.resolve_expr(path, func.value)
                    # `admin.site.register(...)` and the like are not routes.
                    if held is None or held.kind != 'external' or held.name.endswith('Router()'):
                        self._registered(path, call, prefix, (path,), env)

    def _pattern(self, path, call, prefix, chain, env, regex):
        self.visited.add(id(call))
        route = self._text(path, argument(call, 0, 'route', 'regex'), env)
        route = prefix + (clean_regex(route) if regex else route)
        view = argument(call, 1, 'view')
        if isinstance(view, ast.Call) and callee(view) == 'include':
            self._include(path, view, route, chain, env)
        elif isinstance(view, ast.Attribute) and view.attr == 'urls':
            self.patterns(path, view, route, chain, env)
        elif isinstance(view, (ast.Tuple, ast.List)):         # an (patterns, app_name) pair
            self.patterns(path, view.elts[0] if view.elts else None, route, chain, env)
        elif view is not None:
            self._view(path, view, route, chain, env)

    def _include(self, path, call, prefix, chain, env):
        target = argument(call, 0, 'arg')
        if isinstance(target, ast.Tuple) and target.elts:     # include((patterns, 'app'))
            target = target.elts[0]
        if isinstance(target, ast.Constant) and isinstance(target.value, str):
            found = self.index.find_module(target.value, path)
            if found is None:
                self.external.append((prefix, target.value))
            else:
                self.module(found, prefix, chain)
            return
        entity = self.index.resolve_expr(path, target) if target is not None else None
        if entity is not None and entity.kind == 'module' and not entity.rest:
            self.module(entity.path, prefix, chain)
        elif target is not None:
            self.patterns(path, target, prefix, chain, env)

    def _outside(self, path, node, prefix):
        entity = self.index.resolve_expr(path, node)
        self.external.append((prefix, entity.name if entity and entity.kind == 'external'
                              else ast.unparse(node)))

    # ------------------------------------------------------------ routers

    def _nested_prefix(self, router, prefix, seen=()):
        """Where the routes of a router start: a nested one hangs off its parent's."""
        values = self.index.modules[router[0]].values.get(router[1], [])
        call = next((v for v in values if isinstance(v, ast.Call)), None)
        if call is None or 'Nested' not in callee(call) or len(call.args) < 2 or router in seen:
            return prefix
        parent = self._variable(router[0], call.args[0])
        start = self._nested_prefix(parent, prefix, seen + (router,)) if parent else prefix
        env = {'': self.index.modules[router[0]]}
        lookup = argument(call, 2, 'lookup')
        name = self._text(router[0], lookup, env) if lookup is not None else 'nested_1'
        return f'{start}{self._text(router[0], call.args[1], env)}/<{name}_pk>/'

    def router(self, router, prefix, chain, seen=()):
        """The routes of everything registered on a router."""
        if router in seen:
            return
        start = self._nested_prefix(router, prefix)
        for path, call, env in self.registrations.get(router, []):
            here = chain + (path,)
            if call.func.attr == 'extend':
                source = call.args[0] if call.args else None
                other = self._variable(path, source.value) \
                    if isinstance(source, ast.Attribute) else None
                if other is not None:
                    self.router(other, prefix, here, seen + (router,))
                continue
            self._registered(path, call, start, here, env)

    def _registered(self, path, call, prefix, chain, env):
        self.visited.add(id(call))
        route = clean_regex(self._text(path, argument(call, 0, 'prefix'), env))
        view = argument(call, 1, 'viewset')
        if view is not None:
            self._view(path, view, prefix + route, chain, env, routed=True)

    # ------------------------------------------------------------ views

    def _view(self, path, node, route, chain, env, routed=False):
        """The entry points of one mounted view."""
        if isinstance(node, ast.Name) and node.id in env:
            node = env[node.id]
        actions = None
        while isinstance(node, ast.Call):
            if callee(node) == 'as_view' and isinstance(node.func, ast.Attribute):
                mapping = argument(node, 0, 'actions')
                if isinstance(mapping, ast.Dict):
                    actions = [(self._text(path, k, env), self._text(path, v, env))
                               for k, v in zip(mapping.keys, mapping.values) if k is not None]
                node = node.func.value
            elif node.args:                   # csrf_exempt(view), cache_page(60)(view)
                node = node.args[-1]
            else:
                node = node.func
        name = callee(node)
        if not name or any(ignored in name for ignored in self.ignore_views):
            return
        route = '/' + route.lstrip('/')
        entity = self.index.resolve_expr(path, node)
        if entity is not None and entity.kind == 'function' and not entity.rest:
            self._function(entity, route, chain)
        elif entity is not None and entity.kind == 'class' and not entity.rest:
            self._class(entity.path, entity.name, route, chain, routed, actions)
        elif name in self.class_file:
            self._class(self.class_file[name], name, route, chain, routed, actions)
        elif entity is not None and entity.kind == 'external':
            self.external.append((route, entity.name))
        else:
            self.drop(path, 'view class not found in the extraction', f'{route} {name}')

    def _add(self, chain, path, symbol, route, methods=(), **more):
        label = f'{", ".join(methods)} {route}' if methods else route
        entry = {'label': label, 'kind': 'http', 'path': path, 'symbol': symbol}
        if methods:
            entry['route'] = route
        entry.update({k: v for k, v in more.items() if v})
        self.entries.append((chain, entry))

    def _function(self, entity, route, chain):
        methods = []
        for decorator in self.index.function_node(entity).decorator_list:
            if isinstance(decorator, ast.Call) and callee(decorator) in ('api_view',
                                                                         'require_http_methods'):
                listed = argument(decorator, 0, 'http_method_names', 'request_method_list')
                methods = [m.value.upper() for m in getattr(listed, 'elts', [])
                           if isinstance(m, ast.Constant)] or ['GET']
        self._add(chain, entity.path, entity.name, route, methods)

    def _class(self, path, name, route, chain, routed, actions):
        """The mount of a class-based view, then one entry per route it answers."""
        self._add(chain, path, name, route)
        allowed = self._allowed(path, name)
        for method, action, suffix in self._served(path, name, routed, actions):
            if allowed is not None and method.lower() not in allowed:
                continue
            owner = self.index.find_method(path, name, action)
            via = {}
            if owner != (path, name):
                runs = self.index.runs(path, name, action,
                                       lambda method: FRAMEWORK_CALLS.get(method, ()))
            if owner is None:
                via = {'via': self._framework_base(path, name, action), 'runs': runs}
            elif owner != (path, name):
                via = {'via': f'{owner[1]}.{action}', 'via_path': owner[0], 'runs': runs}
            self._add(chain, path, f'{name}.{action}', route.rstrip('/') + suffix
                      if suffix else route, [method], **via)

    def _framework_base(self, path, name, action):
        for base in self.index.external_bases(path, name):
            if action in FRAMEWORK_BASES.get(base.split('.')[-1], ()):
                return base.split('.')[-1]
        return None

    def _allowed(self, path, name):
        """The literal `http_method_names` of a view, or None when it does not say."""
        _, values = self.index.class_values(path, name, 'http_method_names')
        items = getattr(values[-1], 'elts', None) if values else None
        if items is None or not all(isinstance(i, ast.Constant) for i in items):
            return None
        return {str(i.value).lower() for i in items}

    def _served(self, path, name, routed, actions):
        """(HTTP method, python method, route suffix) of a class-based view."""
        if actions is not None:                        # as_view({'get': 'list'})
            return [(verb.upper(), action, '') for verb, action in actions]
        inherited = {a for base in self.index.external_bases(path, name)
                     for a in FRAMEWORK_BASES.get(base.split('.')[-1], ())}

        def has(method):
            return method in inherited or self.index.find_method(path, name, method)

        if not routed:
            return [(verb.upper(), verb, '') for verb in HTTP_METHODS[:5] if has(verb)]
        key = 'pk'
        for attr in ('lookup_field', 'lookup_url_kwarg'):
            _, values = self.index.class_values(path, name, attr)
            if values and isinstance(values[-1], ast.Constant) and values[-1].value:
                key = values[-1].value
        served = [(verb, action, f'/<{key}>' if detail else '')
                  for action, (verb, detail) in ROUTER_ACTIONS.items() if has(action)]
        return served + self._extra_actions(path, name, key)

    def _extra_actions(self, path, name, key):
        """The `@action` routes of a viewset, inherited ones included."""
        found, suffixes, seen = [], {}, set()
        for owner in self.index.mro(path, name):
            info = self.index.class_info(*owner)
            for method, node in (info.methods.items() if info else ()):
                if method in seen or not isinstance(node, FUNCTIONS):
                    continue
                seen.add(method)
                for decorator in node.decorator_list:
                    if isinstance(decorator, ast.Call) and callee(decorator) == 'action':
                        env = {'': self.index.modules[owner[0]]}
                        given = argument(decorator, 2, 'url_path')
                        tail = clean_regex(self._text(owner[0], given, env)) \
                            if given is not None and not (isinstance(given, ast.Constant)
                                                          and given.value is None) else method
                        detail = argument(decorator, 1, 'detail')
                        one = isinstance(detail, ast.Constant) and detail.value
                        suffixes[method] = (f'/<{key}>/' if one else '/') + tail
                        verbs = argument(decorator, 0, 'methods')
                        verbs = [self._text(owner[0], v, env)
                                 for v in getattr(verbs, 'elts', [])] or ['get']
                        found += [(v.upper(), method, suffixes[method]) for v in verbs]
                    elif isinstance(decorator, ast.Attribute) \
                            and isinstance(decorator.value, ast.Attribute) \
                            and decorator.value.attr == 'mapping' \
                            and callee(decorator.value.value) in suffixes:
                        # @borrow.mapping.delete: another method on the route of `borrow`
                        found.append((decorator.attr.upper(), method,
                                      suffixes[callee(decorator.value.value)]))
        return found


def root_urlconfs(index):
    """The url modules `ROOT_URLCONF` names in any settings module of the project."""
    roots = []
    for path, module in index.modules.items():
        for value in module.values.get('ROOT_URLCONF', []):
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                found = index.find_module(value.value, path)
                if found and found not in roots and not found.endswith('/'):
                    roots.append(found)
    return roots


def join_methods(entries):
    """Merge the entries of one (symbol, route) that differ only in the HTTP method."""
    merged, at = [], {}
    for entry in entries:
        route = entry.get('route', entry['label'])
        key = (entry['path'], entry['symbol'], route)
        verbs = entry['label'][:-len(route)].strip()
        if key in at and verbs:
            kept = merged[at[key]]
            before = kept['label'][:-len(route)].strip()
            if verbs not in before.split(', '):
                kept['label'] = f'{before}, {verbs} {route}' if before else entry['label']
        elif key not in at:
            at[key] = len(merged)
            merged.append(entry)
    return merged


def parse(files, class_file, options, index=None, repo_root=None):
    """Return the entry points of the url modules `files`.

    `files` are absolute paths, `class_file` maps a top-level class name to the
    repo-relative file that declares it, and `options` is the config entry minus
    `name` and `files`. `index` is the PyIndex of the extraction and `repo_root` the
    directory its paths are relative to; without them only `files` themselves are read
    and a view is looked up by its class name in `class_file`.

    With an index, the project's `ROOT_URLCONF` says where each file is mounted, and no
    `files` at all means the whole url configuration.
    """
    for key in options:
        if key not in OPTIONS:
            warn(f'warning: parser {NAME}: unknown option "{key}"')
    try:
        from . import record_parser_drop
    except ImportError:  # pragma: no cover - parser used outside the package
        def record_parser_drop(_parser, _file, reason, what):
            warn(f'parser {NAME} ({_file}): dropped [{reason}]: {what}')

    alone = index is None
    if alone and files:
        repo_root = os.path.commonpath([os.path.dirname(os.path.abspath(f)) for f in files])
        index = PyIndex(repo_root, [norm_path(os.path.relpath(f, repo_root)) for f in files])
    listed = [norm_path(os.path.relpath(f, repo_root)) for f in files]
    roots = root_urlconfs(index) if index is not None else []
    if not listed and not roots:
        warn(f'warning: parser {NAME}: no files to scan; it produced no entry points')
        return []

    drops = []
    urls = Urls(index, class_file, options.get('ignore_views') or [],
                lambda path, reason, what: drops.append((path, reason, what)))
    for root in roots:
        urls.module(root, '')
    prefix = (options.get('route_prefix') or '').strip('/')
    mounted = [f for f in listed if f in urls.reached]
    if prefix and mounted:
        warn(f'warning: parser {NAME}: route_prefix "/{prefix}" not applied to '
             f'{", ".join(mounted)}: ROOT_URLCONF already says where it is mounted')
    # A listed file nothing mounts starts at route_prefix. One that another listed file
    # includes is reached through it, at its real place.
    pending = [f for f in listed if f not in urls.reached]
    probe = Urls(index, class_file, [], lambda *_: None)
    for path in pending:
        probe.module(path, '')
    included = {f for f in pending if probe.reached.get(f)}
    for path in [f for f in pending if f not in included] + sorted(included):
        if path not in urls.reached:
            urls.module(path, prefix + '/' if prefix else '')
    for path in listed:
        urls.loose(path, prefix + '/' if prefix else '')

    wanted = set(listed)
    entries = [entry for chain, entry in urls.entries if not wanted or wanted & set(chain)]
    for path, reason, what in drops:
        record_parser_drop(NAME, path, reason, what)
    if urls.external:
        # Not a drop: the code is a dependency's, so no file of the map could show it.
        shown = ', '.join(f'/{route.lstrip("/")} ({name})' for route, name in urls.external[:5])
        rest = len(urls.external) - 5
        warn(f'parser {NAME}: {len(urls.external)} routes lead outside the extraction: {shown}'
             + (f', +{rest}' if rest > 0 else ''))
    return join_methods(entries)
