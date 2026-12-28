"""test_viewer_graph.py — the graph core of the viewer, run under node.

viewer/template.html keeps the call index, the call tree and the search ranking between two
sentinels, as pure functions of the embedded data. This module extracts that block and runs
it under bare `node`. Reference: docs/data-contract.md, sections 8.2 and 13.7.
"""
import json

import pytest

import viewer_node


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
    core, folder = viewer_node.block('graph core'), tmp_path_factory.mktemp('graph')

    def call(expression):
        return viewer_node.node(folder, (
            f'const FILES={json.dumps(FILES)}, CALLS={json.dumps(CALLS)}, '
            f'EPS={json.dumps(EPS)}, UCS={json.dumps(UCS)};\n{core}'
            'const INDEX = indexCalls(FILES, CALLS);\n'
            "const ENTRIES = searchEntries(FILES, EPS, UCS, i => FILES[i].p.startsWith('tests/'));\n"
            "const names = q => rankSearch(ENTRIES, q).filter(e => e.k !== 'note').map(e => e.label);\n"
            f'process.stdout.write(JSON.stringify({expression}));\n'))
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


PICKED = SMALL.replace('entryStarts(index, root)', 'root')


def tree(run, files, calls, root):
    return run(SMALL % ', '.join(json.dumps(x) for x in (files, calls, root)))


def test_a_function_that_calls_nothing_is_a_tree_of_one_box(run):
    files = [['views', [], ['ping', 'wipe']], ['store', [], ['erase']]]
    calls = {'0': {'n': [], 'x': [['wipe', 1, 'erase', 5]]}}
    assert tree(run, files, calls, {'i': 0, 'symbol': 'ping'}) == ['views', ['ping']]
    assert tree(run, files, calls, {'i': 0, 'symbol': 'wipe'}) == [
        'views', ['wipe'], [['store', ['erase']]]]
    # A symbol the file does not have calls nothing either: the calls of `wipe` are not its.
    assert tree(run, files, calls, {'i': 0, 'symbol': 'gone'}) == ['views', ['gone']]
    # Only a citation of the whole file opens the tree of the whole file.
    assert tree(run, files, calls, {'i': 0, 'symbol': None}) == ['views', [], [['store', ['erase']]]]
    # An entry point whose citation did not hold has no tree at all.
    assert run("entryStarts(INDEX, {i: 0, symbol: 'gone', broken: 'no_symbol'})") is None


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
    calls = {'1': {'n': [], 'x': [['B.work', 2, 'A.go', 3, {'self': 'super', 'on': [[1, 'B']]}],
                                  ['B.work', 3, 'C.go', 3, {'self': 'super', 'on': [[0, 'D']]}]]}}
    root = {'i': 0, 'symbol': 'D.work', 'via': 'B.work', 'runs': [[1, 'B.work']]}
    assert tree(run, files, calls, root) == [
        'd', [], [['b', ['B.work'], [['c', ['C.go']]]]]]
    assert tree(run, files, calls, {'i': 1, 'symbol': 'B.work'}) == [
        'b', ['B.work'], [['a', ['A.go']]]]


# One file holds A, B and the marker `bad`; C, D and `good` are each elsewhere.
DIAMOND = [['base', [['A', ['go']], ['B', ['work']]], []], ['c', [['C', ['go']]], []],
           ['d', [['D', []]], []], ['tools', [], ['bad', 'good']]]
DIAMOND_CALLS = {'0': {'n': [['B.work', 'A.go', 5, {'self': 'super', 'on': [[0, 'B']]}]],
                       'x': [['B.work', 1, 'C.go', 5, {'self': 'super', 'on': [[2, 'D']]}],
                             ['A.go', 3, 'bad', 2]]},
                 '1': {'n': [], 'x': [['C.go', 3, 'good', 2]]}}


