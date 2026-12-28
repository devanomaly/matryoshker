"""test_truth_django.py — the django-drf parser against the installed Django and REST framework.

The parser reads sources and never imports a project. Here each small project is also
loaded for real, in a process of its own, and asked which method answers a request; the
entry points have to say the same, a 404 included. A second test runs requests and records
the methods of the project each one executes, to compare with `runs`. A third compares the
table of framework classes with the sources of the framework.

Needs requirements-test.txt; skipped without it. Reference: docs/data-contract.md, 6.4.
"""
import ast
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip('django')
pytest.importorskip('rest_framework')

from pipeline.entry_points import django_drf, reset_parser_drops  # noqa: E402
from test_django_urls import parse  # noqa: E402

SETTINGS = ('SECRET_KEY = "x"\nROOT_URLCONF = "urls"\nALLOWED_HOSTS = ["*"]\n'
            'INSTALLED_APPS = ["django.contrib.contenttypes", "django.contrib.auth", '
            '"rest_framework"]\n')

ASK = '''
import json, os, sys
sys.path.insert(0, os.getcwd())
sys.dont_write_bytecode = True
os.environ["DJANGO_SETTINGS_MODULE"] = "settings"
import django
django.setup()
from django.urls import Resolver404, resolve
out = []
for verb, address in json.loads(sys.argv[1]):
    try:
        view = resolve(address).func
    except Resolver404:
        out.append(None)
        continue
    name, cls = verb.lower(), getattr(view, "cls", None) or getattr(view, "view_class", None)
    actions = getattr(view, "actions", None)
    if actions is not None:
        served = name in actions and name in cls.http_method_names
        out.append(f"{cls.__name__}.{actions[name]}" if served else "405")
    elif cls is not None and cls.__qualname__ != "WrappedAPIView":
        served = name in cls.http_method_names and hasattr(cls, name)
        out.append(f"{cls.__name__}.{name}" if served else "405")
    else:
        allowed = [m.lower() for m in getattr(cls, "http_method_names", [name])]
        out.append((cls or view).__name__ if name in allowed else "405")
print(json.dumps(out))
'''

RUN = '''
import json, os, sys
sys.path.insert(0, os.getcwd())
sys.dont_write_bytecode = True
os.environ["DJANGO_SETTINGS_MODULE"] = "settings"
import django
django.setup()
from django.test import RequestFactory
from django.urls import resolve
here, out = os.getcwd(), []
for verb, address in json.loads(sys.argv[1]):
    ran = []
    def watch(frame, event, _arg):
        code = frame.f_code
        if event == "call" and code.co_filename.startswith(here) and "self" in frame.f_locals:
            ran.append(code.co_name)
    match = resolve(address)
    request = getattr(RequestFactory(), verb.lower())(address)
    sys.setprofile(watch)
    try:
        response = match.func(request, *match.args, **match.kwargs)
    finally:
        sys.setprofile(None)
    out.append([response.status_code, sorted(set(ran))])
print(json.dumps(out))
'''


def ask(root, script, probes):
    done = subprocess.run([sys.executable, '-c', script, json.dumps(probes)], cwd=root,
                          capture_output=True, text=True, encoding='utf-8')
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def write(root, files):
    for name, text in dict({'settings.py': SETTINGS}, **files).items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')


def matcher(route):
    """The addresses a route of the map stands for, as a regular expression."""
    parts = []
    for text, slot in re.findall(r'([^<]+)|<([^>]*)>', route.strip('/')):
        kind = slot.split(':')[0] if ':' in slot else ''
        parts.append(text if text else {'int': r'\\d+', 'path': '.+'}.get(kind, '[^/]+')
                     .replace('\\\\', '\\') if re.fullmatch(r'[\w:]+', slot) else slot)
    return re.compile('/' + ''.join(parts) + '/?')


def answer(entries, verb, address):
    """What the map says of a request: the first route that matches, and its method."""
    routes = sorted((order, route, verbs, entry['symbol']) for entry in entries
                    for order, route, verbs in entry['routes'])
    detailed = {symbol.split('.')[0] for _, _, _, symbol in routes if '.' in symbol}
    routes = [r for r in routes if r[3] not in detailed]
    first = next((r[1] for r in routes if matcher(r[1]).fullmatch(address)), None)
    if first is None:
        return None
    return next((r[3] for r in routes if r[1] == first and (not r[2] or verb in r[2])), '405')


