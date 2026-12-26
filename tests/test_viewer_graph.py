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
    """Every edge listed under one symbol's calls is under the other's callers."""
    lost = run('''(() => {
      const syms = FILES.map(f => f.c.flatMap(c => [c[0], ...c[3].map(m => c[0] + '.' + m)])
                                     .concat(f.f.map(x => x[0])));
      const lost = [];
      syms.forEach((list, i) => list.forEach(s => {
        for (const c of relations(INDEX, i, s).calls)
          if (!relations(INDEX, c.i, c.s).callers.some(b => b.i === i && b.s === c.own))
            lost.push([i, s, c]);
        for (const c of relations(INDEX, i, s).callers)
          if (!relations(INDEX, c.i, c.s).calls.some(b => b.i === i && b.s === c.own))
            lost.push([i, s, c]);
      }));
      return lost; })()''')
    assert lost == []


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
    assert run(TREE % 1) == ['api/views.py', ['BookView.borrow'], [
        ['core/loans.py', ['LoanService.open'], [['core/mail.py', ['Mailer.send'], []]]]]]


def test_routes_a_view_inherits_have_their_own_trees(run):
    """Only what the route runs, plus the class body; never the other methods of the view."""
    inherited = """(runs => { const files = [[0, 'Shelf', ['on_save', 'other']], [1, 'Base', ['create', 'destroy']],
        [2, 'Row', []], [3, 'Mail', []], [4, 'Log', []]].map(([, c, m], i) => ({p: 'f' + i, c: [[c, 1, 9, m]], f: []}));
      const index = indexCalls(files, {0: {n: [], x: [['Shelf', 2, 'Row', 1, {k: 'ref'}], ['Shelf.on_save', 3, 'Mail', 2],
        ['Shelf.other', 4, 'Log', 3]]}, 1: {n: [], x: [['Base.destroy', 4, 'Log', 5]]}});
      const top = buildCallTree(index, entryStarts(index, {i: 0, symbol: 'Shelf.x', via: 'Base.x', ...runs}), 1, 8);
      return top.kids.map(k => [k.fi, k.syms]); })(%s)"""
    create = run(inherited % "{vi: 1, runs: [[1, 'Base.create'], [0, 'Shelf.on_save']]}")
    assert create == [[1, ['Base.create']], [2, ['Row']], [3, ['Mail']]]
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


def test_the_ranking_never_drops_a_match(run):
    """What the panel shows is capped; what the search found is not."""
    found = run("names('loan')")
    assert {'LoanView', 'LoanService', 'LoanServiceTest', 'loans.py', 'test_loans.py',
            'LoanService.open'} <= set(found)


def test_a_test_loses_only_to_an_equal_match(run):
    assert run("names('LoanServiceTest')")[0] == 'LoanServiceTest'
    assert run("names('')") == [] and run("names('zzz')") == []