def test_one_call_has_one_answer_inside_the_file_or_outside_it(run):
    """`super().go()` of B: A.go is in the file of B and C.go is not. A D runs C.go only."""
    mounted = {'i': 2, 'symbol': 'D.work', 'via': 'B.work', 'runs': [[0, 'B.work'], [1, 'C.go']]}
    assert tree(run, DIAMOND, DIAMOND_CALLS, mounted) == ['d', [], [
        ['base', ['B.work']], ['c', ['C.go'], [['tools', ['good']]]]]]
    assert tree(run, DIAMOND, DIAMOND_CALLS, {'i': 0, 'symbol': 'B.work'}) == [
        'base', ['B.work'], [['tools', ['bad']]]]
    # the other way round: the answer for the class at hand is the one inside the file
    calls = {'0': {'n': [['B.work', 'A.go', 5, {'self': 'super', 'on': [[2, 'D']]}]],
                   'x': [['B.work', 1, 'C.go', 5, {'self': 'super', 'on': [[0, 'B']]}],
                         ['A.go', 3, 'bad', 2]]}, '1': DIAMOND_CALLS['1']}
    assert tree(run, DIAMOND, calls, mounted) == ['d', [], [
        ['base', ['B.work'], [['tools', ['bad']]]], ['c', ['C.go'], [['tools', ['good']]]]]]
    assert tree(run, DIAMOND, calls, {'i': 0, 'symbol': 'B.work'}) == [
        'base', ['B.work'], [['c', ['C.go'], [['tools', ['good']]]]]]


# Base.list calls self.helper(), which calls self.go(); Sub has its own go. `peer` holds
# another object, a Base whatever the class of the caller. `twin` has a class of its own that
# is also called Sub: a class is [file, name], and nothing of one Sub is ever the other's.
HOOKS = [['base', [['Base', ['list', 'helper', 'go', 'peer']]], []], ['sub', [['Sub', ['go', 'show']]], []],
         ['tools', [], ['bad', 'good', 'twin']], ['views', [], ['view', 'both']], ['twin', [['Sub', ['go']]], []]]
HOOK_CALLS = {'0': {'n': [['Base.list', 'Base.helper', 3, {'self': True}],
                          ['Base.helper', 'Base.go', 5, {'self': True, 'on': [[0, 'Base']]}]],
                    'x': [['Base.helper', 1, 'Sub.go', 5, {'self': True, 'on': [[1, 'Sub']]}],
                          ['Base.helper', 4, 'Sub.go', 5, {'self': True, 'on': [[4, 'Sub']]}],
                          ['Base.go', 2, 'bad', 7]]},
              '1': {'n': [], 'x': [['Sub.go', 2, 'good', 3],
                                   ['Sub.show', 0, 'Base.list', 5, {'self': True}]]},
              '3': {'n': [], 'x': [['view', 0, 'Base.list', 2, {'on': [[1, 'Sub']]}],
                                   ['view', 1, 'Sub', 2, {'via': ['list']}],
                                   ['both', 0, 'Base.list', 4, {'on': [[1, 'Sub'], [0, 'Base']]}]]},
              '4': {'n': [], 'x': [['Sub.go', 2, 'twin', 3]]}}
ON_A_SUB = [['sub', ['Sub.go'], [['tools', ['good']]]]]


@pytest.mark.parametrize('root, below', [
    # a route of Sub that Base declares
    ({'i': 1, 'symbol': 'Sub.list', 'via': 'Base.list', 'runs': [[0, 'Base.list'], [1, 'Sub.go']]},
     ['sub', ['Sub.go'], [['base', ['Base.list']], ['tools', ['good']]]]),
    # the same route of the other Sub
    ({'i': 4, 'symbol': 'Sub.list', 'via': 'Base.list', 'runs': [[0, 'Base.list'], [4, 'Sub.go']]},
     ['twin', ['Sub.go'], [['base', ['Base.list']], ['tools', ['twin']]]]),
    # a method of Sub that goes up to Base and comes back, two calls deep
    ({'i': 1, 'symbol': 'Sub.show'}, ['sub', ['Sub.show'], [['base', ['Base.list'], ON_A_SUB]]]),
    # an object that was built as a Sub
    ({'i': 3, 'symbol': 'view'}, ['views', ['view'], [['base', ['Base.list'], ON_A_SUB], ['sub', ['Sub']]]]),
    # the method itself: a Base, as far as anyone knows
    ({'i': 0, 'symbol': 'Base.list'}, ['base', ['Base.list'], [['tools', ['bad']]]]),
    # the same method on two objects: each class has its own answer
    ({'i': 3, 'symbol': 'both'}, ['views', ['both'], [
        ['base', ['Base.list'], [['sub', ['Sub.go'], [['tools', ['good']]]], ['tools', ['bad']]]]]]),
])
def test_a_call_on_self_runs_the_method_of_the_class_of_the_object(run, root, below):
    assert tree(run, HOOKS, HOOK_CALLS, root) == below


