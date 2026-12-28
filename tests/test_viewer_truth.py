"""test_viewer_truth.py — the call trees and `Called by` of the viewer against what really ran.

Two levels, both run for real under a profiler that records every function of the project
that was called and who called it.

Small Python projects are indexed and handed to the graph core of the template under node.
A Django project answers real requests; the complete HTML is built by the pipeline, the
address of each request is searched for in that page, and what opens is compared with the
request: once with the functions of the page run under node, and once in headless Chromium,
typing in the search box and reading the screen. The last one needs Playwright, which the
suite does not: it is skipped without it.

In both, a tree may not draw a function that did not run, has to draw every function that
was called from another file, and every call that happened has to be in `Called by`.

Reference: docs/data-contract.md, sections 8, 13.4 and 13.7.
"""
import ast
import json
import os
import re
import subprocess
import sys

import pytest

from conftest import REPO_ROOT, VIEWER_TEMPLATE, skip_without_node, skip_without_node_binary
from pipeline import prep_extra
from pipeline.pyindex import PyIndex

# Records [caller, callee] for every call of a function of the project, each as
# [file, first line]; the caller is null when the call came from outside the project. A
# lambda or a comprehension counts as the function that holds it.
WATCH = '''
import json, os, sys
sys.path.insert(0, os.getcwd())
sys.dont_write_bytecode = True
here = os.getcwd() + os.sep
def where(frame):
    code = frame.f_code
    if code.co_filename.startswith(here):
        return [os.path.relpath(code.co_filename, here).replace(os.sep, "/"), code.co_firstlineno]
def watching(calls):
    def watch(frame, event, _arg):
        if event != "call" or frame.f_code.co_name.startswith("<") or not where(frame):
            return
        host = frame.f_back
        while host is not None and host.f_code.co_name.startswith("<") and where(host):
            host = host.f_back
        calls.append([host and where(host), where(frame)])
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


def write(root, files):
    for name, text in files.items():
        (root / name).write_text(text, encoding='utf-8')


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
    """The recorded calls as [(caller, callee)], each (file, symbol); caller None from outside."""
    return [(at[tuple(caller)] if caller else None, at[tuple(callee)]) for caller, callee in calls]


def compare(boxes, callers, classes, calls):
    """A tree and the `Called by` lists against the calls that happened.

    `boxes` are (file, symbols, is a mention) of the tree; `callers` gives, for a symbol,
    the (file, symbol) pairs its panel lists.
    """
    ran = {callee for _, callee in calls}
    drawn = {(path, sym) for path, syms, mention in boxes if not mention for sym in syms} - classes
    assert drawn <= ran, f'drawn, and it never ran: {sorted(drawn - ran)}'
    across = {callee for caller, callee in calls if caller is None or caller[0] != callee[0]}
    assert across <= drawn, f'ran, called from another file, and is not drawn: {sorted(across - drawn)}'
    for caller, callee in calls:
        if caller is not None:
            # a constructor is called through its class
            listed = callers(callee) + (callers((callee[0], callee[1].split('.')[0]))
                                        if callee[1].endswith('.__init__') else [])
            assert caller in listed, f'{callee} ran from {caller}, which `Called by` does not list'


def core_of(page):
    blocks = [re.search(f'// --- {name}.*?// --- end {name} ---', page, re.S)
              for name in ('graph core', 'pure layout geometry', 'tree layout')]
    assert all(blocks), 'a block of the viewer lost its sentinels'
    return '\n'.join(block.group(0) for block in blocks)


def node(folder, script):
    path = folder / 'run.js'
    path.write_text(script, encoding='utf-8')
    out = subprocess.run(['node', str(path)], capture_output=True, text=True, encoding='utf-8')
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


# What the page computes for one root, in terms a test can compare: the boxes of the call
# tree of the map (`read`), those of the tree layout, one symbol each (`readTree`), and, for every symbol, who its panel says calls it. Mentions are not calls.
READ = '''
const INDEX = indexCalls(FILES, CALLS);
const read = root => {
  const boxes = [], walk = n => { boxes.push([FILES[n.fi].p, n.syms.concat(n.body || []), n.ref]); n.kids.forEach(walk); };
  walk(buildCallTree(INDEX, root, DEPTH, KIDS));
  return boxes;
};
const readTree = start => {
  const graph = symbolGraph(FILES, symbolLinks(INDEX, () => true), 'out', start), tree = spanTree(graph, graph.root);
  // an inherited method has no code in the class that was mounted: its box is only the start
  return tree.ids.filter(id => !(start.via && id === graph.root))
    .map(id => [FILES[symOf(id).i].p, [symOf(id).s], tree.leaves.has(id)]);
};
const callers = {};
FILES.forEach((f, i) => f.c.flatMap(c => [c[0], ...c[3].map(m => c[0] + '.' + m)]).concat(f.f.map(x => x[0]))
  .forEach(s => { callers[f.p + ' ' + s] = relations(INDEX, i, s).callers.filter(c => c.k !== 'ref').map(c => [FILES[c.i].p, c.s]); }));
