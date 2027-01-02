"""test_viewer_truth.py — the call trees and `Called by` of the viewer against what really ran.

Two levels, both run for real under a profiler that records every function of the project
that was called and who called it.

Small Python projects are indexed and handed to the graph core of the template under node.
A Django project answers real requests; the complete HTML is built by the pipeline, the
address of each request is searched for in that page, and what opens is compared with the
request: once with the functions of the page run under node, and once in headless Chromium,
typing in the search box and reading the screen. The last one needs Playwright, which the
suite does not: it is skipped without it.

The same browser, on the same page, shows what no function of the viewer computes alone and
only a reader's clicks bring about: which selection Flow draws, under which files a use-case
is listed, where a stack sits once the window changes, and whether the entry points show.

In both, whole relations are compared, not names: a tree draws a function on an object of
some class under the file that called it, and that has to be a call that happened, with
that class, from that file; every function called from another file has to be drawn; and
every call that happened has to be in `Called by` for the class it happened on. Where the
scenario runs every call the map can show (the Django project), `Called by` may list
nothing else.

Reference: docs/data-contract.md, sections 7.4, 8, 13.3 to 13.5 and 13.7.
"""
import ast
import json
import os
import re
import subprocess
import sys

import pytest

import viewer_node
from conftest import REPO_ROOT, skip_without_node, skip_without_node_binary, write
from pipeline import prep_extra
from pipeline.pyindex import PyIndex

# Records [caller, callee, class] for every call of a function of the project, the first
# two as [file, first line]; the caller is null when the call came from outside the project.
# The class, as [file, name], is the one of the object the callee runs on (`self`, or `cls`
# itself), null for a function. A lambda or a comprehension counts as the function that
# holds it.
WATCH = '''
import json, os, sys
sys.path.insert(0, os.getcwd())
sys.dont_write_bytecode = True
here = os.getcwd() + os.sep
def where(frame):
    code = frame.f_code
    if code.co_filename.startswith(here):
        return [os.path.relpath(code.co_filename, here).replace(os.sep, "/"), code.co_firstlineno]
def receiver(frame):
    code = frame.f_code
    first = code.co_varnames[0] if code.co_argcount else None
    if first in ("self", "cls"):
        kind = frame.f_locals[first] if first == "cls" else type(frame.f_locals[first])
        path = getattr(sys.modules.get(kind.__module__), "__file__", None) or ""
        if path.startswith(here):
            return [os.path.relpath(path, here).replace(os.sep, "/"), kind.__name__]
def watching(calls):
    def watch(frame, event, _arg):
        if event != "call" or frame.f_code.co_name.startswith("<") or not where(frame):
            return
        host = frame.f_back
        while host is not None and host.f_code.co_name.startswith("<") and where(host):
            host = host.f_back
        calls.append([host and where(host), where(frame), receiver(frame)])
    return watch
'''

RUN_APP = WATCH + '''
import app
calls = []
sys.setprofile(watching(calls))
try:
    app.go()
finally:
    sys.setprofile(None)
print(json.dumps(calls))
'''

RUN_REQUESTS = WATCH + '''
os.environ["DJANGO_SETTINGS_MODULE"] = "settings"
import django
django.setup()
from django.test import RequestFactory
from django.urls import resolve
out = []
for verb, address in json.loads(sys.argv[1]):
    calls, match = [], resolve(address)
    request = getattr(RequestFactory(), verb.lower())(address)
    sys.setprofile(watching(calls))
    try:
        response = match.func(request, *match.args, **match.kwargs)
    finally:
        sys.setprofile(None)
    view = match.func
    out.append({"status": response.status_code, "calls": calls,
                "answers": f"{view.cls.__name__}.{view.actions[verb.lower()]}"})
print(json.dumps(out))
'''


