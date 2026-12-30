"""test_truth_django.py — the django-drf parser against the installed Django and REST framework.

The parser reads sources and never imports a project. Here each small project is also
loaded for real, in a process of its own, and asked which method answers a request; the
entry points have to say the same, a 404 included, for addresses a pattern refuses as well
as for the ones it takes. Other tests run requests and record the declarations of the
project each one executes, to compare with `runs`; ask the installed framework classes
what their methods call, to compare with the parser's table; and check that what the
parser cannot follow is said.

Needs requirements-test.txt; skipped without it. Reference: docs/data-contract.md, 6.4, 6.5.
"""
import functools
import json
import re
import subprocess
import sys

import pytest

pytest.importorskip('django')
pytest.importorskip('rest_framework')

from conftest import write as write_files  # noqa: E402
from pipeline.entry_points import django_drf  # noqa: E402
from pipeline.pyindex import PyIndex  # noqa: E402
from test_django_urls import parse, taken_otherwise_in_javascript  # noqa: E402

OUTSIDE = 'outside'           # what the map says of a route no file of the project answers

SETTINGS = ('SECRET_KEY = "x"\nROOT_URLCONF = "urls"\nALLOWED_HOSTS = ["*"]\n'
            'INSTALLED_APPS = ["django.contrib.contenttypes", "django.contrib.auth", '
            '"rest_framework"]\n')

# How a script that asks Django starts: the project of the current folder, loaded for real.
LOAD = '''
import json, os, sys
sys.path.insert(0, os.getcwd())
sys.dont_write_bytecode = True
os.environ["DJANGO_SETTINGS_MODULE"] = "settings"
import django
django.setup()
'''

ASK = LOAD + '''
from django.urls import Resolver404, resolve
out, here = [], os.getcwd()
for verb, address in json.load(sys.stdin):
    try:
        view = resolve(address).func
    except Resolver404:
        out.append(None)
        continue
    name, cls = verb.lower(), getattr(view, "cls", None) or getattr(view, "view_class", None)
    home = getattr(sys.modules.get((cls or view).__module__), "__file__", "") or ""
    if not home.startswith(here) or not (cls or view).__name__.isidentifier():
        out.append("outside")          # the framework's, or a view with no name of its own
        continue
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

RUN = LOAD + '''
from django.test import RequestFactory
from django.urls import resolve
from django.views import View
here, out = os.getcwd(), []
def declared(code, owner):
    """[file, Class.method, first line] of the method a frame runs, found by its code."""
    for cls in owner.__mro__:
        for held in vars(cls).values():
            if getattr(getattr(held, "fget", held), "__code__", None) is code:
                return [os.path.relpath(code.co_filename, here).replace(os.sep, "/"),
                        cls.__qualname__ + "." + code.co_name, code.co_firstlineno]
    return [code.co_filename, code.co_name, code.co_firstlineno]
for verb, address in json.load(sys.stdin):
    ran = []
    def watch(frame, event, _arg):
        code = frame.f_code
        if event == "call" and code.co_filename.startswith(here) \
                and isinstance(frame.f_locals.get("self"), View):   # the view, no helper object
            ran.append(declared(code, type(frame.f_locals["self"])))
    match = resolve(address)
    request = getattr(RequestFactory(), verb.lower())(address)
    sys.setprofile(watch)
    try:
        response = match.func(request, *match.args, **match.kwargs)
    finally:
        sys.setprofile(None)
    out.append([response.status_code, sorted(map(list, set(map(tuple, ran))))])
print(json.dumps(out))
'''


def ask(root, script, probes):
    done = subprocess.run([sys.executable, '-c', script], input=json.dumps(probes), cwd=root,
                          capture_output=True, text=True, encoding='utf-8')
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def write(root, files):
    write_files(root, dict({'settings.py': SETTINGS}, **files))


CONVERTERS = {'int': '[0-9]+', 'slug': '[-a-zA-Z0-9_]+', 'path': '.+',
              'uuid': '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'}


def takes(route, address):
    """Whether a route of the map takes an address: by its pattern when it has one, else by
    its address as it reads. None when the map says it does not know."""
    if len(route) > 3:
        return re.fullmatch(route[3], address[1:]) is not None if route[3] else None
    parts = [re.escape(text) if text else CONVERTERS.get(slot.split(':')[0], '[^/]+')
             if ':' in slot else '[^/]+'
             for text, slot in re.findall(r'([^<]+)|<([^>]*)>', route[1])]
    return re.fullmatch(''.join(parts), address) is not None


def fits(route, address):
    """Whether an address may be one of a route the map is not sure of: one that begins as
    its pattern is known to begin, else one its address reads like."""
    if route[4:]:
        return re.match(route[4], address[1:]) is not None
    return takes(route[:3], address)


def in_order(entries, outside=()):
    """Every route of the map with what it leads to, as the framework tries them. The entry
    of a class is left out when its methods have their own."""
    detailed = {e['symbol'].split('.')[0] for e in entries if '.' in e['symbol']}
    routes = [(route, e['symbol']) for e in entries if e['symbol'] not in detailed
              for route in e['routes']] + [(route, OUTSIDE) for route in outside]
    return sorted(routes, key=lambda pair: pair[0][0])


def answer(entries, verb, address, outside=()):
    """What the map says of a request: the first route that takes it, and its method.

    A route the map is not sure of does not settle it: the answer then starts with '?'
    and names every candidate up to the first sure one.
    """
    routes, unsure = in_order(entries, outside), []
    for route, symbol in routes:
        taken = takes(route, address)
        if taken is None and fits(route, address):
            unsure.append(symbol if not route[2] or verb in route[2] else '405')
        if not taken:
            continue
        same = [s for r, s in routes if r[1] == route[1] and r[3:] == route[3:]
                and (not r[2] or verb in r[2])]
        found = same[0] if same else '405'
        return '? ' + ' | '.join(unsure + [found]) if unsure else found
    return '? ' + ' | '.join(unsure + ['None']) if unsure else None


def agree(said, real):
    """The map's answer is Django's, or names it among the ones it is not sure of."""
    return said == real or str(said).startswith('? ') and str(real) in said[2:].split(' | ')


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

class Keyed(viewsets.ViewSet):
    lookup_value_regex = "[0-9]+"
    lookup_url_kwarg = "number"
    def retrieve(self, request, number=None): return Response()
    @action(detail=False, url_path=r"(?P<key>[a-z]+)")
    def zeta(self, request, key=None): return Response()
    @action(detail=False, url_path="export")
    def alpha(self, request): return Response()
    @action(detail=True, methods=["get", "post"])
    def beta(self, request, number=None): return Response()
    @beta.mapping.delete
    def unbeta(self, request, number=None): return Response()
    @action(detail=True, url_path="")
    def gamma(self, request, number=None): return Response()

class Narrow(Keyed):
    lookup_value_regex = "[a-f]{2}"
    lookup_field = "code"
    lookup_url_kwarg = None
    alpha = None
    def zeta(self, request, key=None): return Response()
    @action(detail=False)
    def Beta(self, request): return Response()
    @action(detail=False, url_path=r"(?P<key>[a-z]+)")
    def omega(self, request, key=None): return Response()
    def unbeta(self, request, code=None): return Response()

class Counted(viewsets.ViewSet):
    lookup_value_converter = "int"
    def list(self, request, shelf=None): return Response()
    def retrieve(self, request, pk=None, shelf=None): return Response()
    @action(detail=True)
    def pages(self, request, pk=None, shelf=None): return Response()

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
    'a router class with a constructor of its own': ({'urls.py': ROUTER + PATHS + '''
