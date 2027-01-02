"""test_django_urls.py — the django-drf parser against Django's own answer.

DJANGO is what the url resolver of Django itself lists for tests/fixtures/django-urls
(Django 5 with the REST framework installed, `http_method_names` applied, the format
suffix routes and trailing slashes left out). The parser never imports the project, so
the suite needs neither installed: it has to reach the same table from the source alone.

Reference: docs/data-contract.md, sections 6.4 and 6.5.
"""
import ast
import contextlib
import copy
import io
import json
import os
import re
import shutil
import subprocess
import sys
import warnings
from collections import namedtuple
from random import Random

import pytest

import viewer_node
from pipeline import inject, prep_extra
from pipeline.entry_points import django_drf, merge_entry_points, portable
from pipeline.pyindex import PyIndex

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures', 'django-urls')

DJANGO = {
    ('/api/archive', 'GET', 'ArchiveViewSet.list'),
    ('/api/archive/export/<kind>', 'GET', 'ArchiveViewSet.export'),
    ('/api/coupons', 'GET', 'CouponViewSet.list'),
    ('/api/coupons/<pk>', 'DELETE', 'CouponViewSet.destroy'),
    ('/api/orders', 'GET', 'OrderViewSet.list'),
    ('/api/orders', 'POST', 'OrderViewSet.create'),
    ('/api/orders/<code>/hold', 'DELETE', 'OrderViewSet.put_on_hold'),
    ('/api/orders/<code>/hold', 'POST', 'OrderViewSet.put_on_hold'),
    ('/api/orders/<code>/lines', 'GET', 'OrderViewSet.lines'),
    ('/api/orders/<code>/lines', 'POST', 'OrderViewSet.add_line'),
    ('/api/orders/export/<kind>', 'GET', 'OrderViewSet.export'),
    ('/api/products', 'GET', 'ProductViewSet.list'),
    ('/api/products/<pk>', 'GET', 'ProductViewSet.retrieve'),
    ('/api/products/<pk>', 'PATCH', 'ProductViewSet.partial_update'),
    ('/api/things', 'GET', 'ReadOnlyThingViewSet.list'),
    ('/api/things/<pk>', 'GET', 'ReadOnlyThingViewSet.retrieve'),
    ('/audited', 'GET', 'CartView.get'),
    ('/audited', 'POST', 'CartView.post'),
    ('/conditional', 'GET', 'OrderSearch.get'),
    ('/extra', 'GET', 'stock'),
    ('/extra', 'PUT', 'stock'),
    ('/legacy/picks', 'GET', 'PickViewSet.list'),
    ('/legacy/picks', 'POST', 'PickViewSet.start'),
    ('/legacy/stock/<int:pk>', 'GET', 'stock'),
    ('/legacy/stock/<int:pk>', 'PUT', 'stock'),
    ('/reports/<year>', '', 'report'),
    ('/shop/picks', 'GET', 'PickViewSet.list'),
    ('/shop/picks', 'POST', 'PickViewSet.start'),
    ('/shop/stock/<int:pk>', 'GET', 'stock'),
    ('/shop/stock/<int:pk>', 'PUT', 'stock'),
    ('/v2/cart', 'GET', 'CartView.get'),
    ('/v2/cart', 'POST', 'CartView.post'),
    ('/v2/ping', '', 'ping'),
}


def index_of(root):
    paths = []
    for folder, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d != '__pycache__')
        paths += [os.path.relpath(os.path.join(folder, n), root).replace(os.sep, '/')
                  for n in sorted(names) if n.endswith('.py')]
    return PyIndex(root, sorted(paths))


# What one run of the parser gives for a project, and the index it read the project from.
Parsed = namedtuple('Parsed', 'entries index outside drops')


def parse(root, files, **options):
    index = index_of(root)
    classes = {c: p for p, m in index.modules.items() for c in m.classes}
    entries, outside, drops = django_drf.parse(
        [os.path.join(root, *f.split('/')) for f in files], classes, options, index=index,
        repo_root=root)
    return Parsed(entries, index, outside, drops)


def table(entries):
    """(route, HTTP method, symbol) of the entries that say more than where a class is mounted."""
    detailed = {e['symbol'].split('.')[0] for e in entries if '.' in e['symbol']}
    out = set()
    for entry in entries:
        if '.' not in entry['symbol'] and entry['symbol'] in detailed:
            continue
        route = entry.get('route', entry['label'])
        verbs = entry['label'][:-len(route)].strip()
        out |= {(route.rstrip('/'), verb, entry['symbol']) for verb in verbs.split(', ')}
    return out


