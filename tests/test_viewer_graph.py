"""test_viewer_graph.py — the graph core of the viewer, run under node.

viewer/template.html keeps the call index, the call tree and the search ranking between two
sentinels, as pure functions of the embedded data. This module extracts that block and runs
it under bare `node`. Reference: docs/data-contract.md, sections 8.2 and 13.7.
"""
import json
import os
import re
import shutil
import subprocess

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(REPO_ROOT, 'viewer', 'template.html')

pytestmark = pytest.mark.skipif(shutil.which('node') is None, reason='node is not on PATH')


def source_file(path, classes=(), functions=()):
    return {'p': path, 'l': 0, 's': 10, 'im': [], 'z': '',
            'c': [[name, 1, 9, methods] for name, methods in classes],
            'f': [[name, 1, 2] for name in functions]}


FILES = [
    source_file('api/views.py', [('BookView', ['list', 'borrow']), ('LoanView', [])]),
    source_file('core/loans.py', [('LoanService', ['open', '_check'])], ['open_desk']),
    source_file('core/base.py', [('BaseView', ['list'])]),
    source_file('core/mail.py', [('Mailer', ['send'])]),
    source_file('tests/test_loans.py', [('LoanServiceTest', ['test_open'])]),
]
CALLS = {
    '0': {'n': [], 'x': [['BookView.list', 2, 'BaseView.list', 5],
                         ['BookView.borrow', 1, 'LoanService.open', 9, {'k': 'ref'}]]},
    '1': {'n': [['open', '_check', 4]], 'x': [['LoanService._check', 3, 'send', 7]]},
    '4': {'n': [], 'x': [['LoanServiceTest.test_open', 1, 'LoanService.open', 3]]},
}
EPS = [
    {'label': 'GET /api/books/', 'route': '/api/books/', 'kind': 'http', 'i': 0,
     'symbol': 'BookView.list'},
    {'label': 'POST /api/books/<pk>/borrow/', 'route': '/api/books/<pk>/borrow/',
     'also': ['/v1/books/<pk>/borrow/'], 'kind': 'http', 'i': 0, 'symbol': 'BookView.borrow'},
    {'label': 'GET /api/loans/', 'route': '/api/loans/', 'kind': 'http', 'i': 0,
     'symbol': 'LoanView.list', 'via': 'BaseView.list', 'vi': 2},
]
UCS = [{'name': 'Sessão de empréstimo', 'actor': 'Member', 'hops': [{'i': 1, 's': None}]}]


@pytest.fixture(scope='module')
def run(tmp_path_factory):
    with open(TEMPLATE, encoding='utf-8') as fh:
        block = re.search(r'// --- graph core: .*?// --- end graph core ---', fh.read(), re.S)
    assert block, 'the graph core lost its sentinels'
    folder = tmp_path_factory.mktemp('graph')

    def call(expression):
        script = folder / 'run.js'
        script.write_text(
            f'const FILES={json.dumps(FILES)}, CALLS={json.dumps(CALLS)}, '
            f'EPS={json.dumps(EPS)}, UCS={json.dumps(UCS)};\n{block.group(0)}\n'
            'const INDEX = indexCalls(FILES, CALLS);\n'
            "const ENTRIES = searchEntries(FILES, EPS, UCS, i => FILES[i].p.startsWith('tests/'));\n"
            'const names = q => rankSearch(ENTRIES, q).map(e => e.label);\n'
            f'process.stdout.write(JSON.stringify({expression}));\n', encoding='utf-8')
        out = subprocess.run(['node', str(script)], capture_output=True, text=True,
                             encoding='utf-8')
        assert out.returncode == 0, out.stderr
        return json.loads(out.stdout)
    return call


def test_both_ends_of_a_call_show_it(run):
    """Each edge of CALLS, once under the caller's calls and once under the callee's callers."""
    edges = [[0, 'BookView.list', 2, 'BaseView.list'],
             [0, 'BookView.borrow', 1, 'LoanService.open'],
             [1, 'LoanService.open', 1, 'LoanService._check'],
             [1, 'LoanService._check', 3, 'Mailer.send'],
             [4, 'LoanServiceTest.test_open', 1, 'LoanService.open']]
    said = run('''(() => {
      const from = [], to = [];
      FILES.forEach((f, i) => f.c.flatMap(c => c[3].map(m => c[0] + '.' + m)).concat(f.f.map(x => x[0])).forEach(s => {
        for (const c of relations(INDEX, i, s).calls) from.push([i, s, c.i, c.s]);
        for (const c of relations(INDEX, i, s).callers) to.push([c.i, c.s, i, s]);
      }));
      return [from, to]; })()''')
    assert sorted(said[0]) == sorted(edges)
    assert sorted(said[1]) == sorted(edges)