VIEWS = '''
from http import HTTPMethod
from rest_framework import viewsets
from rest_framework.decorators import action, action as expose, api_view
from rest_framework.response import Response
from rest_framework.views import APIView
METHODS = ["post"]

class Books(viewsets.ViewSet):
    def list(self, request): return Response()
    def retrieve(self, request, pk=None): return Response()
    @expose(detail=False)
    def renamed(self, request): return Response()
    @action(detail=True, methods=METHODS)
    def constant(self, request, pk=None): return Response()
    @action(detail=False, methods=[HTTPMethod.PUT, "delete"])
    def both(self, request): return Response()

class Lists(viewsets.ViewSet):
    def list(self, request): return Response()

class Loans(viewsets.ModelViewSet):
    http_method_names = METHODS + ["get"]

class First(APIView):
    def get(self, request): return Response()

class Second(APIView):
    def get(self, request): return Response()
    def post(self, request): return Response()

@api_view(METHODS)
def push(request): return Response()

def plain(request): return Response()
'''
if sys.version_info < (3, 11):      # HTTPMethod is newer than that
    VIEWS = VIEWS.replace('from http import HTTPMethod\n', '').replace('HTTPMethod.PUT', '"put"')
ROUTER = 'from rest_framework.routers import DefaultRouter, SimpleRouter\nimport views\n'
PATHS = 'from django.urls import include, path, re_path\nimport views\n'

PROJECTS = {
    'an aliased decorator and methods in a constant': ({'urls.py': ROUTER + '''
router = SimpleRouter()
router.register("books", views.Books, basename="b")
router.register("loans", views.Loans, basename="l")
urlpatterns = router.urls
'''}, [('GET', '/books/'), ('GET', '/books/renamed/'), ('POST', '/books/renamed/'),
       ('GET', '/books/7/'), ('POST', '/books/7/constant/'), ('GET', '/books/7/constant/'),
       ('PUT', '/books/both/'), ('DELETE', '/books/both/'), ('GET', '/books/both/'),
       ('POST', '/loans/'), ('PUT', '/loans/3/'), ('GET', '/loans/3/')]),
    'a router that lists its own urls': ({'urls.py': ROUTER + PATHS + '''
class Own(SimpleRouter):
    def get_urls(self):
        return [path("only/", views.plain)]
router = Own()
router.register("books", views.Books, basename="b")
urlpatterns = router.urls
'''}, [('GET', '/only/'), ('GET', '/books/'), ('GET', '/books/7/')]),
    'a router that adds to the standard urls': ({'urls.py': ROUTER + PATHS + '''
class Own(DefaultRouter):
    def get_urls(self):
        """Ours after the standard ones."""
        urls = super().get_urls()
        urls += [path("only/", views.plain)]
        return urls
router = Own()
router.register("books", views.Books, basename="b")
urlpatterns = [path("api/", include(router.urls))]
'''}, [('GET', '/api/only/'), ('GET', '/api/books/'), ('GET', '/api/books/7/')]),
    'a regular expression that demands a language': ({'urls.py': PATHS + r'''
urlpatterns = [
    re_path(r"^(?:en|pt)/books/$", views.First.as_view()),
    re_path(r"^v[0-9]+/books/(?P<pk>\d+)/$", views.plain),
    re_path(r"^(?:old/)?loans/$", views.push),
]
'''}, [('GET', '/en/books/'), ('GET', '/pt/books/'), ('GET', '/books/'), ('GET', '/fr/books/'),
       ('GET', '/v2/books/7/'), ('GET', '/books/7/'), ('POST', '/loans/'), ('GET', '/loans/')]),
    'two views at one address': ({'urls.py': PATHS + '''
urlpatterns = [path("x/", views.First.as_view()), path("x/", views.Second.as_view()),
               path("y/<int:one>/", views.First.as_view()),
               path("y/<int:two>/", views.Second.as_view()),
               path("z/<slug:one>/", views.First.as_view()), path("z/new/", views.plain)]
'''}, [('GET', '/x/'), ('POST', '/x/'), ('GET', '/y/1/'), ('POST', '/y/1/'), ('GET', '/z/old/'),
       ('GET', '/z/new/'), ('POST', '/z/new/')]),
    'a word an earlier pattern already takes': ({'urls.py': ROUTER + '''
router = SimpleRouter()
router.register("books", views.Books, basename="b")
router.register("books/archive", views.Lists, basename="a")
router.register("lists", views.Lists, basename="c")
router.register("lists/archive", views.Lists, basename="d")
urlpatterns = router.urls
'''}, [('GET', '/books/archive/'), ('GET', '/lists/archive/'), ('GET', '/lists/other/')]),
    'a list nothing mounts': ({'urls.py': PATHS + '''
draft = [path("draft/", views.plain)]
used = [path("used/", views.plain)]
urlpatterns = [path("a/", include(used))]
'''}, [('GET', '/draft/'), ('GET', '/a/draft/'), ('GET', '/a/used/'), ('GET', '/used/')]),
    'a list assigned again and put in front': ({'urls.py': PATHS + '''
urlpatterns = [path("gone/", views.plain), path("x/", views.push)]
urlpatterns = [path("x/", views.First.as_view())]
urlpatterns = [path("w/", views.First.as_view())] + urlpatterns
urlpatterns.insert(0, path("w/", views.Second.as_view()))
urlpatterns += [path("x/", views.Second.as_view())]
'''}, [('GET', '/gone/'), ('GET', '/x/'), ('POST', '/x/'), ('GET', '/w/'), ('POST', '/w/')]),
    'path and include under other names': ({'urls.py': '''
from django.urls import include as mount, path as at
import views
urlpatterns = [at("a/", mount([at("b/", views.plain)]))]
'''}, [('GET', '/a/b/'), ('GET', '/b/')]),
    'a framework view with the name of a project class': ({'urls.py': '''
from django.urls import path
from django.views.generic import TemplateView
urlpatterns = [path("about/", TemplateView.as_view(template_name="a.html"))]
''', 'widgets.py': 'class TemplateView:\n    def post(self, request): pass\n'}, []),
}