class Own(SimpleRouter):
    def __init__(self, name):
        super().__init__(trailing_slash=False)
router = Own("main")
router.register("books", views.Books, basename="b")
urlpatterns = [path("api/", include(router.urls))]
'''}, [('GET', '/api/books'), ('GET', '/api/books/'), ('GET', '/api/books/7'),
       ('GET', '/api/books/7/')]),
    'a router that adds to the standard urls': ({'urls.py': ROUTER + PATHS + '''
class Own(DefaultRouter):
    def get_urls(self):
        """Ours after the standard ones."""
        urls = super().get_urls()
        urls += [path("only/", views.plain)]
        same = urls
        same.insert(0, path("books/", views.push))
        return urls
router = Own()
router.register("books", views.Books, basename="b")
urlpatterns = [path("api/", include(router.urls))]
'''}, [('GET', '/api/only/'), ('GET', '/api/books/'), ('POST', '/api/books/'),
       ('GET', '/api/books/7/')]),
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
first = path("used/", views.plain)
used = [first, path("two/", views.push)]
urlpatterns = [path("a/", include(used)), path("b/", include((used, "b")))]
'''}, [('GET', '/draft/'), ('GET', '/a/draft/'), ('GET', '/a/used/'), ('GET', '/used/'),
       ('POST', '/a/two/'), ('GET', '/a/two/'), ('POST', '/b/two/')]),
    'a list assigned again and put in front': ({'urls.py': PATHS + '''
urlpatterns = [path("gone/", views.plain), path("x/", views.push)]
urlpatterns = [path("x/", views.First.as_view())]
urlpatterns = [path("w/", views.First.as_view())] + urlpatterns
urlpatterns.insert(0, path("w/", views.Second.as_view()))
urlpatterns += [path("x/", views.Second.as_view())]
same = urlpatterns
same.insert(1, path("x/", views.push))
other = [*urlpatterns]
other.insert(0, path("w/", views.plain))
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
''', 'widgets.py': 'class TemplateView:\n    def post(self, request): pass\n'},
        [('GET', '/about/'), ('POST', '/about/')]),
    'a router whose parent lists its own urls': ({'urls.py': ROUTER + PATHS + '''
class Parent(SimpleRouter):
    def get_urls(self):
        return [path("only/", views.plain)]
class Child(Parent):
    def get_urls(self):
        return super().get_urls() + [path("more/", views.push)]
router = Child()
router.register("books", views.Books, basename="b")
urlpatterns = [path("x/", include(router.urls))]
'''}, [('GET', '/x/only/'), ('POST', '/x/more/'), ('GET', '/x/books/')]),
    'a router whose urls go up three classes and a mixin': ({'urls.py': ROUTER + PATHS + '''
class Extra:
    def get_urls(self):
        return [path("extra/", views.plain)] + super().get_urls()
class Unused:
    def get_urls(self):
        return [path("unused/", views.plain)]
class Low(Extra, SimpleRouter, Unused):
    pass
class Middle(Low):
    def get_urls(self):
        urls = super().get_urls()
        urls.insert(0, path("books/", views.push))
        return urls
class Top(Middle):
    def get_urls(self):
        return [*Middle.get_urls(self), path("top/", views.First.as_view())]
router = Top()
router.register("books", views.Books, basename="b")
urlpatterns = router.urls
'''}, [('GET', '/extra/'), ('POST', '/books/'), ('GET', '/books/'), ('GET', '/books/7/'),
       ('GET', '/top/'), ('GET', '/unused/')]),
    'a router that skips a class with super(Class, self)': ({'urls.py': ROUTER + PATHS + '''
class Parent(SimpleRouter):
    def get_urls(self):
        return [path("only/", views.plain)]
class Child(Parent):
    def get_urls(self):
        return super(Parent, self).get_urls() + self.more()
    def more(self):
        return helper()
def helper():
    made = [path("more/", views.push)]
    made.append(path("last/", views.plain))
    return made
router = Child()
router.register("books", views.Books, basename="b")
urlpatterns = [path("x/", include(router.urls))]
'''}, [('GET', '/x/only/'), ('POST', '/x/more/'), ('GET', '/x/last/'), ('GET', '/x/books/')]),
    'a router whose urls come from a function': ({'urls.py': ROUTER + PATHS + '''
def get_urls():
    return [path("only/", views.plain)]
class Local(SimpleRouter):
    def get_urls(self):
        return get_urls()
router = Local()
router.register("books", views.Books, basename="b")
urlpatterns = [path("x/", include(router.urls)), path("y/", include(get_urls()))]
'''}, [('GET', '/x/only/'), ('GET', '/x/books/'), ('GET', '/y/only/')]),
    'a default router with its root view and format suffixes': ({'urls.py': ROUTER + PATHS + '''
class Quiet(DefaultRouter):
    include_root_view = False
class Mixed(SimpleRouter):
    def get_urls(self):
        return super().get_urls() + [path("mixed/", views.plain)]
class Both(DefaultRouter, Mixed):
    include_format_suffixes = True
router = DefaultRouter()
quiet = Quiet()
both = Both()
bare = DefaultRouter(trailing_slash=False)
router.register("books", views.Books, basename="b")
quiet.register("books", views.Books, basename="q")
both.register("books", views.Books, basename="o")
bare.register("books", views.Books, basename="a")
urlpatterns = [path("api/", include(router.urls)), path("api/", views.plain),
               path("quiet/", include(quiet.urls)), path("quiet/", views.plain),
               path("both/", include(both.urls)), path("bare/", include(bare.urls))]
'''}, [('GET', '/api/'), ('GET', '/api/.json'), ('GET', '/api/books/'), ('GET', '/api/books.json'),
       ('GET', '/api/books/7.json'), ('GET', '/api/books/7.json/'), ('GET', '/api/books/7/x'),
       ('GET', '/quiet/'), ('GET', '/quiet/books.api'), ('GET', '/both/mixed/'),
       ('GET', '/both/mixed.json'), ('GET', '/both/'), ('GET', '/bare/books'),
       ('GET', '/bare/books/'), ('GET', '/bare/books/7.json')]),
    'a registry copied into a router of another kind': ({'urls.py': ROUTER + PATHS + '''
full = DefaultRouter()
full.register("books", views.Books, basename="b")
bare = SimpleRouter(trailing_slash=False)
bare.registry.extend(full.registry)
plain = SimpleRouter(trailing_slash=False)
plain.register("lists", views.Lists, basename="l")
rich = DefaultRouter()
rich.registry.extend(plain.registry)
urlpatterns = [path("bare/", include(bare.urls)), path("rich/", include(rich.urls))]
'''}, [('GET', '/bare/books'), ('GET', '/bare/books/'), ('GET', '/bare/books.json'),
       ('GET', '/bare/'), ('GET', '/bare/books/7'), ('GET', '/bare/books/7/'),
       ('GET', '/rich/lists/'), ('GET', '/rich/lists'), ('GET', '/rich/lists.json'),
       ('GET', '/rich/')]),
    'extra actions in the order of their names': ({'urls.py': ROUTER + PATHS + '''
router = SimpleRouter()
slashless = SimpleRouter(trailing_slash=False)
pathed = SimpleRouter(use_regex_path=False)
router.register("keyed", views.Keyed, basename="k")
router.register("narrow", views.Narrow, basename="n")
router.register("", views.Keyed, basename="e")
slashless.register("keyed", views.Keyed, basename="s")
pathed.register("counted/<int:shelf>", views.Counted, basename="p")
pathed.register("", views.Counted, basename="q")
urlpatterns = [path("s/", include(slashless.urls)), path("p/", include(pathed.urls)),
               path("y/", include(router.urls))]
'''}, [('GET', '/y/keyed/export/'), ('GET', '/y/keyed/other/'), ('GET', '/y/keyed/12/'),
       ('GET', '/y/keyed/ab/'), ('POST', '/y/keyed/12/beta/'), ('DELETE', '/y/keyed/12/beta/'),
       ('GET', '/y/keyed/12/gamma/'), ('GET', '/y/narrow/export/'), ('GET', '/y/narrow/Beta/'),
       ('GET', '/y/narrow/ab/'), ('GET', '/y/narrow/abc/'), ('DELETE', '/y/narrow/ab/beta/'),
       ('GET', '/y/export/'), ('GET', '/y/12/'), ('GET', '/y/12/beta/'), ('GET', '/s/keyed/12'),
       ('GET', '/s/keyed/12/'), ('GET', '/s/keyed/export'), ('GET', '/p/counted/3/7/'),
       ('GET', '/p/counted/3/x/'), ('GET', '/p/counted/x/7/'), ('GET', '/p/counted/3/7/pages/'),
       ('GET', '/p/7/'), ('GET', '/p/')]),
    'a list changed by place': ({'urls.py': PATHS + '''
urlpatterns = [path("ping/", views.plain), path("items/<slug:pk>/", views.First.as_view())]
urlpatterns.insert(1, path("items/new/", views.push))
urlpatterns.insert(-1, path("items/old/", views.plain))
urlpatterns.insert(-99, path("ping/", views.First.as_view()))
urlpatterns.insert(99, path("items/late/", views.plain))
urlpatterns[2:2] = [path("items/cut/", views.Second.as_view())]
urlpatterns[0:0] = (path("front/", views.plain),)
urlpatterns[1] = path("ping/", views.push)
urlpatterns.extend([path("gone/", views.plain), path("gone/", views.push)])
del urlpatterns[-2]
urlpatterns.append(path("last/", views.plain))
urlpatterns.pop()
urlpatterns.reverse()
'''}, [('POST', '/items/new/'), ('GET', '/items/new/'), ('GET', '/items/old/'), ('POST', '/ping/'),
       ('GET', '/ping/'), ('GET', '/items/late/'), ('POST', '/items/cut/'), ('GET', '/front/'),
       ('POST', '/gone/'), ('GET', '/last/'), ('GET', '/items/other/')]),
    'a list made again from what it was': ({'urls.py': PATHS + '''
from rest_framework.urlpatterns import format_suffix_patterns
urlpatterns = [path("a/", views.plain), path("b/<int:pk>/", views.First.as_view())]
urlpatterns = format_suffix_patterns(urlpatterns)
urlpatterns = [path("v2/", include(urlpatterns))] + urlpatterns
urlpatterns += [path("late/", views.push)]
shared = [path("c/", views.plain)]
urlpatterns = urlpatterns + [path("s/", include(shared)), path("t/", include((shared, "t")))]
shared.append(path("d/", views.push))
also = shared
shared = shared + [path("e/", views.plain)]
also.insert(0, path("c/", views.push))
'''}, [('GET', '/a/'), ('GET', '/a.json'), ('GET', '/v2/a/'), ('GET', '/v2/a.json'),
       ('GET', '/v2/b/7/'), ('GET', '/v2/b/7.api'), ('GET', '/v2/v2/a/'), ('POST', '/late/'),
       ('POST', '/v2/late/'), ('POST', '/late.json'), ('GET', '/s/c/'), ('POST', '/s/d/'),
       ('POST', '/t/d/'), ('POST', '/t/c/'), ('GET', '/s/e/')]),
    'a prefix that is matched once and not again': ({'urls.py': PATHS + '''
urlpatterns = [
    path("<path:p>/", include([path("<int:n>/", views.push)])),
    re_path(r"^(?:a|ab)", include([path("c/", views.plain)])),
    path("7/<int:pk>/", views.Second.as_view()),
    path("abc/", views.First.as_view()),
]
'''}, [('GET', '/7/7/'), ('POST', '/7/7/'), ('POST', '/x/7/'), ('GET', '/abc/'), ('GET', '/ac/'),
       ('GET', '/abc/c/')]),
    'a framework view before a view of the project': ({'urls.py': PATHS + '''
from django.views.generic import RedirectView, TemplateView
urlpatterns = [
    path("same/", TemplateView.as_view(template_name="a.html")),
    path("same/", views.plain),
    path("p/<int:pk>/", RedirectView.as_view(url="/")),
    path("p/<slug:name>/", views.plain),
    path("p/7/", views.push),
    re_path(r"^q/(?P<pk>[0-9]+)/$", lambda request, pk: None),
    path("q/<str:name>/", views.plain),
]
'''}, [('GET', '/same/'), ('GET', '/p/7/'), ('GET', '/p/seven/'), ('POST', '/p/7/'),
       ('GET', '/q/7/'), ('GET', '/q/seven/')]),
    'an include named by a constant': ({'urls.py': PATHS + '''
from names import BRANCH, PAIR
LEAF = "leaf"
ROOT = "le"
urlpatterns = [path("api/", include(LEAF)), path("b/", include(BRANCH)),
               path("c/", include(ROOT + "af")), path("d/", include(PAIR)),
               path("e/", include((LEAF, "tagged")))]
for part in ("leaf", "twig"):
    urlpatterns.append(path(f"{part}/", include(f"{part}")))
''', 'names.py': 'TWIG = "twig"\nBRANCH = TWIG\nPAIR = (BRANCH, "paired")\n',
        'leaf.py': PATHS + 'urlpatterns = [path("local/", views.plain)]\n',
        'twig.py': PATHS + 'urlpatterns = [path("far/", views.push)]\n'},
        [('GET', '/api/local/'), ('POST', '/b/far/'), ('GET', '/c/local/'), ('POST', '/d/far/'),
         ('GET', '/e/local/'), ('GET', '/leaf/local/'), ('POST', '/twig/far/')]),
    'patterns that accept less than their address shows': ({'urls.py': PATHS + r'''
from django.urls import register_converter
class Year:
    regex = "[0-9]{4}"
    def to_python(self, value): return value
    def to_url(self, value): return str(value)
class Number(Year):
    regex = "[a-z0-9]+"
    def to_python(self, value): return int(value)
register_converter(Year, "year")
register_converter(Number, "number")
def digits(request, pk): pass
def byname(request, name): pass
urlpatterns = [
    re_path(r"^obj/(?P<pk>\d+)/$", digits),
    path("obj/<slug:name>/", byname),
    path("n/<number:pk>/", digits),
    path("n/<slug:name>/", byname),
    path("y/<year:y>/", digits),
    path("y/<int:n>/", byname),
    path("y/<uuid:u>/", views.plain),
    path("y/<str:s>/", views.push),
    re_path(r"^open/(?P<pk>[0-9]+)", digits),
    re_path(r"loose/$", byname),
    re_path(r"^v(?P<n>[0-9]+)/", include([path("deep/", views.plain),
                                          re_path(r"^(?P<m>[0-9])x/$", digits)])),
    path("files/<path:rest>/", include([path("x/", views.push)])),
    path("files/<path:rest>", views.plain),
    re_path(r"^word/(?P<w>\w+)/$", byname),
    path("word/<str:w>/", views.plain),
]
'''}, [('GET', '/obj/42/'), ('GET', '/obj/foo/'), ('GET', '/obj/\u0664\u0662/'),
       ('GET', '/n/15/'), ('GET', '/n/foo/'), ('GET', '/n/a-b/'),
       ('GET', '/y/2024/'), ('GET', '/y/24/'), ('GET', '/y/0b9d4b10-1b1c-4b6e-8f0a-3c2d1e0f9a8b/'),
       ('GET', '/y/0B9D4B10-1B1C-4B6E-8F0A-3C2D1E0F9A8B/'), ('GET', '/open/7/and/more'),
       ('GET', '/open/x'), ('GET', '/very/loose/'), ('GET', '/loose/x'), ('GET', '/v12/deep/'),
       ('GET', '/v12/3x/'), ('GET', '/v123x/'), ('POST', '/files/a/x/'), ('GET', '/files/a/x/'),
       ('GET', '/word/caf\u00e9/'), ('GET', '/word/a-b/')]),
}