'''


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
    assert {callee[1] for _, callee in calls} & {'bad', 'good'}, 'the case proves nothing'
    index = PyIndex(str(tmp_path), list(case))
    order = {path: n for n, path in enumerate(case)}
    files, edges = [], {}
    for path in case:
        found, functions = index.declarations(path)
        files.append({'p': path, 'c': [[c['name'], 1, 9, c['methods']] for c in found],
                      'f': [[f['name'], 1, 2] for f in functions]})
        inside, across = prep_extra.indexed_calls(index, path, order)
        edges[order[path]] = {'n': inside, 'x': across}
    with open(VIEWER_TEMPLATE, encoding='utf-8') as fh:
        core = core_of(fh.read())
    said = node(tmp_path, f'''const FILES = {json.dumps(files)}, CALLS = {json.dumps(edges)}, DEPTH = 9, KIDS = 99;
{core}{READ}
const entry = {{i: {order["app.py"]}, symbol: {json.dumps(root)}}};
process.stdout.write(JSON.stringify({{callers, drawings: [read(entryStarts(INDEX, entry)), readTree(entry)]}}));''')
    # only what the root reaches: `go` itself is outside a tree opened at a method
    reached, grew = {('app.py', root)}, True
    while grew:
        more = {callee for caller, callee in calls if caller in reached} - reached
        reached, grew = reached | more, bool(more)
    under = [(caller if caller in reached else None, callee) for caller, callee in calls
             if callee in reached]
    for boxes in said['drawings']:
        if silent:
            drawn = {(p, s) for p, syms, _ in boxes for s in syms} - classes
            assert drawn <= {callee for _, callee in under}
            continue
        compare([tuple(box) for box in boxes],
                lambda symbol: [tuple(c) for c in said['callers'][' '.join(symbol)]], classes,
                [pair for pair in under if pair[0] is not None or pair[1] == ('app.py', root)])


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
# request, the method Django hands it to, and the functions of tools.py it ends in
REQUESTS = [('GET', '/d/', 'D.list', {'good'}), ('GET', '/sub/', 'Sub.list', {'good'}),
            ('GET', '/base/', 'Base.list', {'bad'}), ('GET', '/peer/', 'Peer.list', {'bad', 'plain'})]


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
        assert {s for _, (path, s) in one['calls'] if path == 'tools.py'} == ends
    (out / 'config.json').write_text(json.dumps(CONFIG), encoding='utf-8')
    built = subprocess.run(
        [sys.executable, os.path.join(REPO_ROOT, 'pipeline', 'build.py'), '--repo', str(root),
         '--config', str(out / 'config.json'), '--out', str(out / 'map.html'),
         '--extract-out', str(out / 'extract'), '--strict'],
        capture_output=True, text=True, encoding='utf-8')
    assert built.returncode == 0, built.stderr
    return {'page': (out / 'map.html').read_text(encoding='utf-8'), 'ran': ran,
            'classes': classes, 'folder': out}


@pytest.mark.parametrize('request_at', range(len(REQUESTS)))
def test_the_page_opens_what_answered_and_draws_what_ran(site, request_at):
    """The functions of the built page, under node, on the data embedded in that page."""
    verb, address, answers, _ = REQUESTS[request_at]
    page = site['page']
    data = re.search(r'<script type="application/json" id="data">(.*?)</script>', page, re.S)
    depth, kids = re.search(r'const TREE_DEPTH = (\d+), TREE_KIDS = (\d+)', page).groups()
    said = node(site['folder'], f'''const DATA = {data.group(1)}, FILES = DATA.files, CALLS = DATA.calls;