@pytest.mark.parametrize('name', PROJECTS)
def test_the_map_answers_what_django_answers(name, tmp_path):
    files, probes = PROJECTS[name]
    write(tmp_path, dict({'views.py': VIEWS}, **files))
    entries, _ = parse(str(tmp_path), ['urls.py'])
    truth = ask(tmp_path, ASK, probes)
    assert [(p, answer(entries, *p)) for p in probes] == list(zip(probes, truth))
    if not probes:          # everything mounted is the framework's own
        assert entries == []


@pytest.mark.parametrize('name', [n for n in PROJECTS if PROJECTS[n][1]])
def test_the_map_has_no_route_django_refuses(name, tmp_path):
    """The other direction: an address made up from each route resolves to its method."""
    files, _ = PROJECTS[name]
    write(tmp_path, dict({'views.py': VIEWS}, **files))
    entries, _ = parse(str(tmp_path), ['urls.py'])
    made, said = [], []
    detailed = {e['symbol'].split('.')[0] for e in entries if '.' in e['symbol']}
    for entry in entries:
        if entry['symbol'] in detailed:         # the class itself; its methods follow
            continue
        for _, route, verbs in entry['routes']:
            address = re.sub(r'\((\w+)\|[^)]*\)', r'\1', route).rstrip('/') + '/'
            address = re.sub(r'<[^>]*>', '7', address)
            for verb in verbs or ['GET']:
                made.append((verb, address))
                said.append(entry['symbol'])
    assert made and ask(tmp_path, ASK, made) == said