def test_another_object_keeps_its_own_class(run):
    """Base.peer calls go() on an object that is a Base, also when `self` is a Sub."""
    calls = dict(HOOK_CALLS, **{'0': {'n': [['Base.peer', 'Base.go', 9], *HOOK_CALLS['0']['n']],
                                      'x': HOOK_CALLS['0']['x']},
                                '1': {'n': [], 'x': [['Sub.go', 2, 'good', 3],
                                                     ['Sub.show', 0, 'Base.peer', 5, {'self': True}]]}})
    assert tree(run, HOOKS, calls, {'i': 1, 'symbol': 'Sub.show'}) == [
        'sub', ['Sub.show'], [['base', ['Base.peer'], [['tools', ['bad']]]]]]
    # one line that calls it on both: the edge says nothing of the object, and holds for all
    calls['0'] = {'n': [['Base.helper', 'Base.go', 5]], 'x': HOOK_CALLS['0']['x']}
    calls['1']['x'][1] = ['Sub.show', 0, 'Base.helper', 5, {'self': True}]
    assert tree(run, HOOKS, calls, {'i': 1, 'symbol': 'Sub.show'}) == ['sub', ['Sub.show'], [
        ['base', ['Base.helper'], [['sub', ['Sub.go'], [['tools', ['good']]]], ['tools', ['bad']]]]]]


def test_a_mixin_has_no_answer_of_its_own_and_says_what_it_may_be(run):
    """No `go` for `self.go()`. For `super().go()`, all of them when the method was only picked,
    and none for an entry point, whose object is known: there the call leaves the map."""
    files = [['mixin', [['Mixin', ['list']]], []], ['one', [['One', ['go']]], []],
             ['two', [['Two', ['go']]], []]]
    for through, below in ((True, None), ('super', [['one', ['One.go']], ['two', ['Two.go']]])):
        calls = {'0': {'n': [], 'x': [
            ['Mixin.list', 1, 'One.go', 3, {'self': through, 'on': [[1, 'One']]}],
            ['Mixin.list', 2, 'Two.go', 3, {'self': through, 'on': [[2, 'Two']]}]]}}
        assert run(PICKED % ', '.join(json.dumps(x) for x in (files, calls, {'i': 0, 'starts': ['Mixin.list']}))) == [
            'mixin', ['Mixin.list']] + ([below] if below else [])
        assert tree(run, files, calls, {'i': 0, 'symbol': 'Mixin.list'}) == ['mixin', ['Mixin.list']]
        # a class that uses the mixin has its answer either way
        assert tree(run, files, calls, {'i': 2, 'symbol': 'Two.list', 'via': 'Mixin.list',
                                        'runs': [[0, 'Mixin.list'], [2, 'Two.go']]}) == [
            'two', ['Two.go'], [['mixin', ['Mixin.list']]]]


def test_the_whole_file_knows_no_object_and_draws_what_it_drew_before(run):
    """`self.go()` as the class that declares it, `super().go()` with all its alternatives."""
    assert tree(run, HOOKS, HOOK_CALLS, {'i': 0, 'symbol': None}) == ['base', [], [['tools', ['bad']]]]
    assert tree(run, DIAMOND, DIAMOND_CALLS, {'i': 0, 'symbol': None}) == [
        'base', [], [['c', ['C.go'], [['tools', ['good']]]], ['tools', ['bad']]]]