# What an address is made of where a route has a parameter: values a pattern takes and
# values it refuses, so that a route that says less than its pattern is caught.
VALUES = ('7', 'new', 'a.b', 'a-b_1', 'Z', '\u00e9', '\u0663', 'a/b', '', ' ', '4.5',
          '0b9d4b10-1b1c-4b6e-8f0a-3c2d1e0f9a8b')


def addresses(routes):
    """Addresses made up from the routes of a map: each parameter with each value, then
    the same without the last slash, with one more segment after or before, with more text
    in front, with a format suffix and with a line break at the end."""
    made = []
    for route in routes:
        text = re.sub(r'\((\w+)\|[^)]*\)', r'\1', route[1])
        slots = re.findall(r'<[^>]*>', text)
        for at in range(max(len(slots), 1)):
            for value in VALUES if slots else ('',):
                fill = iter(value if n == at else '7' for n in range(len(slots)))
                address = re.sub(r'<[^>]*>', lambda _: next(fill), text)
                bare = address.rstrip('/')
                made += [address, bare, bare + '/', bare + '/more/', bare + '.json',
                         bare + '.json/', '/x' + address, '/x' + address[1:], address + '\n']
    return list(dict.fromkeys(a for a in made if a.startswith('/')))


def made_up(found):
    """A request for each address made up from the routes of a map, with each verb the map
    names and with GET."""
    routes = [route for route, _ in in_order(found.entries, found.outside)]
    verbs = sorted({'GET'} | {verb for route in routes for verb in route[2]})
    return [(verb, address) for address in addresses(routes) for verb in verbs]


