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

Routes come out in the order Django tries them. One whose address an earlier pattern
always takes is left out, and so is one that nothing mounts; both are listed on stderr.

What is specific to the framework is the tables below and the names `path`, `include`,
`register`, `as_view` and `action`, recognized through any alias; resolving a name to its
declaration is `pyindex.py`, which knows nothing about Django.

Options (from the same config entry): `route_prefix` (default "", for a file whose mount
point is not found) and `ignore_views` (default []).

Reference: docs/data-contract.md, section 6.4.
"""
import ast
import os
import re
from collections import namedtuple

try:
    from _common import norm_path, warn
    from pyindex import FUNCTIONS, PyIndex, c3_merge, flat_body, is_none
except ImportError:  # imported as part of the package
    from pipeline._common import norm_path, warn
    from pipeline.pyindex import FUNCTIONS, PyIndex, c3_merge, flat_body, is_none

NAME = 'django-drf'

# prep_extra.py hands the shared PyIndex and the repo root to parsers that say so.
USES_INDEX = True

# Options this parser understands; anything else is reported and ignored.
OPTIONS = ('route_prefix', 'ignore_views')

# The routes a DRF router builds for a viewset: action -> (HTTP method, on one object?).
ROUTER_ACTIONS = {'list': ('GET', False), 'create': ('POST', False),
                  'retrieve': ('GET', True), 'update': ('PUT', True),
                  'partial_update': ('PATCH', True), 'destroy': ('DELETE', True)}

# `head` and `options` are left out: the framework answers them for every view.
HTTP_METHODS = ('get', 'post', 'put', 'patch', 'delete')

# The classes a project builds its views on: {class: (bases, {method: what it calls on the
# object})}, so that an inherited route leads to the hooks the project wrote and to no
# other. Read off mixins.py, generics.py and viewsets.py of the REST framework 3.18 and
# django/views/generic of Django 5.2; tests/test_truth_django.py compares it with the
# installed sources. `super.x` is the next class that has x.
FRAMEWORK = {
    'CreateModelMixin': ((), {
        'create': ('get_serializer', 'perform_create', 'get_success_headers'),
        'perform_create': (), 'get_success_headers': ()}),
    'ListModelMixin': ((), {
        'list': ('get_queryset', 'filter_queryset', 'paginate_queryset', 'get_serializer',
                 'get_paginated_response')}),
    'RetrieveModelMixin': ((), {'retrieve': ('get_object', 'get_serializer')}),
    'UpdateModelMixin': ((), {
        'update': ('get_object', 'get_serializer', 'perform_update'),
        'perform_update': (), 'partial_update': ('update',)}),
    'DestroyModelMixin': ((), {
        'destroy': ('get_object', 'perform_destroy'), 'perform_destroy': ()}),
    'GenericAPIView': ((), {
        'get_queryset': (), 'filter_queryset': (), 'paginate_queryset': (),
        'get_paginated_response': (), 'get_serializer_class': (),
        'get_serializer_context': (),
        'get_object': ('get_queryset', 'filter_queryset', 'check_object_permissions'),
        'get_serializer': ('get_serializer_class', 'get_serializer_context')}),
    'CreateAPIView': (('CreateModelMixin', 'GenericAPIView'), {'post': ('create',)}),
    'ListAPIView': (('ListModelMixin', 'GenericAPIView'), {'get': ('list',)}),
    'RetrieveAPIView': (('RetrieveModelMixin', 'GenericAPIView'), {'get': ('retrieve',)}),
    'DestroyAPIView': (('DestroyModelMixin', 'GenericAPIView'), {'delete': ('destroy',)}),
    'UpdateAPIView': (('UpdateModelMixin', 'GenericAPIView'), {
        'put': ('update',), 'patch': ('partial_update',)}),
    'ListCreateAPIView': (('ListModelMixin', 'CreateModelMixin', 'GenericAPIView'), {
        'get': ('list',), 'post': ('create',)}),
    'RetrieveUpdateAPIView': (('RetrieveModelMixin', 'UpdateModelMixin', 'GenericAPIView'), {
        'get': ('retrieve',), 'put': ('update',), 'patch': ('partial_update',)}),
    'RetrieveDestroyAPIView': (('RetrieveModelMixin', 'DestroyModelMixin', 'GenericAPIView'), {
        'get': ('retrieve',), 'delete': ('destroy',)}),
    'RetrieveUpdateDestroyAPIView': (
        ('RetrieveModelMixin', 'UpdateModelMixin', 'DestroyModelMixin', 'GenericAPIView'), {
            'get': ('retrieve',), 'put': ('update',), 'patch': ('partial_update',),
            'delete': ('destroy',)}),
    'GenericViewSet': (('GenericAPIView',), {}),
    'ReadOnlyModelViewSet': (('RetrieveModelMixin', 'ListModelMixin', 'GenericViewSet'), {}),
    'ModelViewSet': (('CreateModelMixin', 'RetrieveModelMixin', 'UpdateModelMixin',
                      'DestroyModelMixin', 'ListModelMixin', 'GenericViewSet'), {}),
    'ContextMixin': ((), {'get_context_data': ()}),
    'TemplateResponseMixin': ((), {
        'render_to_response': ('get_template_names',), 'get_template_names': ()}),
    'TemplateView': (('TemplateResponseMixin', 'ContextMixin'), {
        'get': ('get_context_data', 'render_to_response')}),
    'RedirectView': ((), {
        'get_redirect_url': (), 'get': ('get_redirect_url',), 'post': ('get',),
        'put': ('get',), 'patch': ('get',), 'delete': ('get',)}),
    'MultipleObjectMixin': (('ContextMixin',), {
        'get_queryset': ('get_ordering',), 'get_ordering': (), 'get_paginate_by': (),
        'paginate_queryset': ('get_paginator', 'get_paginate_orphans', 'get_allow_empty'),
        'get_paginator': (), 'get_paginate_orphans': (), 'get_allow_empty': (),
        'get_context_object_name': (),
        'get_context_data': ('get_paginate_by', 'get_context_object_name',
                             'super.get_context_data', 'paginate_queryset')}),
    'BaseListView': (('MultipleObjectMixin',), {
        'get': ('get_queryset', 'get_allow_empty', 'get_context_data', 'render_to_response',
                'get_paginate_by')}),
    'MultipleObjectTemplateResponseMixin': (('TemplateResponseMixin',), {
        'get_template_names': ('super.get_template_names',)}),
    'ListView': (('MultipleObjectTemplateResponseMixin', 'BaseListView'), {}),
    'SingleObjectMixin': (('ContextMixin',), {
        'get_object': ('get_queryset', 'get_slug_field'), 'get_queryset': (),
        'get_slug_field': (), 'get_context_object_name': (),
        'get_context_data': ('super.get_context_data', 'get_context_object_name')}),
    'BaseDetailView': (('SingleObjectMixin',), {
        'get': ('get_object', 'get_context_data', 'render_to_response')}),
    'SingleObjectTemplateResponseMixin': (('TemplateResponseMixin',), {
        'get_template_names': ('super.get_template_names',)}),
    'DetailView': (('SingleObjectTemplateResponseMixin', 'BaseDetailView'), {}),
    'FormMixin': (('ContextMixin',), {
        'get_initial': (), 'get_prefix': (), 'get_form_class': (), 'get_success_url': (),
        'get_form': ('get_form_class', 'get_form_kwargs'),
        'get_form_kwargs': ('get_initial', 'get_prefix'),
        'form_valid': ('get_success_url',),
        'form_invalid': ('render_to_response', 'get_context_data'),
        'get_context_data': ('super.get_context_data', 'get_form')}),
    'ModelFormMixin': (('FormMixin', 'SingleObjectMixin'), {
        'get_form_class': ('get_queryset',), 'get_form_kwargs': ('super.get_form_kwargs',),
        'get_success_url': (), 'form_valid': ('super.form_valid',)}),
    'ProcessFormView': ((), {
        'get': ('render_to_response', 'get_context_data'),
        'post': ('get_form', 'form_valid', 'form_invalid'), 'put': ('post',)}),
    'BaseFormView': (('FormMixin', 'ProcessFormView'), {}),
    'FormView': (('TemplateResponseMixin', 'BaseFormView'), {}),
    'BaseCreateView': (('ModelFormMixin', 'ProcessFormView'), {
        'get': ('super.get',), 'post': ('super.post',)}),
    'CreateView': (('SingleObjectTemplateResponseMixin', 'BaseCreateView'), {}),
    'BaseUpdateView': (('ModelFormMixin', 'ProcessFormView'), {
        'get': ('get_object', 'super.get'), 'post': ('get_object', 'super.post')}),
    'UpdateView': (('SingleObjectTemplateResponseMixin', 'BaseUpdateView'), {}),
    'DeletionMixin': ((), {
        'delete': ('get_object', 'get_success_url'), 'post': ('delete',),
        'get_success_url': ()}),
    'BaseDeleteView': (('DeletionMixin', 'FormMixin', 'BaseDetailView'), {
        'post': ('get_object', 'get_form', 'form_valid', 'form_invalid'),
        'form_valid': ('get_success_url',)}),
    'DeleteView': (('SingleObjectTemplateResponseMixin', 'BaseDeleteView'), {}),
}

# What a router class can redefine so that its routes are no longer the standard ones.
ROUTER_HOOKS = ('get_urls', 'urls', 'routes', 'get_routes', 'get_method_map', 'register')

MAX_INCLUDES = 24


def framework_order(name):
    """The classes of FRAMEWORK in method resolution order, or [] for an unknown one."""
    if name not in FRAMEWORK:
        return []
    bases = list(FRAMEWORK[name][0])
    return [name] + c3_merge([framework_order(b) for b in bases] + [bases])


def framework_calls(base, method):
    """What `method` calls on the object when a framework class has it, else None."""
    calls = None
    for owner in framework_order(base.split('.')[-1]):
        found = FRAMEWORK[owner][1].get(method)
        if found is None:
            continue
        calls = (calls or []) + [c for c in found if not c.startswith('super.')]
        if f'super.{method}' not in found:
            break
    return calls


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


# One piece of a regular expression: what a route shows for it, and what it matches.
QUANTIFIER = re.compile(r'[*+?]\??|\{\d*,?\d*\}\??')
CLASS = re.compile(r'\[\^?\]?(?:\\.|[^\]\\])*\]')


def group_end(pattern, at):
    """The index after the group that opens at `at`."""
    depth, end = 0, at
    while end < len(pattern):
        if pattern[end] == chr(92):
            end += 1
        elif pattern[end] == '[':
            found = CLASS.match(pattern, end)
            end = found.end() - 1 if found else end
        elif pattern[end] in '()':
            depth += 1 if pattern[end] == '(' else -1
            if not depth:
                return end + 1
        end += 1
    return len(pattern)


def alternatives(text):
    """The branches of a regular expression at its outer level: `a|b(c|d)` -> a, b(c|d)."""
    out, start, at = [], 0, 0
    while at < len(text):
        if text[at] == '(':
            at = group_end(text, at)
            continue
        if text[at] == chr(92):
            at += 1
        elif text[at] == '|':
            out.append(text[start:at])
            start = at + 1
        at += 1
    return out + [text[start:]]


def clean_regex(pattern):
    """A readable route for a `re_path` pattern: `^b/(?P<pk>[0-9]+)/$` -> `b/<pk>/`.

    What has no name keeps its own text, so nothing a request must have goes missing:
    `(?:en|pt)/` -> `(en|pt)/` and `[0-9]+/` -> `<[0-9]+>/`. What may be absent is left out.
    """
    out, at = [], 0
    while at < len(pattern):
        char, start, plain, text = pattern[at], at, True, None
        if char == '(':
            at = group_end(pattern, at)
            group = pattern[start:at]
            named = re.match(r'\(\?P<(\w+)>', group)
            if named:
                text = f'<{named.group(1)}>'
            elif group.startswith('(?:'):
                branches = [clean_regex(b) for b in alternatives(group[3:-1])]
                plain = False
                text = branches[0] if len(branches) == 1 else '(' + '|'.join(branches) + ')'
            elif group.startswith('(?'):
                continue                      # a look-ahead or a flag: it matches no text
            else:
                text = '<arg>'
        elif char == '[' and CLASS.match(pattern, at):
            at = CLASS.match(pattern, at).end()
            plain = False
        elif char == chr(92) and at + 1 < len(pattern):
            at += 2
            if pattern[start + 1] in 'AZbB':
                continue
            if pattern[start + 1] in 'dDwWsS':
                plain = False
            else:
                text = pattern[start + 1]
        else:
            at += 1
            if char in '^$':
                continue
            text = char
        repeat = QUANTIFIER.match(pattern, at)
        if repeat:
            at = repeat.end()
            if repeat.group() in ('?', '??') and char != '(' and text is not None:
                pass                          # `/?`: shown as the project's urls end
            elif repeat.group()[0] in '?*' and not (text or '').startswith('<') \
                    and not (text == '.' and char == '.') and plain is False:
                continue                      # it may be absent
            elif not (text or '').startswith('<'):
                text = None                   # `a+`, `.*`: not one piece of text
        out.append(f'<{pattern[start:at]}>' if text is None else text)
    return ''.join(out)


def regex_shape(pattern):
    """What a regular expression matches, as far as `covers` compares it."""
    pattern = re.sub(r'\(\?P<\w+>', '(', pattern)
    out, at = [], 0
    while at < len(pattern):
        start = at
        if pattern[at] == '(':
            at = group_end(pattern, at)
        elif pattern[at] == '[' and CLASS.match(pattern, at):
            at = CLASS.match(pattern, at).end()
        elif pattern[at] == chr(92) and at + 1 < len(pattern):
            at += 2
        else:
            at += 1
        body, repeat = pattern[start:at], QUANTIFIER.match(pattern, at)
        if repeat:
            at = repeat.end()
        if body == '^':
            continue
        if repeat or body[0] in '([.|' or re.match(r'\\[A-Za-z0-9]', body):
            out.append(token(body[1:-1] + repeat.group() if repeat and body[0] == '(' else
                             body[1:-1] if body[0] == '(' else pattern[start:at]))
        else:
            out.append(body[-1])
    return ''.join(out)


def token(text):
    """A part of a shape that is not literal text; it holds no '/' so that shapes split."""
    return '\0' + text.replace('/', '\1') + '\0'


# What Django's own converters match, and the patterns that stay inside one segment.
CONVERTERS = {'str': '[^/]+', 'int': '[0-9]+', 'slug': '[-a-zA-Z0-9_]+', 'path': '.+',
              'uuid': '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'}
WORDS = {token(p) for p in ('[^/.]+', r'\d+', r'\w+', '[0-9]+', '[-a-zA-Z0-9_]+',
                            CONVERTERS['uuid'])}


def path_shape(route):
    """The shape of a `path()` route. A project's own converter matches nothing but itself."""
    return re.sub(r'<(?:(\w+):)?\w+>', lambda m: token(
        CONVERTERS.get(m.group(1) or 'str', f':{m.group(1)}')), route)


