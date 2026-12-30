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
A pattern answered outside the project (a framework view, an installed package) keeps its
place in that order and goes to `outside_routes`, since it can take an address from a
route of the map. A route whose address does not show all its pattern demands carries the
pattern as well (`rx`), and one whose address the source does not show carries how its
pattern begins (`under`).

What is specific to the framework is the tables below and the names `path`, `include`,
`register`, `as_view` and `action`, recognized through any alias; resolving a name to its
declaration is `pyindex.py`, which knows nothing about Django.

Options (from the same config entry): `route_prefix` (default "", for a file whose mount
point is not found) and `ignore_views` (default []).

Reference: docs/data-contract.md, sections 6.4 and 6.5.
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

from . import portable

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
# other. Read off views.py, mixins.py, generics.py and viewsets.py of the REST framework
# 3.18 and django/views/generic of Django 5.2: every method a handler (`get`, `list`, ...)
# can reach on the object is here, and what runs before the handler is not.
# tests/test_truth_django.py asks the installed classes for the same. `super.x` is the next
# class that has x.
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
    'APIView': ((), {
        'check_object_permissions': ('get_permissions', 'permission_denied'),
        'get_permissions': (), 'permission_denied': ()}),
    'GenericAPIView': (('APIView',), {
        'get_queryset': (), 'filter_queryset': (), 'paginator': (),
        'paginate_queryset': ('paginator',), 'get_paginated_response': ('paginator',),
        'get_serializer_class': (), 'get_serializer_context': (),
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

# How a drop begins when the parser itself gave up on a piece of source.
FAILED = 'the parser failed on it'

# The object a project reads its settings from: what it holds is the project's own.
SETTINGS = 'django.conf.settings'

# Calls that give back the text they are given.
TEXT_WRAPPERS = ('str', '_', 'gettext', 'gettext_lazy', 'gettext_noop')

# What a statement may call on a url list: the ones that change it, the ones that do not.
LIST_CHANGES = ('append', 'extend', 'insert', 'pop', 'remove', 'clear', 'reverse', 'sort')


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


# The parameters of a `path()` route, as Django itself finds them.
PARAMETER = re.compile(r'<(?:(?P<converter>[^>:]+):)?(?P<parameter>[^>]+)>')

# What the format suffix of the REST framework adds to a pattern, and its `path()` converter.
FORMAT_SUFFIX = r'\.(?P<format>[a-z0-9]+)/?$'
FORMAT_CONVERTER = 'drf_format_suffix'

# A pattern Django matches one piece at a time: what the piece must be (None when that has
# no portable form), whether it can match in one way only, whether the address as shown
# says as much.
Piece = namedtuple('Piece', 'text settled plain', defaults=(None, False, False))
UNKNOWN = Piece()
ANYTHING = portable.ANYTHING


def regex_piece(text, endpoint):
    """How Django matches a `re_path` pattern.

    It searches: a pattern with no `^` may start anywhere, and a view's pattern that does
    not end in `$` takes any address that goes on after it.
    """
    whole = endpoint and text.endswith('$')
    found = portable.rewrite(text, whole)
    if found is None:
        return UNKNOWN
    start = '' if found.anchored or whole else ANYTHING + '*?'
    end = ANYTHING + '*' if endpoint and not whole else ''
    plain = not start and not end and found.text == portable.literal(clean_regex(text))
    return Piece(start + found.text + end, found.settled and not start, plain)


def path_piece(route, endpoint, converters):
    """How Django matches a `path()` route; `converters` holds the patterns of the
    project's own converters by name, None for one that is not known."""
    parts, plain, last = ['^'], True, 0
    for found in PARAMETER.finditer(route):
        kind = found['converter'] or 'str'
        pattern = CONVERTERS.get(kind) or converters.get(kind)
        if pattern is None:
            return UNKNOWN
        # `<path:...>` is read as it is written only where nothing is tried after it
        plain = plain and kind in CONVERTERS and (kind != 'path' or endpoint)
        parts += [re.escape(route[last:found.start()]), f'(?:{pattern})']
        last = found.end()
    parts.append(re.escape(route[last:]) + ('$' if endpoint else ''))
    found = portable.rewrite(''.join(parts), endpoint)
    return UNKNOWN if found is None else Piece(found.text, found.settled, plain)


class Mount(namedtuple('Mount', 'route shape maybe rx groups plain loose suffix under',
                       defaults=('', '', False, '', 0, True, False, False, None))):
    """Where a pattern hangs.

    `route` is its address as shown and `shape` the same as `covers` compares it. `maybe`:
    some condition decides if it is there at all. `rx` is the pattern an address must match
    to get this far, None when it has no portable form, with `groups` groups in it; `plain`
    says that `route` alone tells as much. `loose`: its place among the other patterns, or
    what it takes, is not known. `suffix`: the REST framework adds a format suffix here.
    `under`: the pattern of the prefix as far as the source shows it, when `route` goes on
    with something the source does not show; else None.
    """

    def shown(self, route, shape):
        return self._replace(route=self.route + route, shape=self.shape + shape)

    def then(self, route, shape, piece):
        """What a prefix leads to. Django matches the prefix once and for all before it
        tries what hangs under it, so a prefix that could match in two ways is pinned."""
        rx, groups = None, self.groups
        if self.rx is not None and piece.text is not None:
            groups += not piece.settled
            rx = self.rx + (piece.text if piece.settled else portable.once(piece.text, groups))
        return self._replace(route=self.route + route, shape=self.shape + shape, rx=rx,
                             groups=groups, plain=self.plain and piece.plain and piece.settled)

    def ends(self, piece, other=None):
        """The mount of a view: nothing is tried after its pattern. `other` is a second
        pattern the same view answers at, right after the first."""
        rx = None
        if self.rx is not None and piece.text is not None and (other is None or other.text
                                                               is not None):
            rx = self.rx + (piece.text if other is None else f'(?:{piece.text}|{other.text})')
        return self._replace(rx=rx, plain=self.plain and piece.plain and other is None)

    def unsure(self):
        """The same place under a prefix the source does not show: what it takes is not
        known, only that Django matched the prefix this far before it tried it."""
        under = self.rx if self.rx is not None else self.under or ''
        return self._replace(rx=None, plain=False, loose=True, under=under)

    def below(self):
        """Where the routes of a viewset registered here begin: after one slash."""
        return self if self.route.endswith('/') else self.shown('/', '/')

    def item(self, place, verbs):
        """`[place, address, verbs]`, and the pattern when the address is not all of it:
        '' when there is no telling whether this is what answers, then with `under` when
        the address itself is not what the source shows."""
        route = '/' + self.route.lstrip('/')
        if self.loose or self.rx is None:
            return [place, route, list(verbs), ''] + ([] if self.under is None else [self.under])
        return [place, route, list(verbs)] + ([] if self.plain else [self.rx])


# One route on its way out: the url modules it came through, the entry, which url
# configuration and which view of it, which of its patterns, where it hangs, its verbs.
Found = namedtuple('Found', 'chain entry tree view pattern mount methods')

# How a router ends its addresses, the prefix a viewset is registered at (None when the
# source does not give all of it), and whether its patterns are regular expressions.
Routed = namedtuple('Routed', 'end prefix regex')
SIMPLE_ROUTER = 'rest_framework.routers.SimpleRouter'
DRF_ROUTERS = {SIMPLE_ROUTER, 'rest_framework.routers.DefaultRouter'}

# Stand-ins for what a router's `get_urls` returns besides patterns: the routes of the
# viewsets registered on it, and the index view of a `DefaultRouter`.
STANDARD, ROOT = 'standard routes', 'root view'

# One member of a url list: the expression, the loop names around it, whether a condition
# decides if it is there, whether it is exactly one element, (line, why) of the statement
# that left its place unknown, if one did, and whether the REST framework adds a format
# suffix to it, as a `DefaultRouter` does to what its `get_urls` gives.
Part = namedtuple('Part', 'node env maybe one loose suffix',
                  defaults=(False, True, None, False))
# In the names of a Part: {name: the list it meant where the part was written}, for a name
# that got another list since. `urlpatterns = [path('v2/', include(urlpatterns))] +
# urlpatterns` includes the old list.
HELD = '='
# In the names of a Part that stands for what a statement may have put in a list: why the
# statement, which is the node of the part, is not read.
UNREAD = '?'


def held(env, node):
    """The list `node` named where a part was written, when the name got another one
    since; else None."""
    return env.get(HELD, {}).get(node.id) if isinstance(node, ast.Name) else None


class Unread(Exception):
    """A piece of source that makes routes in a way this parser does not follow."""

    def __init__(self, node, why):
        super().__init__(why)
        self.line, self.why = getattr(node, 'lineno', 0), why


def parts_of(node, lists, env, maybe, other=None):
    """The Parts of a list expression. A list is the same list under every name `lists` has
    for it, and what `+` or `[*...]` makes of it is another; an element written out is one
    Part. An expression that is none of these gives what `other` says, or else one Part of
    unknown length, to be read when the list is walked."""
    def read(node):
        if isinstance(node, ast.Name) and node.id in lists:
            return lists[node.id]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return read(node.left) + read(node.right)
        if isinstance(node, (ast.List, ast.Tuple)):
            return [part for e in node.elts for part in (
                read(e.value) if isinstance(e, ast.Starred) else [Part(e, env, maybe)])]
        return other(node) if other else [Part(node, env, maybe, one=False)]
    return read(node)


def position(parts, index):
    """Where `list.insert(index, ...)` puts an element among `parts`, or None when the
    source does not say: `index` is None, or the count runs over a part of unknown length."""
    def sure(some):
        return all(part.one and not part.maybe for part in some)

    if index is None:
        return None
    if index >= 0:
        if len(parts) >= index and sure(parts[:index]):
            return index
        return len(parts) if sure(parts) else None
    if len(parts) >= -index and sure(parts[index:]):
        return len(parts) + index
    return 0 if sure(parts) else None


def integer(node):
    """The value of a literal integer, negative ones included, else None."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        inner = integer(node.operand)
        return None if inner is None else -inner
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    return None


def gives_back(method):
    """Whether a method does nothing but return its one argument, as it came."""
    body = [stmt for stmt in method.body
            if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))]
    given = [arg.arg for arg in method.args.args[1:]]
    return len(body) == 1 and isinstance(body[0], ast.Return) and len(given) == 1 \
        and not method.decorator_list and getattr(body[0].value, 'id', None) == given[0]


class Urls:
    """One pass over the url modules of a project."""

    def __init__(self, index, class_file, ignore_views, drop):
        self.index, self.class_file, self.drop = index, class_file, drop
        self.ignore_views = ignore_views
        self.entries, self.external = [], []
        self.unread = []                      # (what, why): mapped, but not completely read
        self.unplaced = {}                    # (module, line) -> why a place is not known
        self.reached = {}                     # url module -> modules it was included from
        self.visited = set()                  # id() of every path()/register() call used
        self.tree = self.mounts = 0           # which url configuration, which view of it
        self.vague = 0                        # texts read so far that were not all literal
        self._converters = None
        self.hidden = {}                      # router variable -> loops that hide registrations
        self._lists = {}                      # url module -> {name: the Parts of its list}
        self._open = []                       # the lists and routers being read, outermost first
        self.roots = ()                       # the url modules a settings module names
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
            elif entity is not None and entity.kind == 'external' \
                    and entity.name == f'{SETTINGS}.{node.attr}':
                homes = [p for p, m in self.index.modules.items()
                         if 'ROOT_URLCONF' in m.values and node.attr in m.values]
                if len(homes) == 1:             # settings.API_URLS, said by the one settings
                    path = homes[0]
                    held = self.index.modules[path].flow.at_end(node.attr)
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

    def _statements(self, body, env, unrolled=None):
        """(statement, names bound by the loops around it) at module level.

        A loop over something the source does not list has no statements to give; it is
        added to `unrolled` so that the caller can say what was lost with it.
        """
        for stmt in flat_body(body):
            if isinstance(stmt, ast.For):
                items = self._literal_items(stmt.iter, env)
                if items is None and unrolled is not None:
                    unrolled.append(stmt)
                for item in items or ():
                    bound = dict(env)
                    pairs = zip(stmt.target.elts, getattr(item, 'elts', [])) \
                        if isinstance(stmt.target, (ast.Tuple, ast.List)) \
                        else [(stmt.target, item)]
                    for target, value in pairs:
                        if isinstance(target, ast.Name):
                            bound[target.id] = value
                    yield from self._statements(stmt.body, bound, unrolled)
            else:
                yield stmt, env

    @staticmethod
    def _literal_items(node, env):
        """What a loop goes over when the source lists it, else None."""
        module = env.get('')
        if isinstance(node, ast.Name) and node.id in env:
            node = env[node.id]
        elif isinstance(node, ast.Name):
            values = module.values.get(node.id, []) if module else []
            node = values[-1] if values else None
        if isinstance(node, ast.Call) and callee(node) == 'items' \
                and isinstance(node.func, ast.Attribute) and not node.args:
            held = node.func.value
            if isinstance(held, ast.Name):
                values = module.values.get(held.id, []) if module else []
                held = values[-1] if values else None
            if isinstance(held, ast.Dict) and None not in held.keys:
                return [ast.Tuple(elts=[k, v], ctx=ast.Load())
                        for k, v in zip(held.keys, held.values)]
            return None
        if isinstance(node, ast.Dict):
            return None if None in node.keys else list(node.keys)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)) \
                and not any(isinstance(e, ast.Starred) for e in node.elts):
            return list(node.elts)
        return None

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
            unrolled = []
            for stmt, env in self._statements(module.tree.body, {'': module}, unrolled):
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
            for loop in unrolled:
                for call in ast.walk(loop):
                    if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) \
                            and call.func.attr == 'register':
                        router = self._variable(path, call.func.value)
                        if router is not None:
                            self.hidden.setdefault(router, {})[path, loop.lineno] = None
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
            self.vague += callee(node) not in TEXT_WRAPPERS
            return self._text(path, node.args[0], env)
        if node is not None:
            where, value = self._constant(path, node)
            if value is not node and isinstance(value, (ast.Constant, ast.JoinedStr, ast.BinOp)):
                return self._text(where, value, {'': None})
        self.vague += 1
        return '{' + (callee(node) if node is not None else '') + '}'

    def _exact(self, path, node, env):
        """(the text of a route expression, whether the source gives all of it)."""
        before = self.vague
        text = self._text(path, node, env)
        return text, self.vague == before and node is not None

    def _piece(self, path, node, env, regex, endpoint):
        """(the route as shown, its shape, its Piece) of the first argument of a pattern."""
        text, exact = self._exact(path, node, env)
        if regex:
            return clean_regex(text), regex_shape(text), \
                regex_piece(text, endpoint) if exact else UNKNOWN
        return text, path_shape(text), \
            path_piece(text, endpoint, self.converters()) if exact else UNKNOWN

    def converters(self):
        """{name: pattern} of the converters the project registers for `path()` routes.

        The pattern is None when it is not a literal `regex` of a class of the project,
        when two registrations disagree, or when `to_python` may refuse a value the pattern
        takes: Django then goes on to the next route. Only a `to_python` of the project
        that gives back what it is given is sure not to; no other is run or read further.
        """
        if self._converters is not None:
            return self._converters
        self._converters = found = {}
        for path, module in self.index.modules.items():
            known = {alias for alias, (_, name) in module.imports.items()
                     if name == 'register_converter'} | {'register_converter'}
            for call in ast.walk(module.tree):
                if not (isinstance(call, ast.Call) and callee(call) in known
                        and len(call.args) == 2
                        and self.called(path, call) == 'register_converter'):
                    continue
                name, exact = self._exact(path, call.args[1], {'': module})
                entity = self.index.resolve_expr(path, call.args[0])
                pattern = None
                if exact and entity is not None and entity.kind == 'class' and not entity.rest:
                    owner, values = self.index.class_values(entity.path, entity.name, 'regex')
                    value = self._constant(owner[0], values[-1])[1] if values else None
                    reader = self.index.find_method(entity.path, entity.name, 'to_python')
                    if isinstance(value, ast.Constant) and isinstance(value.value, str) \
                            and len(values) == 1 and reader is not None and gives_back(
                                self.index.class_info(*reader).methods['to_python']):
                        pattern = value.value
                found[name] = pattern if found.get(name, pattern) == pattern else None
        return found

    # ------------------------------------------------------------ url patterns

    def module(self, path, mount, chain=()):
        """Every pattern of the `urlpatterns` of a module, mounted at `mount`."""
        module = self.index.modules.get(path)
        if module is None or path in chain or len(chain) > MAX_INCLUDES:
            return
        self.reached.setdefault(path, set()).update(chain)
        held = self._urlpatterns(path)
        if held is not None:
            self._members(held[0], self._list_parts(*held), mount, chain + (path,))
        elif chain or path in self.roots:       # Django would not start without them
            self._lost(path, f'{path}: urlpatterns', mount, chain + (path,),
                       'a url module whose urlpatterns the source does not show')

    def _urlpatterns(self, path, depth=0):
        """(module, name) of the list a url module calls `urlpatterns`, wherever it is made."""
        held = self._variable(path, ast.Name(id='urlpatterns', ctx=ast.Load()))
        module = self.index.modules.get(path)
        for text in (module.stars if module and held is None and depth < 10 else ()):
            source = self.index.find_module(text, path)     # from .routes import *
            held = held or (self._urlpatterns(source, depth + 1) if source else None)
        return held

    def _members(self, path, parts, mount, chain, node=None):
        """Everything a list of the module `path` holds, in its order."""
        if any(parts is seen for seen in self._open):
            raise Unread(node, 'a list that holds itself')
        self._open.append(parts)
        try:
            for part in parts:
                if part.loose:
                    self.unplaced[path, part.loose[0]] = part.loose[1]
                self._part(path, part, mount, chain)
        finally:
            self._open.pop()

    def _part(self, path, part, mount, chain):
        """One member of a url list. Whatever goes wrong while reading it loses that member
        and no other, and is said: no source may stop the build."""
        mount = mount._replace(maybe=mount.maybe or part.maybe,
                               loose=mount.loose or bool(part.loose))
        self._safely(path, part.node, mount, chain,
                     lambda: self.patterns(path, part.node, mount, chain, part.env))

    def _safely(self, path, node, mount, chain, step):
        try:
            if step() is False:
                self._lost(path, node, mount, chain, 'part of a url list is not read')
        except Unread as unread:
            self._lost(path, node, mount, chain, f'{unread.why} (line {unread.line})')
        except Exception as error:      # noqa: BLE001 - reported, and counted as a drop
            self._lost(path, node, mount, chain,
                       f'{FAILED} ({type(error).__name__}: {error})')

    def _lost(self, path, node, mount, chain, reason):
        """Report an expression that mounts something this parser could not follow. It may
        still answer addresses under its mount, so it keeps its place as an unknown."""
        text = (ast.unparse(node) if isinstance(node, ast.AST) else str(node)).split('\n')[0]
        text = text if len(text) <= 60 else text[:57] + '...'
        self.drop(path, reason, f'/{mount.route.lstrip("/")} line {getattr(node, "lineno", 0)}: '
                                f'{text}')
        self._subtree(chain, mount, None)

    def _list_parts(self, path, name):
        """The Parts of the list a module-level name ends up with, in the list's order.

        Follows `=`, `+=`, `.append`, `.extend`, `.insert`, `.pop`, `.clear`, `.reverse`,
        `del` and assignment to an index or a slice, with the meaning Python gives them, and
        a value built from the list itself (`urlpatterns = [...] + urlpatterns`). A list is
        the same list under every name it is given (`backup = urlpatterns`), and what `+`
        or `[*...]` makes of it is another. A plain assignment starts a name again, unless
        it sits under a condition, where the other branch may be the one that runs. An
        index the source does not give, or one counted over a part of unknown length,
        leaves the place of what it touches unknown. Any other statement that names a list
        may have changed it: the list gets a member that is not read, where the statement
        could have put one.
        """
        if path in self._lists:
            return self._lists[path].get(name, [])
        module = self.index.modules[path]
        always = {id(stmt) for stmt in module.tree.body}
        lists = {}                              # name -> its Parts; one list, one object

        def of(node):
            return lists.get(node.id) if isinstance(node, ast.Name) else None

        def keep(part, name, old):
            """A part written before a name gets another list means the old one by it."""
            said = part.env.get(HELD, {})
            return part if name in said else part._replace(
                env={**part.env, HELD: {**said, name: old}})

        def adrift(stmt, why, some):
            """`some` parts, with a place that is not known from here on."""
            return [part._replace(loose=part.loose or (stmt.lineno, why)) for part in some]

        def unread(stmt, env, why):
            """Every list a statement names gets a member that is not read: after the others
            when the statement can only add there, else in front, where it may be what
            answers, and then the place of no member the list had is known."""
            adds = {id(n.target if isinstance(n, ast.AugAssign) else n.func.value)
                    for n in ast.walk(stmt) if isinstance(n, ast.AugAssign)
                    or isinstance(n, ast.Call) and callee(n) in ('append', 'extend')
                    and isinstance(n.func, ast.Attribute)}
            named = {}
            for node in ast.walk(stmt):
                if of(node) is not None:
                    named.setdefault(id(of(node)), []).append(node)
            for nodes in named.values():
                parts, new = of(nodes[0]), [Part(stmt, {**env, UNREAD: why}, one=False)]
                parts[:] = parts + new if all(id(node) in adds for node in nodes) \
                    else new + adrift(stmt, why, parts)

        def spot(parts, node):
            """The place an index expression names, None when the source does not say."""
            return position(parts, integer(self._constant(path, node)[1]))

        def bounds(parts, node):
            """(start, end) of what `list[node]` names among the parts, or None."""
            if not isinstance(node, ast.Slice):
                index = integer(self._constant(path, node)[1])
                at = position(parts, index)
                # an element that is there: the count stops short of the end
                if at is None or at >= len(parts) or index < -len(parts) \
                        or not parts[at].one or parts[at].maybe:
                    return None
                return at, at + 1
            if node.step is not None:
                return None
            start = 0 if node.lower is None else spot(parts, node.lower)
            end = len(parts) if node.upper is None else spot(parts, node.upper)
            return None if start is None or end is None else (start, max(start, end))

        def loops():
            """The same for the loops passed since the last statement, in their place."""
            while unrolled:
                unread(unrolled.pop(0), {'': module},
                       'a loop over something the source does not list')

        unrolled = []
        for stmt, env in self._statements(module.tree.body, {'': module}, unrolled):
            loops()
            maybe = id(stmt) not in always and len(env) == 1
            read = isinstance(stmt, FUNCTIONS + (ast.ClassDef,))    # it runs later, if ever
            if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                if stmt.value is None:
                    continue
                read = True
                for target in stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]:
                    parts = of(getattr(target, 'value', None))
                    if isinstance(target, ast.Name) and isinstance(stmt, ast.AugAssign):
                        lists.setdefault(target.id, []).extend(
                            parts_of(stmt.value, lists, env, maybe))
                    elif isinstance(target, ast.Name):
                        old, new = lists.get(target.id), of(stmt.value)
                        if new is None:
                            new = parts_of(stmt.value, lists, env, maybe)
                        elif maybe and old:     # either list: all of that one, as it ends up
                            new = [Part(stmt.value, env, maybe, one=False)]
                        if maybe and old and not all(part in new for part in old):
                            new = old + new     # the other branch may be the one that runs
                        for parts in [new] + list(lists.values()) if old is not None else ():
                            parts[:] = [keep(part, target.id, old) for part in parts]
                        lists[target.id] = new
                    elif isinstance(target, ast.Subscript) and parts is not None:
                        new = parts_of(stmt.value, lists, env, maybe) if isinstance(
                            target.slice, ast.Slice) else [Part(stmt.value, env, maybe)]
                        found = bounds(parts, target.slice)
                        if isinstance(stmt, ast.AugAssign) or found is None \
                                or maybe and found[0] != found[1]:
                            parts[:] = adrift(stmt, 'an assignment to a place the source does '
                                                    'not say', parts + new)
                        else:
                            parts[found[0]:found[1]] = new
                    else:
                        read = False
            elif isinstance(stmt, ast.Delete):
                for target in stmt.targets:
                    parts = of(getattr(target, 'value', None))
                    if not isinstance(target, ast.Subscript) or parts is None:
                        continue
                    read, found = True, bounds(parts, target.slice)
                    if found is None or maybe:
                        parts[:] = adrift(stmt, '`del` of a place the source does not say', parts)
                    else:
                        del parts[found[0]:found[1]]
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                call, func = stmt.value, stmt.value.func
                parts = of(func.value) if isinstance(func, ast.Attribute) \
                    and func.attr in LIST_CHANGES else None
                read, args = parts is not None, call.args
                if parts is None:
                    pass
                elif func.attr == 'append' and len(args) == 1:
                    parts.append(Part(args[0], env, maybe))
                elif func.attr == 'extend' and len(args) == 1:
                    parts.extend(parts_of(args[0], lists, env, maybe))
                elif func.attr == 'insert' and len(args) == 2:
                    at, new = spot(parts, args[0]), [Part(args[1], env, maybe)]
                    if at is None:              # tried first: it may be what answers
                        parts[:0] = adrift(stmt, '`insert` at a place the source does not say',
                                           new)
                    else:
                        parts[at:at] = new
                elif func.attr == 'clear' and not maybe:
                    parts.clear()
                elif func.attr == 'reverse' and not maybe \
                        and all(part.one and not part.maybe for part in parts):
                    parts.reverse()
                elif func.attr == 'pop' and not maybe and not call.keywords and len(args) < 2 \
                        and bounds(parts, args[0] if args else ast.Constant(value=-1)) is not None:
                    del parts[bounds(parts, args[0] if args else ast.Constant(value=-1))[0]]
                else:
                    parts[:] = adrift(stmt, f'`{func.attr}` changes the list in a way that is '
                                            'not followed', parts)
            if not read:
                unread(stmt, env, 'a statement that may change the list and is not followed')
        loops()
        self._lists[path] = lists
        return lists.get(name, [])

    def patterns(self, path, node, mount, chain, env):
        """The url patterns an expression evaluates to. False when it is an expression this
        parser has no reading for: the caller says so."""
        if UNREAD in env:
            raise Unread(node, env[UNREAD])
        if isinstance(node, (ast.List, ast.Tuple)):
            for item in node.elts:
                self._part(path, Part(item, env), mount, chain)
        elif isinstance(node, ast.Starred):
            return self.patterns(path, node.value, mount, chain, env)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            for side in (node.left, node.right):
                self._part(path, Part(side, env), mount, chain)
        elif isinstance(node, ast.IfExp):
            for side in (node.body, node.orelse):
                self._part(path, Part(side, env, True), mount, chain)
        elif isinstance(node, ast.ListComp) and len(node.generators) == 1 \
                and not node.generators[0].ifs:
            generator = node.generators[0]
            loop = ast.For(target=generator.target, iter=generator.iter,
                           body=[ast.Expr(value=node.elt)], orelse=[])
            unrolled = []
            for stmt, bound in self._statements([loop], env, unrolled):
                self._part(path, Part(stmt.value, bound), mount, chain)
            return not unrolled
        elif isinstance(node, ast.Name) and node.id in env:
            return self.patterns(path, env[node.id], mount, chain, {'': env['']})
        elif held(env, node) is not None:
            self._members(path, held(env, node), mount, chain, node)
        elif isinstance(node, ast.Attribute) and node.attr in ('urls', 'registry'):
            router = self._variable(path, node.value)
            if router in self._open:
                raise Unread(node, 'a router whose urls hold themselves')
            if router is not None:
                self.router(router, mount, chain)
            else:
                self._outside(path, node, mount, chain)
        elif isinstance(node, (ast.Name, ast.Attribute)):
            variable = self._variable(path, node)
            if variable is not None and len(chain) <= MAX_INCLUDES:
                self._members(variable[0], self._list_parts(*variable), mount,
                              chain + (variable[0],), node)
            else:
                entity = self.index.resolve_expr(path, node)
                if entity is None or entity.kind != 'external' or variable is not None \
                        or entity.name.startswith(SETTINGS + '.'):
                    return False
                self._subtree(chain, mount, entity.name)
        elif isinstance(node, ast.Call):
            name = self.called(path, node)
            if name in ('path', 're_path', 'url'):
                self._pattern(path, node, mount, chain, env, regex=name != 'path')
            elif name == 'include':
                self._include(path, node, mount, chain, env)
            else:
                return self._made(path, node, name, mount, chain, env)
        else:
            return False
        return True

    def _made(self, path, call, name, mount, chain, env, named=False):
        """The patterns a call other than `path` and `include` gives; False when unread.
        `named`: what it gives is included, so it may as well be the name of a module of
        the project, and a call into a library is not taken for patterns of the library."""
        entity = self.index.resolve_expr(path, call.func)
        inside = [arg for arg in call.args if isinstance(
            arg, (ast.List, ast.Tuple, ast.Starred, ast.Name, ast.BinOp, ast.Call, ast.ListComp))]
        if entity is not None and entity.kind == 'function' and not entity.rest:
            if len(chain) > MAX_INCLUDES:
                raise Unread(call, 'a function that leads back to itself')
            try:
                made = self._returned(entity.path, self.index.function_node(entity))
            except Unread:
                if not inside:
                    raise
                made = None                     # it is given patterns: they are read below
            if made is not None:
                for part in made:
                    self._part(entity.path, part, mount, chain + (entity.path,))
                return True
        elif entity is not None and entity.kind != 'external':
            return False
        # format_suffix_patterns([...]), i18n_patterns(...), a decorator of a library or of the
        # project: the patterns it is given are the project's. Only the first adds nothing in
        # front, so the others leave the address unsure.
        if name == 'format_suffix_patterns' and len(call.args) == 1 and not call.keywords:
            under = mount._replace(suffix=True)
        else:
            under = mount.unsure()
        before, drop, held = len(self.entries), self.drop, []
        self.drop = lambda *said: held.append(said)
        try:
            for arg in inside:
                try:
                    self.patterns(path, arg, under, chain, env)
                except Unread:
                    pass
        finally:
            self.drop = drop
        if any(found.entry.get('outside') is None for found in self.entries[before:]):
            for said in held:
                drop(*said)
            return True
        del self.entries[before:]               # static(...): the patterns are the library's
        if entity is None or entity.kind != 'external' or named:
            return False
        self._subtree(chain, mount, entity.name)
        return True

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
                start, *shape = self._router_shape(path, call.func.value, mount)
                self._safely(path, call, start, (path,), lambda: self._registered(
                    path, call, start, (path,), env, shape))
            else:
                self._part(path, Part(call, env), mount, (path,))

    def unmounted(self, path):
        """The addresses of the routes of a module that nothing mounts, for a message."""
        return [self._text(path, argument(call, 0, 'route', 'regex', 'prefix'), env)
                for call, env, _ in self._unmounted(path)]

    def _pattern(self, path, call, mount, chain, env, regex):
        self.visited.add(id(call))
        view = argument(call, 1, 'view')
        included = isinstance(view, ast.Call) and self.called(path, view) == 'include' \
            or isinstance(view, ast.Attribute) and view.attr == 'urls' \
            or isinstance(view, (ast.Tuple, ast.List))
        shown, shape, piece = self._piece(path, argument(call, 0, 'route', 'regex'), env, regex,
                                          not included)
        if not included:
            if view is None:
                raise Unread(call, 'a pattern with no view')
            other = None
            if mount.suffix:                    # the same view, with `.json` after the address
                text = self._text(path, argument(call, 0, 'route', 'regex'), env)
                trimmed = text.rstrip('$').rstrip('/')
                other = regex_piece(trimmed + FORMAT_SUFFIX, True) if regex else path_piece(
                    f'{trimmed}<{FORMAT_CONVERTER}:format>', True,
                    dict(self.converters(), **{FORMAT_CONVERTER: r'\.[a-z0-9]+/?'}))
            route = mount.shown(shown, shape if regex else shape + '$').ends(piece, other)
            self._view(path, view, route, chain, env)
            return
        route = mount.then(shown, shape, piece)
        if isinstance(view, ast.Call):
            self._safely(path, view, route, chain,
                         lambda: self._include(path, view, route, chain, env))
        elif isinstance(view, ast.Attribute):
            self._part(path, Part(view, env), route, chain)
        else:                                               # an (patterns, app_name) pair
            self._part(path, Part(view.elts[0] if view.elts else view, env, one=False), route,
                       chain)

    def _include(self, path, call, prefix, chain, env):
        """What `include(...)` leads to: a module by name or by itself, a list, a router.
        One that cannot be followed is reported, and counts as dropped."""
        target = argument(call, 0, 'arg')
        if target is None:
            raise Unread(call, 'an include of nothing')
        if isinstance(target, ast.Name) and target.id in env:
            target = env[target.id]
        named = path, target
        where, value = self._constant(*named)
        if isinstance(value, ast.Tuple) and len(value.elts) == 2:   # (patterns, 'app'): Django
            named = where, value.elts[0]            # takes a tuple for the pair, a list never
            where, value = self._constant(*named)
        parts = held(env, named[1]) if named[0] == path else None
        if parts is not None and [part.node for part in parts] != [value]:
            self._members(path, parts, prefix, chain, call)
            return
        if isinstance(value, (ast.JoinedStr, ast.BinOp)) or isinstance(value, ast.Constant) \
                and isinstance(value.value, str):
            text, exact = self._exact(where, value, env if where == path else {'': None})
            if exact:
                found = self.index.find_module(text, path)
                if found is None:
                    self._subtree(chain, prefix, text)
                elif found not in self.index.modules or found in chain \
                        or len(chain) > MAX_INCLUDES:
                    raise Unread(call, f'an include of {text}, which is not followed')
                else:
                    self.module(found, prefix, chain)
                return
            raise Unread(call, 'an include of a name the source does not give')
        entity = self.index.resolve_expr(where, value)
        if entity is not None and entity.kind == 'module' and not entity.rest \
                and entity.path in self.index.modules:
            if entity.path in chain or len(chain) > MAX_INCLUDES:
                raise Unread(call, f'an include of {entity.path}, which is not followed')
            self.module(entity.path, prefix, chain)
            return
        variable = self._variable(*named)
        if variable is not None and [p.node for p in self._list_parts(*variable)] != [value]:
            where, value = named                # a list by its name: as the module leaves it
        names = env if where == path else {'': self.index.modules.get(where)}
        made = self.called(where, value) if isinstance(value, ast.Call) else None
        if made is not None and made not in ('path', 're_path', 'url', 'include'):
            read = self._made(where, value, made, prefix, chain, names, named=True)
        else:
            read = self.patterns(where, value, prefix, chain, names)
        if not read:
            raise Unread(call, 'an include that cannot be followed')

    def _outside(self, path, node, prefix, chain):
        entity = self.index.resolve_expr(path, node)
        self._subtree(chain, prefix, entity.name if entity and entity.kind == 'external'
                      else ast.unparse(node))

    def _subtree(self, chain, mount, name):
        """Patterns this parser does not see, mounted at `mount`: an installed package, or
        source it could not follow. Whether they take an address under it is not known, so
        they neither hide a later pattern nor are hidden. Their addresses, the mount and
        anything after it, show what is known of them as far as the mount's own did. `name`
        says what answers, None when it was reported already."""
        if name is not None:
            self.external.append((mount.route, name))
        self.mounts += 1
        for rest in ('', '<path:rest>'):
            self._add(chain, None, None, mount.shown(rest, rest).unsure()._replace(
                under=mount.under), pattern=rest, outside=name or '')

    # ------------------------------------------------------------ routers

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
            return kind, []
        found = []
        for owner in self.index.mro(*kind):
            info = self.index.class_info(*owner)
            found += [h for h in ROUTER_HOOKS if h in info.methods or h in info.attrs]
        return kind, found

    def _returned(self, path, function, router=None, owner=None, depth=0):
        """The Parts of the list a function returns.

        Reads a body that builds one list in a straight line: literals, `+`, `+=`, `.append`,
        `.extend`, `.insert`, a call to another such function of the project. With `router`,
        the (path, class) of the object, the function is a `get_urls` declared in `owner`:
        `super().get_urls()` is then what the next class of the object's MRO gives.
        Raises Unread for anything else.
        """
        if function is None or depth > MAX_INCLUDES:
            raise Unread(function, 'a function that is not found, or leads back to itself')
        env, held = {'': self.index.modules[path]}, {}

        def base_urls(call):
            """What `<something>.get_urls(...)` gives, or None when it is no such call."""
            func = call.func
            if router is None or not (isinstance(func, ast.Attribute) and func.attr == 'get_urls'):
                return None
            target = func.value
            if isinstance(target, ast.Call) and callee(target) == 'super':
                after = owner
                if target.args:                 # super(Parent, self): past the named class
                    named = self.index.resolve_expr(path, target.args[0])
                    after = (named.path, named.name) if named is not None \
                        and named.kind == 'class' and not named.rest else None
                order = self.index.full_mro(*router)
                if after not in order:
                    raise Unread(call, 'a super() whose class is not in the router\'s bases')
                return self._router_urls(router, order[order.index(after) + 1:], call, depth + 1)
            if isinstance(target, ast.Name) and target.id == 'self':
                raise Unread(call, 'a get_urls that calls itself')
            named = self.index.resolve_expr(path, target)
            if named is not None and named.kind == 'class' and not named.rest:
                return self._router_urls(router, self.index.full_mro(named.path, named.name),
                                         call, depth + 1)       # Parent.get_urls(self)
            if named is not None and named.kind == 'external':
                return self._router_urls(router, [(None, named.name)], call, depth + 1)
            return None

        def read(value):
            return parts_of(value, held, env, False, from_call)

        def from_call(value):
            """What a call gives: the urls of a class of the router, a copy of a list, the
            list another function of the project returns."""
            if isinstance(value, ast.Call):
                found = base_urls(value)
                if found is not None:
                    return found
                if isinstance(value.func, ast.Name) and value.func.id in ('list', 'tuple') \
                        and len(value.args) == 1 and not value.keywords:
                    return list(read(value.args[0]))
                if router is not None and isinstance(value.func, ast.Attribute) \
                        and isinstance(value.func.value, ast.Name) \
                        and value.func.value.id == 'self':
                    home = self.index.find_method(*router, value.func.attr)
                    if home is not None:        # self.more_urls(): looked up on the object
                        return self._returned(
                            home[0], self.index.class_info(*home).methods[value.func.attr],
                            router, home, depth + 1)
                named = self.index.resolve_expr(path, value.func)
                if named is not None and named.kind == 'function' and not named.rest:
                    return self._returned(named.path, self.index.function_node(named),
                                          depth=depth + 1)
            raise Unread(value, 'a value that is not a list of patterns the source shows')

        for stmt in function.body:
            if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) \
                    or isinstance(stmt, ast.Pass):
                continue                        # the docstring
            if isinstance(stmt, ast.Return) and stmt.value is not None:
                return read(stmt.value)
            call = stmt.value if isinstance(stmt, ast.Expr) else None
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 \
                    and isinstance(stmt.targets[0], ast.Name):
                held[stmt.targets[0].id] = read(stmt.value)
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) \
                    and stmt.value is not None:
                held[stmt.target.id] = read(stmt.value)
            elif isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name) \
                    and isinstance(stmt.op, ast.Add) and stmt.target.id in held:
                held[stmt.target.id] += read(stmt.value)
            elif isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) \
                    and isinstance(call.func.value, ast.Name) and call.func.value.id in held \
                    and not call.keywords \
                    and (call.func.attr, len(call.args)) in (('append', 1), ('extend', 1),
                                                             ('insert', 2)):
                sequence = held[call.func.value.id]
                if call.func.attr == 'append':
                    sequence.append(Part(call.args[0], env))
                elif call.func.attr == 'extend':
                    sequence += read(call.args[0])
                else:
                    at = position(sequence, integer(call.args[0]))
                    if at is None:
                        raise Unread(call.args[0], 'an insert at a place the source does not say')
                    sequence.insert(at, Part(call.args[1], env))
            else:
                raise Unread(stmt, 'a statement that is not followed')
        raise Unread(function, 'a function that returns no list')

    def _router_urls(self, kind, order, at, depth=0):
        """What `get_urls` gives for a router of class `kind`, taking the first of the classes
        in `order` that has one. Only the REST framework's own are known besides the
        project's: of any other class the routes are not guessed."""
        full = self.index.full_mro(*kind)
        for owner in order:
            if owner[0] is None:
                if owner[1] == SIMPLE_ROUTER:
                    return [Part(STANDARD, None, one=False)]
                if owner[1] not in DRF_ROUTERS:
                    raise Unread(at, f'the get_urls of {owner[1]}, which is not in the '
                                     'extraction')
                # DefaultRouter adds its root view and the format suffixes to what the
                # next class gives, which is SimpleRouter unless a subclass of it is there
                later = [o for o in (full[full.index(owner) + 1:] if owner in full else [])
                         if o[0] is None or set(self.index.external_bases(*o)) & DRF_ROUTERS]
                found = self._router_urls(kind, later + [(None, SIMPLE_ROUTER)], at, depth)
                root, suffix = self._default_router(kind)
                found = found + [Part(ROOT, None, one=False)] if root else found
                return [part._replace(suffix=suffix or part.suffix) for part in found]
            info = self.index.class_info(*owner)
            if info and 'get_urls' in info.methods:
                return self._returned(owner[0], info.methods['get_urls'], kind, owner, depth)
            if info and 'get_urls' in info.attrs:
                raise Unread(info.attrs['get_urls'][-1], 'a get_urls that is not a method')
        raise Unread(at, 'a get_urls that no class of the router has')

    def _default_router(self, kind):
        """(has a root view, adds format suffixes): what a router class takes from the REST
        framework's DefaultRouter, by its own name or by its bases."""
        if not isinstance(kind, tuple):
            return (kind or '').endswith('DefaultRouter'), (kind or '').endswith('DefaultRouter')
        if not any(base.endswith('DefaultRouter') for base in self.index.external_bases(*kind)):
            return False, False
        said = []
        for attr in ('include_root_view', 'include_format_suffixes'):
            owner, values = self.index.class_values(*kind, attr)
            value = self._constant(owner[0], values[-1])[1] if values else None
            said.append(not (isinstance(value, ast.Constant) and not value.value))
        return tuple(said)

    def router(self, router, prefix, chain):
        """The routes of everything registered on a router, and of its own `get_urls`."""
        kind, redefined = self._redefined(router)
        if not redefined:
            root, suffix = self._default_router(kind)
            self._standard(router, prefix._replace(suffix=prefix.suffix or suffix), chain)
            if root:
                self._root_view(prefix._replace(suffix=prefix.suffix or suffix), chain)
            return
        for path, call, _ in self.registrations.get(router, []):
            self.visited.add(id(call))          # replaced or dropped, not forgotten
        if set(redefined) != {'get_urls'}:
            self.drop(router[0], f'{kind[1]} redefines {", ".join(dict.fromkeys(redefined))}: '
                      'its routes are not the standard ones', f'/{prefix.route} {router[1]}')
            self._subtree(chain, prefix, None)
            return
        try:
            urls = self._router_urls(kind, self.index.full_mro(*kind), None)
        except Unread as unread:
            self.drop(router[0], f'{kind[1]}.get_urls is not read: {unread.why}'
                      + (f' (line {unread.line})' if unread.line else ''),
                      f'/{prefix.route} {router[1]}')
            self._subtree(chain, prefix, None)
            return
        self._open.append(router)
        try:
            for part in urls:
                under = prefix._replace(suffix=prefix.suffix or part.suffix)
                if part.node is STANDARD:
                    self._standard(router, under, chain)
                elif part.node is ROOT:
                    self._root_view(under, chain)
                else:
                    where = part.env[''].path
                    self._part(where, part, under, chain + (where,))
        finally:
            self._open.pop()

    def _root_view(self, prefix, chain):
        """The index a DefaultRouter serves at its mount: the framework's, in its place."""
        self.mounts += 1
        other = path_piece(f'<{FORMAT_CONVERTER}:format>', True,
                           {FORMAT_CONVERTER: r'\.[a-z0-9]+/?'}) if prefix.suffix else None
        self._add(chain, None, None, prefix.shown('', '$').ends(path_piece('', True, {}), other),
                  pattern='', outside='rest_framework.routers.APIRootView')

    def _router_shape(self, path, node, mount, seen=()):
        """(where its routes start, the end of its addresses, are they regular expressions)
        for the router `node` names in `path`, mounted at `mount`: what the class it is made
        of and the call that made it say.

        The patterns this parser writes are the ones a router of the REST framework builds:
        a `SimpleRouter`, a `DefaultRouter`, or a class of the project that has no other
        base outside the project and no `__init__` of its own. A router made any other way
        keeps its routes on the map, at the address the source shows and unsure of what they
        take. One nested in another (`Nested*Router(parent_router, parent_prefix,
        lookup=...)`, whose own arguments come after those two) hangs off its parent's
        registration, and a part of it the call does not show reads `{}`.
        """
        kind = self._router_class(path, node)
        bases = self.index.external_bases(*kind) if isinstance(kind, tuple) else [kind]
        where, made = self._router_value(path, node)
        nested = made is not None and made not in seen and any(
            'Nested' in str(base).split('.')[-1] for base in bases)
        said = []
        for at, name in enumerate(('trailing_slash', 'use_regex_path'), 2 * nested):
            value = argument(made, at, name) if made else None
            value = self._constant(where, value)[1] if value is not None else None
            said.append(not (isinstance(value, ast.Constant) and not value.value))
        shape = '/' if said[0] else '', said[1]
        if set(bases) <= DRF_ROUTERS and (
                kind in DRF_ROUTERS or self.index.find_method(*kind, '__init__') is None):
            return (mount,) + shape
        if nested:
            parent = argument(made, 0, 'parent_router')
            if parent is not None:
                mount = self._router_shape(where, parent, mount, seen + (made,))[0]
            env = {'': self.index.modules[where]}
            lookup = next((k.value for k in made.keywords if k.arg == 'lookup'), None)
            name = self._text(where, lookup, env) if lookup is not None else 'nested_1'
            base = self._text(where, argument(made, 1, 'parent_prefix'), env)
            mount = mount.shown(f'{base}/<{name}_pk>/', f'{base}/{token("[^/.]+")}/')
        return (mount.unsure(),) + shape

    def _standard(self, router, prefix, chain):
        """The routes a router builds for what its registry holds. A registry copied from
        another router brings that one's registrations and nothing else of it: the routes
        are built here, the way this router builds them."""
        start, *shape = self._router_shape(
            router[0], ast.Name(id=router[1], ctx=ast.Load()), prefix)

        def registry(holder, chain, seen):
            for path, line in self.hidden.get(holder, ()):
                self.drop(path, 'viewsets registered in a loop over something the source does '
                          'not list', f'/{prefix.route} {holder[1]} (line {line})')
            for path, call, env in self.registrations.get(holder, []):
                here = chain + (path,)
                if call.func.attr == 'extend':
                    source = call.args[0] if call.args else None
                    other = self._variable(path, source.value) \
                        if isinstance(source, ast.Attribute) else None
                    if other is not None and other not in seen:
                        registry(other, here, seen + (other,))
                    continue
                self._safely(path, call, start, here,
                             lambda: self._registered(path, call, start, here, env, shape))

        registry(router, chain, (router,))

    def _registered(self, path, call, prefix, chain, env, shape=('/', True)):
        self.visited.add(id(call))
        text, exact = self._exact(path, argument(call, 0, 'prefix'), env)
        view = argument(call, 1, 'viewset')
        if view is None:
            raise Unread(call, 'a registration with no viewset')
        end, regex = shape
        routed = Routed(end, text if exact else None, regex)
        shown = prefix.shown(clean_regex(text), regex_shape(text)) if regex \
            else prefix.shown(text, path_shape(text))
        self._view(path, view, shown, chain, env, routed=routed)

    # ------------------------------------------------------------ views

    def _view(self, path, node, mount, chain, env, routed=None):
        """The entry points of one mounted view; `routed` when a router mounts it."""
        if isinstance(node, ast.Name) and node.id in env:
            node = env[node.id]
        actions, given = None, node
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
        mount = mount._replace(route='/' + mount.route.lstrip('/'))
        self.mounts += 1
        entity = self.index.resolve_expr(path, node) if name else None
        if name and any(ignored in name for ignored in self.ignore_views):
            self._elsewhere(chain, mount, routed, '')
        elif entity is not None and entity.kind == 'function' and not entity.rest:
            self._function(entity, mount, chain)
        elif entity is not None and entity.kind == 'class' and not entity.rest:
            self._class(entity.path, entity.name, mount, chain, routed, actions)
        elif name in self.class_file:         # only without an index: see parse()
            self._class(self.class_file[name], name, mount, chain, routed, actions)
        elif entity is not None and entity.kind == 'external':
            self.external.append((mount.route, entity.name))
            self._elsewhere(chain, mount, routed, entity.name)
        else:
            text = name or ast.unparse(given)
            self.drop(path, 'view class not found in the extraction' if name else
                      'view that is not a name', f'{mount.route} {text[:60]}')
            self._elsewhere(chain, mount, routed, '')

    def _elsewhere(self, chain, mount, routed, name):
        """A view the map has no place for keeps its pattern: it answers there all the
        same, and a later pattern with the same address does not."""
        if routed is not None:                # a viewset: its routes are not known
            self._subtree(chain, mount.below(), None)
        else:
            self._add(chain, None, None, mount, pattern='', outside=name)

    def _add(self, chain, path, symbol, mount, methods=(), pattern=None, outside=None, **more):
        """Record one entry. `pattern` tells apart the patterns of one view; None is the
        view itself, which is there as long as one of its patterns answers. `outside` names
        what answers when no file of the map does."""
        route = mount.route
        label = f'{", ".join(methods)} {route}' if methods else route
        if outside is not None:
            entry = {'outside': outside}
        else:
            entry = {'label': label, 'kind': 'http', 'path': path, 'symbol': symbol}
        if methods:
            entry['route'] = route
        entry.update({k: v for k, v in more.items() if v})
        self.entries.append(Found(chain, entry, self.tree, self.mounts, pattern, mount,
                                  tuple(methods)))

    def _function(self, entity, mount, chain):
        methods = []
        node = self.index.function_node(entity)
        for decorator in node.decorator_list if node is not None else ():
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
        served = self._served(path, name, routed, actions)
        if routed is None or self.index.class_info(path, name) is None:
            self._add(chain, path, name, mount)
        else:                                 # the address of the mount is the list's, if any
            at_mount = [self._routed(mount, routed, tail) for _, _, _, _, tail in served
                        if tail == '']
            self._add(chain, path, name, at_mount[0] if at_mount else mount._replace(
                rx='(?!)', plain=False))
        allowed = self._allowed(path, name)
        for method, action, suffix, shape, tail in served:
            if method is None:                  # see _extra_actions: `suffix` is a file
                self._lost(suffix, shape, mount.below(), chain,
                           f'{name}.{action}: an action whose `detail` is not a literal')
                continue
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
                here = shape + routed.end
                where = self._routed(where, routed, tail)._replace(shape=mount.shape + (
                    here[1:] if routed.prefix == '' and here.startswith('/') else here) + '$')
            self._add(chain, path, f'{name}.{action}', where, [method] if method else [],
                      pattern=suffix, **via)

    def _routed(self, mount, routed, tail):
        """`mount` with the pattern a router builds for one route of a viewset. `tail` is
        what the route has after the prefix of the registration, None when not known."""
        if tail is None or routed.prefix is None:
            return mount.unsure()
        if routed.regex:
            text = f'^{routed.prefix}{tail}{routed.end}$'
            text = '^' + text[2:] if not routed.prefix and text.startswith('^/') else text
            piece = regex_piece(text, True)
            other = regex_piece(text.rstrip('$').rstrip('/') + FORMAT_SUFFIX, True)
        else:
            text = f'{routed.prefix}{tail}{routed.end}'
            text = text[1:] if not routed.prefix and text.startswith('/') else text
            known = dict(self.converters(), **{FORMAT_CONVERTER: r'\.[a-z0-9]+/?'})
            piece = path_piece(text, True, known)
            other = path_piece(f'{text.rstrip("$").rstrip("/")}<{FORMAT_CONVERTER}:format>',
                               True, known)
        # a router's address is shown without the end of its urls: the pattern has it
        return mount.ends(piece._replace(plain=False), other if mount.suffix else None)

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
        """(HTTP method, python method, route suffix, its shape, the same as the router
        writes it), in the router's order. The last is None when the source does not say."""
        if actions is not None:                        # as_view({'get': 'list'})
            return [(verb.upper(), action, '', '', None) for verb, action in actions]

        def has(method):
            return any(self._provider(path, name, method))

        if routed is None:
            return [(verb.upper(), verb, '', '', None) for verb in HTTP_METHODS if has(verb)]
        given, exact = {}, True
        for attr in ('lookup_field', 'lookup_url_kwarg', 'lookup_value_regex',
                     'lookup_value_converter'):
            owner, values = self.index.class_values(path, name, attr)
            _, value = self._constant(owner[0], values[-1]) if values else (None, None)
            said = isinstance(value, ast.Constant) and isinstance(value.value, (str, type(None)))
            given[attr] = value.value if said else None
            exact = exact and (not values or said)
        key = given['lookup_url_kwarg'] or given['lookup_field'] or 'pk'
        if routed.regex:
            value = given['lookup_value_regex'] or '[^/.]+'
            lookup = f'/(?P<{key}>{value})'
        else:                                          # `path()` routes: a converter
            kind = given['lookup_value_converter'] or given['lookup_value_regex'] or 'str'
            value, lookup = CONVERTERS.get(kind, f':{kind}'), f'/<{kind}:{key}>'
        one = f'/<{key}>', '/' + token(value), lookup if exact else None
        many = '', '', ''
        standard = [(verb, action) + (one if detail else many)
                    for action, (verb, detail) in ROUTER_ACTIONS.items() if has(action)]
        extra = self._extra_actions(path, name, one, routed.regex)
        return [r for r in standard if not r[2]] + [r[:5] for r in extra if not r[5]] + \
            [r for r in standard if r[2]] + [r[:5] for r in extra if r[5]]

    def _extra_actions(self, path, name, one, regex=True):
        """The `@action` routes of a viewset, each with whether it is on one object, in the
        order the router lists them: by the name of the method. What counts is what the class
        ends up with, so a subclass that gives the name to something else removes the route.
        An action whose `detail` is not a literal has no route to give: its row has no verb,
        then the file and the decorator, at the first place the action could take."""
        members = {}
        for owner in self.index.mro(path, name):
            info = self.index.class_info(*owner)
            for method in list(info.methods) + list(info.attrs) if info else ():
                members.setdefault(method, (owner, info.methods.get(method)))
        found, routes = [], {}
        for method in sorted(members):
            owner, node = members[method]
            for decorator in node.decorator_list if isinstance(node, FUNCTIONS) else ():
                if not (isinstance(decorator, ast.Call)
                        and self.called(owner[0], decorator) == 'action'):
                    continue
                env = {'': self.index.modules[owner[0]]}
                given = argument(decorator, 2, 'url_path')
                text, exact = (method, True) if given is None or is_none(given) \
                    else self._exact(owner[0], given, env)
                text = text or method
                _, detail = self._constant(owner[0], argument(decorator, 1, 'detail'))
                if not isinstance(detail, ast.Constant) or detail.value is None:
                    found.append((None, method, owner[0], decorator, None, False))
                    continue                    # on the list or on one object: not said
                detail = bool(detail.value)
                start = one if detail else ('', '', '')
                tail = None if start[2] is None or not exact else f'{start[2]}/{text}'
                routes[method] = (
                    f'{start[0]}/{clean_regex(text) if regex else text}',
                    f'{start[1]}/{regex_shape(text) if regex else path_shape(text)}',
                    tail, detail)
                listed = argument(decorator, 0, 'methods')
                verbs = ['get'] if listed is None or is_none(listed) \
                    else self._strings(owner[0], listed, env)
                if verbs is None:
                    self.unread.append((f'{name}.{method}',
                                        'its HTTP methods are not literal'))
                found += [(v.upper(), method) + routes[method]
                          for v in ([''] if verbs is None else verbs)]
        # @borrow.mapping.delete: another method on the route of `borrow`. The mapping is
        # the action's own, so it is read where the action is declared, or below, and holds
        # whatever a subclass makes of the method it names.
        order = self.index.mro(path, name)
        for owner in order:
            info = self.index.class_info(*owner)
            for method, node in info.methods.items() if info else ():
                for decorator in node.decorator_list:
                    action = callee(decorator.value.value) if isinstance(
                        decorator, ast.Attribute) and isinstance(decorator.value, ast.Attribute) \
                        and decorator.value.attr == 'mapping' else None
                    if action not in routes or order.index(owner) > order.index(members[action][0]):
                        continue
                    at = max((n for n, route in enumerate(found) if route[1] == action
                              or route[2:] == routes[action]), default=len(found) - 1)
                    found.insert(at + 1, (decorator.attr.upper(), method) + routes[action])
        return found

    # ------------------------------------------------------------ what answers

    def answering(self):
        """(entries that can be reached, [address and view] of the ones that cannot).

        Django takes the first pattern that matches. A later one whose every address is
        already taken never runs, whatever its HTTP methods are. A pattern that a condition
        may leave out takes nothing from the ones after it, and one whose place or extent
        is not known neither takes nor is taken, and one that also answers with a format
        suffix is not taken by its address alone. A pattern answered outside the project
        counts like any other.
        """
        alive, dead, before, taken = [], [], {}, {}
        for found in self.entries:
            pattern = (found.tree, found.view, found.pattern)
            if found.pattern is not None and pattern not in taken:
                earlier = before.setdefault(found.tree, [])
                taken[pattern] = not found.mount.loose and not found.mount.suffix and any(
                    covers(shape, found.mount.shape) for shape in earlier)
                # under a prefix that is matched once (`<path:p>/`, `(?:a|ab)`), a pattern
                # takes less than its address shows: nothing is concluded from it
                if not taken[pattern] and not found.mount.maybe and not found.mount.loose \
                        and not found.mount.groups:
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
                dead.append(f'{found.entry["label"]} ({found.entry["symbol"]})'
                            if 'outside' not in found.entry else
                            f'{found.mount.route} ({found.entry["outside"] or "not on the map"})')
                continue
            found.entry['routes'] = [found.mount.item(order, found.methods)]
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
        if key not in at:
            at[key] = len(merged)
            merged.append(entry)
            continue
        kept, new = merged[at[key]], entry['routes'][0]
        before = kept['label'][:-len(route)].strip()
        if verbs and verbs not in before.split(', '):
            kept['label'] = f'{before}, {verbs} {route}' if before else entry['label']
        # two patterns that read alike and accept different addresses stay two
        same = next((r for r in kept['routes'] if r[3:] == new[3:]), None)
        if same is None:
            kept['routes'].append(new)
        else:
            same[2] += [v for v in new[2] if v not in same[2]]
    return merged


def parse(files, class_file, options, index=None, repo_root=None):
    """The entry points of the url modules `files`, the routes that lead outside the map,
    and how many routes were dropped.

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

    alone = index is None
    if alone and files:
        repo_root = os.path.commonpath([os.path.dirname(os.path.abspath(f)) for f in files])
        index = PyIndex(repo_root, [norm_path(os.path.relpath(f, repo_root)) for f in files])
    listed = [norm_path(os.path.relpath(f, repo_root)) for f in files]
    roots = root_urlconfs(index) if index is not None else []
    if not listed and not roots:
        warn(f'warning: parser {NAME}: no files to scan; it produced no entry points')
        return [], [], 0

    drops = []
    # A class is looked up by its bare name only when there is no index to ask: with one, a
    # `TemplateView` that comes from Django is not the project's class of the same name.
    urls = Urls(index, class_file if alone else {}, options.get('ignore_views') or [],
                lambda path, reason, what: drops.append((path, reason, what)))
    urls.roots = tuple(roots)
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
    kept = [found.entry for found in alive if not wanted or wanted & set(found.chain)]
    entries = [entry for entry in kept if 'outside' not in entry]
    outside = [entry['routes'][0] for entry in kept if 'outside' in entry]
    drops = list(dict.fromkeys(drops))
    for path, reason, what in drops:
        warn(f'parser {NAME} ({path}): dropped [{reason}]: {what}')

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
    tell([f'{path}:{line} ({why})' for (path, line), why in urls.unplaced.items()],
         'changes to a url list leave the place of its patterns unknown, so the map does not '
         'say which of them answers first')
    tell([f'{what} ({why})' for what, why in dict.fromkeys(urls.unread)],
         'routes are on the map without their HTTP methods')
    return join_methods(entries), outside, len(drops)