HOOKS = {'views.py': '''
from django.http import HttpResponse
from django.views.generic import RedirectView, TemplateView
from rest_framework.generics import ListAPIView, RetrieveAPIView
from rest_framework.response import Response

class Listing(ListAPIView):
    permission_classes = []
    def list(self, request, *args, **kwargs):
        cb = self.erase
        return Response([])
    def get_object(self): raise AssertionError
    def get_queryset(self): raise AssertionError
    def erase(self): raise AssertionError

class Single(RetrieveAPIView):
    permission_classes = []
    def get_object(self): return self.found
    @property
    def found(self): return None
    def get_queryset(self): raise AssertionError
    def get_serializer(self, *args): return self.wrap()
    def wrap(self): return type("S", (), {"data": {}})
    def list(self, request): raise AssertionError

class Away(RedirectView):
    def get_redirect_url(self): return "/"
    def get_context_data(self): raise AssertionError

class Page(TemplateView):
    def get_context_data(self, **kwargs): return super().get_context_data(**kwargs)
    def render_to_response(self, context): return HttpResponse()
    def get_template_names(self): raise AssertionError
''', 'urls.py': PATHS + '''
urlpatterns = [path("list/", views.Listing.as_view()), path("one/", views.Single.as_view()),
               path("away/", views.Away.as_view()), path("page/", views.Page.as_view())]
'''}


def test_a_route_runs_the_methods_a_request_executes(tmp_path):
    write(tmp_path, HOOKS)
    entries, _ = parse(str(tmp_path), ['urls.py'])
    gets = [(e, r[1]) for e in entries for r in e['routes'] if 'GET' in r[2]]
    assert len(gets) == 4
    ran = ask(tmp_path, RUN, [('GET', route) for _, route in gets])
    for (entry, _), (status, methods) in zip(gets, ran):
        assert status in (200, 301, 302)
        assert sorted(s.split('.')[1] for _, s in entry['runs']) == methods, entry['symbol']


def test_the_framework_table_matches_the_framework():
    import django
    import rest_framework
    rest, views = Path(rest_framework.__file__).parent, Path(django.__file__).parent / 'views/generic'
    seen = set()
    for source in [rest / f'{m}.py' for m in ('mixins', 'generics', 'viewsets')] + [
            views / f'{m}.py' for m in ('base', 'detail', 'edit', 'list')]:
        for node in ast.parse(source.read_text(encoding='utf-8')).body:
            if not isinstance(node, ast.ClassDef) or node.name not in django_drf.FRAMEWORK:
                continue
            seen.add(node.name)
            bases, methods = django_drf.FRAMEWORK[node.name]
            named = [ast.unparse(b).split('.')[-1] for b in node.bases]
            assert tuple(b for b in named if b in django_drf.FRAMEWORK) == bases, node.name
            known = {m for _, table in django_drf.FRAMEWORK.values() for m in table}
            real = {f.name: calls_on_self(f) for f in node.body if isinstance(f, ast.FunctionDef)}
            assert set(real) & known <= set(methods), node.name
            for method, calls in methods.items():
                listed = {c for c in calls if c != 'check_object_permissions'}
                assert listed == {c for c in real[method] if c.split('.')[-1] in known}, \
                    f'{node.name}.{method}'
    assert seen == set(django_drf.FRAMEWORK)


def calls_on_self(function):
    out = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            value = node.func.value
            if getattr(value, 'id', '') == 'self':
                out.add(node.func.attr)
            elif isinstance(value, ast.Call) and getattr(value.func, 'id', '') == 'super':
                out.add(f'super.{node.func.attr}')
    return out


def test_what_is_left_out_is_said(tmp_path, capsys):
    reset_parser_drops()
    write(tmp_path, {'views.py': VIEWS, 'urls.py': ROUTER + PATHS + '''
def verbs(): return ["post"]
class Odd(SimpleRouter):
    routes = []
odd = Odd()
odd.register("odd", views.Books, basename="o")
draft = [path("draft/", views.plain)]
urlpatterns = odd.urls + [path("x/", views.First.as_view()), path("x/", views.plain)]
'''})
    entries, _ = parse(str(tmp_path), ['urls.py'])
    assert [e['label'] for e in entries] == ['/x/', 'GET /x/']
    said = capsys.readouterr().err
    assert 'Odd redefines routes' in said
    assert '1 routes are declared and mounted nowhere, so they are not on the map: draft/' in said
    assert '1 routes never answer, because an earlier pattern takes their address: /x/ (plain)' \
        in said


def test_a_registry_that_is_no_router_is_left_alone(tmp_path):
    write(tmp_path, {'views.py': VIEWS, 'urls.py': PATHS + 'urlpatterns = []\n',
                     'plugins.py': 'registry = []\nregistry.extend([1])\nregistry.register(2)\n'})
    assert parse(str(tmp_path), ['urls.py'])[0] == []
