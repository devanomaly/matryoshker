"""test_django_urls.py — the django-drf parser against Django's own answer.

DJANGO is what the url resolver of Django itself lists for tests/fixtures/django-urls
(Django 5 with the REST framework installed, `http_method_names` applied, the format
suffix routes and trailing slashes left out). The parser never imports the project, so
the suite needs neither installed: it has to reach the same table from the source alone.

Reference: docs/data-contract.md, section 6.4.
"""
import os

import pytest

from pipeline import prep_extra
from pipeline.entry_points import django_drf, merge_entry_points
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


def parse(root, files, **options):
    index = index_of(root)
    classes = {c: p for p, m in index.modules.items() for c in m.classes}
    return django_drf.parse([os.path.join(root, *f.split('/')) for f in files], classes,
                            options, index=index, repo_root=root), index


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
    found = table(parsed[0])
    assert DJANGO - found == set(), 'routes Django serves and the parser missed'
    assert found - DJANGO == set(), 'routes the parser made up'


HOMES = {'ArchiveViewSet': 'shop/views.py'}


def test_every_entry_is_in_the_file_that_has_it_and_only_once(parsed):
    entries, index = parsed
    for entry in entries:
        name = entry['symbol'].split('.')[0]
        module = index.modules[entry['path']]
        assert name in module.classes or name in module.functions, entry
    served = [(e['path'], e['symbol'], route.rstrip('/'), verb)
              for e in entries for _, route, verbs in e['routes'] for verb in verbs or ['']]
    assert len(served) == len(set(served))
    places = [at for e in entries for at, _, _ in e['routes']]
    assert places == sorted(places) and len(places) == len(set(places))


def test_no_files_means_the_whole_url_configuration(parsed):
    assert table(parse(FIXTURE, [])[0]) == table(parsed[0])


def test_a_listed_app_keeps_only_its_routes_at_their_real_mounts():
    routes = {route for route, _, _ in table(parse(FIXTURE, ['shop/urls.py'])[0])}
    assert routes == {'/shop/stock/<int:pk>', '/legacy/stock/<int:pk>', '/shop/picks',
                      '/legacy/picks'}


def test_the_mount_django_knows_beats_route_prefix(capsys):
    entries, _ = parse(FIXTURE, ['project/urls.py'], route_prefix='/api')
    assert table(entries) == DJANGO
    assert not [e for e in entries if e['label'].startswith('/api/api')]
    assert 'route_prefix "/api" not applied' in capsys.readouterr().err


def test_a_route_into_a_dependency_is_reported_and_is_not_a_drop(capsys):
    from pipeline import entry_points
    entry_points.reset_parser_drops()
    parse(FIXTURE, ['project/urls.py'])
    assert entry_points.parser_drops() == 0
    assert 'lead outside the extraction: /schema/' in capsys.readouterr().err


def test_an_inherited_route_says_where_it_is_declared(parsed):
    by_label = {e['label']: e for e in parsed[0]}
    exported = by_label['GET /api/orders/export/<kind>']
    assert (exported['symbol'], exported['path']) == ('OrderViewSet.export', 'shop/views.py')
    assert (exported['via'], exported['via_path']) == ('ExportMixin.export', 'shop/base.py')
    assert by_label['GET /api/things']['via'] == 'ReadOnlyModelViewSet'
    assert 'via' not in by_label['POST /api/orders']


def test_a_view_mounted_twice_is_one_entry_with_both_addresses(parsed):
    entries, index = parsed
    at = {p: i for i, p in enumerate(sorted(index.modules))}
    merged = merge_entry_points([dict(e, i=at[e['path']]) for e in entries], [], [])
    cart = next(e for e in merged if e['symbol'] == 'CartView.get')
    assert [cart['route']] + cart['also'] == ['/v2/cart/', '/audited/']


def test_a_route_nothing_mounts_is_kept_under_the_prefix(tmp_path):
    (tmp_path / 'views.py').write_text('class Thing:\n    def list(self): pass\n', encoding='utf-8')
    (tmp_path / 'api.py').write_text(
        'from views import Thing\nfrom lib import DefaultRouter\n'
        'api = DefaultRouter()\napi.register("things", Thing)\n', encoding='utf-8')
    entries, _ = parse(str(tmp_path), ['api.py'], route_prefix='/v1')
    assert [e['label'] for e in entries] == ['/v1/things', 'GET /v1/things']


def test_two_files_that_include_each_other_end(tmp_path):
    for one, other in (('a', 'b'), ('b', 'a')):
        (tmp_path / f'{one}.py').write_text(
            f'from django.urls import include, path\ndef view(request): pass\n'
            f'urlpatterns = [path("{one}/", view), path("x/", include("{other}"))]\n',
            encoding='utf-8')
    entries, _ = parse(str(tmp_path), ['a.py', 'b.py'])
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
    index = parsed[1]
    at = {p: i for i, p in enumerate(sorted(index.modules))}
    entries = prep_extra.run_parsers(config, FIXTURE, {}, at, index)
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
    entries, index = parse(str(tmp_path), ['urls.py'])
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
        prep_extra.run_parsers(config, str(tmp_path), {}, at, index), [], [])
    update = next(e for e in merged if e['symbol'] == 'Books.update')
    assert sorted(update['runs']) == [[at['base.py'], 'Tenant.get_queryset'],
                                      [at['views.py'], 'Books.narrow'],
                                      [at['views.py'], 'Books.perform_update']]