@pytest.fixture(scope='module')
def parsed():
    return parse(FIXTURE, ['project/urls.py'])


def test_every_route_django_serves_is_found_and_no_other(parsed):
    found = table(parsed.entries)
    assert DJANGO - found == set(), 'routes Django serves and the parser missed'
    assert found - DJANGO == set(), 'routes the parser made up'


def test_every_entry_is_in_the_file_that_has_it_and_only_once(parsed):
    entries, index = parsed.entries, parsed.index
    for entry in entries:
        name = entry['symbol'].split('.')[0]
        module = index.modules[entry['path']]
        assert name in module.classes or name in module.functions, entry
    served = [(e['path'], e['symbol'], route.rstrip('/'), verb)
              for e in entries for _, route, verbs, *_ in e['routes'] for verb in verbs or ['']]
    assert len(served) == len(set(served))
    places = [route[0] for e in entries for route in e['routes']]
    assert places == sorted(places) and len(places) == len(set(places))


def test_no_files_means_the_whole_url_configuration(parsed):
    assert table(parse(FIXTURE, []).entries) == table(parsed.entries)


def test_a_listed_app_keeps_only_its_routes_at_their_real_mounts():
    routes = {route for route, _, _ in table(parse(FIXTURE, ['shop/urls.py']).entries)}
    assert routes == {'/shop/stock/<int:pk>', '/legacy/stock/<int:pk>', '/shop/picks',
                      '/legacy/picks'}


def test_the_mount_django_knows_beats_route_prefix(capsys):
    entries = parse(FIXTURE, ['project/urls.py'], route_prefix='/api').entries
    assert table(entries) == DJANGO
    assert not [e for e in entries if e['label'].startswith('/api/api')]
    assert 'route_prefix "/api" not applied' in capsys.readouterr().err


def test_a_route_into_a_dependency_is_reported_and_is_not_a_drop(capsys):
    assert parse(FIXTURE, ['project/urls.py']).drops == 0
    assert 'lead outside the extraction: /schema/' in capsys.readouterr().err


def test_an_inherited_route_says_where_it_is_declared(parsed):
    by_label = {e['label']: e for e in parsed.entries}
    exported = by_label['GET /api/orders/export/<kind>']
    assert (exported['symbol'], exported['path']) == ('OrderViewSet.export', 'shop/views.py')
    assert (exported['via'], exported['via_path']) == ('ExportMixin.export', 'shop/base.py')
    assert by_label['GET /api/things']['via'] == 'ReadOnlyModelViewSet'
    assert 'via' not in by_label['POST /api/orders']


def test_a_view_mounted_twice_is_one_entry_with_both_addresses(parsed):
    entries, index = parsed.entries, parsed.index
    at = {p: i for i, p in enumerate(sorted(index.modules))}
    merged = merge_entry_points([dict(e, i=at[e['path']]) for e in entries], [], [])
    cart = next(e for e in merged if e['symbol'] == 'CartView.get')
    assert [cart['route']] + cart['also'] == ['/v2/cart/', '/audited/']


def test_a_route_nothing_mounts_is_kept_under_the_prefix(tmp_path):
    (tmp_path / 'views.py').write_text('class Thing:\n    def list(self): pass\n', encoding='utf-8')
    (tmp_path / 'api.py').write_text(
        'from views import Thing\nfrom lib import DefaultRouter\n'
        'api = DefaultRouter()\napi.register("things", Thing)\n', encoding='utf-8')
    entries = parse(str(tmp_path), ['api.py'], route_prefix='/v1').entries
    assert [e['label'] for e in entries] == ['/v1/things', 'GET /v1/things']


def test_two_files_that_include_each_other_end(tmp_path):
    for one, other in (('a', 'b'), ('b', 'a')):
        (tmp_path / f'{one}.py').write_text(
            f'from django.urls import include, path\ndef view(request): pass\n'
            f'urlpatterns = [path("{one}/", view), path("x/", include("{other}"))]\n',
            encoding='utf-8')
    entries = parse(str(tmp_path), ['a.py', 'b.py']).entries
    assert {e['label'] for e in entries} == {'/a/', '/x/b/'}