const DEPTH = {depth}, KIDS = {kids};
{core_of(page)}{READ}
const hit = rankSearch(searchEntries(FILES, DATA.entry_points, DATA.ucs, i => false, DATA.outside_routes), {json.dumps(f"{verb} {address}")})[0];
const entry = DATA.entry_points[hit.j];
process.stdout.write(JSON.stringify({{kind: hit.k, symbol: entry.symbol, callers,
  drawings: [read(entryStarts(INDEX, entry)), readTree({{...entry, cls: entry.symbol.split('.')[0]}})]}}));''')
    assert (said['kind'], said['symbol']) == ('ep', answers)
    for boxes in said['drawings']:
        compare([tuple(box) for box in boxes],
                lambda symbol: [tuple(c) for c in said['callers'][' '.join(symbol)]],
                site['classes'], site['ran'][request_at]['calls'])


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
  out.tree = [...document.querySelectorAll('#map .tbox title')].map(t => t.textContent.split(' · ')[0].split(' : '));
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


@pytest.mark.parametrize('request_at', range(len(REQUESTS)))
def test_the_browser_opens_what_answered_and_draws_what_ran(site, browser, request_at):
    verb, address, answers, _ = REQUESTS[request_at]
    calls = site['ran'][request_at]['calls']
    errors = []
    page = opened(browser, site['page'], errors)
    wanted = sorted({callee for caller, callee in calls if caller is not None}
                    | {(path, s.split('.')[0]) for _, (path, s) in calls if s.endswith('.__init__')})
    seen = page.evaluate(BROWSE, [f'{verb} {address}', wanted])
    page.close()
    assert errors == []
    assert (seen['symbol'], seen['shown']) == (answers, 'none')
    # a box says its file, then its symbols; a method on an object of another class says so
    # after the name, and a mention ends with a line in brackets
    boxes = [(lines[0], [s.split(' · ')[0] for s in lines[1:] if not s.startswith('(')],
              lines[-1].startswith('(')) for lines in seen['boxes']]
    assert boxes, 'no call tree on screen'

    def callers(symbol):
        listed = seen['callers'][' '.join(symbol)]
        assert listed is not None, f'the search does not find {symbol}'
        return [(path, name) for path, name, text in listed if 'mentioned' not in text]
    compare(boxes, callers, site['classes'], calls)
    # an inherited method has no code in the class that was mounted: its box is only the start
    assert seen['tree'][0] == ['mount.py' if answers != 'Base.list' else 'basex.py', answers] and not seen['closed']
    start = 1 if (seen['tree'][0][0], answers) not in {callee for _, callee in calls} else 0
    compare([(path, [symbol], False) for path, symbol in seen['tree'][start:]], callers, site['classes'], calls)


# Routes as a parser writes them when the text of an address does not say what it takes
# (data-contract 6.1): a rule as the fourth item, and addresses answered outside the map.
RULES = [('GET /obj/<pk>/', 'bad', [[90, '/obj/<pk>/', ['GET'], r'obj/(\d+)/']]),
         ('GET /obj/<slug:name>/', 'good', [[91, '/obj/<slug:name>/', ['GET']]]),
         ('GET /same/', 'plain', [[93, '/same/', ['GET']]]),
         ('GET /odd/<x>/', 'bad', [[94, '/odd/<x>/', ['GET'], '']]),
         ('GET /odd/<slug:x>/', 'good', [[95, '/odd/<slug:x>/', ['GET']]])]
TYPE = '''([text, keys]) => {
  const input = document.getElementById('search'), results = document.getElementById('results');
  document.getElementById('dbody').innerHTML = '';
  input.value = text;
  input.dispatchEvent(new Event('input', {bubbles: true}));
  const rows = [...results.querySelectorAll('button[data-z]')].map(b => [b.className, b.textContent]);
  for (const key of keys) input.dispatchEvent(new KeyboardEvent('keydown', {key, bubbles: true}));
  return {rows, open: results.style.display === 'block',
          symbol: (document.querySelector('#dbody .sym') || {}).textContent || null};
}'''


def test_the_browser_says_where_an_address_goes_before_it_opens_anything(site, browser):
    data = re.search(r'(<script type="application/json" id="data">)(.*?)(</script>)', site['page'], re.S)
    embedded = json.loads(data.group(2))
    tools = [f['p'] for f in embedded['files']].index('tools.py')
    embedded['entry_points'] += [{'label': label, 'kind': 'http', 'i': tools, 'symbol': symbol,
                                  'route': routes[0][1], 'ucs': [], 'routes': routes}
                                 for label, symbol, routes in RULES]
    embedded['outside_routes'] = [[92, '/same/', []]]
    html = site['page'].replace(data.group(2), json.dumps(embedded).replace('<', '\\u003c'))
    errors = []
    page = opened(browser, html, errors)

    def typed(text, *keys):
        return page.evaluate(TYPE, [text, list(keys)])
    assert typed('/obj/42/', 'Enter')['symbol'] == 'bad'
    assert typed('/obj/foo/', 'Enter')['symbol'] == 'good'
    assert [text for _, text in typed('/obj/foo/')['rows']] == ['entry pointGET /obj/<slug:name>/tools.py']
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
    page.close()
    assert errors == []
