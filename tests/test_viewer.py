"""test_viewer.py — what the viewer computes on its own, and what it shares with the contract.

The viewer is a single vanilla-JS file with no test harness of its own. What it computes in
a function or holds in a table of its own is run under node (viewer_node.py); what needs a
page is observed in a browser by tests/test_viewer_truth.py and tools/visual_review.py.
Two checks read text, because text is what they are about: the contract's table of UI
strings, and the resources the markup asks a browser for.

- docs/data-contract.md 13.2: the `UI_STRINGS` tables stay key-for-key aligned between `en`
  and `pt-BR` (a key missing in `pt-BR` falls back to English, which is invisible until a
  Portuguese reader sees an English sentence), and the contract's table lists exactly those
  keys with both texts, in the same order.
- docs/data-contract.md 13.4: which selection the Flow scene draws for every combination
  of what was chosen last and what is still active, and whether a fit was applied.
- docs/data-contract.md 13.6: which files the stars ranking lists for a known input, in
  which order, and how many at most.
"""
import json
import os
import re

import pytest

import viewer_node
from conftest import REPO_ROOT

CONTRACT = os.path.join(REPO_ROOT, 'docs', 'data-contract.md')
# A row of the contract's table of UI strings: the key, the English text, the Portuguese one.
DOC_ROW = re.compile(r'^\| `([^`]+)` \| `(.*)` \| `(.*)` \|$', re.M)


def test_ui_strings_tables_have_the_same_keys_in_the_same_order():
    ui_strings = viewer_node.ui_strings()
    en, pt = list(ui_strings['en']), list(ui_strings['pt-BR'])
    assert en == pt, (
        'UI_STRINGS.en and UI_STRINGS["pt-BR"] must hold the same keys in the same '
        'order — a key present only in en silently falls back to English for a '
        f'pt-BR reader. Missing from pt-BR: {[k for k in en if k not in pt]}; '
        f'only in pt-BR: {[k for k in pt if k not in en]}')


def test_ui_strings_are_the_table_of_the_data_contract():
    with open(CONTRACT, encoding='utf-8') as fh:
        contract = fh.read()
    start = contract.index('### 13.2 UI strings')
    doc = DOC_ROW.findall(contract[start:contract.index('### 13.3', start)])
    en, pt = viewer_node.ui_strings()['en'], viewer_node.ui_strings()['pt-BR']
    assert doc == [(key, text, pt.get(key)) for key, text in en.items()], (
        'the UI-strings table of docs/data-contract.md 13.2 must list exactly the keys of '
        'UI_STRINGS.en with their two texts, in the same order (project principle: the '
        'contract is updated in the same change)')


# For each file [is muted, use-cases, inbound imports, inbound calls], then the limit and
# the files the panel lists, in order (contract 13.6).
STARS = {
    'use-cases first, then imports, then calls, and a tie keeps file order': (
        [[False, 0, 9, 9], [False, 2, 0, 0], [False, 2, 1, 0], [False, 2, 1, 5], [False, 2, 1, 5]],
        20, [3, 4, 2, 1, 0]),
    'something has to point at a file, and a muted one stays out': (
        [[False, 0, 0, 0], [True, 9, 9, 9], [False, 0, 0, 1], [False, 0, 1, 0], [False, 1, 0, 0]],
        20, [4, 3, 2]),
    'no more than the limit, the best ones': ([[False, n, 0, 0] for n in range(8)], 3, [7, 6, 5]),
    'nothing qualifies': ([[False, 0, 0, 0], [True, 1, 1, 1]], 20, []),
}


@pytest.mark.parametrize('name', STARS)
def test_the_stars_ranking_lists_what_the_contract_says(name):
    rows, limit, listed = STARS[name]
    assert viewer_node.node(viewer_node.function('rankStars') + (
        f'process.stdout.write(JSON.stringify(rankStars({json.dumps(rows)}, {limit})));')) == listed