@pytest.fixture(scope='module')
def project(tmp_path_factory):
    """`project(name)`: (the folder one of PROJECTS is written in, what the parser reads
    there). Each is written and read once, by whichever test asks first."""
    @functools.lru_cache(maxsize=None)
    def prepared(name):
        root = tmp_path_factory.mktemp('project')
        write(root, dict({'views.py': VIEWS}, **PROJECTS[name][0]))
        return root, parse(str(root), ['urls.py'])
    return prepared


@pytest.fixture(scope='module')
def django_says(project):
    """`django_says(name)`: {(verb, address): what Django answers} for the requests written
    for a project and for the ones made up from its map, asked in one start of Django."""
    @functools.lru_cache(maxsize=None)
    def asked(name):
        root, found = project(name)
        probes = PROJECTS[name][1] + made_up(found)
        return dict(zip(probes, ask(root, ASK, probes)))
    return asked


def disagreements(found, probes, truth):
    """(request, what the map says, what Django says) wherever the first is not the second."""
    said = [answer(found.entries, *probe, found.outside) for probe in probes]
    return [(p, s, truth[p]) for p, s in zip(probes, said) if not agree(s, truth[p])]


@pytest.mark.parametrize('name', PROJECTS)
def test_the_map_answers_what_django_answers(name, project, django_says):
    (_, found), probes, truth = project(name), PROJECTS[name][1], django_says(name)
    assert disagreements(found, probes, truth) == []
    if {truth[probe] for probe in probes} == {OUTSIDE}:     # all mounted is the framework's own
        assert found.entries == []


