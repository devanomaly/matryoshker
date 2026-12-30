"""test_viewer_fanout.py — topology of the Flow scene's fan-out grouping.

Extracts the fan-out block of viewer/template.html between its sentinel comments and
runs it under `node` against the hops of tests/fixtures/branching-usecases.json,
resolved through the pipeline: the levels (groupHops), the lines drawn between them
(rowEdges) and the rows of the map overlay (overlayRows). The block is required to be pure
(no DOM, no globals, no layout constants) precisely so this extraction can execute it.

Reference: docs/data-contract.md, section 5.1.
"""
import json
import os

import pytest

import viewer_node

from pipeline import usecases

FIXTURE_UCS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           'fixtures', 'branching-usecases.json')


def resolved_fixture_hops():
    """The ten fixture hops as the viewer receives them, with their derived `k`; a file is
    numbered by the order it is first cited in."""
    raw = json.load(open(FIXTURE_UCS, encoding='utf-8'))
    paths, seen = [], set()
    for line in raw[0]['hops']:
        path = line.split(':', 1)[0].strip()
        if path not in seen:
            seen.add(path)
            paths.append(path)
    find_file = usecases.make_file_finder({p: n for n, p in enumerate(paths)})
    hops = []
    for line in raw[0]['hops']:
        hop, reason = usecases.parse_hop(line, find_file)
        assert hop is not None, reason
        hops.append(hop)
    return hops


def flow(hops, hidden=()):
    """What the extracted block makes of `hops`: the levels as [number, is a fan, hops in it],
    how many lines the Flow scene draws between them, and the rows of the map overlay with
    the lines between those, the files in `hidden` not being drawn."""
    return viewer_node.node(viewer_node.block('fan-out grouping') + (
        f'const LEVELS = groupHops({json.dumps(hops)});\n'
        f'const ROWS = overlayRows(LEVELS, i => !{json.dumps(list(hidden))}.includes(i));\n'
        'process.stdout.write(JSON.stringify({\n'
        '  levels: LEVELS.map(level => [level.n, level.fan, level.hops.length]),\n'
        '  edges: rowEdges(LEVELS.map(level => level.hops)).length,\n'
        '  rows: ROWS, row_edges: rowEdges(ROWS)}));\n'))


@pytest.fixture(scope='module')
def fixture():
    return flow(resolved_fixture_hops())


def test_the_fixture_groups_into_six_levels_three_of_them_fans(fixture):
    """Fans of three, two and two; between them one hop where the branches reconverge, and
    the last fan ends the chain."""
    assert fixture['levels'] == [[1, False, 1], [2, True, 3], [3, False, 1], [4, True, 2],
                                 [5, False, 1], [6, True, 2]]


def test_fixture_draws_twelve_edges(fixture):
    # 1x3 + 3x1 + 1x2 + 2x1 + 1x2 = 12, derived from the cartesian-product rule.
    assert fixture['edges'] == 12


def test_hops_without_k_keep_one_level_per_hop():
    """Backward compatibility: a registry with no role prefixes numbers 1..N."""
    said = flow([{'i': n, 's': f'f{n}', 'r': 'does a thing'} for n in range(5)])
    assert said['levels'] == [[n, False, 1] for n in range(1, 6)]
    assert said['edges'] == 4


def test_a_leading_branch_hop_opens_a_fan_with_no_incoming_edge():
    said = flow([{'i': 0, 's': 'a', 'r': 'branch: a', 'k': 'branch'},
                 {'i': 1, 's': 'b', 'r': 'branch: b', 'k': 'branch'},
                 {'i': 2, 's': 'c', 'r': 'reconverges'}])
    assert said['levels'] == [[1, True, 2], [2, False, 1]]
    assert said['edges'] == 2  # only the fan -> reconvergence edges


def test_a_fan_of_one_sibling_is_still_a_fan():
    said = flow([{'i': 0, 's': 'a', 'r': 'selects'},
                 {'i': 1, 's': 'b', 'r': 'branch: lone lateral', 'k': 'branch'},
                 {'i': 2, 's': 'c', 'r': 'reconverges'}])
    assert said['levels'] == [[1, False, 1], [2, True, 1], [3, False, 1]]
    assert said['edges'] == 2


# ---------------------------------------------------------------------------
# Map overlay (paintState) — file-level, so it dedups where the Flow scene does not
# ---------------------------------------------------------------------------

def test_map_overlay_shows_a_fan_across_files_and_collapses_one_inside_a_file(fixture):
    """The level-2 siblings live in three distinct files, so the file-level overlay draws
    them as a fan of three. Documented limitation: level 6's siblings and its selector
    (level 5) are all the same file, so nothing of that fan survives the file-level dedup."""
    assert fixture['rows'] == [[0], [1, 2, 3], [4], [5, 6], [4]]


def test_map_overlay_joins_files_and_never_a_file_to_itself():
    """Two siblings in one file are one file of their row, a file the map does not draw has
    no row, and a file in two consecutive rows gets no line to itself."""
    said = flow([{'i': 0, 's': 'a', 'r': 'selects'},
                 {'i': 1, 's': 'b', 'r': 'branch: b', 'k': 'branch'},
                 {'i': 1, 's': 'c', 'r': 'branch: c', 'k': 'branch'},
                 {'i': 2, 's': 'd', 'r': 'branch: d', 'k': 'branch'},
                 {'i': 9, 's': 'e', 'r': 'in a file that is not drawn'},
                 {'i': 2, 's': 'f', 'r': 'reconverges'},
                 {'i': 2, 's': 'g', 'r': 'goes on in the same file'}], hidden=[9])
    assert said['rows'] == [[0], [1, 2], [2]]
    assert said['row_edges'] == [[0, 1], [0, 2], [1, 2]]