@pytest.mark.parametrize('pattern, route', [
    (r'^books/(?P<pk>[^/.]+)/$', 'books/<pk>/'),
    (r'^a/(?P<x>(?:b|c)+)/(\d+)/?$', 'a/<x>/<arg>/'),
    (r'v\.1/x', 'v.1/x'),
])
def test_a_regex_route_reads_like_a_route(pattern, route):
    assert django_drf.clean_regex(pattern) == route


def test_run_parsers_turns_the_declaring_file_into_an_index(parsed):
    config = {'entry_points': {'parsers': [{'name': 'django-drf', 'files': []}]}}
    index = parsed.index
    at = {p: i for i, p in enumerate(sorted(index.modules))}
    entries, _, _ = prep_extra.run_parsers(config, FIXTURE, {}, at, index)
    exported = next(e for e in entries if e['symbol'] == 'OrderViewSet.export')
    assert exported['vi'] == at['shop/base.py']


INHERITED = {
    'base.py': """
from rest_framework import viewsets

class Tenant:
    def get_queryset(self):
        return self.narrow(super().get_queryset())

    def narrow(self, rows):
        return rows

class Base(Tenant, viewsets.ModelViewSet):
    def destroy(self, request, pk=None):
        self.audit()
        return super().destroy(request, pk)

    def audit(self):
        pass
""",
    'views.py': """
from base import Base

class Books(Base):
    def narrow(self, rows):
        return rows

    def perform_update(self, serializer):
        pass

    def perform_destroy(self, book):
        pass

    def lend(self, request):
        pass
""",
    'urls.py': """
from rest_framework.routers import DefaultRouter
from views import Books
router = DefaultRouter()
router.register("books", Books)
urlpatterns = router.urls
"""}


def test_an_inherited_route_lists_what_the_project_runs_for_it(tmp_path):
    """Hooks the framework calls, overrides found from the mounted class, `super()`."""
    for name, text in INHERITED.items():
        (tmp_path / name).write_text(text, encoding='utf-8')
    entries, index, _, _ = parse(str(tmp_path), ['urls.py'])
    runs = {e['symbol']: {s for _, s in e.get('runs', [])} for e in entries}
    reading = {'Tenant.get_queryset', 'Books.narrow'}
    assert runs == {
        'Books': set(), 'Books.list': reading, 'Books.create': set(),
        'Books.retrieve': reading, 'Books.update': reading | {'Books.perform_update'},
        'Books.partial_update': reading | {'Books.perform_update'},
        'Books.destroy': reading | {'Base.destroy', 'Base.audit', 'Books.perform_destroy'}}
    config = {'entry_points': {'parsers': [{'name': 'django-drf', 'files': ['urls.py']}]}}
    at = {p: i for i, p in enumerate(sorted(index.modules))}
    merged = merge_entry_points(
        prep_extra.run_parsers(config, str(tmp_path), {}, at, index)[0], [], [])
    update = next(e for e in merged if e['symbol'] == 'Books.update')
    assert sorted(update['runs']) == [[at['base.py'], 'Tenant.get_queryset'],
                                      [at['views.py'], 'Books.narrow'],
                                      [at['views.py'], 'Books.perform_update']]


OUTSIDE = {
    'views.py': 'def plain(request): pass\ndef other(request): pass\n',
    'urls.py': '''
from django.urls import path, re_path
from django.views.generic import TemplateView
from views import other, plain
urlpatterns = [path("about/", TemplateView.as_view()), path("about/", other),
               re_path(r"^obj/(?P<pk>[0-9]+)/$", plain)]
'''}


def extraction(root, files):
    """Write the project `files` under `root` with what an extraction says of it and a config
    that asks for this parser: the arguments a script of the pipeline takes for it."""
    for name, text in files.items():
        (root / name).write_text(text, encoding='utf-8')
    given = {'es': {'results': [{'path': name, 'language': 'python', 'fileCategory': 'code',
                                 'totalLines': 9} for name in sorted(files)]},
             'im': {'importMap': {}},
             'config': {'repo': 'demo', 'categories': [{'id': 'app', 'label': 'App'}],
                        'rules': [], 'fallback_category': 'app', 'entry_points': {
                            'parsers': [{'name': 'django-drf', 'files': ['urls.py']}]}}}
    for name, value in given.items():
        (root / f'{name}.json').write_text(json.dumps(value), encoding='utf-8')
    return ['--es', str(root / 'es.json'), '--imports', str(root / 'im.json'),
            '--config', str(root / 'config.json'), '--repo', str(root)]