def test_template_loads_exactly_one_off_file_resource():
    """Only one `src=`/`href=` in the template points off the file.

    This is a source-text check, not a network trace: it looks at the attributes the
    browser resolves into a fetch (`src=`, `href=`) and keeps every value that is not a
    same-document fragment, so a sibling file next to the HTML counts too. A URL written
    in a comment or a JS string is not a request and is deliberately out of scope here; a
    page that grew, say, an `<img src>` or a second stylesheet would be caught.
    """
    attrs = re.findall(r'\b(?:src|href)\s*=\s*"([^"]*)"' + r"|\b(?:src|href)\s*=\s*'([^']*)'",
                       viewer_node.template())
    values = [(a or b).strip() for a, b in attrs]
    off_file = [v for v in values if v and not v.startswith('#')]
    assert len(off_file) == 1, (
        'the template must load exactly one resource from off the file — the Google Fonts '
        'stylesheet — as README.md and QUICKSTART.md state. '
        f'src=/href= values pointing off-file: {off_file}')
    assert off_file[0].startswith('https://fonts.googleapis.com/')


def table_failures(setup, cases, check):
    """The cases of a truth table that the extracted code gets wrong, as text: `check` is
    the body of a JavaScript function of one case `c` that returns what is wrong, or null."""
    return viewer_node.node(setup + (
        f'\nconst bad = [];\nfor (const c of {json.dumps(cases)})' + '{\n'
        f'  const wrong = (c => {{ {check} }})(c);\n'
        '  if (wrong !== null) bad.push(JSON.stringify(c) + " -> " + wrong);\n}\n'
        'process.stdout.write(JSON.stringify(bad));\n'))


# (pick, uc, ep, tree) -> expected pick after the resolver runs
FLOW_PICK_TABLE = [
    (None, False, False, False, None),
    ('uc', True, True, False, 'uc'),
    ('ep', True, True, False, 'ep'),      # an entry point chosen after a use-case wins
    ('tree', True, False, True, 'tree'),
    ('ep', True, False, False, 'uc'),     # the entry point was cleared: fall back
    ('tree', True, False, False, 'uc'),
    ('uc', False, True, False, 'ep'),
    ('uc', False, False, True, 'tree'),
    ('uc', False, False, False, None),
    (None, True, True, False, 'ep'),
    (None, True, False, False, 'uc'),
]


def test_resolve_flow_pick_truth_table():
    """The pure resolver keeps `flowPick` on a selection that is still active."""
    cases = [{'pick': pick, 'live': {'uc': uc, 'ep': ep, 'tree': tree}, 'want': want}
             for pick, uc, ep, tree, want in FLOW_PICK_TABLE]
    bad = table_failures(
        viewer_node.function('resolveFlowPick'), cases,
        'const got = resolveFlowPick(c.pick, c.live); return got === c.want ? null : JSON.stringify(got);')
    assert bad == [], ('resolveFlowPick does not match the Flow-source truth table '
                       '(data-contract 13.4):\n' + '\n'.join(bad))


# (bbox, svg width, svg height) -> did fit() apply a transform?
FIT_TABLE = [
    ({'x': 0, 'y': 0, 'width': 400, 'height': 300}, 1600, 1000, True),
    ({'x': 0, 'y': 0, 'width': 400, 'height': 300}, 0, 0, False),     # no layout yet
    ({'x': 0, 'y': 0, 'width': 0, 'height': 0}, 1600, 1000, False),   # nothing drawn
    (None, 1600, 1000, False),                                       # getBBox() throws
]


def test_fit_reports_whether_it_applied_a_transform():
    """fit() must answer truthfully, because renderFlow only records the refit as done
    when it happened: a Flow drawn into a zero-width SVG has to be refitted later
    (data-contract 13.4)."""
    cases = [{'bb': bb, 'w': w, 'h': h, 'want': want} for bb, w, h, want in FIT_TABLE]
    setup = (
        'let k = 1, tx = 0, ty = 0, applied = 0;\n'
        'let bb = null, W = 0, H = 0;\n'
        'function apply(){ applied++; }\n'
        'const world = { getBBox(){ if (!bb) throw new Error("no layout"); return bb; } };\n'
        'const svg = { get clientWidth(){ return W; }, get clientHeight(){ return H; } };\n'
        + viewer_node.function('fit'))
    bad = table_failures(
        setup, cases,
        'bb = c.bb; W = c.w; H = c.h; applied = 0; const got = fit(); '
        'return got !== c.want ? "returned " + JSON.stringify(got) '
        ': !!applied !== c.want ? "applied " + applied : null;')
    assert bad == [], 'fit() must return true exactly when it applied a transform:\n' + '\n'.join(bad)