@pytest.mark.parametrize('name', PROJECTS)
def test_the_map_and_django_agree_on_every_address_made_from_its_routes(name, project,
                                                                        django_says):
    """The other direction, refusals included: an address made up from a route goes where
    Django sends it, and one the pattern refuses goes nowhere, or to the next route."""
    _, found = project(name)
    probes = made_up(found)
    assert probes
    assert disagreements(found, probes, django_says(name)) == []


def test_a_browser_reads_the_patterns_of_the_map_like_python(project):
    """Every pattern the map carries, on the addresses made from its routes: JavaScript,
    with no flag and with `u`, takes the ones Python takes. With the test above, a page
    that matches an address against a pattern says what Django says."""
    rows = []
    for name in PROJECTS:
        _, found = project(name)
        routes = [route for route, _ in in_order(found.entries, found.outside)]
        texts = [address[1:] for address in addresses(routes)]
        rows += [(name, route[3], texts, [bool(re.fullmatch(route[3], t)) for t in texts])
                 for route in routes if route[3:] and route[3]]
    assert len(rows) > 50
    assert taken_otherwise_in_javascript(rows) == []


ORDER = LOAD + '''
from django.urls import get_resolver
def walk(resolver):
    for item in resolver.url_patterns:
        if hasattr(item, "url_patterns"):
            yield from walk(item)
        else:
            view = item.callback
            actions = getattr(view, "actions", None) or {}
            yield sorted([verb.upper(), view.cls.__name__ + "." + method]
                         for verb, method in actions.items()) or [["", view.__name__]]
print(json.dumps(list(walk(get_resolver()))))
'''


def test_the_routes_of_a_router_come_in_the_order_the_router_gives_them(project):
    """Pattern by pattern, as Django holds them: the list route, the extra actions by name,
    the detail route, the detail actions, for a lookup by regex and for one by converter."""
    root, found = project('extra actions in the order of their names')
    said = []
    for route, symbol in in_order(found.entries):
        if not said or said[-1][0] != (route[1], route[3:]):
            said.append(((route[1], route[3:]), []))
        said[-1][1].extend([verb, symbol] for verb in route[2] or [''])
    assert [sorted(pairs) for _, pairs in said] == ask(root, ORDER, [])


HOOKS = {'views.py': '''
from django.http import HttpResponse
from django.views.generic import RedirectView, TemplateView
from rest_framework.generics import ListAPIView, RetrieveAPIView
from rest_framework.response import Response
from shared import Shared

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

class Rows:
    model = type("Row", (), {"DoesNotExist": LookupError})
    def get(self, **found): return object()

class Kept(RetrieveAPIView):             # the framework's own get_object: it asks who may
    permission_classes = []
    def get_queryset(self): return Rows()
    def get_permissions(self): return []
    def get_serializer(self, *args): return type("S", (), {"data": {}})

class Paged(ListAPIView):
    permission_classes = []
    def get_queryset(self): return []
    @property
    def paginator(self): return None
    def get_serializer(self, *args, **kwargs): return type("S", (), {"data": []})

class Shelf(ListAPIView):                # the names of `Nearer`, on a class no route asks
    def get_queryset(self): raise AssertionError
    def narrow(self, queryset): raise AssertionError

class Nearer(Shared):
    def narrow(self, queryset): return super().narrow(queryset)
''', 'shared.py': '''
from rest_framework.generics import ListAPIView
from rest_framework.response import Response

class Shared(ListAPIView):
    permission_classes = []
    def get_queryset(self): return []
    def filter_queryset(self, queryset): return self.narrow(queryset)
    def narrow(self, queryset): return queryset
    def paginate_queryset(self, queryset): return None
    def get_serializer(self, *args, **kwargs): return type("S", (), {"data": []})
''', 'urls.py': PATHS + '''
urlpatterns = [path("list/", views.Listing.as_view()), path("one/", views.Single.as_view()),
               path("away/", views.Away.as_view()), path("page/", views.Page.as_view()),
               path("near/", views.Nearer.as_view()), path("kept/<pk>/", views.Kept.as_view()),
               path("paged/", views.Paged.as_view())]
'''}


def where_declared(index, path, symbol):
    """[file, Class.method, first line of the declaration] of a target of `runs`, as the
    index of the project has it; the line is None when the file declares no such method."""
    owner, _, method = symbol.partition('.')
    info = index.class_info(path, owner)
    node = info.methods.get(method) if info else None
    return [path, symbol, node and min([node.lineno] + [d.lineno for d in node.decorator_list])]


COMMITS = '''
from django.db import transaction
from django.db import transaction as saved
from django.db.transaction import on_commit
from hooks import transaction as other
def one(): pass
def two(): pass
def three(): pass
def never(): pass
def go():
    def _inner():
        two()
    with saved.atomic():
        transaction.on_commit(lambda: one())
        saved.on_commit(func=_inner)
        on_commit(lambda: three(), robust=True)
        other.on_commit(lambda: never())
'''

