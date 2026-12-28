"""test_viewer_tree.py — the tree layout of the viewer, run under node.

viewer/template.html draws any scene as a tree with pure functions kept between two
sentinels. This module extracts that block, with the three it builds on, and runs them
under bare `node`. Reference: docs/data-contract.md, section 13.8.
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

BLOCKS = [('// --- graph core: ', '// --- end graph core ---'),
          ('// --- pure layout geometry: ', '// --- end pure layout geometry ---'),
          ('// --- tree layout: ', '// --- end tree layout ---'),
          ('// --- fan-out grouping ', '// --- end fan-out grouping ---')]

# a -> b, c, d; b -> d; d -> a (back up) and e: a tree of 5 that leaves two links out
SETUP = '''
const plain = rows => ({links: id => (rows[id] || []).map(to => ({to, n: 1}))});
const DIAMOND = plain({a: ['b', 'c', 'd'], b: ['d'], d: ['a', 'e']});
const WIDE = plain({r: Array.from({length: 12}, (_, n) => 'k' + n), k0: ['deep']});
const file = (p, classes, functions) =>
  ({p, c: classes.map(([name, methods]) => [name, 1, 9, methods]), f: functions.map(x => [x, 1, 2])});
const show = (tree, more = {}) => shownTree(tree, {isOpen: () => true, wide: new Set(), pins: new Set(), ...more});
const targets = (graph, id) => graph.links(id).map(l => l.to);
'''


@pytest.fixture(scope='module')
def run(tmp_path_factory):
    with open(TEMPLATE, encoding='utf-8') as fh:
        html = fh.read()
    code = []
    for start, end in BLOCKS:
        block = re.search(re.escape(start) + '.*?' + re.escape(end), html, re.S)
        assert block, f'the viewer lost the sentinels of "{start}"'
        code.append(block.group(0))
    folder = tmp_path_factory.mktemp('tree')

    def call(expression):
        script = folder / 'run.js'
        script.write_text('\n'.join(code) + SETUP +
                          f'process.stdout.write(JSON.stringify({expression}));\n', encoding='utf-8')
        out = subprocess.run(['node', str(script)], capture_output=True, text=True, encoding='utf-8')
        assert out.returncode == 0, out.stderr
        return json.loads(out.stdout)
    return call


def test_every_link_is_drawn_or_counted(run):
    """The promise of the bar: what a tree does not draw, it says."""
    drawn, hidden = run('''(tree => [tree.ids.length - 1, hiddenLinks(DIAMOND, tree).map(h => [h.from, h.to, h.cycle])])
      (spanTree(DIAMOND, 'a'))''')
    assert drawn == 4
    assert hidden == [['b', 'd', False], ['d', 'a', True]]


def test_a_box_appears_once_at_its_shortest_distance(run):
    assert run("treePath(spanTree(DIAMOND, 'a'), 'e').map(key => key.split('\\u0000').pop())") == ['a', 'd', 'e']


def test_a_wide_branch_is_cut_and_says_so(run):
    top = run("show(spanTree(WIDE, 'r'))")
    assert (len(top['kids']), top['more'], top['total']) == (8, 4, 12)
    assert run("show(spanTree(WIDE, 'r'), {wide: new Set(['r'])}).more") == 0


def test_a_match_past_the_cut_is_shown_without_the_rest(run):
    ids = run('''show(spanTree(WIDE, 'r'), {pins: new Set([treeKey('r', 'k11')])}).kids.map(k => k.id)''')
    assert ids == [f'k{n}' for n in range(8)] + ['k11']


def test_a_small_tree_opens_whole_and_a_large_one_within_the_budget(run):
    chain = "plain(Object.fromEntries(Array.from({length: 11}, (_, n) => ['s' + n, ['s' + (n + 1)]])))"
    opened = '''(tree => flatTree(show(tree, {isOpen: (_, d) => d < openingDepth(tree)})).length)(spanTree(%s, '%s'))'''
    assert run(opened % (chain, 's0')) == 12
    assert run(opened % ('WIDE', 'r')) == 10
    bushy = "plain({r: ['a', 'b', 'c'], a: ['a1', 'a2', 'a3', 'a4', 'a5', 'a6'], b: ['b1', 'b2', 'b3', 'b4', 'b5', 'b6']})"
    assert run(opened % (bushy, 'r')) == 4


def test_find_covers_closed_branches_and_ranks_names_first(run):
    found = run('''findInTree([1, 2, 3, 4], id => ({1: {title: 'mail.py', sub: 'loan'}, 2: {title: 'open_loan', sub: ''},
      3: {title: 'Loan', sub: 'models.py'}, 4: {title: 'book', sub: ''}})[id], 'LOÁN')''')
    assert found == [3, 2, 1]
    assert run("findInTree([1], () => ({title: 'a', sub: ''}), '  ')") == []


@pytest.mark.parametrize('side', ['true', 'false'])
def test_boxes_never_overlap_and_the_layout_is_repeatable(run, side):
    graph = "plain({r: ['a', 'b', 'c'], a: ['a1', 'a2', 'a3', 'a4'], c: ['c1'], c1: ['x', 'y', 'z']})"
    boxes, again = run(f'''[0, 1].map(() => [...layoutTree(show(spanTree({graph}, 'r')), {side},
      n => 120 + 30 * n.id.length)].map(([key, p]) => [key, p.x, p.y, p.w, p.h]))''')
    assert boxes == again
    assert len(boxes) == 12
    for n, (_, x, y, w, h) in enumerate(boxes):
        for key, x2, y2, w2, h2 in boxes[n + 1:]:
            assert x + w <= x2 or x2 + w2 <= x or y + h <= y2 or y2 + h2 <= y, key


def test_a_line_grows_with_what_it_stands_for_and_stays_bounded(run):
    widths = run('[0, 1, 2, 10, 100, 100000].map(lineWidth)')
    assert widths[0] == widths[1] and widths[1:] == sorted(widths[1:]) and widths[-1] == 9
    assert run('[1, 100000].map(n => TREE.HEAD.includes(headFor(lineWidth(n))))') == [True, True]


IMPORTS = '''(dir => { const index = {out: [{x: [['f', 2, 'g', 1], ['f', 2, 'h', 2]]}, {x: []}, {x: []}, {x: []}]};
  const folder = ['web', 'web', 'core', null];
  const graph = importGraph(index, [[0, 1], [0, 2], [1, 2], [3, 2]], i => folder[i], dir, %s);
  return [graph.links('web').map(l => [l.to, l.n]), graph.links('core').map(l => [l.to, l.n])]; })(%s)'''


def test_folders_link_through_the_imports_between_them(run):
    """Imports inside one folder and from a hidden file make no link."""
    assert run(IMPORTS % ("'imports'", "'out'")) == [[['core', 2]], []]
    assert run(IMPORTS % ("'imports'", "'in'")) == [[], [['web', 2]]]
    assert run(IMPORTS % ("'calls'", "'out'")) == [[['core', 2]], []]


SYMBOLS = '''(start => { const files = [file('jobs/sweep.py', [['Sweep', ['run', 'label']]], []),
    file('core/base.py', [['Job', ['send', 'run']]], []), file('core/mail.py', [], ['notify']),
    file('web/views.py', [['Desk', ['close']]], ['health'])];
  const index = indexCalls(files, {0: {n: [], x: [['Sweep.run', 2, 'notify', 4]]},
    3: {n: [['Desk.close', 'health', 7]], x: [['Desk.close', 0, 'Sweep', 5, {via: ['send']}], ['Desk.close', 1, 'Job.send', 5]]}});
  const graph = symbolGraph(files, symbolLinks(index, () => true), start.dir || 'out', start);
  const tree = spanTree(graph, graph.root);
  return [graph.root, tree.ids.map(id => [id, targets(graph, id)])]; })(%s)'''


def test_a_file_starts_with_what_it_contains(run):
    root, links = run(SYMBOLS % "{i: 3, symbol: null}")
    assert root == '3|'
    assert dict(links)['3|'] == ['3|Desk', '3|health']
    assert dict(links)['3|Desk'] == ['3|Desk.close']


def test_a_dispatched_class_goes_on_to_the_method_its_base_runs(run):
    """`Sweep.send()` is written in the base class; the work is in `Sweep.run`."""
    _, links = run(SYMBOLS % "{i: 3, symbol: 'Desk.close'}")
    assert dict(links)['0|Sweep'] == ['0|Sweep.run']
    assert dict(links)['0|Sweep.run'] == ['2|notify']


def test_who_uses_a_symbol_is_the_same_links_read_backwards(run):
    _, links = run(SYMBOLS % "{i: 2, symbol: 'notify', dir: 'in'}")
    assert dict(links)['2|notify'] == ['0|Sweep.run']


def test_an_inherited_route_starts_at_what_it_runs(run):
    _, links = run(SYMBOLS % "{i: 3, symbol: 'Desk.create', via: 'Job.run', vi: 1, runs: [[1, 'Job.run'], [3, 'Desk.close']]}")
    assert links[0] == ['3|Desk.create', ['1|Job.run', '3|Desk.close']]


def test_a_box_that_was_only_mentioned_is_a_leaf_until_something_calls_it(run):
    """a mentions b and calls c. Nothing of b runs because of a; once c calls b, it does."""
    graph = """({links: id => ({a: [{to: 'b', n: 1, leaf: true}, {to: 'c', n: 1}], b: [{to: 'd', n: 1}], c: %s})[id] || []})"""
    tree = '(g => { const t = spanTree(g, "a"); return [t.ids, [...t.parent], hiddenLinks(g, t).map(h => h.from + h.to)]; })(%s)'
    ids, parent, left = run(tree % (graph % '[]'))
    assert (ids, left) == (['a', 'b', 'c'], [])
    ids, parent, left = run(tree % (graph % "[{to: 'b', n: 1}]"))
    assert sorted(ids) == ['a', 'b', 'c', 'd'] and len(ids) == 4
    assert dict(parent)['b'] == 'c' and dict(parent)['d'] == 'b'
    assert left == ['ab']


KINDS = """(start => { const files = [file('web/views.py', [], ['close', 'open']),
    file('core/loan.py', [['Loan', ['__init__', 'settle']], ['Base', ['settle']], ['Other', ['settle']]], ['tariff', 'audit', 'fine'])];
  const index = indexCalls(files, {
    0: {n: [], x: [['close', 1, 'Loan', 3], ['close', 1, 'audit', 4, {k: 'ref'}], ['open', 1, 'Loan.settle', 9]]},
    1: {n: [['Loan', 'tariff', 2], ['Loan.__init__', 'fine', 5], ['Loan.settle', 'tariff', 8], ['audit', 'fine', 30],
            ['Loan.settle', 'Base.settle', 9, {self: 'super', on: ['Loan']}], ['Loan.settle', 'Other.settle', 9, {self: 'super', on: ['Child']}]], x: []}});
  const graph = symbolGraph(files, symbolLinks(index, () => true), start.dir || 'out', start);
  const tree = spanTree(graph, graph.root);
  return tree.ids.map(id => [id, (tree.kids.get(id) || []).map(l => l.to)]); })(%s)"""


def test_a_class_that_was_called_runs_its_constructor_and_nothing_else(run):
    tree = dict(run(KINDS % "{i: 0, symbol: 'close'}"))
    assert tree['1|Loan'] == ['1|Loan.__init__']
    assert tree['1|Loan.__init__'] == ['1|fine']
    assert '1|Loan.settle' not in tree and '1|tariff' not in tree


def test_a_mentioned_function_does_not_open_what_it_calls(run):
    tree = dict(run(KINDS % "{i: 0, symbol: 'close'}"))
    assert tree['0|close'] == ['1|Loan', '1|audit'] and tree['1|audit'] == []


def test_who_uses_a_constructor_are_the_callers_of_its_class(run):
    tree = dict(run(KINDS % "{i: 1, symbol: 'Loan.__init__', dir: 'in'}"))
    assert tree['1|Loan.__init__'] == ['1|Loan'] and tree['1|Loan'] == ['0|close']


def test_super_follows_the_class_the_tree_is_about(run):
    assert dict(run(KINDS % "{i: 1, symbol: 'Loan.settle'}"))['1|Loan.settle'] == ['1|tariff', '1|Base.settle on Loan', '1|Other.settle']
    assert dict(run(KINDS % "{i: 1, symbol: 'Loan.settle', cls: 'Child'}"))['1|Loan.settle on Child'] == ['1|tariff', '1|Other.settle on Child']
    known = "{i: 1, symbol: 'Loan.settle', cls: 'Loan'}"
    assert dict(run(KINDS % known))['1|Loan.settle'] == ['1|tariff', '1|Base.settle on Loan']
    # the tree of the whole file is about no object in particular
    whole = run(KINDS.replace('(tree.kids.get(id) || [])', 'graph.links(id)') % "{i: 1, symbol: null}")
    assert dict(whole)['1|Loan.settle'] == ['1|tariff', '1|Base.settle', '1|Other.settle']


def test_a_usecase_with_frames_is_its_own_tree(run):
    graph = '''(u => { const g = usecaseGraph(u), tree = spanTree(g, g.root);
      return [tree.ids, tree.ids.slice(1).map(id => g.step(id).s), hiddenLinks(g, tree).length]; })'''
    ids, symbols, hidden = run(graph + '''({hops: [], frames: [{id: 'a', i: 0, s: 'open', parent: null, e: 'entry'},
      {id: 'b', i: 1, s: 'save', parent: 'a', e: 'call'}, {id: 'c', i: 2, s: 'work', parent: 'a', e: 'queue'}]})''')
    assert (ids, symbols, hidden) == (['fa', 'fb', 'fc'], ['save', 'work'], 0)


def test_a_usecase_without_frames_follows_its_levels(run):
    """A fan shares a level; when the flow joins again, the extra lines are counted."""
    ids, hidden = run('''(u => { const g = usecaseGraph(u), tree = spanTree(g, g.root); return [tree.ids, hiddenLinks(g, tree).length]; })
      ({hops: [{i: 0, s: 'a', r: ''}, {i: 1, s: 'b', r: '', k: 'branch'}, {i: 2, s: 'c', r: '', k: 'branch'}, {i: 3, s: 'd', r: ''}]})''')
    assert ids == ['h1.0', 'h2.0', 'h2.1', 'h3.0']
    assert hidden == 1


def test_a_link_tells_the_usecases_that_take_it_from_those_that_only_pass_by(run):
    ucs = '''[{hops: [{i: 0}, {i: 1}, {i: 2}]}, {hops: [{i: 0}, {i: 2}]}, {hops: [{i: 1}]}]'''
    assert run(f'usecasesOn({ucs}, [[0, 2]])') == {'cross': [1], 'both': [0]}