def step(root, script, out, *args):
    """What one script of the pipeline says on stderr; it has to end well."""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    done = subprocess.run([sys.executable, os.path.join(here, 'pipeline', script), *args,
                           '--out', str(root / out)],
                          capture_output=True, text=True, encoding='utf-8')
    assert done.returncode == 0, done.stderr
    return done.stderr


def test_a_route_answered_outside_the_project_reaches_the_page_in_its_place(tmp_path, capsys):
    """Through the scripts of the pipeline: the framework's view keeps the place Django
    gives it, ahead of the view of the project it hides, and a pattern travels with its
    route."""
    common = extraction(tmp_path, OUTSIDE)
    (tmp_path / 'page.html').write_text(inject.PLACEHOLDER, encoding='utf-8')
    step(tmp_path, 'prep_data.py', 'data.json', *common)
    said = step(tmp_path, 'prep_extra.py', 'extra.json', *common)
    assert '1 routes never answer, because an earlier pattern takes their address: ' \
           '/about/ (other)' in said
    step(tmp_path, 'inject.py', 'map.html', '--data', str(tmp_path / 'data.json'), '--extra',
         str(tmp_path / 'extra.json'), '--template', str(tmp_path / 'page.html'))
    page = json.loads((tmp_path / 'map.html').read_text(encoding='utf-8'))
    assert page['outside_routes'] == [[0, '/about/', []]]
    assert [(e['symbol'], e['routes']) for e in page['entry_points']] == [
        ('plain', [[2, '/obj/<pk>/', [], 'obj/(?:[0-9]+)/']])]


NESTED = {
    'views.py': '''
from rest_framework import viewsets
from rest_framework.response import Response

class Parents(viewsets.ViewSet):
    def list(self, request): return Response()
    def retrieve(self, request, pk=None): return Response()

class Children(viewsets.ViewSet):
    def list(self, request, parent_pk=None): return Response()
    def retrieve(self, request, pk=None, parent_pk=None): return Response()
''',
    'urls.py': '''
from django.urls import include, path
from rest_framework.routers import SimpleRouter
from rest_framework_nested.routers import NestedSimpleRouter
from rest_framework_nested.routers import NestedSimpleRouter as Under
from views import Children, Parents

class Own(NestedSimpleRouter):
    pass

router = SimpleRouter()
router.register("parents", Parents, basename="parent")
SAID = {"parent_router": router, "parent_prefix": "parents", "lookup": "parent"}
nested = %s
nested.register("children", Children, basename="child")
urlpatterns = [path("api/", include(router.urls)), path("api/", include(nested.urls))]
'''}


@pytest.mark.parametrize('made, shown', [
    ('NestedSimpleRouter(router, "parents", lookup="parent")', True),
    ('NestedSimpleRouter(parent_router=router, parent_prefix="parents", lookup="parent")', True),
    ('Under(router, "parents", lookup="parent")', True),
    ('Own(router, "parents", lookup="parent")', True),
    ('NestedSimpleRouter(**SAID)', False),
])
def test_a_nested_router_under_a_mount_keeps_its_routes_through_a_strict_build(tmp_path, made,
                                                                               shown):
    """The routes of a router nested in another hang off the parent's registration, under
    the mount of the include and in the order Django tries them, whatever the constructor
    is called in the module and however it is given its arguments: Django serves
    `/api/parents/1/children/` for each of these and answers 404 at `/api/children/`. None
    is a drop, so `--strict` lets the build go on. The patterns are the library's own: each
    of these routes says that it does not know what it takes beyond the mount, and where the
    source does not show the parent's registration (`shown`) its address is not the one of
    a router mounted alone."""
    files = dict(NESTED, **{'urls.py': NESTED['urls.py'] % made})
    step(tmp_path, 'prep_extra.py', 'extra.json', *extraction(tmp_path, files), '--strict')
    extra = json.loads((tmp_path / 'extra.json').read_text(encoding='utf-8'))
    assert 'outside_routes' not in extra
    routes = sorted((route, e['symbol']) for e in extra['entry_points']
                    if '.' in e['symbol'] for route in e['routes'])
    assert [(symbol, route[1:]) for route, symbol in routes[:2]] == [
        ('Parents.list', ['/api/parents', ['GET'], 'api/parents/']),
        ('Parents.retrieve', ['/api/parents/<pk>', ['GET'], 'api/parents/(?:[^/.]+)/'])]
    nested = [(symbol, route[1], route[3:]) for route, symbol in routes[2:]]
    assert [(symbol, rest) for symbol, _, rest in nested] == [
        ('Children.list', ['', 'api/']), ('Children.retrieve', ['', 'api/'])]
    if shown:
        assert [address for _, address, _ in nested] == [
            '/api/parents/<parent_pk>/children', '/api/parents/<parent_pk>/children/<pk>']
    else:
        assert not {address for _, address, _ in nested} & {
            '/api/children', '/api/children/<pk>'}