COMMIT = '''
import json, os, sys
sys.path.insert(0, os.getcwd())
sys.dont_write_bytecode = True
from django.conf import settings
settings.configure(DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3",
                                          "NAME": ":memory:"}})
import django
django.setup()
import app
ran = []
def watch(frame, event, _arg):
    if event == "call" and frame.f_code.co_filename == app.__file__:
        ran.append(frame.f_code.co_name)
sys.setprofile(watch)
app.go()
sys.setprofile(None)
print(json.dumps(ran))
'''


def test_a_function_given_to_on_commit_runs_when_the_transaction_ends(tmp_path):
    """Django's own `on_commit` calls what it is given; another object of that name may not."""
    files = {'app.py': COMMITS, 'hooks.py': 'class transaction:\n    on_commit = id\n'}
    write(tmp_path, files)
    edges = PyIndex(str(tmp_path), list(files)).calls('app.py')
    said = {(symbol, extra.get('k') != 'ref') for source, path, symbol, _, extra in edges
            if source == 'go' and path == 'app.py'}
    ran = set(ask(tmp_path, COMMIT, [])) - {'go', '_inner', '<lambda>'}
    assert {name for name, runs in said if runs} == ran == {'one', 'two', 'three'}
    assert ('never', False) in said


def test_a_route_runs_the_methods_a_request_executes(tmp_path):
    """`runs` names the very declarations a request executes: file, class and line, so a
    method of the same name in another class or file is not taken for it."""
    write(tmp_path, HOOKS)
    entries, index, _, _ = parse(str(tmp_path), ['urls.py'])
    gets = [(e, r[1]) for e in entries for r in e['routes'] if 'GET' in r[2]]
    assert len(gets) == 7
    ran = ask(tmp_path, RUN, [('GET', route) for _, route in gets])
    for (entry, _), (status, methods) in zip(gets, ran):
        assert status in (200, 301, 302)
        assert sorted(where_declared(index, *run) for run in entry['runs']) == methods, \
            entry['symbol']
    near = [run for entry, route in gets if route == '/near/' for run in entry['runs']]
    assert ('shared.py', 'Shared.narrow') in near and ('views.py', 'Nearer.narrow') in near


# What the installed classes say of themselves, asked without the table: for each class
# named on stdin its bases, and for every method a handler can reach on any of them what
# that method calls on its object: `self.x(...)`, a property read through `self`, and
# `super().x(...)`, the same method up the classes included.
INSPECT = LOAD + r"""
import ast, importlib, inspect, textwrap
HOMES = ["rest_framework." + m for m in ("views", "mixins", "generics", "viewsets")] + [
    "django.views.generic." + m for m in ("base", "detail", "edit", "list")]
wanted, starts = json.load(sys.stdin)

def installed(name):
    for home in HOMES:
        found = getattr(importlib.import_module(home), name, None)
        if inspect.isclass(found) and found.__module__ == home:
            return found

def function(cls, name, after=None):
    order = cls.__mro__[:-1]
    for owner in order[order.index(after) + 1 if after else 0:]:
        held = vars(owner).get(name)
        held = getattr(held, "fget", held)
        if inspect.isfunction(held):
            return owner, held
    return None, None

def calls(cls, name):
    out, after = None, None
    while True:
        owner, found = function(cls, name, after)
        if found is None:
            return out
        out, again = out or set(), False
        tree = ast.parse(textwrap.dedent(inspect.getsource(found)))
        called = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute) or node.attr not in names:
                continue
            value = node.value
            if isinstance(value, ast.Call) and getattr(value.func, "id", "") == "super":
                again = again or node.attr == name
                out |= {node.attr} - {name}
            elif getattr(value, "id", "") == "self" and (
                    id(node) in called or node.attr in properties):
                out.add(node.attr)
        if not again:
            return out
        after = owner

real = {name: installed(name) for name in wanted}
missing = sorted(name for name, cls in real.items() if cls is None)
real = {name: cls for name, cls in real.items() if cls is not None}
family = {k for cls in real.values() for k in cls.__mro__[:-1]}
names = {n for k in family for n, v in vars(k).items()
         if inspect.isfunction(getattr(v, "fget", v))}
properties = {n for k in family for n, v in vars(k).items() if isinstance(v, property)}
reached = set()
for cls in real.values():
    todo = list(starts)
    while todo:
        method = todo.pop()
        found = calls(cls, method)
        if found is not None and (cls, method) not in reached:
            reached.add((cls, method))
            todo += found
reached = sorted({method for _, method in reached})
print(json.dumps({
    "missing": missing, "reached": reached,
    "bases": {name: [b.__name__ for b in cls.__bases__] for name, cls in real.items()},
    "calls": {name: {m: None if calls(cls, m) is None else sorted(calls(cls, m))
                     for m in reached} for name, cls in real.items()}}))
"""


def test_the_framework_table_matches_the_framework(tmp_path):
    """The table against the installed classes, which are asked without it: every method a
    handler can reach on a class of the table calls there what the table says, and one the
    table does not have is not reached. A class or a method left out of the table shows
    as a method the installed class has and the table has not."""
    write(tmp_path, {})
    starts = sorted(set(django_drf.HTTP_METHODS) | set(django_drf.ROUTER_ACTIONS))
    real = ask(tmp_path, INSPECT, [sorted(django_drf.FRAMEWORK), starts])
    assert real['missing'] == []
    wrong = []
    for name, (bases, methods) in django_drf.FRAMEWORK.items():
        assert list(bases) == [b for b in real['bases'][name] if b in django_drf.FRAMEWORK], name
        assert set(methods) <= set(real['reached']), name       # nothing the check passes by
        for method, calls in real['calls'][name].items():
            said = django_drf.framework_calls(name, method)
            if (None if said is None else sorted(set(said))) != calls:
                wrong.append((f'{name}.{method}', said, calls))
    assert wrong == []


def test_what_is_left_out_is_said(tmp_path, capsys):
    write(tmp_path, {'views.py': VIEWS, 'urls.py': ROUTER + PATHS + '''
def verbs(): return ["post"]
class Odd(SimpleRouter):
    routes = []
odd = Odd()
odd.register("odd", views.Books, basename="o")
draft = [path("draft/", views.plain)]
urlpatterns = odd.urls + [path("x/", views.First.as_view()), path("x/", views.plain)]
'''})
    entries = parse(str(tmp_path), ['urls.py']).entries
    assert [e['label'] for e in entries] == ['/x/', 'GET /x/']
    said = capsys.readouterr().err
    assert 'Odd redefines routes' in said
    assert '1 routes are declared and mounted nowhere, so they are not on the map: draft/' in said
    assert '1 routes never answer, because an earlier pattern takes their address: /x/ (plain)' \
        in said