def test_callers_in_other_files_are_listed_with_what_the_edge_is(run):
    callers = run("relations(INDEX, 1, 'LoanService.open').callers")
    assert [(c['i'], c['s'], c['k']) for c in callers] == [
        (0, 'BookView.borrow', 'ref'), (4, 'LoanServiceTest.test_open', None)]


def test_a_bare_method_name_is_shown_with_its_class(run):
    calls = run("relations(INDEX, 1, 'LoanService.open').calls")
    assert [c['s'] for c in calls] == ['LoanService._check']


def test_a_class_answers_for_its_methods_and_not_for_calls_inside_itself(run):
    found = run("relations(INDEX, 1, 'LoanService')")
    assert [c['s'] for c in found['calls']] == ['Mailer.send']
    assert len(found['callers']) == 2


TREE = '''(ep => { const walk = n => [FILES[n.fi].p, n.syms, n.kids.map(walk)];
  return walk(buildCallTree(INDEX, entryStarts(INDEX, ep), 6, 8)); })(EPS[%d])'''


def test_two_methods_of_one_view_have_different_trees(run):
    assert run(TREE % 0) == ['api/views.py', ['BookView.list'],
                             [['core/base.py', ['BaseView.list'], []]]]
    # `borrow` only mentions LoanService.open, so nothing is followed through it.
    assert run(TREE % 1) == ['api/views.py', ['BookView.borrow'], [
        ['core/loans.py', ['LoanService.open'], []]]]


# A small project as {file: (classes, functions, edges out of it)}, edges as in `calls`.
SMALL = """((files, calls, root, depth = 6) => {
  const index = indexCalls(files.map(([p, c, f]) => ({p, c: c.map(([n, m]) => [n, 1, 9, m]), f: f.map(n => [n, 1, 2])})), calls);
  const walk = n => [files[n.fi][0] + (n.ref ? '?' : ''), n.syms, ...(n.kids.length ? [n.kids.map(walk)] : [])];
  return walk(buildCallTree(index, entryStarts(index, root), depth, 8)); })(%s)"""


def tree(run, files, calls, root):
    return run(SMALL % ', '.join(json.dumps(x) for x in (files, calls, root)))


def test_a_function_that_calls_nothing_is_a_tree_of_one_box(run):
    files = [['views', [], ['ping', 'wipe']], ['store', [], ['erase']]]
    calls = {'0': {'n': [], 'x': [['wipe', 1, 'erase', 5]]}}
    assert tree(run, files, calls, {'i': 0, 'symbol': 'ping'}) == ['views', ['ping']]
    assert tree(run, files, calls, {'i': 0, 'symbol': 'wipe'}) == [
        'views', ['wipe'], [['store', ['erase']]]]
    # Only a symbol the file does not have falls back to the whole file.
    assert tree(run, files, calls, {'i': 0, 'symbol': 'gone'}) == [
        'views', [], [['store', ['erase']]]]


def test_a_mention_is_a_leaf_and_a_call_of_the_same_file_is_not(run):
    files = [['views', [], ['give', 'use']], ['store', [], ['erase', 'log']], ['disk', [], ['rm']]]
    store = {'n': [], 'x': [['erase', 2, 'rm', 2]]}
    mention = ['give', 1, 'erase', 3, {'k': 'ref'}]
    assert tree(run, files, {'0': {'n': [], 'x': [mention]}, '1': store},
                {'i': 0, 'symbol': 'give'}) == ['views', ['give'], [['store?', ['erase']]]]
    # `give` mentions erase; `use`, called by it, calls erase.
    calls = {'0': {'n': [['give', 'use', 2]], 'x': [mention, ['use', 1, 'erase', 9]]}, '1': store}
    assert tree(run, files, calls, {'i': 0, 'symbol': 'give'}) == [
        'views', ['give'], [['store', ['erase'], [['disk', ['rm']]]]]]
    # A mention inside the file is not followed either.
    calls = {'0': {'n': [['give', 'use', 2, {'k': 'ref'}]], 'x': [['use', 1, 'erase', 9]]}}
    assert tree(run, files, calls, {'i': 0, 'symbol': 'give'}) == ['views', ['give']]