def python(root, script, *args):
    done = subprocess.run([sys.executable, '-c', script, *args], cwd=root,
                          capture_output=True, text=True, encoding='utf-8')
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def declared(files):
    """{(file, first line): symbol} and the classes, as {(file, name)}, of some sources."""
    at, classes = {}, set()
    for path, text in files.items():
        for node in ast.parse(text).body:
            inside = node.body if isinstance(node, ast.ClassDef) else [node]
            if isinstance(node, ast.ClassDef):
                classes.add((path, node.name))
            for part in inside:
                if isinstance(part, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    name = part.name if part is node else f'{node.name}.{part.name}'
                    for line in [part.lineno] + [d.lineno for d in part.decorator_list]:
                        at[path, line] = (path, name)
    return at, classes


def named(calls, at):
    """The recorded calls as [(caller, callee, class)], the first two (file, symbol) and the
    caller None from outside; the class (file, name), None for a function."""
    return [(at[tuple(caller)] if caller else None, at[tuple(callee)], on and tuple(on))
            for caller, callee, on in calls]


def same_class(said, on):
    """A class the page names against the one of the object: a tree in the browser shows
    the name alone."""
    return said == on or (isinstance(said, str) and on is not None and said == on[1])


def compare(boxes, callers, classes, calls, universe=None, runs=()):
    """A tree and the `Called by` lists against the calls that happened, relation by relation.

    `boxes` are (file, [(symbol, class)], is a mention, file of the box above) of the tree,
    the last one None at the root and absent where the screen does not show it; `callers`
    gives, for a symbol, the (file, symbol, [classes]) rows its panel lists, mentions left
    out. `runs` are the (file, symbol) an inherited entry point says it runs: its tree
    starts at them, whoever called them. `universe`, when the scenario is closed, is every
    call any run of it made: what the panel of a symbol that ran lists has to be among them.
    """
    def ran(symbol, cls, came_from):
        return any(callee == symbol and same_class(cls, on) and came_from(caller)
                   for caller, callee, on in calls)
    drawn = {((path, sym), cls) for path, on, mention, *_ in boxes if not mention
             for sym, cls in on if (path, sym) not in classes}
    wrong = sorted((sym, cls) for sym, cls in drawn if not ran(
        sym, cls, lambda caller: sym in runs or caller is None or caller[0] != sym[0]))
    assert not wrong, f'drawn, and it never ran so, called from another file: {wrong}'
    across = {(callee, on) for caller, callee, on in calls if caller is None or caller[0] != callee[0]}
    missing = sorted(a for a in across if not any(d[0] == a[0] and same_class(d[1], a[1]) for d in drawn))
    assert not missing, f'ran, called from another file, and is not drawn so: {missing}'
    for path, on, mention, *above in boxes:
        for sym, cls in on if above and above[0] is not None else ():
            # a call drawn under a box came from the file of that box; a mention did not
            called = ran((path, sym), cls, lambda caller: caller is not None and caller[0] == above[0])
            if (path, sym) not in classes and (path, sym) not in runs:
                assert called != bool(mention), (
                    f'{sym} of {path} on {cls} is drawn under {above[0]} as '
                    f'{"a mention" if mention else "a call"}, and what ran says otherwise')
    for caller, callee, on in calls:
        if caller is not None:
            # a constructor is called through its class
            listed = callers(callee) + (callers((callee[0], callee[1].split('.')[0]))
                                        if callee[1].endswith('.__init__') else [])
            assert any((path, sym) == caller and (not said or any(same_class(c, on) for c in said))
                       for path, sym, said in listed), (
                f'{callee} ran on {on} from {caller}, which `Called by` does not list: {listed}')
    for callee in {callee for _, callee, _ in calls} if universe is not None else ():
        happened = [(caller, on) for caller, to, on in universe if to == callee]
        for path, sym, said in callers(callee):
            for cls in said or [None]:
                assert any(caller == (path, sym) and (cls is None or same_class(cls, on))
                           for caller, on in happened), (
                    f'`Called by` of {callee} lists {sym} of {path}'
                    + (f' for {cls}' if cls else '') + ', and no run made that call')


# What the page computes for one root, in terms a test can compare: the boxes of the call
# tree of the map (`read`), each with the file of the box above and the class every symbol
# runs on; the links of the tree layout (`readTree`), symbol by symbol; and, for every
# symbol, who its panel says calls it and for which classes. Mentions are not calls.
READ = '''
const INDEX = indexCalls(FILES, CALLS);
const named = cls => cls && [FILES[cls[0]].p, cls[1]];
const read = root => {
  const boxes = [], walk = (n, above) => {
    boxes.push([FILES[n.fi].p, n.on.map(([sym, cls]) => [sym, named(cls)]), n.ref, above]);
    n.kids.forEach(kid => walk(kid, FILES[n.fi].p));
  };
  walk(buildCallTree(INDEX, root, DEPTH, KIDS), null);
  return boxes;
};
const readTree = start => {
  const graph = symbolGraph(FILES, symbolLinks(INDEX, () => true), 'out', start), tree = spanTree(graph, graph.root);
  const say = id => { const {i, s, on} = symOf(id); return [FILES[i].p, s, named(on || classOf(INDEX, i, s))]; };
  // an inherited method has no code in the class that was mounted: its box is only the start
  return {boxes: tree.ids.filter(id => !tree.leaves.has(id) && !(start.via && id === graph.root)).map(say),
          links: tree.ids.filter(id => !tree.leaves.has(id)).flatMap(id => graph.links(id)
            .filter(l => !l.leaf && !['has', 'runs', 'ref'].includes(l.k)).map(l => [say(id), say(l.to)]))};
};
const callers = {};
FILES.forEach((f, i) => f.c.flatMap(c => [c[0], ...c[3].map(m => c[0] + '.' + m)]).concat(f.f.map(x => x[0]))
  .forEach(s => { callers[f.p + ' ' + s] = relations(INDEX, i, s).callers.filter(c => c.k !== 'ref')
    .map(c => [FILES[c.i].p, c.s, c.on.map(named)]); }));
'''


def core_of(page=None):
    """The blocks READ needs: the tree layout builds on the two others."""
    return ''.join(viewer_node.block(name, page) for name in ('graph core', 'pure layout geometry', 'tree layout'))


def as_tuples(said):
    """The boxes and the rows of READ with every [file, name] as a tuple."""
    boxes = [(path, [(sym, cls and tuple(cls)) for sym, cls in on], mention, above)
             for path, on, mention, above in said['boxes']]
    return boxes, lambda symbol: [(path, sym, [tuple(c) for c in on])
                                  for path, sym, on in said['callers'][' '.join(symbol)]]


def tree_of(said):
    """The boxes and the links of `readTree`, every one (file, symbol, class or None)."""
    def one(box):
        return box[0], box[1], box[2] and tuple(box[2])
    return [one(b) for b in said['tree']['boxes']], [(one(a), one(b)) for a, b in said['tree']['links']]


def compare_tree(boxes, links, classes, calls):
    """The tree layout against the calls that happened: a box is one symbol on one class of
    object, and a link between two is a call from the first to the second."""
    opened = {box[:2] for box in boxes}
    wrong = [link for link in links if link[1][:2] not in classes and link[0][:2] not in classes
             and not any((caller, callee, on) == (link[0][:2], *(link[1][:2], link[1][2]))
                         for caller, callee, on in calls)]
    assert not wrong, f'the tree says these calls happened, and they did not: {wrong}'
    for caller, callee, on in calls:
        assert callee in opened, f'{callee} ran, and the tree has no box for it'
        # a constructor is called through its class
        names = {callee} | ({(callee[0], callee[1].split('.')[0])} if callee[1].endswith('.__init__') else set())
        assert caller is None or any(a[:2] == caller and b[:2] in names and (b[2] == on or b[:2] != callee)
                                     for a, b in links), f'{caller} called {callee} on {on}, and no link says so'
    ran = {callee for _, callee, _ in calls}
    assert opened - classes <= ran, f'boxes of what did not run: {opened - classes - ran}'


# ---------------------------------------------------------------- Python projects

TOOLS = 'def bad(): return "bad"\ndef good(): return "good"\n'
BASE = '''
from tools import bad
class Base:
    def list(self): return self.go()
    def go(self): return bad()
'''
SUB = '''
from base import Base
from tools import good
class Sub(Base):
    def go(self): return good()
'''
DEEP = '''
from tools import bad
class Base:
    def list(self): return self.render()
    def render(self): return self.go()
    def go(self): return bad()
'''
SHOW = SUB + '''
    def show(self): return self.list()
def go(): return Sub().show()
'''

# name: files, then optionally `root` (the symbol of app.py the tree is opened at, `go`
# when absent) and `silent` (the index cannot know the object, and must then draw nothing
# rather than something that did not run).
CASES = {
    'the object is of a subclass with a hook of its own': {
        'base.py': BASE, 'app.py': SUB + 'def go(): return Sub().list()\n'},
    'the object is of the base class': {
        'base.py': BASE, 'app.py': SUB + 'def go(): return Base().list()\n'},
    'one object of each in the same function': {
        'base.py': BASE, 'app.py': SUB + 'def go(): return Base().list() + Sub().list()\n'},
    'two calls deep in the base class and back': {'base.py': DEEP, 'app.py': SHOW},
    'opened at a method of the subclass': {'base.py': DEEP, 'app.py': SHOW, 'root': 'Sub.show'},
    'a class method calls another through cls': {'base.py': '''
from tools import bad
class Base:
    @classmethod
    def make(cls): return cls.build()
    @classmethod
    def build(cls): return bad()
''', 'app.py': '''
from base import Base
from tools import good
class Sub(Base):
    @classmethod
    def build(cls): return good()
def go(): return Sub.make()
'''},
    'super() hands the same object over': {'base.py': BASE, 'app.py': SUB + '''
    def list(self): return super().list()
def go(): return Sub().list()
'''},
    'the base class is named and given self': {'base.py': BASE, 'app.py': SUB + '''
    def list(self): return Base.list(self)
def go(): return Sub().list()
'''},
    'self under another name': {'base.py': '''
from tools import bad
class Base:
    def list(self):
        me = self
        return me.go()
    def go(self): return bad()
''', 'app.py': SUB + 'def go(): return Sub().list()\n'},
    'the bound method under another name': {'base.py': '''
from tools import bad
class Base:
    def list(self):
        hook = self.go
        return hook()
    def go(self): return bad()
''', 'app.py': SUB + 'def go(): return Sub().list()\n'},
    'the hook on itself and on a new object, in one line': {'base.py': '''
from tools import bad
class Base:
    def list(self): return self.go() + Base().go()
    def go(self): return bad()
''', 'app.py': SUB + 'def go(): return Sub().list()\n'},
    'the hook of the object and the one above it, in one line': {'base.py': BASE, 'app.py': '''
from base import Base
from tools import good
class Sub(Base):
    def work(self): return self.go() + super().go()
    def go(self): return good()
class Leaf(Sub):
    def go(self): return "leaf"
def go(): return Sub().work()
'''},
    'self handed to a class method of another family': {'base.py': '''
from tools import bad, good
class Rules:
    @classmethod
    def check(cls, thing): return cls.rule()
    @classmethod
    def rule(cls): return good()
class Strict(Rules):
    @classmethod
    def rule(cls): return bad()
''', 'app.py': '''
from base import Rules
class Sub:
    def list(self): return Rules.check(self)
def go(): return Sub().list()
'''},
    'inside a lambda and a comprehension': {'base.py': '''
from tools import bad
class Base:
    def list(self): return [(lambda: self.go())() for _ in range(1)]
    def go(self): return bad()
''', 'app.py': SUB + 'def go(): return Sub().list()\n'},
    'a subclass calls the hook on a new object of the base class': {
        'base.py': BASE, 'app.py': SUB + '''
    def list(self): return Base().go() + self.go()
def go(): return Sub().list()
'''},
    'the base class calls the hook on another object of its own class': {'base.py': '''
from tools import bad
class Base:
    def list(self): return Base().go()
    def go(self): return bad()
''', 'app.py': SUB + 'def go(): return Sub().list()\n'},
    'the object changes on the way down': {'base.py': BASE + '''
class Wrap(Base):
    def go(self): return Base().list()
''', 'app.py': 'from base import Wrap\ndef go(): return Wrap().list()\n'},
    'a mixin whose hook only the classes that use it have': {'base.py': '''
class Mixin:
    def list(self): return self.go()
''', 'app.py': '''
from base import Mixin
from tools import bad, good
class Real(Mixin):
    def go(self): return good()
class Fake(Mixin):
    def go(self): return bad()
def go(): return Real().list()
'''},
    'a diamond, one alternative in the file of the caller': {'base.py': '''
from tools import bad
class A:
    def go(self): return bad()
class B(A):
    def work(self): return super().go()
''', 'app.py': '''
from base import A, B
from tools import good
class C(A):
    def go(self): return good()
class D(B, C): pass
def go(): return D().work()
'''},
    'a constructor that hands over to the one of the base': {'base.py': '''
from tools import bad
class Base:
    def __init__(self): self.setup()
    def setup(self): return bad()
''', 'app.py': '''
from base import Base
from tools import good
class Sub(Base):
    def __init__(self): super().__init__()
    def setup(self): return good()
def go(): return Sub()
'''},
    'a constructor only the base class declares': {'base.py': '''
from tools import bad
class Base:
    def __init__(self): self.setup()
    def setup(self): return bad()
''', 'app.py': '''
from base import Base
from tools import good
class Sub(Base):
    def setup(self): return good()
def go(): return Sub()
'''},
    'a constructor that gives an object of another class': {'base.py': '''
from tools import bad
class Other: pass
class Base:
    def __init__(self): self.setup()
    def setup(self): return bad()
class Factory(Base):
    def __new__(cls): return Other()
''', 'app.py': '''
from base import Factory
from tools import good
class Made(Factory): pass
def go():
    Made()
    return good()
'''},
    'a class method the class inherits makes no object': {'base.py': '''
from tools import good
class Base:
    @classmethod
    def make(cls): return good()
''', 'app.py': '''
from base import Base
from tools import bad
class Created(Base):
    def __init__(self): self.record()
    def record(self): return bad()
def go(): return Created.make()
'''},
    'a grandchild uses the hook of the class in between': {'base.py': BASE, 'app.py': SUB + '''
class Leaf(Sub): pass
def go(): return Leaf().list()
'''},
    'only a sibling has a hook of its own': {'base.py': BASE, 'app.py': SUB + '''
class Plain(Base): pass
def go(): return Plain().list()
'''},
    'the class has a method nothing calls': {
        'base.py': BASE.replace('from tools import bad', 'from tools import bad, good'), 'app.py': SUB + '''
class More(Base):
    def other(self): return good()
def go(): return More().list()
'''},
    'super() of a mixin leaves the project for this class and not for another': {'base.py': '''
from tools import bad, good
class Mix:
    def copy(self):
        good()
        return super().copy()
class Fake:
    def copy(self): return bad()
class Other(Mix, Fake): pass
''', 'app.py': '''
from base import Mix
class Real(Mix, dict): pass
def go(): return Real().copy()
'''},
    'an object nobody declared': {'base.py': BASE, 'app.py': SUB + '''
def use(thing): return thing.list()
def go(): return use(Sub())
''', 'silent': True},
}


@pytest.mark.parametrize('name', CASES)
def test_a_tree_draws_what_python_runs_for_the_class_of_the_object(name, tmp_path):
    skip_without_node_binary()
    case = dict(CASES[name], **{'tools.py': TOOLS})
    root, silent = case.pop('root', 'go'), case.pop('silent', False)
    write(tmp_path, case)
    at, classes = declared(case)
    calls = named(python(tmp_path, RUN_APP), at)
    assert {callee[1] for _, callee, _ in calls} & {'bad', 'good'}, 'the case proves nothing'
    index = PyIndex(str(tmp_path), list(case))
    order = {path: n for n, path in enumerate(case)}
    files, edges = [], {}
    for path in case:
        found, functions = index.declarations(path)
        files.append({'p': path, 'c': [[c['name'], 1, 9, c['methods']] for c in found],
                      'f': [[f['name'], 1, 2] for f in functions]})
        inside, across = prep_extra.indexed_calls(index, path, order)
        edges[order[path]] = {'n': inside, 'x': across}
    said = viewer_node.node(f'''const FILES = {json.dumps(files)}, CALLS = {json.dumps(edges)}, DEPTH = 9, KIDS = 99;
{core_of()}{READ}
const entry = {{i: {order["app.py"]}, symbol: {json.dumps(root)}}};
process.stdout.write(JSON.stringify({{callers, boxes: read(entryStarts(INDEX, entry)), tree: readTree(entry)}}));''')
    # only what the root reaches: `go` itself is outside a tree opened at a method
    reached, grew = {('app.py', root)}, True
    while grew:
        more = {callee for caller, callee, _ in calls if caller in reached} - reached
        reached, grew = reached | more, bool(more)
    under = [(caller if caller in reached else None, callee, on) for caller, callee, on in calls
             if callee in reached]
    boxes, callers = as_tuples(said)
    if silent:
        drawn = {(path, sym) for path, on, *_ in boxes for sym, _ in on} - classes
        assert drawn <= {callee for _, callee, _ in under}
        assert {(path, sym) for path, sym, _ in tree_of(said)[0]} - classes <= {c for _, c, _ in under}
        return
    compare(boxes, callers, classes,
            [call for call in under if call[0] is not None or call[1] == ('app.py', root)])
    compare_tree(*tree_of(said), classes, under)


# ---------------------------------------------------------------- a Django project, end to end

SITE = {'settings.py': (
    'SECRET_KEY = "x"\nROOT_URLCONF = "urls"\nALLOWED_HOSTS = ["*"]\n'
    'INSTALLED_APPS = ["django.contrib.contenttypes", "django.contrib.auth", "rest_framework"]\n'),
    'urls.py': '''
from django.urls import include, path
from rest_framework.routers import SimpleRouter

import basex
import mount

router = SimpleRouter()
router.register("d", mount.D, basename="d")
router.register("b", basex.B, basename="b")
router.register("sub", mount.Sub, basename="sub")
router.register("base", basex.Base, basename="base")
router.register("peer", mount.Peer, basename="peer")
urlpatterns = [path("", include(router.urls))]
''', 'basex.py': '''
from django.http import HttpResponse
from rest_framework import viewsets

from tools import bad


class A(viewsets.ViewSet):
    def go(self):
        return bad()


class B(A):
    def list(self, request):
        return HttpResponse(super().go())


class Base(viewsets.ViewSet):
    def list(self, request):
        return HttpResponse(self.render())

    def render(self):
        return self.go()

    def go(self):
        return bad()
''', 'mount.py': '''
from django.http import HttpResponse

from basex import A, B, Base
from tools import good, plain


class C(A):
    def go(self):
        return good()


class D(B, C):
    pass


class Sub(Base):
    def go(self):
        return good()


class Peer(Base):
    def list(self, request):
        return HttpResponse(Base().go() + self.render())

    def go(self):
        return plain()
''', 'tools.py': '''
def bad():
    return "bad"


def good():
    return "good"


def plain():
    return "plain"
'''}
CONFIG = {'repo': 'site', 'commit': '0000000', 'date': '2026-01-01', 'lang': 'en',
          'categories': [{'id': 'code', 'label': 'Code'}], 'rules': [], 'fallback_category': 'code',
          'test_category': 'code', 'entry_points': {'parsers': [{'name': 'django-drf', 'files': []}]}}
# request, the method Django hands it to, and the functions of tools.py it ends in. Between
# them they make every call the project has, so its `Called by` lists are closed.
REQUESTS = [('GET', '/d/', 'D.list', {'good'}), ('GET', '/sub/', 'Sub.list', {'good'}),
            ('GET', '/base/', 'Base.list', {'bad'}), ('GET', '/peer/', 'Peer.list', {'bad', 'plain'}),
            ('GET', '/b/', 'B.list', {'bad'})]


@pytest.fixture(scope='module')
def site(tmp_path_factory):
    """The project, what each request ran in it, and its map as one HTML page."""
    pytest.importorskip('django')
    pytest.importorskip('rest_framework')
    skip_without_node()
    root, out = tmp_path_factory.mktemp('site'), tmp_path_factory.mktemp('built')
    write(root, SITE)
    at, classes = declared(SITE)
    ran = python(root, RUN_REQUESTS, json.dumps([r[:2] for r in REQUESTS]))
    for (_, _, answers, ends), one in zip(REQUESTS, ran):
        one['calls'] = named(one['calls'], at)
        assert (one['status'], one['answers']) == (200, answers)
        assert {s for _, (path, s), _ in one['calls'] if path == 'tools.py'} == ends
    (out / 'config.json').write_text(json.dumps(CONFIG), encoding='utf-8')
    built = subprocess.run(
        [sys.executable, os.path.join(REPO_ROOT, 'pipeline', 'build.py'), '--repo', str(root),
         '--config', str(out / 'config.json'), '--out', str(out / 'map.html'),
         '--extract-out', str(out / 'extract'), '--strict'],
        capture_output=True, text=True, encoding='utf-8')
    assert built.returncode == 0, built.stderr
    page = (out / 'map.html').read_text(encoding='utf-8')
    data = json.loads(viewer_node.EMBEDDED.search(page).group(2))
    return {'page': page, 'ran': ran, 'classes': classes,
            'all': [call for one in ran for call in one['calls']],
            'runs': {entry['symbol']: {(data['files'][at]['p'], symbol) for at, symbol in entry.get('runs', ())}
                     for entry in data['entry_points']}}


@pytest.mark.parametrize('request_at', range(len(REQUESTS)))
def test_the_page_opens_what_answered_and_draws_what_ran(site, request_at):
    """The functions of the built page, under node, on the data embedded in that page."""
    verb, address, answers, _ = REQUESTS[request_at]
    page = site['page']
    depth, kids = re.search(r'const TREE_DEPTH\s*=\s*(\d+),\s*TREE_KIDS\s*=\s*(\d+)', page).groups()
    said = viewer_node.node(f'''const DATA = {viewer_node.EMBEDDED.search(page).group(2)}, FILES = DATA.files, CALLS = DATA.calls;
const DEPTH = {depth}, KIDS = {kids};
{core_of(page)}{READ}
const hit = rankSearch(searchEntries(FILES, DATA.entry_points, DATA.ucs, i => false, DATA.outside_routes), {json.dumps(f"{verb} {address}")})[0];
const entry = DATA.entry_points[hit.j];
process.stdout.write(JSON.stringify({{kind: hit.k, symbol: entry.symbol, callers,
  boxes: read(entryStarts(INDEX, entry)),
  tree: readTree({{...entry, cls: [entry.i, entry.symbol.split('.')[0]]}})}}));''')
    assert (said['kind'], said['symbol']) == ('ep', answers)
    compare(*as_tuples(said), site['classes'], site['ran'][request_at]['calls'], site['all'],
            site['runs'][answers])
    compare_tree(*tree_of(said), site['classes'], site['ran'][request_at]['calls'])


# Typing in the search box and reading the screen. `Called by` is read off the panel of each
# symbol, which the search opens too.
BROWSE = '''async ([query, symbols]) => {
  const files = JSON.parse(document.getElementById('data').textContent).files;
  const input = document.getElementById('search'), results = document.getElementById('results');
  const type = text => { input.value = text; input.dispatchEvent(new Event('input', {bubbles: true})); };
  document.getElementById('lmap').click();
  type(query);
  input.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
  const detail = document.getElementById('dbody');
  const out = {symbol: (detail.querySelector('.sym') || {}).textContent, callers: {},
               shown: results.style.display,
               boxes: [...document.querySelectorAll('#map g[data-i] title')].map(t => t.textContent.split('\\n'))};
  // the same entry point as a tree: a box says its file, its symbol and the class of the object
  document.getElementById('ltree').click();
  out.tree = [...document.querySelectorAll('#map .tbox title')].map(t => {
    const [where, object] = t.textContent.split(' · object: '), [path, name] = where.split(' : ');
    return [path, name, object || (name.includes('.') ? name.split('.')[0] : null)];
  });
  out.closed = [...document.querySelectorAll('#map .tchip title')].filter(t => t.textContent !== 'close').length;
  document.getElementById('lmap').click();
  for (const [path, symbol] of symbols){
    type(symbol);
    const row = [...results.querySelectorAll('button[data-z]')].find(b =>
      b.querySelector('.p') && b.querySelector('.p').textContent === path && b.lastChild.previousSibling.textContent === symbol);
    if (!row){ out.callers[path + ' ' + symbol] = null; continue; }
    row.click();
    const lists = detail.querySelectorAll('ul');
    out.callers[path + ' ' + symbol] = [...lists[1].querySelectorAll('li')].map(li => {
      const a = li.querySelector('a.symlink');
      return [a.dataset.opensym ? files[+a.dataset.opensym].p : path, a.dataset.sym || a.dataset.selsym,
              li.textContent];
    });
  }
  return out;
}'''


@pytest.fixture(scope='module')
def browser():
    sync_api = pytest.importorskip('playwright.sync_api')
    with sync_api.sync_playwright() as pw:
        try:
            chromium = pw.chromium.launch(
                executable_path=os.environ.get('MATRYOSHKER_CHROMIUM') or None,
                args=['--no-sandbox', '--disable-dev-shm-usage'])
        except sync_api.Error:
            pytest.skip('no Chromium available to Playwright')
        yield chromium
        chromium.close()


def opened(browser, html, errors):
    """The map in a tab. It is handed over in memory: no file is opened, nothing leaves."""
    page = browser.new_page()
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.route('**/*', lambda route: route.fulfill(
        status=200, content_type='text/html; charset=utf-8', body=html)
        if route.request.url == 'http://map.test/' else route.abort())
    page.goto('http://map.test/')
    return page


def changed(html, change):
    """The map with its embedded data changed in place by `change`."""
    data = viewer_node.EMBEDDED.search(html)
    embedded = json.loads(data.group(2))
    change(embedded)
    return html.replace(data.group(2), json.dumps(embedded).replace('<', '\\u003c'))


def file_at(embedded, path):
    return [f['p'] for f in embedded['files']].index(path)


def on_screen(seen, classes):
    """What BROWSE read, as `compare` takes it. A box says its file, then its symbols: a
    method says the class of its object after its name when that is not its own class,
    and a mention ends with a line in brackets. A row of `Called by` says the same way
    which classes it holds for. Only the name of a class is on screen."""
    said = re.compile(r'when the object is a ([\w, ]+)')

    def own(path, sym):
        return sym.split('.')[0] if '.' in sym or (path, sym) in classes else None
    boxes = [(lines[0], [(text.split(' · ')[0], (said.search(text) or [0, own(lines[0], text)])[1])
                         for text in lines[1:] if not text.startswith('(')],
              lines[-1].startswith('(')) for lines in seen['boxes']]

    def callers(symbol):
        listed = seen['callers'][' '.join(symbol)]
        assert listed is not None, f'the search does not find {symbol}'
        return [(path, name, said.search(text).group(1).split(', ') if said.search(text) else [])
                for path, name, text in listed if 'mentioned' not in text]
    return boxes, callers


@pytest.mark.parametrize('request_at', range(len(REQUESTS)))
def test_the_browser_opens_what_answered_and_draws_what_ran(site, browser, request_at):
    verb, address, answers, _ = REQUESTS[request_at]
    calls = site['ran'][request_at]['calls']
    errors = []
    page = opened(browser, site['page'], errors)
    wanted = sorted({callee for _, callee, _ in calls}
                    | {(path, s.split('.')[0]) for _, (path, s), _ in calls if s.endswith('.__init__')})
    seen = page.evaluate(BROWSE, [f'{verb} {address}', wanted])
    page.close()
    assert errors == []
    assert (seen['symbol'], seen['shown']) == (answers, 'none')
    boxes, callers = on_screen(seen, site['classes'])
    assert boxes, 'no call tree on screen'
    compare(boxes, callers, site['classes'], calls, site['all'], site['runs'][answers])
    # the tree has one box for each symbol and class of object: exactly the ones that ran. An
    # inherited method has no code in the class that was mounted: its box is only the start
    start, tree = seen['tree'][0], {tuple(box) for box in seen['tree']}
    assert start[1] == answers and (start[0], answers.split('.')[0]) in site['classes'] and not seen['closed']
    ran = {(*callee, on and on[1]) for _, callee, on in calls}
    if (start[0], answers) not in {callee for _, callee, _ in calls}:
        tree.discard(tuple(start))
    assert {box for box in tree if box[:2] not in site['classes']} == ran


# Routes as a parser writes them when the text of an address does not say what it takes
# (data-contract 6.1): a rule as the fourth item, and addresses answered outside the map.
RULES = [('GET /obj/<pk>/', 'bad', [[90, '/obj/<pk>/', ['GET'], r'obj/(\d+)/']]),
         ('GET /obj/<slug:name>/', 'good', [[91, '/obj/<slug:name>/', ['GET']]]),
         ('GET /same/', 'plain', [[93, '/same/', ['GET']]]),
         ('GET /odd/<x>/', 'bad', [[94, '/odd/<x>/', ['GET'], '']]),
         ('GET /odd/<slug:x>/', 'good', [[95, '/odd/<slug:x>/', ['GET']]]),
         ('GET /Case/', 'bad', [[96, '/Case/', ['GET']]]), ('GET /case/', 'good', [[97, '/case/', ['GET']]]),
         ('GET /bar/', 'bad', [[98, '/bar/', ['GET']]]), ('GET /bar', 'good', [[99, '/bar', ['GET']]])]
TYPE = '''([text, keys]) => {
  const input = document.getElementById('search'), results = document.getElementById('results');
  document.getElementById('dbody').innerHTML = '';
  input.value = text;
  input.dispatchEvent(new Event('input', {bubbles: true}));
  const rows = [...results.querySelectorAll('button[data-z]')].map(b => [b.className, b.textContent]);
  for (const key of keys) input.dispatchEvent(new KeyboardEvent('keydown', {key, bubbles: true}));
  return {rows, open: results.style.display === 'block',
          symbol: (document.querySelector('#dbody .sym') || {}).textContent || null,
          why: (document.querySelector('#dbody .brokenrow') || {}).textContent || null,
          boxes: document.querySelectorAll('#world g[data-i], #world .tbox').length,
          drawn: [...document.querySelectorAll('#world text')].map(t => t.textContent)};
}'''


def test_the_browser_says_where_an_address_goes_before_it_opens_anything(site, browser):
    def more_routes(embedded):
        tools = file_at(embedded, 'tools.py')
        embedded['entry_points'] += [{'label': label, 'kind': 'http', 'i': tools, 'symbol': symbol,
                                      'route': routes[0][1], 'ucs': [], 'routes': routes}
                                     for label, symbol, routes in RULES]
        # a citation of a name the file does not have, as the pipeline marks it
        embedded['entry_points'].append({'label': 'Wipes the disk', 'kind': 'other', 'i': tools,
                                         'symbol': 'gone', 'route': None, 'ucs': [], 'broken': 'no_symbol'})
        embedded['outside_routes'] = [[92, '/same/', []]]
    errors = []
    page = opened(browser, changed(site['page'], more_routes), errors)

    def typed(text, *keys):
        return page.evaluate(TYPE, [text, list(keys)])
    assert typed('/obj/42/', 'Enter')['symbol'] == 'bad'
    assert typed('/obj/foo/', 'Enter')['symbol'] == 'good'
    # what answers is first; the other only looks like the address
    assert [text for _, text in typed('/obj/foo/')['rows']] == [
        'entry pointGET /obj/<slug:name>/tools.py', 'entry pointGET /obj/<pk>/tools.py']
    # the case and the slash at the end are part of an address
    assert [typed(address, 'Enter')['symbol'] for address in ('GET /case/', 'GET /Case/', '/bar/', '/bar')] == [
        'good', 'bad', 'bad', 'good']
    # nothing takes the address as it was typed: the list says so, and Enter alone opens nothing
    near = typed('GET /CASE/', 'Enter')
    assert near['rows'][0] == ['note on', '!nothing on this map is known to answer exactly GET /CASE/: '
                                          'what follows only looks like it']
    assert [text for _, text in near['rows'][1:]] == [
        'entry pointGET /Case/tools.py', 'entry pointGET /case/tools.py']
    assert (near['open'], near['symbol']) == (True, None)
    assert typed('GET /CASE/', 'ArrowDown', 'Enter')['symbol'] == 'bad'
    # code outside the map answers first: the list says so, and Enter alone opens nothing
    outside = typed('/same/', 'Enter')
    assert outside['rows'][0] == ['note on', '!/same/ is answered by code outside this map']
    assert (outside['open'], outside['symbol']) == (True, None)
    assert typed('/same/', 'ArrowDown', 'Enter')['symbol'] == 'plain'
    # a rule that could not be written: its route may answer, and the next one may too
    unsure = typed('GET /odd/x/', 'Enter')
    assert unsure['rows'][0][1] == '!GET /odd/<x>/ may answer this address first: its pattern could not be read'
    assert [text for _, text in unsure['rows'][1:]] == [
        'entry pointGET /odd/<x>/tools.py', 'entry pointGET /odd/<slug:x>/tools.py']
    assert (unsure['open'], unsure['symbol']) == (True, None)
    # an entry point that cites a name its file does not have says so, and has no tree:
    # the calls of the rest of the file are not its calls
    broken = typed('gone', 'Enter')
    assert (broken['symbol'], broken['why'], broken['boxes']) == (
        'gone', 'the file does not declare this name', 0)
    assert broken['drawn'][1:] == ['the file does not declare this name']
    assert typed('/obj/42/', 'Enter')['boxes'] == 1
    page.close()
    assert errors == []


# ---------------------------------------------------------------- selections, as a reader makes them

STORY = 'Reader lists what is there'
EMBEDDED = "() => JSON.parse(document.getElementById('data').textContent)"


def with_stories(embedded):
    """Two use-cases as the pipeline writes them (data-contract 7.4). The only hop of the
    second is in basex.py, and its stack goes on into tools.py, which no hop cites."""
    frame = {'e': 'call', 'r': '', 'reg': '', 'st': 'inferred', 'en': '', 'sr': '', 'why': '', 'ok': True}
    base, tools = file_at(embedded, 'basex.py'), file_at(embedded, 'tools.py')
    story = {'actor': 'Reader', 'goal': '', 'seam': False, 'rules': [], 'status': 'inferred'}
    embedded['ucs'] = [
        dict(story, name='Reader borrows', hops=[{'i': file_at(embedded, 'mount.py'), 's': 'Sub.go', 'r': 'lends'}]),
        dict(story, name=STORY, hops=[{'i': base, 's': 'Base.list', 'r': 'answers'}], frames=[
            dict(frame, id='S1', parent=None, e='entry', i=base, s='Base.list', d=0, proof='entry'),
            dict(frame, id='S2', parent='S1', i=tools, s='bad', d=1, proof='import')])]


CHOOSE_STORY = '#uclist .uc[data-j="1"]'


@pytest.fixture
def stories(site, browser):
    """The map of the site with those use-cases, in a tab, drawn as a map of its files: what
    these tests read is that drawing. No error of the page goes unseen."""
    errors = []
    page = opened(browser, changed(site['page'], with_stories), errors)
    page.click('#lmap')
    page.click('#bpac')
    yield page
    page.close()
    assert errors == []


def test_the_browser_draws_in_flow_the_selection_made_last(stories):
    """A use-case, an entry point and a call tree may be chosen one over the other. Flow draws
    the one chosen last, falls back on what is left when that one is cleared, and has its
    crumb for as long as there is something to draw (data-contract 13.4)."""
    page = stories
    first = int(page.get_attribute('#eplist .ep >> nth=0', 'data-ep'))
    entry = page.evaluate(EMBEDDED)['entry_points'][first]['label']

    def title():
        return page.text_content('#world .classhdr')
    assert not page.is_visible('#bflow')
    page.click('#eplist .ep >> nth=0')
    page.click('#bflow')
    assert entry in title()
    # the use-case over the entry point, which stays chosen
    page.click(CHOOSE_STORY)
    assert title() == STORY and page.is_visible('#bep')
    # a call tree opened from a symbol over the use-case; the entry point makes way for it
    page.fill('#search', 'plain')
    page.press('#search', 'Enter')
    page.click('#dbody [data-tree="sym"]')
    assert 'tools.py · plain' in title() and not page.is_visible('#bep')
    # the tree is cleared: the use-case is what is left
    page.click('#btree')
    assert title() == STORY
    # the entry point over the use-case, which stays chosen
    page.click('#eplist .ep >> nth=0')
    assert entry in title() and page.is_visible('#ucclear')
    # cleared one by one, down to nothing to draw
    page.click('#bep')
    assert title() == STORY and page.is_visible('#bflow')
    page.click('#ucclear')
    assert STORY not in title() and not page.is_visible('#bflow')
    assert page.locator('#world g[data-i]').count() == 0


def test_the_browser_lists_a_use_case_under_the_files_of_its_hops_only(stories):
    """`Use-cases passing here` is curated: the stack of a use-case adds no file to it. While
    a use-case is chosen, the panel of any file opens with the way back to it, the only one
    there is from a file that is only in its stack (data-contract 7.4, 13.5)."""
    page = stories
    embedded = page.evaluate(EMBEDDED)

    def panel(path):
        """The use-cases the panel of a file links to, and whether its first line holds one."""
        page.click(f'#world .node[data-i="{file_at(embedded, path)}"]')
        return page.evaluate("""() => { const body = document.getElementById('dbody');
            return [[...body.querySelectorAll('[data-setuc]')].map(a => a.textContent),
                    !!body.firstElementChild.querySelector('[data-setuc]')]; }""")
    assert panel('tools.py') == [[], False]
    assert panel('basex.py') == [[STORY], False]
    page.click(CHOOSE_STORY)
    assert panel('basex.py') == [[STORY, STORY], True]
    assert panel('tools.py') == [[STORY], True]
    assert page.text_content('#dbody > :first-child') == f'Use-case: {STORY}'
    page.click('#dbody [data-setuc]')
    assert (page.text_content('#dtitle'), page.text_content('#dbody strong')) == ('Use-case', STORY)


def test_the_browser_keeps_a_stack_under_the_crumbs_when_the_window_changes(stories):
    """A stack is read from the top: every fit pins its top under the crumbs instead of
    centring it, a change of the window included (data-contract 13.5)."""
    page = stories
    page.click(CHOOSE_STORY)
    page.click('#bflow')
    page.click('#world [data-stacktoggle]')

    def top():
        return page.evaluate("""() => { const world = document.getElementById('world');
            const at = world.transform.baseVal.consolidate().matrix;
            return Math.round(world.getBBox().y * at.d + at.f); }""")
    assert top() == 56
    page.set_viewport_size({'width': 1000, 'height': 500})
    page.wait_for_function('() => window.innerHeight === 500')
    assert top() == 56


def test_the_browser_opens_the_entry_points_and_has_no_panel_for_none(site, browser):
    """A map with entry points shows them open; one with none has no header, no filter and
    no list (data-contract 13.3)."""
    errors = []
    page = opened(browser, site['page'], errors)
    assert page.is_visible('#ephdr:not(.closed)') and page.is_visible('#eplist .ep')
    page.close()
    page = opened(browser, changed(site['page'], lambda embedded: embedded.update(entry_points=[])), errors)
    assert not any(page.is_visible(part) for part in ('#ephdr', '#epfilter', '#eplist'))
    page.close()
    assert errors == []


def built(root, out, config, *more):
    """The map of the project at `root`, built strictly into `out`, as one HTML page."""
    write(out, {'config.json': json.dumps(config)})
    done = subprocess.run(
        [sys.executable, os.path.join(REPO_ROOT, 'pipeline', 'build.py'), '--repo', str(root),
         '--config', str(out / 'config.json'), '--out', str(out / 'map.html'),
         '--extract-out', str(out / 'extract'), '--strict', *more],
        capture_output=True, text=True, encoding='utf-8')
    assert done.returncode == 0, done.stderr
    return (out / 'map.html').read_text(encoding='utf-8')


# ---------------------------------------------------------------- an address, as it is pasted

ANSWERS = ('accent', 'under', 'slash', 'escaped', 'percent', 'space', 'rest')
PASTED_SITE = {'settings.py': 'SECRET_KEY = "x"\nROOT_URLCONF = "urls"\nALLOWED_HOSTS = ["*"]\n',
               'urls.py': '''
from django.urls import path, re_path

import views

urlpatterns = [
    path("café/", views.accent),
    path("café/<str:name>/", views.under),
    path("a/b/", views.slash),
    path("a%2Fb/", views.escaped),
    path("100%/", views.percent),
    path("x y/", views.space),
    re_path(r"^(?P<rest>.*)$", views.rest),
]
''', 'views.py': 'from django.http import HttpResponse\n' + ''.join(
    f'\n\ndef {name}(request, **kwargs):\n    return HttpResponse("{name}")\n' for name in ANSWERS)}
# An address as a browser shows it, and the view that answers it: every route is tried
# before the one that takes anything, so that one answers whatever is read another way.
PASTED = {'/caf%C3%A9/': 'accent', '/caf%C3%A9/100%/': 'under', '/a%2Fb/': 'slash',
          '/a%252Fb/': 'escaped', '/100%25/': 'percent', '/x%20y/': 'space', '/caf%E9/': 'rest'}
RUN_PASTED = '''
import json, os, sys
os.environ["DJANGO_SETTINGS_MODULE"] = "settings"
import django
django.setup()
from django.test import Client
print(json.dumps({address: Client().get(address).content.decode() for address in json.loads(sys.argv[1])}))
'''


def test_the_page_reads_a_pasted_address_as_django_reads_the_request(tmp_path):
    """Django matches its routes against the path of a request with the `%XX` of the address
    read as UTF-8, once, and left alone where they are not. The page has to find the same
    view for the address pasted whole, scheme and host included."""
    pytest.importorskip('django')
    skip_without_node()
    root, out = tmp_path / 'site', tmp_path / 'built'
    write(root, PASTED_SITE)
    served = python(root, RUN_PASTED, json.dumps(list(PASTED)))
    assert served == PASTED
    page = built(root, out, CONFIG)
    said = viewer_node.node(f'''const DATA = {viewer_node.EMBEDDED.search(page).group(2)};
{viewer_node.block('graph core', page)}
const entries = searchEntries(DATA.files, DATA.entry_points, DATA.ucs, i => false, DATA.outside_routes);
const first = text => {{ const hit = rankSearch(entries, text)[0]; return hit.k === 'ep' ? DATA.entry_points[hit.j].symbol : hit.k; }};
process.stdout.write(JSON.stringify(Object.fromEntries({json.dumps(list(PASTED))}.map(a => [a, first('http://map.test' + a)]))));''')
    assert said == served


# ---------------------------------------------------------------- a method, as it is cited

CITED_SITE = {'base.py': '''
from tools import bad


class Base:
    def hook(self):
        return self.step()

    def step(self):
        return bad()
''', 'app.py': '''
from base import Base
from tools import good


class Owner:
    def work(self):
        return good()


class Sub(Base):
    def step(self):
        return good()
''', 'tools.py': TOOLS}
# What a use-case may cite as the place its story enters the code, and the class of app.py
# Python is asked to run that method on: a method with its class, by its name alone, and
# through a class that inherits it. The last one is cited as a hop only: the first hop of a
# use-case that declares no entry point is its entry point.
CITED = {'app.py:Owner.work': 'Owner', 'app.py:work': 'Owner', 'app.py:Sub.hook': 'Sub',
         'app.py:step': 'Sub'}
HOP_ONLY = 'app.py:step'
RUN_CITED = WATCH + '''
import app
out = []
for cls, method in json.loads(sys.argv[1]):
    calls, thing = [], getattr(app, cls)()
    sys.setprofile(watching(calls))
    try:
        getattr(thing, method)()
    finally:
        sys.setprofile(None)
    out.append(calls)
print(json.dumps(out))
'''


@pytest.fixture(scope='module')
def cited(tmp_path_factory):
    """The project, the map a strict build makes of it with one use-case for each
    citation, and what Python ran for each."""
    skip_without_node()
    root, out = tmp_path_factory.mktemp('cited'), tmp_path_factory.mktemp('built')
    write(root, CITED_SITE)
    at, classes = declared(CITED_SITE)
    ran = python(root, RUN_CITED, json.dumps(
        [[cls, citation.split(':')[1].split('.')[-1]] for citation, cls in CITED.items()]))
    write(out, {'ucs.json': json.dumps([
        {'name': citation, 'hops': [citation], 'entry_points': [] if citation == HOP_ONLY else [citation]}
        for citation in CITED])})
    page = built(root, out, dict(CONFIG, entry_points={'parsers': []}), '--ucs', str(out / 'ucs.json'))
    return {'page': page, 'classes': classes,
            'ran': {citation: named(calls, at) for citation, calls in zip(CITED, ran)}}


@pytest.mark.parametrize('citation', CITED)
def test_the_tree_of_a_cited_method_draws_what_python_runs(cited, citation):
    """A citation the strict build takes names a method Python can run, and the tree of
    its entry point is that run: the method where it is declared, on an object of the
    class that was cited."""
    page, calls = cited['page'], cited['ran'][citation]
    assert any(callee[0] == 'tools.py' for _, callee, _ in calls), 'the case proves nothing'
    depth, kids = re.search(r'const TREE_DEPTH\s*=\s*(\d+),\s*TREE_KIDS\s*=\s*(\d+)', page).groups()
    said = viewer_node.node(f'''const DATA = {viewer_node.EMBEDDED.search(page).group(2)}, FILES = DATA.files, CALLS = DATA.calls;
const DEPTH = {depth}, KIDS = {kids};
{core_of(page)}{READ}
const entry = DATA.entry_points.find(e => e.ucs.includes({json.dumps(citation)})), root = entryStarts(INDEX, entry);
const starts = (root.starts || []).map(s => [root.i, s]).concat(root.more || []).map(([i, s]) => [FILES[i].p, s]);
process.stdout.write(JSON.stringify({{starts, callers, boxes: read(root),
  tree: readTree({{...entry, cls: [entry.i, entry.symbol.split('.')[0]]}})}}));''')
    # the tree starts where the page says the cited method is, whoever called it
    compare(*as_tuples(said), cited['classes'], calls, runs=[tuple(start) for start in said['starts']])
    compare_tree(*tree_of(said), cited['classes'], calls)


# ---------------------------------------------------------------- an address a route may take

DOUBT_SITE = {'settings.py': PASTED_SITE['settings.py'], 'urls.py': '''
import os

from django.urls import include, path, re_path
from rest_framework.routers import SimpleRouter

import views

router = SimpleRouter()
router.register(os.environ.get("SHELF", "books"), views.Books, basename="book")

urlpatterns = [
    path("first/", views.first),
    path("api/", include(router.urls)),
    path("docs/", views.docs),
    re_path(r"^(?P<rest>.*)$", views.rest),
]
''', 'views.py': '''
from django.http import HttpResponse
from rest_framework import viewsets
from rest_framework.response import Response


class Books(viewsets.ViewSet):
    def list(self, request):
        return Response()

    def retrieve(self, request, pk=None):
        return Response()


def first(request):
    return HttpResponse()


def docs(request):
    return HttpResponse()


def rest(request, rest=None):
    return HttpResponse()
'''}
# An address and what Django resolves it to. The viewset is registered at a prefix only the
# run knows, so the map shows its routes without knowing what they take. SETTLED are the
# addresses no route of that router can take: one that Django tries before them answers,
# or they are not under the mount of the router.
DOUBT = {'/first/': 'first', '/api/books/': 'Books.list', '/api/books/7/': 'Books.retrieve',
         '/api/7/': 'rest', '/docs/': 'docs', '/other/': 'rest'}
SETTLED = ('/first/', '/docs/', '/other/')
RUN_RESOLVED = '''
import json, os, sys
os.environ["DJANGO_SETTINGS_MODULE"] = "settings"
import django
django.setup()
from django.urls import resolve
def name(view):
    return f"{view.cls.__name__}.{view.actions['get']}" if hasattr(view, "actions") else view.__name__
print(json.dumps({address: name(resolve(address).func) for address in json.loads(sys.argv[1])}))
'''


def test_the_page_names_no_later_route_for_an_address_an_unread_one_may_take(tmp_path):
    """Django asks its routes in order. Where one of them is on the map without its pattern,
    the page cannot tell which addresses under its mount it takes, whatever its text looks
    like: for those it names no route that comes later as the one that answers, and says
    that it does not know. Everywhere else it names the view Django resolves."""
    pytest.importorskip('rest_framework')
    skip_without_node()
    root, out = tmp_path / 'site', tmp_path / 'built'
    write(root, DOUBT_SITE)
    resolved = python(root, RUN_RESOLVED, json.dumps(list(DOUBT)))
    assert resolved == DOUBT
    page = built(root, out, CONFIG)
    said = viewer_node.node(f'''const DATA = {viewer_node.EMBEDDED.search(page).group(2)};
{viewer_node.block('graph core', page)}
const entries = searchEntries(DATA.files, DATA.entry_points, DATA.ucs, i => false, DATA.outside_routes);
const first = text => {{ const hit = rankSearch(entries, text)[0]; return hit.k === 'ep' ? DATA.entry_points[hit.j].symbol : hit.why; }};
process.stdout.write(JSON.stringify(Object.fromEntries({json.dumps(list(DOUBT))}.map(a => [a, first(a)]))));''')
    assert said == {address: view if address in SETTLED else 'unsure'
                    for address, view in resolved.items()}