def covers(first, later):
    """Whether every address of the pattern `later` is already taken by `first`.

    True only when it is certain: the same pattern, or one with a parameter where the
    other has a word it accepts (`books/<pk>/` before `books/new/`).
    """
    mine, other = first.split('/'), later.split('/')
    return len(mine) == len(other) and all(
        have == want or takes(have, want) for have, want in zip(mine, other))


def takes(have, want):
    """Whether one segment of a shape, a parameter, accepts whatever another one does."""
    if not re.fullmatch('\0[^\0]*\0', have) or want in ('', '$'):
        return False
    if '\0' in want:
        return want in WORDS and have in (token('[^/]+'), token('[^/.]+')) \
            or want == token('[0-9]+') and have == token('[-a-zA-Z0-9_]+')
    try:
        return re.fullmatch(have.strip('\0').replace('\1', '/'), want) is not None
    except re.error:
        return False


class Mount(namedtuple('Mount', 'route shape maybe', defaults=('', '', False))):
    """Where a pattern hangs: its address as shown, the same as matched, and whether some
    condition decides if it is there at all."""

    def then(self, route, shape):
        return self._replace(route=self.route + route, shape=self.shape + shape)


# One route on its way out: the url modules it came through, the entry, which url
# configuration and which view of it, which of its patterns, where it hangs, its verbs.
Found = namedtuple('Found', 'chain entry tree view pattern mount methods')