def test_two_symbols_of_one_file_reached_apart_are_both_there(run):
    files = [['endpoint', [], ['go']], ['first', [], ['a']], ['second', [], ['b']],
             ['shared', [], ['f', 'g']], ['last', [], ['erase']]]
    calls = {'0': {'n': [], 'x': [['go', 1, 'a', 1], ['go', 2, 'b', 2]]},
             '1': {'n': [], 'x': [['a', 3, 'f', 1]]}, '2': {'n': [], 'x': [['b', 3, 'g', 1]]},
             '3': {'n': [], 'x': [['g', 4, 'erase', 1]]}, '4': {'n': [], 'x': [['erase', 0, 'go', 1]]}}
    assert tree(run, files, calls, {'i': 0, 'symbol': 'go'}) == ['endpoint', ['go'], [
        ['first', ['a'], [['shared', ['f']]]],
        ['second', ['b'], [['shared', ['g'], [['last', ['erase']]]]]]]]


def test_building_an_object_does_not_run_its_methods(run):
    files = [['views', [], ['go']], ['jobs', [['Job', ['__init__', 'wipe']]], []],
             ['disk', [], ['rm', 'stat']]]
    calls = {'0': {'n': [], 'x': [['go', 1, 'Job', 1]]},
             '1': {'n': [], 'x': [['Job.__init__', 2, 'stat', 2], ['Job.wipe', 2, 'rm', 4]]}}
    assert tree(run, files, calls, {'i': 0, 'symbol': 'go'}) == [
        'views', ['go'], [['jobs', ['Job'], [['disk', ['stat']]]]]]
    # Opened at the class itself, the tree is about everything it holds.
    assert tree(run, files, calls, {'i': 1, 'symbol': 'Job'}) == [
        'jobs', ['Job'], [['disk', ['stat', 'rm']]]]


def test_super_leads_where_it_leads_for_the_class_that_was_mounted(run):
    """D(B, C): `B.work` calls super().go(), which is C.go for a D and A.go for a B."""
    files = [['d', [['D', []]], []], ['b', [['B', ['work']]], []], ['a', [['A', ['go']]], []],
             ['c', [['C', ['go']]], []]]
    calls = {'1': {'n': [], 'x': [['B.work', 2, 'A.go', 3, {'on': ['B']}],
                                  ['B.work', 3, 'C.go', 3, {'on': ['D']}]]}}
    root = {'i': 0, 'symbol': 'D.work', 'via': 'B.work', 'runs': [[1, 'B.work']]}
    assert tree(run, files, calls, root) == [
        'd', [], [['b', ['B.work'], [['c', ['C.go']]]]]]
    assert tree(run, files, calls, {'i': 1, 'symbol': 'B.work'}) == [
        'b', ['B.work'], [['a', ['A.go']]]]


def test_routes_a_view_inherits_have_their_own_trees(run):
    """Only what the route runs, plus the class body; never the other methods of the view."""
    inherited = """(runs => { const files = [[0, 'Shelf', ['on_save', 'other']], [1, 'Base', ['create', 'destroy']],
        [2, 'Row', []], [3, 'Mail', []], [4, 'Log', []]].map(([, c, m], i) => ({p: 'f' + i, c: [[c, 1, 9, m]], f: []}));
      const index = indexCalls(files, {0: {n: [], x: [['Shelf', 2, 'Row', 1, {k: 'ref'}], ['Shelf.on_save', 3, 'Mail', 2],
        ['Shelf.other', 4, 'Log', 3]]}, 1: {n: [], x: [['Base.destroy', 4, 'Log', 5]]}});
      const top = buildCallTree(index, entryStarts(index, {i: 0, symbol: 'Shelf.x', via: 'Base.x', ...runs}), 1, 8);
      return top.kids.map(k => [k.fi, k.syms]); })(%s)"""
    create = run(inherited % "{vi: 1, runs: [[1, 'Base.create'], [0, 'Shelf.on_save']]}")
    assert create == [[1, ['Base.create']], [3, ['Mail']], [2, ['Row']]]
    destroy = run(inherited % "{vi: 1, runs: [[1, 'Base.destroy']]}")
    assert destroy == [[1, ['Base.destroy']], [2, ['Row']]]
    assert run(inherited % "{via: 'ModelViewSet'}") == [[2, ['Row']]]
    assert run(inherited % '{vi: 1}') == [[1, ['Base.x']], [2, ['Row']]]