LEAF = PATHS + 'urlpatterns = [path("leaf/", views.plain)]\n'
AFTER = ' + [path("x/", views.plain)]\n'

# Sources this parser cannot follow: (urls.py, where it is mounted, what stderr says of it).
# Each is one drop, keeps its place as an address the map is not sure of, and costs no
# other route.
UNREAD = {
    'an include of what a function gives': (
        PATHS + 'def build(): return __import__("leaf").urlpatterns\n'
        'urlpatterns = [path("m/", include(build()))]' + AFTER,
        '/m/', 'a value that is not a list of patterns the source shows (line 3)]: '
               '/m/ line 4: include(build())'),
    'an include of a setting no settings module gives': (
        PATHS + 'from django.conf import settings\n'
        'urlpatterns = [path("m/", include(settings.API_URLS))]' + AFTER,
        '/m/', 'an include that cannot be followed (line 4)]: /m/ line 4'),
    'an include of a name made at run time': (
        PATHS + 'import os\nNAME = os.environ.get("URLS", "leaf")\n'
        'urlpatterns = [path("m/", include(NAME))]' + AFTER,
        '/m/', 'an include that cannot be followed (line 5)]: /m/ line 5: include(NAME)'),
    'an include of a text with an unknown part': (
        PATHS + 'import os\nurlpatterns = [path("m/", include(f"{os.name}.urls"))]' + AFTER,
        '/m/', 'an include of a name the source does not give (line 4)]'),
    'a list that includes itself': (
        PATHS + 'urlpatterns = [path("m/", include("urls"))]' + AFTER,
        '/m/', 'an include of urls, which is not followed (line 3)]'),
    'a list that grows into itself': (
        PATHS + 'urlpatterns = []\nurlpatterns += [path("m/", include(urlpatterns))]\n'
        'urlpatterns +=' + AFTER[2:],
        '/m/', 'a list that holds itself (line 4)]: /m/ line 4: include(urlpatterns)'),
    'a loop over something the source does not list': (
        PATHS + 'import os\nurlpatterns = []\nfor name in os.environ.get("MORE", "").split():\n'
        '    urlpatterns.append(path(f"{name}/", views.plain))\nurlpatterns +=' + AFTER[2:],
        '/', 'a loop over something the source does not list (line 5)]: / line 5: for name in'),
    'a member that is no pattern': (
        PATHS + 'urlpatterns = [{"m/": views.plain}]' + AFTER,
        '/', 'part of a url list is not read]: / line 3: {\'m/\': views.plain}'),
    'a router on a class of a library': (
        ROUTER + PATHS + '''
from nested import NestedRouter
class Own(NestedRouter):
    def get_urls(self):
        return super().get_urls() + [path("extra/", views.plain)]
router = Own()
router.register("books", views.Books, basename="b")
urlpatterns = router.urls''' + AFTER,
        '/', 'Own.get_urls is not read: the get_urls of nested.NestedRouter, which is not in '
             'the extraction (line 9)]: / router'),
    'a router that cuts its urls': (
        ROUTER + PATHS + '''
class Own(SimpleRouter):
    def get_urls(self):
        urls = super().get_urls()
        if len(urls) > 3:
            urls = urls[:3]
        return urls
router = Own()
router.register("books", views.Books, basename="b")
urlpatterns = router.urls''' + AFTER,
        '/', 'Own.get_urls is not read: a statement that is not followed (line 9)]: / router'),
    'a router whose urls hold the router': (
        ROUTER + PATHS + '''
class Own(SimpleRouter):
    def get_urls(self):
        return [path("again/", include(router.urls))]
router = Own()
router.register("books", views.Books, basename="b")
urlpatterns = router.urls''' + AFTER,
        '/again/', 'a router whose urls hold themselves (line 8)]'),
}


@pytest.mark.parametrize('name', UNREAD)
def test_what_is_not_followed_is_a_drop_that_keeps_its_place(name, tmp_path, capsys):
    text, mount, told = UNREAD[name]
    write(tmp_path, {'views.py': VIEWS, 'leaf.py': LEAF, 'urls.py': text})
    entries, _, outside, drops = parse(str(tmp_path), ['urls.py'])
    said = capsys.readouterr().err
    assert drops == 1 and told in said, said
    assert 'never answer' not in said and 'lead outside' not in said
    # no route is made up for it, and the one after it is still there, in its place
    assert [(e['symbol'], e['routes']) for e in entries] == [('plain', [[2, '/x/', []]])]
    assert outside == [[0, mount, [], ''], [1, mount + '<path:rest>', [], '']]
    assert answer(entries, 'GET', '/x/', outside) == (
        '? outside | plain' if mount == '/' else 'plain')
    assert answer(entries, 'GET', mount + 'leaf/', outside) == '? outside | None'


def test_an_include_of_an_installed_package_is_not_a_drop(tmp_path, capsys):
    write(tmp_path, {'views.py': VIEWS, 'urls.py': PATHS + '''
urlpatterns = [path("m/", include("gone.urls"))]''' + AFTER})
    entries, _, outside, drops = parse(str(tmp_path), ['urls.py'])
    assert drops == 0
    assert '1 routes lead outside the extraction: /m/ (gone.urls)' in capsys.readouterr().err
    assert [e['symbol'] for e in entries] == ['plain']
    assert outside == [[0, '/m/', [], ''], [1, '/m/<path:rest>', [], '']]


def test_a_place_the_source_does_not_give_is_said_and_takes_no_route(tmp_path, capsys):
    """`insert` at an index only the run knows: the pattern is on the map, nothing is said
    never to answer because of it, and the map does not choose between it and the rest."""
    write(tmp_path, {'views.py': VIEWS, 'urls.py': PATHS + '''
import os
urlpatterns = [path("items/<slug:pk>/", views.First.as_view())]
urlpatterns.insert(int(os.environ.get("AT", 0)), path("items/new/", views.push))
'''})
    entries = parse(str(tmp_path), ['urls.py']).entries
    said = capsys.readouterr().err
    assert 'urls.py:6 (`insert` at a place the source does not say)' in said
    assert 'never answer' not in said
    assert [(e['symbol'], e['routes'][0][3:]) for e in entries] == [
        ('push', ['']), ('First', []), ('First.get', [])]
    probes = [('POST', '/items/new/'), ('GET', '/items/new/'), ('GET', '/items/old/')]
    told = [answer(entries, *probe) for probe in probes]
    assert told == ['? push | 405', '? 405 | First.get', 'First.get']
    assert all(agree(*pair) for pair in zip(told, ask(tmp_path, ASK, probes)))