def test_a_constructor_runs_on_the_class_that_was_built(run):
    """Sub() runs Sub.__init__, which hands over to Base.__init__, which calls self.setup()."""
    files = [['views', [], ['view']], ['base', [['Base', ['__init__', 'setup']]], []],
             ['sub', [['Sub', ['__init__', 'setup']]], []], ['tools', [], ['bad', 'good']]]
    calls = {'0': {'n': [], 'x': [['view', 2, 'Sub', 2]]},
             '1': {'n': [['Base.__init__', 'Base.setup', 3, {'self': True, 'on': [[1, 'Base']]}]],
                   'x': [['Base.__init__', 2, 'Sub.setup', 3, {'self': True, 'on': [[2, 'Sub']]}],
                         ['Base.setup', 3, 'bad', 5]]},
             '2': {'n': [], 'x': [['Sub.__init__', 1, 'Base.__init__', 3, {'self': True}],
                                  ['Sub.setup', 3, 'good', 5]]}}
    assert tree(run, files, calls, {'i': 0, 'symbol': 'view'}) == ['views', ['view'], [
        ['sub', ['Sub'], [['base', ['Base.__init__'], [['sub', ['Sub.setup'], [['tools', ['good']]]]]]]]]]


def test_a_method_is_opened_once_for_each_class_it_runs_on(run):
    """A Sub two calls away does not hide the Base that `both` reaches later, nor the reverse."""
    top = run("""(() => { const files = %s.map(([p, c, f]) => ({p, c: c.map(([n, m]) => [n, 1, 9, m]), f: f.map(n => [n, 1, 2])}));
      const index = indexCalls(files, %s);
      const boxes = [], walk = n => { boxes.push([n.fi, n.on]); n.kids.forEach(walk); };
      walk(buildCallTree(index, entryStarts(index, {i: 3, symbol: 'both'}), 6, 8));
      return boxes; })()""" % (json.dumps(HOOKS), json.dumps(HOOK_CALLS)))
    assert top[1] == [0, [['Base.list', [1, 'Sub']], ['Base.list', [0, 'Base']]]]
    assert [0, [['Base.list', [0, 'Base']]]] not in top[2:]


def test_a_mention_through_self_is_a_leaf_for_its_class_only(run):
    files = [['base', [['Base', ['list']]], []], ['sub', [['Sub', ['go']]], []],
             ['other', [['Other', ['go']]], []]]
    calls = {'0': {'n': [], 'x': [
        ['Base.list', 1, 'Sub.go', 3, {'k': 'ref', 'self': True, 'on': [[1, 'Sub']]}],
        ['Base.list', 2, 'Other.go', 3, {'k': 'ref', 'self': True, 'on': [[2, 'Other']]}]]}}
    root = {'i': 1, 'symbol': 'Sub.list', 'via': 'Base.list', 'runs': [[0, 'Base.list']]}
    assert tree(run, files, calls, root) == ['sub', [], [['base', ['Base.list'], [['sub?', ['Sub.go']]]]]]


def test_called_by_names_every_parent_the_trees_show(run):
    """Whatever a tree draws under a box is an edge that `Called by` of the symbol lists."""
    missing = run("""(() => { const files = %s.map(([p, c, f]) => ({p, c: c.map(([n, m]) => [n, 1, 9, m]), f: f.map(n => [n, 1, 2])}));
      const index = indexCalls(files, %s), missing = [];
      const roots = [{i: 1, symbol: 'Sub.show'}, {i: 3, symbol: 'view'}, {i: 3, symbol: 'both'}, {i: 0, symbol: 'Base.list'}];
      for (const root of roots) (function walk(n){
        for (const kid of n.kids){
          for (const [sym, cls] of kid.on)
            if (!relations(index, kid.fi, sym).callers.some(c => c.i === n.fi && (!c.on.length || c.on.includes(cls))))
              missing.push([root.symbol, files[kid.fi].p, sym, cls]);
          walk(kid);
        } })(buildCallTree(index, entryStarts(index, root), 6, 8));
      return missing; })()""" % (json.dumps(HOOKS), json.dumps(HOOK_CALLS)))
    assert missing == []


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