def test_a_tree_says_how_many_branches_it_left_out(run):
    top = run('buildCallTree(INDEX, {i: 0, starts: null}, 6, 1)')
    assert (len(top['kids']), top['extra']) == (1, 1)


@pytest.mark.parametrize('query, first', [
    ('LoanService', 'LoanService'),               # the class before its file and its test
    ('loan', 'GET /api/loans/'),
    ('borrow', 'POST /api/books/<pk>/borrow/'),
    ('/api/books/12/borrow/', 'POST /api/books/<pk>/borrow/'),
    ('POST https://shop.example/api/books/7/borrow?x=1', 'POST /api/books/<pk>/borrow/'),
    ('/v1/books/7/borrow', 'POST /api/books/<pk>/borrow/'),
    ('sessao', 'Sessão de empréstimo'),
    ('core mail', 'mail.py'),
])
def test_what_was_meant_comes_first(run, query, first):
    assert run(f'names({json.dumps(query)})')[0] == first


# As the django-drf parser writes them: [place in the resolver, address, verbs].
BOOKS = [('Books', [[0, '/api/books', []]]), ('Books.list', [[1, '/api/books/', ['GET']]]),
         ('Books.create', [[2, '/api/books/', ['POST']]]),
         ('Books.long_report', [[3, '/api/books/long_report/', ['GET']]]),
         ('Books.retrieve', [[4, '/api/books/<pk>/', ['GET']],
                             [9, '/v2/books/<int:pk>/', ['PUT']]]),
         ('Books.late', [[5, '/api/books/late/', ['GET']]]),
         ('Pages', [[20, '/<path:rest>', []]]),
         ('Site.home', [[7, '/(en|pt)/home/', ['GET']]]),
         ('Site.old', [[8, '/v<[0-9]+>/old/', ['GET']]])]


@pytest.mark.parametrize('query, first', [
    ('GET /api/books/long_report/', 'Books.long_report'),
    ('/api/books/12/', 'Books.retrieve'),
    ('GET /api/books/late/', 'Books.retrieve'),          # `late` is never reached: <pk> is first
    ('GET /api/books/', 'Books.list'),
    ('POST /api/books/', 'Books.create'),
    ('PUT /v2/books/7/', 'Books.retrieve'),
    ('GET /v2/books/seven/', 'Pages'),                   # <int:pk> takes digits only
    ('/en/home/', 'Site.home'), ('/fr/home/', 'Pages'), ('/v3/old/', 'Site.old'),
])
def test_an_address_opens_what_answers_it(run, query, first):
    entries = [{'label': name, 'kind': 'http', 'i': 0, 'symbol': name, 'route': routes[0][1],
                'routes': routes} for name, routes in BOOKS]
    found = run(f"""rankSearch(searchEntries(FILES, {json.dumps(entries)}, [], i => false),
                    {json.dumps(query)}).filter(e => e.k === 'ep').map(e => e.label)""")
    assert found[0] == first


@pytest.mark.parametrize('route, address, score', [
    ('/a/<pk>/', '/a/7', 0), ('/a/<int:pk>/', '/a/7/', 0), ('/a/<int:pk>/', '/a/x/', -1),
    ('/a/<path:rest>', '/a/b/c', 0), ('/(en|pt)/a/', '/pt/a/', 0), ('/(en|pt)/a/', '/fr/a/', -1),
    ('/v<[0-9]+>/a/', '/v2/a/', 0), ('/v<[0-9]+>/a/', '/vx/a/', -1), ('/v.1/a', '/vx1/a', -1),
    ('/a/{id}/b', '/a/9/b/', 0), ('/a/<pk>/b/', '/a/7', 1), ('/a/books/', '/a/bo', 1),
    ('/a/books/', '/a/bo/', -1), ('/a/', '/a/b/', -1), ('/x<[a-z>/', '/xb/', 0),
])
def test_what_a_route_takes(run, route, address, score):
    assert run(f'routeScore(routePattern({json.dumps(route)}), {json.dumps(address)})') == score


def test_the_ranking_never_drops_a_match(run):
    """What the panel shows is capped; what the search found is not."""
    found = run("names('loan')")
    assert {'LoanView', 'LoanService', 'LoanServiceTest', 'loans.py', 'test_loans.py',
            'LoanService.open'} <= set(found)


def test_a_test_loses_only_to_an_equal_match(run):
    assert run("names('LoanServiceTest')")[0] == 'LoanServiceTest'
    assert run("names('')") == [] and run("names('zzz')") == []