def test_patterns_under_a_prefix_the_source_does_not_show_take_no_route_and_lose_none(tmp_path):
    """`i18n_patterns` serves what it is given under the language of the request, which no
    source says. Its patterns are on the map without saying what they take: the one written
    after them at the same address still answers, and they do after one written before. No
    address that gets as far as them is settled by a pattern written later."""
    write(tmp_path, {'views.py': VIEWS, 'urls.py': PATHS + '''
from django.conf.urls.i18n import i18n_patterns
urlpatterns = [path("one/", views.plain)] + i18n_patterns(
    path("one/", views.push), path("two/", views.First.as_view())) + [path("two/", views.plain)]
'''})
    entries = parse(str(tmp_path), ['urls.py']).entries
    assert [(symbol, route[1], route[3:]) for route, symbol in in_order(entries)] == [
        ('plain', '/one/', []), ('push', '/one/', ['', '']), ('First.get', '/two/', ['', '']),
        ('plain', '/two/', [])]
    probes = [('GET', '/one/'), ('GET', '/two/'), ('POST', '/en-us/one/'), ('GET', '/en-us/two/')]
    told = [answer(entries, *probe) for probe in probes]
    assert told == ['plain', '? 405 | First.get | plain', '? push | 405 | None',
                    '? 405 | First.get | None']
    real = ask(tmp_path, ASK, probes)
    assert all(agree(*pair) for pair in zip(told, real))
    assert real[2:] == ['push', 'First.get']


def test_a_list_changed_out_of_sight_is_a_drop_and_settles_no_address(tmp_path, capsys):
    """A function is given the list, under its second name: what it does there is not
    followed. The list then begins with a subtree the parser cannot see into, no pattern of
    it is said to win or never to answer, and Django's answer is not contradicted."""
    write(tmp_path, {'views.py': VIEWS, 'urls.py': PATHS + '''
def grow(urls): urls.insert(0, path("x/", views.push))
urlpatterns = [path("x/", views.plain), path("x/", views.First.as_view())]
same = urlpatterns
grow(same)
'''})
    entries, _, outside, drops = parse(str(tmp_path), ['urls.py'])
    said = capsys.readouterr().err
    assert drops == 1 and 'never answer' not in said
    assert ('dropped [a statement that may change the list and is not followed (line 7)]: '
            '/ line 7: grow(same)') in said
    assert outside == [[0, '/', [], ''], [1, '/<path:rest>', [], '']]
    assert [(e['symbol'], e['routes']) for e in entries] == [
        ('plain', [[2, '/x/', [], '']]), ('First', [[3, '/x/', [], '']]),
        ('First.get', [[4, '/x/', ['GET'], '']])]
    assert answer(entries, 'GET', '/x/', outside) == '? outside | plain | First.get | None'
    assert ask(tmp_path, ASK, [('GET', '/x/'), ('POST', '/x/')]) == ['405', 'push']


ACTIONS = '''
ONE = True
class Reports(viewsets.ViewSet):
    def list(self, request): return Response()
    def retrieve(self, request, pk=None): return Response()
    @action(detail=bool(1))
    def report(self, request, pk=None): return Response()
    @action(detail=ONE)
    def summary(self, request, pk=None): return Response()
'''


def test_an_action_whose_detail_is_not_literal_gets_no_route(tmp_path, capsys):
    """`detail` says whether the address has the key of one object. Read through a constant
    it is known; computed, it is not: the action is a drop with no route of its own, and
    where it would come first the map holds a subtree it cannot see into, so the detail
    route is not said to answer `/reports/report/` for sure."""
    write(tmp_path, {'views.py': VIEWS + ACTIONS, 'urls.py': ROUTER + '''
router = SimpleRouter()
router.register("reports", views.Reports, basename="r")
urlpatterns = router.urls
'''})
    entries, _, outside, drops = parse(str(tmp_path), ['urls.py'])
    said = capsys.readouterr().err
    assert drops == 1 and 'Reports.report: an action whose `detail` is not a ' \
        'literal]: /reports/ line ' in said
    assert [e['symbol'] for e in entries] == [
        'Reports', 'Reports.list', 'Reports.retrieve', 'Reports.summary']
    assert outside == [[2, '/reports/', [], ''], [3, '/reports/<path:rest>', [], '']]
    probes = [('GET', '/reports/'), ('GET', '/reports/report/'), ('GET', '/reports/3/report/'),
              ('GET', '/reports/3/summary/')]
    assert [answer(entries, *probe, outside) for probe in probes] == [
        'Reports.list', '? outside | Reports.retrieve', '? outside | None',
        '? outside | Reports.summary']
    assert ask(tmp_path, ASK, probes) == [
        'Reports.list', 'Reports.retrieve', 'Reports.report', 'Reports.summary']


def test_a_pattern_with_no_form_for_the_browser_says_so(project):
    """`\\w` is any letter of any alphabet: the route is on the map with an empty pattern,
    and the map names it as a candidate without saying it takes the address. So is the
    route of a converter whose `to_python` may refuse what its pattern takes; one that
    gives back what it is given keeps its pattern."""
    entries = project('patterns that accept less than their address shows')[1].entries
    patterns = {r[1]: r[3] for e in entries for r in e['routes'] if r[3:]}
    assert patterns['/word/<w>/'] == '' and patterns['/n/<number:pk>/'] == ''
    assert patterns['/y/<year:y>/'] == 'y/[0-9]{4}/'
    assert answer(entries, 'GET', '/word/caf\u00e9/').startswith('? byname | ')
    assert answer(entries, 'GET', '/n/foo/') == '? digits | byname'


def test_a_registry_that_is_no_router_is_left_alone(tmp_path):
    write(tmp_path, {'views.py': VIEWS, 'urls.py': PATHS + 'urlpatterns = []\n',
                     'plugins.py': 'registry = []\nregistry.extend([1])\nregistry.register(2)\n'})
    assert parse(str(tmp_path), ['urls.py']).entries == []