def test_each_parser_numbers_its_outside_routes_after_the_ones_before(tmp_path):
    for name, text in OUTSIDE.items():
        (tmp_path / name).write_text(text, encoding='utf-8')
    index = index_of(str(tmp_path))
    at = {p: i for i, p in enumerate(sorted(index.modules))}
    parser = {'name': 'django-drf', 'files': ['urls.py']}
    entries, outside, _ = prep_extra.run_parsers(
        {'entry_points': {'parsers': [parser, parser]}}, str(tmp_path), {}, at, index)
    assert [r[:2] for r in outside] == [[0, '/about/'], [3, '/about/']]
    assert [r[0] for e in entries for r in e['routes']] == [2, 5]


# Patterns a project may write, and texts to try them on: digits and spaces of other
# scripts, line breaks, what the syntax of a pattern is made of.
PATTERNS = [
    r'^obj/(?P<pk>\d+)/$', r'^(?:en|pt)/books/$', r'^v[0-9]+/books/(?P<pk>\d+)/$',
    r'^(?:old/)?loans/$', r'^a/(?P<x>(?:b|c)+)/(\d+)/?$', r'v\.1/x$',
    r'^x/(?P<y>[0-9]{4})/(?P<m>[0-9]{1,2})/$', r'(?a)^(?P<s>[\w-]+)/$', r'(?a)^\d+\s\S\W$',
    r'^.+/$', r'(?s)^.+$', r'^a.b$', r'^[^/.]+\.[a-z0-9]+/?$', r'^\s+$', r'^\S+$', r'^\D+$',
    r'^[^\d]+$', r'^[\s\S]$', r'^a$|^b/$', r'^(?=ab)a.$', r'^(?!ab)..$', r'^a\Z', r'^a$',
    r'^(a|ab)(c|bcd)$', r'^a{2,3}?a$', r'^\-\_\/\:x$', r'^[\]\-^a|&~]+$', '^\u00e9/\u00fc$',
    r'^\N{DIGIT ONE}$', '(?x)^ a b # c\n$', r'^\x41\u00e9\101$', r'^[a-f\d]+$', r'^[!-~]+$',
    r'^[\x00-\x1f]$', r'^\$a\$$', r'^a\$', r'^$', r'^(?:)$', r'^[.]$', r'^\.$',
    r'^[$?*+(){}]+$', r'^(?P<a>x)?y$', r'^(?:a|b|)c$', r'^[^a-c\s]$',
]
# Patterns with no text that means the same to both: `rewrite` has to say so.
NOT_PORTABLE = [r'^(?P<slug>[\w-]+)/$', r'^\w+$', r'(?i)^books/$', r'^a\b$', r'^(?<=a)b$',
                r'^(a)\1$', r'^a*+$', r'(?m)^a$', r'^(?>a)b$', '^\U0001F600$', r'^[\d\D\W]$',
                r'^(', r'^(?P<a>x)(?(a)y|z)$', r'^a/|b/$']
TEXTS = ['', 'a', 'b', 'ab', 'aa', 'aaa', 'aaaa', 'abc', 'abcd', 'obj/42/', 'obj/\u0664\u0662/',
         'obj/x/', 'obj/42', 'en/books/', 'fr/books/', 'v12/books/7/', 'loans/', 'old/loans/',
         'a/bcb/12/', 'a/bcb/12', 'v.1/x', 'vx1/x', 'x/2024/12/', 'x/24/1/', 'books/',
         'slug-1_x/', 'caf\u00e9/', 'a b', 'a\nb', 'a\n', '\n', ' ', '\u2003', '\u00a0', '\x1c',
         '7', '\uff17', 'x', '\u00e9/\u00fc', '1', 'A\u00e9A', '-_/:x', ']-^a|&~', 'a$', '$a$',
         'ab.', 'a.b', 'a\u2028b', 'a\rb', 'x.json', 'x.json/', '.', '$?*+(){}', '\x01', 'x/',
         '/', 'xy', 'y', 'a/', 'b/', 'c', 'ac', 'd', '\u0085', '9 x!', '12 . ']