# As the django-drf parser writes them: [place in the resolver, address, verbs], and the
# pattern of the address when it was a regular expression.
BOOKS = [('Books', [[0, '/api/books', []]]), ('Books.list', [[1, '/api/books/', ['GET']]]),
         ('Books.create', [[2, '/api/books/', ['POST']]]),
         ('Books.long_report', [[3, '/api/books/long_report/', ['GET']]]),
         ('Books.retrieve', [[4, '/api/books/<pk>/', ['GET']],
                             [9, '/v2/books/<int:pk>/', ['PUT']]]),
         ('Books.late', [[5, '/api/books/late/', ['GET']]]),
         ('Shout', [[6, '/API/books/', ['GET']]]),
         ('Pages', [[20, '/<path:rest>', []]]),
         ('Site.home', [[7, '/(en|pt)/home/', ['GET'], '(?:en|pt)/home/']]),
         ('Site.old', [[8, '/v<[0-9]+>/old/', ['GET'], 'v(?:[0-9]+)/old/']])]


@pytest.mark.parametrize('query, first', [
    ('GET /api/books/long_report/', 'Books.long_report'),
    ('/api/books/12/', 'Books.retrieve'),
    ('GET /api/books/late/', 'Books.retrieve'),          # `late` is never reached: <pk> is first
    ('GET /api/books/', 'Books.list'),
    ('POST /api/books/', 'Books.create'),
    ('/api/books/', 'Books.list'), ('/api/books', 'Books'),     # the slash at the end counts
    ('GET /API/books/', 'Shout'),                        # and so does the case
    ('DELETE /API/books/', ['approx']),                  # the route is Shout's, which has no DELETE
    ('GET /Api/books/', 'Pages'), ('GET /api/books/late', 'Pages'),
    ('PUT /v2/books/7/', 'Books.retrieve'),
    ('GET /v2/books/seven/', 'Pages'),                   # <int:pk> takes digits only
    ('/en/home/', 'Site.home'), ('/fr/home/', 'Pages'), ('/v3/old/', 'Site.old'),
])
def test_an_address_opens_what_answers_it(run, query, first):
    """The first line is what Enter opens: the entry that answers, or a line that says why
    none is known to."""
    entries = [{'label': name, 'kind': 'http', 'i': 0, 'symbol': name, 'route': routes[0][1],
                'routes': routes} for name, routes in BOOKS]
    found = run(f"""rankSearch(searchEntries(FILES, {json.dumps(entries)}, [], i => false),
                    {json.dumps(query)}).map(e => e.k === 'note' ? [e.why] : e.label)""")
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


# Routes whose text does not say what they take carry the rule as a fourth item: a regular
# expression for the address after its first slash, or "" when it could not be written.
DIGITS = ['digits', [[0, '/obj/<pk>/', ['GET'], r'obj/(\d+)/']]]
BYNAME = ['byname', [[1, '/obj/<slug:name>/', ['GET']]]]


def found(run, routes, query, outside=None):
    """The labels the search lists for an address; a line that opens nothing is [why, text]."""
    entries = [{'label': name, 'kind': 'http', 'i': 0, 'symbol': name, 'route': routes[0][1],
                'routes': routes} for name, routes in routes]
    return run(f"""rankSearch(searchEntries(FILES, {json.dumps(entries)}, [], i => false,
                   {json.dumps(outside)}), {json.dumps(query)})
                   .filter(e => e.k === 'ep' || e.k === 'note').map(e => e.k === 'note' ? [e.why, e.label] : e.label)""")


NEAR = ['digits', 'byname']                         # both look like it, and neither is said to answer


@pytest.mark.parametrize('query, listed', [
    ('/obj/42/', ['digits', 'byname']),             # both take it: the first in the order answers
    ('/obj/foo/', ['byname', 'digits']),            # the rule of `digits` refuses it
    ('https://shop.example/obj/foo/?page=2', ['byname', 'digits']),
    # no route takes an address without its last slash, or one that is still being typed
    ('/obj/42', [['approx', '/obj/42']] + NEAR), ('GET /obj/foo', [['approx', 'GET /obj/foo']] + NEAR),
    ('/ob', [['approx', '/ob']] + NEAR), ('/obj/4x', [['approx', '/obj/4x']] + NEAR),
    ('/OBJ/42/', [['approx', '/OBJ/42/']] + NEAR),
    ('obj/42/', NEAR),                              # no address: a text like any other
])
def test_a_route_takes_only_what_its_rule_takes(run, query, listed):
    """What answers comes first; the rest only looks like the address, and when nothing
    answers the first line says so."""
    assert found(run, [DIGITS, BYNAME], query) == listed