class Urls:
    """One pass over the url modules of a project."""

    def __init__(self, index, class_file, ignore_views, drop):
        self.index, self.class_file, self.drop = index, class_file, drop
        self.ignore_views = ignore_views
        self.entries, self.external = [], []
        self.unread = []                      # (what, why): mapped, but not completely read
        self.reached = {}                     # url module -> modules it was included from
        self.visited = set()                  # id() of every path()/register() call used
        self.tree = self.mounts = 0           # which url configuration, which view of it
        self._routers = {}
        self.registrations = self._registrations()

    # ------------------------------------------------------------ names and constants

    def called(self, path, node):
        """The name a call goes by where it is declared, whatever the module calls it.

        `from rest_framework.decorators import action as expose`: `expose(...)` is 'action'.
        A function of the project keeps no name: it is not Django's, even when homonymous.
        """
        func = node.func if isinstance(node, ast.Call) else node
        entity = self.index.resolve_expr(path, func)
        if entity is None or entity.rest or entity.kind == 'instance':
            return callee(func)
        if entity.kind == 'external':
            return entity.name.split('.')[-1]
        return callee(func) if entity.kind == 'method' else ''

    def _constant(self, path, node, depth=0):
        """(module, expression) a name stands for when it has one value; else as given."""
        if not isinstance(node, (ast.Name, ast.Attribute)) or depth > MAX_INCLUDES:
            return path, node
        held, module = None, self.index.modules.get(path)
        if isinstance(node, ast.Name) and module:
            held = module.flow.reads.get(id(node)) or module.flow.at_end(node.id)
        elif isinstance(node, ast.Attribute):
            entity = self.index.resolve_expr(path, node)
            if entity is not None and entity.kind == 'module' and len(entity.rest) == 1 \
                    and entity.path in self.index.modules:
                path = entity.path
                held = self.index.modules[path].flow.at_end(entity.rest[0])
        if not held or len(held) != 1:
            return path, node
        binding = next(iter(held))
        if binding.kind == 'value':
            return self._constant(path, binding.value, depth + 1)
        if binding.kind == 'import' and binding.value[1]:
            holder = self.index.find_module(binding.value[0], path)
            if holder in self.index.modules:
                named = ast.Name(id=binding.value[1], ctx=ast.Load())
                found = self._constant(holder, named, depth + 1)
                if found[1] is not named:
                    return found
        return path, node

    def _strings(self, path, node, env):
        """The strings of a list expression, or None when the source does not say."""
        if isinstance(node, ast.Name) and node.id in env:
            node = env[node.id]
        path, node = self._constant(path, node)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            out = []
            for item in node.elts:
                if isinstance(item, ast.Starred):
                    more = self._strings(path, item.value, env)
                else:
                    where, item = self._constant(path, item)
                    entity = self.index.resolve_expr(where, item)
                    more = [str(item.value)] if isinstance(item, ast.Constant) else \
                        [entity.name.split('.')[-1]] if entity is not None \
                        and entity.kind == 'external' and '.HTTPMethod.' in entity.name else None
                if more is None:
                    return None
                out += more
            return out
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            sides = [self._strings(path, side, env) for side in (node.left, node.right)]
            return None if None in sides else sides[0] + sides[1]
        if isinstance(node, ast.Call) and callee(node) in ('list', 'tuple', 'set') \
                and len(node.args) == 1:
            return self._strings(path, node.args[0], env)
        return None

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
                if call.func.attr == 'extend' and isinstance(target, ast.Attribute) \
                        and target.attr == 'registry':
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
        if node is not None:
            where, value = self._constant(path, node)
            if value is not node and isinstance(value, (ast.Constant, ast.JoinedStr, ast.BinOp)):
                return self._text(where, value, {'': None})
        return '{' + (callee(node) if node is not None else '') + '}'

    # ------------------------------------------------------------ url patterns

    def module(self, path, mount, chain=()):
        """Every pattern of the `urlpatterns` of a module, mounted at `mount`."""
        module = self.index.modules.get(path)
        if module is None or path in chain or len(chain) > MAX_INCLUDES:
            return
        self.reached.setdefault(path, set()).update(chain)
        self._list_variable(path, 'urlpatterns', mount, chain + (path,))

    def _list_variable(self, path, name, mount, chain):
        """Everything a module-level list holds, in its order, at the end of the module."""
        for node, env, maybe in self._list_parts(path, name):
            self.patterns(path, node, mount._replace(maybe=mount.maybe or maybe), chain, env)

    def _list_parts(self, path, name):
        """[(expression, loop names, conditional?)] put into a list variable.

        Follows `=`, `+=`, `.append`, `.extend`, `.insert` and a value built from the list
        itself (`urlpatterns = [...] + urlpatterns`). A plain assignment starts it again,
        unless it sits under a condition, where the other branch may be the one that runs.
        """
        module = self.index.modules[path]
        always = {id(stmt) for stmt in module.tree.body}
        parts = []

        def expand(node, env, maybe):
            if isinstance(node, ast.Name) and node.id == name:
                return list(parts)
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                return expand(node.left, env, maybe) + expand(node.right, env, maybe)
            if isinstance(node, ast.Call) and any(
                    isinstance(arg, ast.Name) and arg.id == name for arg in node.args):
                return [part for arg in node.args for part in expand(arg, env, maybe)]
            if isinstance(node, (ast.List, ast.Tuple)) and any(
                    isinstance(e, ast.Starred) for e in node.elts):
                return [part for e in node.elts for part in expand(
                    e.value if isinstance(e, ast.Starred) else e, env, maybe)]
            return [(node, env, maybe)]

        for stmt, env in self._statements(module.tree.body, {'': module}):
            maybe = id(stmt) not in always and len(env) == 1
            if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                if stmt.value is None or not any(
                        isinstance(t, ast.Name) and t.id == name for t in targets):
                    continue
                new = expand(stmt.value, env, maybe)
                again = isinstance(stmt, ast.AugAssign) or maybe and not all(
                    part in new for part in parts)
                parts = parts + new if again else new
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                call, func = stmt.value, stmt.value.func
                if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                        and func.value.id == name):
                    continue
                if func.attr in ('append', 'extend') and call.args:
                    parts = parts + expand(call.args[0], env, maybe)
                elif func.attr == 'insert' and len(call.args) == 2:
                    new = expand(call.args[1], env, maybe)
                    first = isinstance(call.args[0], ast.Constant) and call.args[0].value == 0
                    parts = new + parts if first else parts + new
        return parts

    def patterns(self, path, node, mount, chain, env):
        """The url patterns an expression evaluates to."""
        if isinstance(node, (ast.List, ast.Tuple)):
            for item in node.elts:
                self.patterns(path, item, mount, chain, env)
        elif isinstance(node, ast.Starred):
            self.patterns(path, node.value, mount, chain, env)
        elif isinstance(node, ast.BinOp):
            self.patterns(path, node.left, mount, chain, env)
            self.patterns(path, node.right, mount, chain, env)
        elif isinstance(node, ast.IfExp):
            either = mount._replace(maybe=True)
            self.patterns(path, node.body, either, chain, env)
            self.patterns(path, node.orelse, either, chain, env)
        elif isinstance(node, ast.ListComp) and len(node.generators) == 1:
            generator = node.generators[0]
            loop = ast.For(target=generator.target, iter=generator.iter,
                           body=[ast.Expr(value=node.elt)], orelse=[])
            for stmt, bound in self._statements([loop], env):
                self.patterns(path, stmt.value, mount, chain, bound)
        elif isinstance(node, ast.Name) and node.id in env:
            self.patterns(path, env[node.id], mount, chain, {'': env['']})
        elif isinstance(node, ast.Attribute) and node.attr in ('urls', 'registry'):
            router = self._variable(path, node.value)
            if router is not None:
                self.router(router, mount, chain)
            else:
                self._outside(path, node, mount)
        elif isinstance(node, (ast.Name, ast.Attribute)):
            variable = self._variable(path, node)
            if variable is not None and len(chain) <= MAX_INCLUDES:
                self._list_variable(*variable, mount, chain + (variable[0],))
        elif isinstance(node, ast.Call):
            name = self.called(path, node)
            if name in ('path', 're_path', 'url'):
                self._pattern(path, node, mount, chain, env, regex=name != 'path')
            elif name == 'include':
                self._include(path, node, mount, chain, env)
            else:                             # format_suffix_patterns([...]), i18n_patterns(...)
                for arg in node.args:
                    if not isinstance(arg, ast.Constant):
                        self.patterns(path, arg, mount, chain, env)

    def _unmounted(self, path):
        """(call, loop names, is it a router's) of the routes of a module nothing used."""
        module = self.index.modules.get(path)
        for stmt, env in self._statements(module.tree.body, {'': module}) if module else ():
            if isinstance(stmt, FUNCTIONS + (ast.ClassDef,)):
                continue
            for call in ast.walk(stmt):
                if not isinstance(call, ast.Call) or id(call) in self.visited:
                    continue
                func = call.func
                if self.called(path, call) in ('path', 're_path', 'url') and len(call.args) > 1:
                    yield call, env, False
                elif isinstance(func, ast.Attribute) and func.attr == 'register' \
                        and isinstance(func.value, ast.Name) and len(call.args) > 1 \
                        and self._router_class(path, func.value) is not None:
                    yield call, env, True

    def loose(self, path, mount):
        """The routes of a module whose mount the project does not show, at `mount`."""
        for call, env, routed in self._unmounted(path):
            if routed:
                self._registered(path, call, mount, (path,), env)
            else:
                self._pattern(path, call, mount, (path,), env,
                              self.called(path, call) != 'path')

    def unmounted(self, path):
        """The addresses of the routes of a module that nothing mounts, for a message."""
        return [self._text(path, argument(call, 0, 'route', 'regex', 'prefix'), env)
                for call, env, _ in self._unmounted(path)]

    def _pattern(self, path, call, mount, chain, env, regex):
        self.visited.add(id(call))
        text = self._text(path, argument(call, 0, 'route', 'regex'), env)
        view = argument(call, 1, 'view')
        route = mount.then(
            clean_regex(text) if regex else text,
            regex_shape(text) if regex else path_shape(text))
        if isinstance(view, ast.Call) and self.called(path, view) == 'include':
            self._include(path, view, route, chain, env)
        elif isinstance(view, ast.Attribute) and view.attr == 'urls':
            self.patterns(path, view, route, chain, env)
        elif isinstance(view, (ast.Tuple, ast.List)):         # an (patterns, app_name) pair
            self.patterns(path, view.elts[0] if view.elts else None, route, chain, env)
        elif view is not None:
            self._view(path, view, route if regex else route.then('', '$'), chain, env)

    def _include(self, path, call, prefix, chain, env):
        target = argument(call, 0, 'arg')
        if isinstance(target, ast.Tuple) and target.elts:     # include((patterns, 'app'))
            target = target.elts[0]
        if isinstance(target, ast.Constant) and isinstance(target.value, str):
            found = self.index.find_module(target.value, path)
            if found is None:
                self.external.append((prefix.route, target.value))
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
        self.external.append((prefix.route, entity.name if entity and entity.kind == 'external'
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
        base = self._text(router[0], call.args[1], env)
        return start.then(f'{base}/<{name}_pk>/', f'{base}/{token("[^/.]+")}/')

    def _router_value(self, path, node):
        """(module, call) that made a router, or (path, None)."""
        where, value = self._constant(path, node)
        return where, value if isinstance(value, ast.Call) else None

    def _router_class(self, path, node):
        """What a router variable is made of: a (path, class) of the project, the name of an
        installed class, '' when that is not known, or None when it is no router."""
        entity = self.index.resolve_expr(path, node)
        if entity is None or entity.rest:
            return ''
        if entity.kind == 'external':           # `admin.site.register(...)` is not a route
            return entity.name[:-2] if entity.name.endswith('Router()') else None
        if entity.kind != 'instance':
            return None
        bases = self.index.external_bases(entity.path, entity.name)
        return (entity.path, entity.name) if any(b.endswith('Router') for b in bases) else None

    def _redefined(self, router):
        """The standard router methods a project's own router class replaces."""
        kind = self._router_class(router[0], ast.Name(id=router[1], ctx=ast.Load()))
        if not isinstance(kind, tuple):
            return None, []
        found = []
        for owner in self.index.mro(*kind):
            info = self.index.class_info(*owner)
            found += [h for h in ROUTER_HOOKS if h in info.methods or h in info.attrs]
        return kind, found

    def _own_urls(self, kind):
        """What a router's `get_urls` returns, as [expression | None], None standing for the
        standard routes. None altogether when the method does more than list them."""
        owner = self.index.find_method(*kind, 'get_urls')
        node = self.index.class_info(*owner).methods['get_urls'] if owner else None
        held = {}

        def read(value):
            if isinstance(value, ast.Name):
                return held.get(value.id)
            if isinstance(value, ast.Call) and callee(value) == 'get_urls' \
                    and isinstance(value.func.value, ast.Call) \
                    and callee(value.func.value) == 'super':
                return [None]
            if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
                sides = read(value.left), read(value.right)
                return None if None in sides else sides[0] + sides[1]
            if isinstance(value, ast.List) and all(isinstance(e, ast.Call) for e in value.elts):
                return list(value.elts)
            return None

        for stmt in node.body if node else ():
            if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
                continue                        # the docstring
            if isinstance(stmt, ast.Return):
                found = read(stmt.value)
                return None if found is None else (owner[0], found)
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 \
                    and isinstance(stmt.targets[0], ast.Name):
                name, more, before = stmt.targets[0].id, read(stmt.value), []
            elif isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name):
                name, more = stmt.target.id, read(stmt.value)
                before = held.get(name)
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call) \
                    and callee(stmt.value) in ('append', 'extend') and stmt.value.args \
                    and isinstance(stmt.value.func, ast.Attribute) \
                    and isinstance(stmt.value.func.value, ast.Name):
                name, value = stmt.value.func.value.id, stmt.value.args[0]
                more = read(ast.List(elts=[value], ctx=ast.Load())
                            if callee(stmt.value) == 'append' else value)
                before = held.get(name)
            else:
                return None
            if more is None or before is None:
                return None
            held[name] = before + more
        return None

    def router(self, router, prefix, chain, seen=()):
        """The routes of everything registered on a router, and of its own `get_urls`."""
        if router in seen:
            return
        kind, redefined = self._redefined(router)
        if not redefined:
            self._standard(router, prefix, chain, seen)
            return
        where, urls = self._own_urls(kind) or (None, None) \
            if set(redefined) == {'get_urls'} else (None, None)
        if urls is None:
            for path, call, _ in self.registrations.get(router, []):
                self.visited.add(id(call))
            self.drop(router[0], f'{kind[1]} redefines {", ".join(dict.fromkeys(redefined))}: '
                      'its routes are not the standard ones', f'/{prefix.route} {router[1]}')
            return
        for item in urls:
            if item is None:
                self._standard(router, prefix, chain, seen)
            else:
                self.patterns(where, item, prefix, chain + (where,),
                              {'': self.index.modules[where]})
        for path, call, _ in self.registrations.get(router, []):
            self.visited.add(id(call))          # replaced, not forgotten

    def _standard(self, router, prefix, chain, seen):
        start = self._nested_prefix(router, prefix)
        where, made = self._router_value(router[0], ast.Name(id=router[1], ctx=ast.Load()))
        slash = made and next((k.value for k in made.keywords if k.arg == 'trailing_slash'),
                              made.args[0] if made.args else None)
        end = '' if isinstance(slash, ast.Constant) and slash.value is False else '/'
        for path, call, env in self.registrations.get(router, []):
            here = chain + (path,)
            if call.func.attr == 'extend':
                source = call.args[0] if call.args else None
                other = self._variable(path, source.value) \
                    if isinstance(source, ast.Attribute) else None
                if other is not None:
                    self.router(other, prefix, here, seen + (router,))
                continue
            self._registered(path, call, start, here, env, end)

    def _registered(self, path, call, prefix, chain, env, end='/'):
        self.visited.add(id(call))
        text = self._text(path, argument(call, 0, 'prefix'), env)
        view = argument(call, 1, 'viewset')
        if view is not None:
            self._view(path, view, prefix.then(clean_regex(text), regex_shape(text)), chain, env,
                       routed=end)

    # ------------------------------------------------------------ views

    def _view(self, path, node, mount, chain, env, routed=None):
        """The entry points of one mounted view; `routed` is the end of a router's urls."""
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
        mount = mount._replace(route='/' + mount.route.lstrip('/'))
        self.mounts += 1
        entity = self.index.resolve_expr(path, node)
        if entity is not None and entity.kind == 'function' and not entity.rest:
            self._function(entity, mount, chain)
        elif entity is not None and entity.kind == 'class' and not entity.rest:
            self._class(entity.path, entity.name, mount, chain, routed, actions)
        elif name in self.class_file:         # only without an index: see parse()
            self._class(self.class_file[name], name, mount, chain, routed, actions)
        elif entity is not None and entity.kind == 'external':
            self.external.append((mount.route, entity.name))
        else:
            self.drop(path, 'view class not found in the extraction', f'{mount.route} {name}')

    def _add(self, chain, path, symbol, mount, methods=(), pattern=None, **more):
        """Record one entry. `pattern` tells apart the patterns of one view; None is the
        view itself, which is there as long as one of its patterns answers."""
        route = mount.route
        label = f'{", ".join(methods)} {route}' if methods else route
        entry = {'label': label, 'kind': 'http', 'path': path, 'symbol': symbol}
        if methods:
            entry['route'] = route
        entry.update({k: v for k, v in more.items() if v})
        self.entries.append(Found(chain, entry, self.tree, self.mounts, pattern, mount,
                                  tuple(methods)))

    def _function(self, entity, mount, chain):
        methods = []
        for decorator in self.index.function_node(entity).decorator_list:
            if isinstance(decorator, ast.Call) and self.called(entity.path, decorator) in (
                    'api_view', 'require_http_methods'):
                listed = argument(decorator, 0, 'http_method_names', 'request_method_list')
                found = ['GET'] if listed is None or is_none(listed) else self._strings(
                    entity.path, listed, {})
                if found is None:
                    self.unread.append((f'{mount.route} {entity.name}',
                                        'its HTTP methods are not literal'))
                methods = [m.upper() for m in found or []]
        self._add(chain, entity.path, entity.name, mount, methods, pattern='')

    def _class(self, path, name, mount, chain, routed, actions):
        """The mount of a class-based view, then one entry per route it answers."""
        self._add(chain, path, name, mount)
        allowed = self._allowed(path, name)
        for method, action, suffix, shape in self._served(path, name, routed, actions):
            if allowed is not None and method and method.lower() not in allowed:
                continue
            owner, base = self._provider(path, name, action)
            via = {}
            if owner != (path, name):
                via = {'via': f'{owner[1]}.{action}', 'via_path': owner[0]} if owner \
                    else {'via': base}
                via['runs'] = self.index.runs(path, name, action, framework_calls)
            where = mount._replace(route=mount.route.rstrip('/') + suffix) if suffix else mount
            if routed is not None:
                where = where._replace(shape=mount.shape + shape + routed + '$')
            self._add(chain, path, f'{name}.{action}', where, [method] if method else [],
                      pattern=suffix, **via)

    def _provider(self, path, name, method):
        """((path, class), None) or (None, framework class) that has a method, by the MRO."""
        for owner in self.index.full_mro(path, name):
            if owner[0] is None:
                if framework_calls(owner[1], method) is not None:
                    return None, owner[1].split('.')[-1]
                continue
            info = self.index.class_info(*owner)
            if info and method in info.methods:
                return owner, None
            if info and method in info.attrs:
                break
        return None, None

    def _allowed(self, path, name):
        """The literal `http_method_names` of a view, or None when it does not say."""
        owner, values = self.index.class_values(path, name, 'http_method_names')
        found = self._strings(owner[0], values[-1], {}) if values else None
        return None if found is None else {m.lower() for m in found}

    def _served(self, path, name, routed, actions):
        """(HTTP method, python method, route suffix, its shape), in the router's order."""
        if actions is not None:                        # as_view({'get': 'list'})
            return [(verb.upper(), action, '', '') for verb, action in actions]

        def has(method):
            return any(self._provider(path, name, method))

        if routed is None:
            return [(verb.upper(), verb, '', '') for verb in HTTP_METHODS if has(verb)]
        given = {}
        for attr in ('lookup_field', 'lookup_url_kwarg', 'lookup_value_regex'):
            owner, values = self.index.class_values(path, name, attr)
            _, value = self._constant(owner[0], values[-1]) if values else (None, None)
            given[attr] = value.value if isinstance(value, ast.Constant) else None
        key = given['lookup_url_kwarg'] or given['lookup_field'] or 'pk'
        one = f'/<{key}>', '/' + token(given['lookup_value_regex'] or '[^/.]+')
        many = '', ''
        standard = [(verb, action) + (one if detail else many)
                    for action, (verb, detail) in ROUTER_ACTIONS.items() if has(action)]
        extra = self._extra_actions(path, name, one)
        return [r for r in standard if not r[2]] + [r[:4] for r in extra if not r[4]] + \
            [r for r in standard if r[2]] + [r[:4] for r in extra if r[4]]

    def _extra_actions(self, path, name, one):
        """The `@action` routes of a viewset, inherited ones included, each with whether it
        is on one object."""
        found, routes, seen = [], {}, set()
        for owner in self.index.mro(path, name):
            info = self.index.class_info(*owner)
            for method, node in (info.methods.items() if info else ()):
                if method in seen or not isinstance(node, FUNCTIONS):
                    continue
                seen.add(method)
                for decorator in node.decorator_list:
                    if isinstance(decorator, ast.Call) \
                            and self.called(owner[0], decorator) == 'action':
                        env = {'': self.index.modules[owner[0]]}
                        given = argument(decorator, 2, 'url_path')
                        text = method if given is None or is_none(given) \
                            else self._text(owner[0], given, env)
                        _, detail = self._constant(owner[0], argument(decorator, 1, 'detail'))
                        detail = bool(isinstance(detail, ast.Constant) and detail.value)
                        start = one if detail else ('', '')
                        routes[method] = (f'{start[0]}/{clean_regex(text)}',
                                          f'{start[1]}/{regex_shape(text)}', detail)
                        listed = argument(decorator, 0, 'methods')
                        verbs = ['get'] if listed is None or is_none(listed) \
                            else self._strings(owner[0], listed, env)
                        if verbs is None:
                            self.unread.append((f'{name}.{method}',
                                                'its HTTP methods are not literal'))
                        found += [(v.upper(), method) + routes[method]
                                  for v in ([''] if verbs is None else verbs)]
                    elif isinstance(decorator, ast.Attribute) \
                            and isinstance(decorator.value, ast.Attribute) \
                            and decorator.value.attr == 'mapping' \
                            and callee(decorator.value.value) in routes:
                        # @borrow.mapping.delete: another method on the route of `borrow`
                        found.append((decorator.attr.upper(), method)
                                     + routes[callee(decorator.value.value)])
        return found

    # ------------------------------------------------------------ what answers

    def answering(self):
        """(entries that can be reached, [address and view] of the ones that cannot).

        Django takes the first pattern that matches. A later one whose every address is
        already taken never runs, whatever its HTTP methods are. A pattern that a condition
        may leave out takes nothing from the ones after it.
        """
        alive, dead, before, taken = [], [], {}, {}
        for found in self.entries:
            pattern = (found.tree, found.view, found.pattern)
            if found.pattern is not None and pattern not in taken:
                earlier = before.setdefault(found.tree, [])
                taken[pattern] = any(covers(shape, found.mount.shape) for shape in earlier)
                if not taken[pattern] and not found.mount.maybe:
                    earlier.append(found.mount.shape)
        answers = {}
        for (tree, view, _), gone in taken.items():
            answers[tree, view] = answers.get((tree, view), False) or not gone
        for order, found in enumerate(self.entries):
            if found.pattern is None:
                gone = not answers.get((found.tree, found.view), True)
            else:
                gone = taken[found.tree, found.view, found.pattern]
            if gone:
                dead.append(f'{found.entry["label"]} ({found.entry["symbol"]})')
                continue
            found.entry['routes'] = [[order, found.mount.route, list(found.methods)]]
            alive.append(found)
        return alive, dead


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
                kept['routes'][0][2] += [v for v in entry['routes'][0][2]
                                         if v not in kept['routes'][0][2]]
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
    # A class is looked up by its bare name only when there is no index to ask: with one, a
    # `TemplateView` that comes from Django is not the project's class of the same name.
    urls = Urls(index, class_file if alone else {}, options.get('ignore_views') or [],
                lambda path, reason, what: drops.append((path, reason, what)))
    for root in roots:
        urls.tree += 1
        urls.module(root, Mount())
    prefix = (options.get('route_prefix') or '').strip('/')
    start = Mount(f'{prefix}/', f'{prefix}/') if prefix else Mount()
    mounted = [f for f in listed if f in urls.reached]
    if prefix and mounted:
        warn(f'warning: parser {NAME}: route_prefix "/{prefix}" not applied to '
             f'{", ".join(mounted)}: ROOT_URLCONF already says where it is mounted')
    # A listed file nothing mounts starts at route_prefix. One that another listed file
    # includes is reached through it, at its real place.
    pending = [f for f in listed if f not in urls.reached]
    probe = Urls(index, {}, [], lambda *_: None)
    for path in pending:
        probe.module(path, Mount())
    included = {f for f in pending if probe.reached.get(f)}
    unmounted = []
    for path in [f for f in pending if f not in included] + sorted(included):
        if path not in urls.reached:
            urls.tree += 1
            urls.module(path, start)
    for path in listed:
        # A module with no `urlpatterns` (a router and its registrations) is taken at its
        # word unless the project's own url configuration was read and does not use it.
        if 'urlpatterns' not in index.modules[path].values and (prefix or not roots) \
                if path in index.modules else False:
            urls.tree += 1
            urls.loose(path, start)
        else:
            unmounted += [f'{route} ({path})' for route in urls.unmounted(path)]

    alive, dead = urls.answering()
    wanted = set(listed)
    entries = [found.entry for found in alive if not wanted or wanted & set(found.chain)]
    for path, reason, what in drops:
        record_parser_drop(NAME, path, reason, what)

    def tell(found, what):
        if found:
            rest = len(found) - 5
            warn(f'parser {NAME}: {len(found)} {what}: {", ".join(found[:5])}'
                 + (f', +{rest}' if rest > 0 else ''))

    # None of these is a drop: there is no place of the map to send the reader to.
    tell([f'/{route.lstrip("/")} ({name})' for route, name in urls.external],
         'routes lead outside the extraction')
    tell(unmounted, 'routes are declared and mounted nowhere, so they are not on the map')
    tell(dead, 'routes never answer, because an earlier pattern takes their address')
    tell([f'{what} ({why})' for what, why in dict.fromkeys(urls.unread)],
         'routes are on the map without their HTTP methods')
    return join_methods(entries)