def rewritten():
    """[(pattern, its portable text, the TEXTS it takes whole)]."""
    out = []
    for pattern in PATTERNS:
        piece = portable.rewrite(pattern, whole=True)
        assert piece is not None, pattern
        out.append((pattern, piece.text if piece.anchored else '[\\s\\S]*?' + piece.text,
                    [bool(re.fullmatch(pattern, text)) for text in TEXTS]))
    return out


def test_a_rewritten_pattern_takes_in_python_what_the_pattern_takes():
    for pattern, text, takes in rewritten():
        assert [bool(re.fullmatch(text, t)) for t in TEXTS] == takes, (pattern, text)


def taken_otherwise_in_javascript(rows):
    """[name, pattern, flags, text] wherever a JavaScript RegExp, built with no flag or with
    `u`, the two ways a page may build it, takes a text and Python does not, or the reverse.
    `rows` are (name, pattern, texts, whether Python takes each)."""
    return viewer_node.node('const rows = %s, bad = [];' % json.dumps(rows) + '''
for (const [name, text, texts, takes] of rows) for (const flags of ['', 'u']) {
  const rx = new RegExp('^(?:' + text + ')$', flags);
  texts.forEach((t, n) => { if (rx.test(t) !== takes[n]) bad.push([name, text, flags, t]); });
}
console.log(JSON.stringify(bad));
''')


def test_a_rewritten_pattern_takes_in_javascript_what_the_pattern_takes():
    assert taken_otherwise_in_javascript(
        [(pattern, text, TEXTS, takes) for pattern, text, takes in rewritten()]) == []


@pytest.mark.parametrize('pattern', NOT_PORTABLE)
def test_a_pattern_the_two_languages_read_differently_is_not_rewritten(pattern):
    assert portable.rewrite(pattern, whole=True) is None


def test_the_digits_and_spaces_listed_are_the_ones_python_means():
    digits = {start + n for start in portable.DIGIT_RUNS for n in range(10)}
    spaces = {code for first, last in portable.SPACE_RUNS for code in range(first, last + 1)}
    assert digits == {code for code in range(0x10000) if re.fullmatch(r'\d', chr(code))}
    assert spaces == {code for code in range(0x10000) if re.fullmatch(r'\s', chr(code))}


def test_a_prefix_is_matched_once_like_django_matches_it():
    """Django takes a prefix, then tries what is under it on the rest, and never comes back
    for another way to match the prefix."""
    prefix = portable.rewrite(r'^(?:a|ab)', whole=False)
    assert not prefix.settled
    text = portable.once(prefix.text, 1) + 'c'
    assert re.fullmatch(text, 'ac') and not re.fullmatch(text, 'abc')
    assert re.fullmatch(prefix.text + 'c', 'abc')           # what a plain join would take
    assert portable.rewrite(r'^[0-9]+/', whole=False).settled


# Odd but valid Python to put where a url module has an expression or a statement.
ODD_EXPRESSIONS = [
    'x', 'None', '0', '-1', '"s"', 'f"{x}/"', 'x.y', 'x.y.z', 'x()', 'x.y()', 'x()()', 'x[0]',
    'x[1:]', 'lambda r: None', '[]', '()', '{}', '[x]', '(x, "a")', '[*x]', 'x + y', 'x % y',
    'x if y else z', '[p for p in x]', '[p for p in x if p]', '[p for a in x for p in a]',
    'not x', 'x or y', 'x.urls', 'x().urls', 'self.x', 'super().get_urls()',
    'super(X, self).get_urls()', 'X.get_urls(self)', 'self.get_urls()', 'path("a/", x)',
    'path()', 'path(x)', 'path(*x)', 'path(route="a/", view=x)', 're_path(r"^(a", x)',
    're_path("[", x)', 'include()', 'include(x)', 'include("x")', 'include((x,))',
    'include((x, y, z))', 'include([])', 'include("")', 'include(".")', 'views', 'action()',
    '"a" + "b"', 'b"x"', '...', '(x := 1)', '{"a": x}', '{**x}', 'x.register', 'router.urls',
    'router.registry', 'type("X", (), {})', 'int', 'DefaultRouter(*x, **y)', 'urlpatterns',
    'urlpatterns[0]', 'urlpatterns + urlpatterns', '[urlpatterns]', '10 ** 100', '-x',
    '"%s" % x', 'x @ y', 'await_ready', 'include(urlpatterns)', 'include(router.urls)']