@pytest.mark.parametrize('routes, query, listed', [
    # the text of two routes is the same and their rules are not
    ([['digits', [[0, '/obj/<pk>/', [], r'obj/[0-9]+/']]], ['letters', [[1, '/obj/<pk>/', [], 'obj/[a-z]+/']]]],
     '/obj/foo/', ['letters', 'digits']),
    # a rule is read as it is written: this one wants a capital
    ([['upper', [[0, '/Obj/<pk>/', [], r'Obj/(\d+)/']]], BYNAME], '/obj/42/', ['byname', 'upper']),
    ([['upper', [[0, '/Obj/<pk>/', [], r'Obj/(\d+)/']]], BYNAME], '/Obj/42/', ['upper', 'byname']),
    # the rule takes more than the text shows: a part that may be absent
    ([['archive', [[0, '/archive/', [], r'archive(/\d+)?/']]], ['pages', [[1, '/<path:rest>', []]]]],
     '/archive/2024/', ['archive', 'pages']),
    ([['archive', [[0, '/archive/', [], r'archive(/\d+)?/']]], ['pages', [[1, '/<path:rest>', []]]]],
     '/archive/may/', ['pages']),
    # the same address under two methods, both with the rule
    ([['read', [[0, '/obj/<pk>/', ['GET'], r'obj/(\d+)/']]], ['write', [[1, '/obj/<pk>/', ['POST'], r'obj/(\d+)/']]]],
     'POST /obj/7/', ['write', 'read']),
])
def test_the_rule_decides_and_not_the_text(run, routes, query, listed):
    assert found(run, routes, query) == listed


@pytest.mark.parametrize('rule', ['', r'obj/(?P<pk>\d+)/', 'obj/(', None])
def test_a_rule_that_cannot_be_read_is_said_and_not_guessed(run, rule):
    """ "" is a rule the parser could not write; one this page cannot compile is no better."""
    first = ['odd', [[0, '/obj/<pk>/', []] + ([] if rule is None else [rule])]]
    listed = found(run, [first, BYNAME], '/obj/foo/')
    if rule is None:                                # no rule at all: the text is the rule
        assert listed == ['odd', 'byname']
    else:
        assert listed == [['unsure', '/obj/<pk>/'], 'odd', 'byname']
    # an address its text does not fit is not its business
    assert found(run, [first, BYNAME], '/other/') == []
    assert found(run, [first, BYNAME], '/ob') == [['approx', '/ob'], 'odd', 'byname']


@pytest.mark.parametrize('outside, query, listed', [
    ([[0, '/same/', []]], '/same/', [['outside', '/same/'], 'hidden']),
    ([[2, '/same/', []]], '/same/', ['hidden']),                  # the project is asked first
    ([[0, '/same/', []]], '/sam', [['approx', '/sam'], 'hidden']),   # still being typed
    ([[0, '/same/<pk>/', [], r'same/(\d+)/']], '/same/', ['hidden']),
    ([[0, '/<path:rest>', [], '']], '/same/', [['unsure', '/<path:rest>'], 'hidden']),
    ([[0, '/away/', []]], '/away/', [['outside', '/away/']]),     # nothing of the map answers
    ([], '/same/', ['hidden']), (None, '/same/', ['hidden']),
])
def test_an_address_answered_outside_the_map_opens_nothing_silently(run, outside, query, listed):
    assert found(run, [['hidden', [[1, '/same/', ['GET']]]]], query, outside) == listed


def test_a_line_that_says_where_an_address_goes_is_no_result(run):
    """It has no file and no entry behind it, so nothing can be opened or filtered by it."""
    entries = [{'label': 'hidden', 'kind': 'http', 'i': 0, 'symbol': 'hidden', 'routes': [[1, '/same/', []]]}]
    hits = run(f"""rankSearch(searchEntries(FILES, {json.dumps(entries)}, UCS, i => false, [[0, '/same/', []]]), '/same/')
                   .map(e => [e.k, e.i, e.j === undefined ? null : e.j, e.sym])""")
    assert hits == [['note', None, None, None], ['ep', 0, 0, None]]
    assert run("searchEntries(FILES, EPS, UCS, i => false, [[0, '/same/', []]]).filter(e => e.k === 'out').length") == 1
    assert run("names('same')") == [] and run("names('/api/books/')")[0] == 'GET /api/books/'
    # routes that came without a place in the order are found, and prove nothing
    assert run("rankSearch(ENTRIES, '/api/books/').slice(0, 2).map(e => e.why || e.label)") == [
        'approx', 'GET /api/books/']
    # one of them may come before any route that has a place: where it takes the address,
    # the placed route that takes it too is not proved to answer
    mixed = EPS + [{'label': 'any', 'kind': 'http', 'i': 0, 'symbol': 'LoanView',
                    'routes': [[0, '/api/<str:x>/', []]]}]
    first = "rankSearch(searchEntries(FILES, %s, UCS, i => false), '%s')[0]" % (json.dumps(mixed), '%s')
    assert run(first % '/api/books/')['why'] == 'approx'
    assert run(first % '/api/shelves/')['label'] == 'any'


@pytest.mark.parametrize('rule, address, takes', [
    (r'a/(\d+)/', '/a/7/', True), (r'a/(\d+)/', '/a/7', False), (r'a/(\d+)/', '/a/x/', False),
    (r'a/(\d+)/', '/A/7/', False), (r'a/(\d+)', '/a/7/', False), (r'a/(\d+)', '/a/7', True),
    # no rule: the text is the rule, and it is read as it is written too
    (None, '/a/7/', True), (None, '/a/7', False), (None, '/A/7/', False), (None, '/a/7/8/', False),
    # a rule that cannot be read: maybe, for what the text looks like
    ('', '/a/x/', None), ('', '/A/x', None), ('', '/b/', False), ('a/(', '/a/x/', None),
])
def test_what_a_route_takes_exactly(run, rule, address, takes):
    assert run(f"routeTakes(routePattern('/a/<pk>/', {json.dumps(rule)}), {json.dumps(address)})") is takes


@pytest.mark.parametrize('route, address, takes', [
    ('/a/<int:pk>/', '/a/7/', True), ('/a/<int:pk>/', '/a/x/', False),
    ('/a/<slug:s>/', '/a/b-c_1/', True), ('/a/<slug:s>/', '/a/b.c/', False),
    ('/a/<path:rest>', '/a/b/c', True), ('/a/<str:s>/', '/a/b/c/', False),
    ('/a/<uuid:u>/', '/a/0f0f0f0f-0f0f-0f0f-0f0f-0f0f0f0f0f0f/', True), ('/a/<uuid:u>/', '/a/7/', False),
    ('/', '/', True), ('/a.b/', '/axb/', False), ('/a/{id}/', '/a/{id}/', True),
    # a converter this page does not know, or what is no converter at all: it cannot say
    ('/a/<hex:n>/', '/a/ff/', None), ('/v<[0-9]+>/', '/v2/', None), ('/a/{id}/', '/a/7/', False),
])
def test_an_address_with_no_rule_is_read_as_the_contract_reads_it(run, route, address, takes):
    assert run(f'routeTakes(routePattern({json.dumps(route)}), {json.dumps(address)})') is takes


def test_the_ranking_never_drops_a_match(run):
    """What the panel shows is capped; what the search found is not."""
    found = run("names('loan')")
    assert {'LoanView', 'LoanService', 'LoanServiceTest', 'loans.py', 'test_loans.py',
            'LoanService.open'} <= set(found)


def test_a_test_loses_only_to_an_equal_match(run):
    assert run("names('LoanServiceTest')")[0] == 'LoanServiceTest'
    assert run("names('')") == [] and run("names('zzz')") == []