ODD_STATEMENTS = [
    'urlpatterns.insert(x, y)', 'urlpatterns.insert()', 'urlpatterns.pop(x)',
    'urlpatterns.pop(0, 1)', 'del urlpatterns[x]', 'del urlpatterns', 'urlpatterns[x] = y',
    'urlpatterns[::2] = []', 'urlpatterns[1:x] = y', 'urlpatterns += x', 'urlpatterns *= 2',
    'urlpatterns: list', 'urlpatterns: list = x', 'urlpatterns = urlpatterns',
    'urlpatterns.append()', 'urlpatterns.extend(x, y)', 'urlpatterns.sort()',
    'urlpatterns.remove(x)', 'for a in x: urlpatterns.append(a)',
    'for a, b in [(1, 2), 3]: urlpatterns.append(a)', 'for a.b in [1]: pass',
    'for a in [1]:\n  for b in a: urlpatterns.append(b)', 'while x: urlpatterns.append(y)',
    'with x: urlpatterns = []', 'try:\n  urlpatterns = x\nexcept E:\n  urlpatterns = y',
    'if x: urlpatterns.clear()', 'router.register()', 'router.register(x)',
    'router.register(*x)', 'router.registry.extend(x)', 'router = x', 'router, other = x',
    'urlpatterns, x = [], 1', 'register_converter(x, y)', 'ROOT_URLCONF = x',
    'from x import *', 'from . import urls', 'urlpatterns = [path("u/", include(urlpatterns))]',
    'class R(SimpleRouter):\n  get_urls = x\nurlpatterns += R().urls',
    'class Q(x.y, *z):\n  def get_urls(self): return [*self.get_urls()]\nurlpatterns = Q().urls',
    'class P(SimpleRouter):\n  def get_urls(self):\n    if x: return []\n'
    '    return super().get_urls()\nurlpatterns += P().urls',
    'class O(SimpleRouter):\n  def get_urls(self): return [o.registry]\no = O()\n'
    'urlpatterns = o.urls', 'def made(): return made()\nurlpatterns += made()']


def bent(tree, random):
    """A url module with a few of its expressions and statements swapped for odd ones."""
    tree = copy.deepcopy(tree)
    spots = [(parent, field, at) for parent in ast.walk(tree)
             if not isinstance(parent, (ast.JoinedStr, ast.FormattedValue))
             for field, value in ast.iter_fields(parent)
             for at, child in (enumerate(value) if isinstance(value, list) else [(None, value)])
             if isinstance(child, ast.expr) and not isinstance(child, ast.Starred)]
    for _ in range(random.randint(1, 3)):
        parent, field, at = random.choice(spots)
        new = ast.parse(random.choice(ODD_EXPRESSIONS)).body[0].value
        if at is None:
            setattr(parent, field, new)
        else:
            getattr(parent, field)[at] = new
    for _ in range(random.randint(0, 2)):
        at = random.randint(0, len(tree.body))
        tree.body[at:at] = ast.parse(random.choice(ODD_STATEMENTS)).body
    return ast.unparse(ast.fix_missing_locations(tree))


def test_no_url_module_stops_the_build(tmp_path):
    """Whatever a url module or its views hold, the parser ends, loses at most what it could
    not read and says so: it never raises, and its own safety net is never what catches the
    source."""
    root = tmp_path / 'project'
    shutil.copytree(FIXTURE, root)
    sources = {name: ast.parse((root / name).read_text(encoding='utf-8'))
               for name in ('project/urls.py', 'shop/urls.py', 'shop/api.py', 'shop/views.py')}
    random = Random(7)
    made = 0
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', SyntaxWarning)
        for _ in range(400):
            name = random.choice(sorted(sources))
            try:
                text = bent(sources[name], random)
                compile(text, name, 'exec')
            except (SyntaxError, ValueError, TypeError):   # the swap gave no valid module
                continue
            (root / name).write_text(text, encoding='utf-8')
            said = io.StringIO()
            with contextlib.redirect_stderr(said):
                parse(str(root), ['project/urls.py'])
            assert django_drf.FAILED not in said.getvalue(), text
            (root / name).write_text(ast.unparse(sources[name]), encoding='utf-8')
            made += 1
    assert made > 300
