"""test_e2e.py — end-to-end tests against the golden extraction and the sample repo.

Three groups:

- Fast, deterministic tests that run prep_data.py, prep_extra.py and inject.py as
  subprocesses against the committed golden extraction (tests/golden/), once for each
  example config — no Node, no filesystem scan, so these always run.
- Tests that need a real extraction (pipeline/build.py end to end, and the
  extractor's own golden_check.py) — these call node and skip cleanly, with a
  message, when node or extractor/node_modules is not available.
- Layout tests that run a pure JavaScript block extracted from viewer/template.html
  under node — these need the node binary only, never the extractor.

Reference: docs/data-contract.md, sections 1, 6, 8 and 10.
"""
import functools
import json
import os
import re
import subprocess
import sys

import pytest

import viewer_node
from conftest import (CONFIG_DIR, EXAMPLE_REPO, EXAMPLE_USECASES, GOLDEN_DIR, REPO_ROOT,
                      VIEWER_TEMPLATE, skip_without_node, skip_without_node_binary)

SCRIPT_TAG = re.compile(r'<script(?:\s[^>]*)?>(.*?)</script>', re.S)
CONFIGS = ['example.json', 'example-ddd.json']


def run_pipeline_script(script, args):
    """Run one pipeline/<script> as a subprocess, the way the CLI contract requires."""
    done = subprocess.run([sys.executable, os.path.join(REPO_ROOT, 'pipeline', script), *args],
                          cwd=REPO_ROOT, capture_output=True, text=True, encoding='utf-8')
    assert done.returncode == 0, f'{script}: {done.stderr}'
    return done


@pytest.fixture(scope='module')
def built(tmp_path_factory):
    """built(config name): the golden extraction taken through prep_data.py, prep_extra.py
    and inject.py with one of the example configs, once however many tests ask: what each
    step wrote, and where."""
    @functools.lru_cache(maxsize=None)
    def build(name):
        folder = tmp_path_factory.mktemp('built')
        data, extra, page = folder / 'data.json', folder / 'extra.json', folder / 'map.html'
        common = ['--es', os.path.join(GOLDEN_DIR, 'es-output.json'),
                  '--imports', os.path.join(GOLDEN_DIR, 'im-output.json'),
                  '--config', os.path.join(CONFIG_DIR, name), '--ucs', EXAMPLE_USECASES]
        data_step = run_pipeline_script('prep_data.py', common + ['--out', str(data)])
        extra_step = run_pipeline_script('prep_extra.py', common + [
            '--repo', EXAMPLE_REPO, '--out', str(extra)])
        run_pipeline_script('inject.py', ['--template', VIEWER_TEMPLATE, '--data', str(data),
                                          '--extra', str(extra), '--out', str(page)])
        return {'data_path': str(data), 'data': json.loads(data.read_text(encoding='utf-8')),
                'data_stderr': data_step.stderr,
                'extra': json.loads(extra.read_text(encoding='utf-8')),
                'extra_stderr': extra_step.stderr, 'page': page.read_bytes()}
    return build


def parsers_count(stderr):
    match = re.search(r'(\d+) from parsers', stderr)
    assert match, f'expected the entry-points breakdown line in stderr, got: {stderr!r}'
    return int(match.group(1))


@pytest.mark.parametrize('config_name', CONFIGS)
def test_build_data_extra_and_html_for_each_config(built, config_name):
    one = built(config_name)
    data, extra = one['data'], one['extra']
    with open(EXAMPLE_USECASES, encoding='utf-8') as fh:
        raw_usecases = json.load(fh)

    assert data['meta']['nfiles'] > 0
    assert data['meta']['nimports'] > 0
    assert data['meta']['nucs'] == len(raw_usecases)
    assert sum(len(uc['hops']) for uc in data['ucs']) == sum(
        len(uc.get('hops', [])) for uc in raw_usecases), (
        f'expected every hop of examples/sample-drf/usecases.json to resolve against '
        f'the golden extraction; stderr was: {one["data_stderr"]!r}')
    assert extra['nfiles'] == data['meta']['nfiles']

    kinds = {e['kind'] for e in extra['entry_points']}
    if config_name == 'example.json':
        # config/example.json configures the django-drf parser: it contributes
        # HTTP routes on top of the use-cases' own declared/fallback entry points.
        assert {'http', 'command', 'other'} <= kinds
        assert parsers_count(one['extra_stderr']) > 0
    else:
        # config/example-ddd.json has no entry_points.parsers: no route comes from
        # a parser, only from what the use-cases declare or fall back to. 'http'
        # can still appear here — some use-cases declare "http: ..." entry points
        # themselves, independently of any parser (data-contract 5.2/6.2) — so the
        # real signal that distinguishes the two configs is the parser count, not
        # the presence of the 'http' kind.
        assert parsers_count(one['extra_stderr']) == 0

    assert '__MATRYOSHKER_DATA__' not in one['page'].decode('utf-8')


@pytest.mark.parametrize('config_name', CONFIGS)
def test_declared_entry_point_label_survives_a_route_parser(built, config_name):
    """A label a use-case author wrote must be the same with and without a parser."""
    entry_points = built(config_name)['extra']['entry_points']
    borrow = [e for e in entry_points if e['symbol'] == 'BookViewSet']
    assert len(borrow) == 1, entry_points
    assert borrow[0]['label'] == 'POST /api/books/{id}/borrow'
    assert borrow[0]['ucs'] == ['Member borrows a copy of a title']
    # the parser adds the route it observed instead of replacing the written label
    assert borrow[0]['route'] == ('/api/books' if config_name == 'example.json' else None)
    # and its generic label is not left over as an entry point of its own
    assert [e for e in entry_points if e['label'] == '/api/books'] == []


# The HTML spec only scans the first 1024 bytes for an encoding declaration, and a
# document without one is decoded by guessing: over HTTP with no charset in the
# Content-Type, Chromium falls back to windows-1252 and the map renders mojibake.
# The viewer's own text carries non-ASCII characters (the middle-dot separator, em
# dashes, ellipses, arrows, and every accented character of the pt-BR UI_STRINGS
# table), so a missing declaration is not cosmetic.
CHARSET_PRESCAN_BYTES = 1024
CHARSET_META = re.compile(rb'<meta[^>]+charset\s*=\s*["\']?utf-8', re.I)


def test_a_page_built_without_extra_declares_utf8_in_the_prescan_window(built, tmp_path):
    """--extra is optional: without it the page carries no entry points and no calls. The
    template declares the encoding and inject.py neither loses the declaration nor pushes
    it out of the window; the page is UTF-8 whatever the platform's default encoding."""
    out_path = tmp_path / 'map.html'
    run_pipeline_script('inject.py', ['--template', VIEWER_TEMPLATE,
                                      '--data', built('example.json')['data_path'],
                                      '--out', str(out_path)])
    page = out_path.read_bytes()
    assert CHARSET_META.search(page[:CHARSET_PRESCAN_BYTES]), (
        'the generated HTML has no <meta charset="utf-8"> within its first '
        f'{CHARSET_PRESCAN_BYTES} bytes: viewer/template.html lost it, or inject.py '
        'pushed it out; without it a browser guesses the encoding and non-ASCII UI '
        'text renders as mojibake')
    html = page.decode('utf-8')
    assert 'Â·' not in html
    embedded = json.loads(viewer_node.EMBEDDED.search(html).group(2))
    assert (embedded['entry_points'], embedded['calls']) == ([], {})


def test_nothing_in_the_data_can_end_or_swallow_the_script(tmp_path):
    """`<!--<script>` in a route would make a browser read the rest of the page as data."""
    nasty = '/a/<!--<script>/</script>/<pk>/'
    data_path, extra_path = tmp_path / 'data.json', tmp_path / 'extra.json'
    data_path.write_text(json.dumps({'meta': {'nfiles': 1}, 'files': [{'p': 'a.py'}]}),
                         encoding='utf-8')
    extra_path.write_text(json.dumps({'nfiles': 1, 'calls': {}, 'entry_points': [
        {'label': nasty}]}), encoding='utf-8')
    out_path = tmp_path / 'map.html'
    run_pipeline_script('inject.py', [
        '--template', VIEWER_TEMPLATE, '--data', str(data_path), '--extra', str(extra_path),
        '--out', str(out_path)])
    payload = viewer_node.EMBEDDED.search(out_path.read_text(encoding='utf-8')).group(2)
    assert '<' not in payload
    assert json.loads(payload)['entry_points'][0]['label'] == nasty


def test_last_script_of_injected_html_is_valid_javascript(built, tmp_path):
    """The template's second <script> (the viewer app) must still be syntactically
    valid JavaScript once the data has been injected into the first one."""
    skip_without_node_binary()
    scripts = SCRIPT_TAG.findall(built('example.json')['page'].decode('utf-8'))
    assert len(scripts) >= 2, 'expected at least the data script and the app script'
    script_path = tmp_path / 'app.js'
    script_path.write_text(scripts[-1], encoding='utf-8')
    result = subprocess.run(['node', '--check', str(script_path)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_build_py_end_to_end_against_sample_drf(tmp_path):
    """python pipeline/build.py, all four steps, against the real sample repo."""
    skip_without_node()

    out_path = tmp_path / 'matryoshker.html'
    extract_out = tmp_path / 'out'
    result = subprocess.run([
        sys.executable, os.path.join(REPO_ROOT, 'pipeline', 'build.py'),
        '--repo', EXAMPLE_REPO,
        '--config', os.path.join(CONFIG_DIR, 'example.json'),
        '--ucs', EXAMPLE_USECASES,
        '--out', str(out_path),
        '--extract-out', str(extract_out),
        '--lang', 'python',
    ], cwd=REPO_ROOT, capture_output=True, text=True, encoding='utf-8')

    assert result.returncode == 0, f'stdout={result.stdout!r} stderr={result.stderr!r}'
    html = out_path.read_text(encoding='utf-8')
    assert '__MATRYOSHKER_DATA__' not in html
    assert '<script type="application/json" id="data">' in html


def test_golden_check_against_fresh_extraction(tmp_path):
    """extractor/golden_check.py, run against a fresh extraction of examples/sample-drf.

    Regenerated exactly as CONTRIBUTING/README document it (--lang python), so a
    failure here means the committed extraction in tests/golden/ has drifted from
    examples/sample-drf and needs to be regenerated — not a bug in this test.
    """
    skip_without_node()

    run_dir = tmp_path / 'golden-run'
    run_dir.mkdir()
    extract_result = subprocess.run([
        'node', os.path.join(REPO_ROOT, 'extractor', 'extract.mjs'), EXAMPLE_REPO,
        '--out', str(run_dir), '--lang', 'python',
    ], capture_output=True, text=True, encoding='utf-8')
    assert extract_result.returncode == 0, extract_result.stderr

    check_result = subprocess.run([
        sys.executable, os.path.join(REPO_ROOT, 'extractor', 'golden_check.py'),
        '--run-dir', str(run_dir), '--golden-dir', GOLDEN_DIR,
    ], capture_output=True, text=True, encoding='utf-8')

    assert check_result.returncode == 0, (
        'extractor/golden_check.py reported a divergence between a fresh extraction '
        'of examples/sample-drf and the committed tests/golden/ fixture (likely stale '
        'relative to the sample repo, not a test bug):\n' + check_result.stdout)


# Drives the extracted block the way layoutPac does and reports the shape of the packed
# map and whether every label fits inside its own box.
GEOMETRY_HARNESS = """
const spec = __CLUSTERS__;
const cls = packClusters(spec.map(([key, n]) => [key, Array.from({length: n}, (_, i) => i)]));
const W = Math.max(...cls.map(c => c.x + c.w)), H = Math.max(...cls.map(c => c.y + c.h));
let overlap = false;
for (let i = 0; i < cls.length; i++) for (let j = i + 1; j < cls.length; j++) {
  const a = cls[i], b = cls[j];
  if (a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h) overlap = true;
}
console.log(JSON.stringify({
  w: W, h: H, overlap,
  labels: cls.map(c => ({shown: c.shown, full: c.label,
                         room: c.w - 2 * PAD, width: textW(c.shown, CLABEL_CHARW)}))}));
"""

FIXTURE_CLUSTERS = [['catalog', 5], ['lending/handlers', 3], ['lending/services', 3],
                    ['library', 3], ['catalog/services', 2], ['lending', 2],
                    ['lending/domain', 2], ['lending/tasks', 2], ['(root)', 1]]
STRESS_CLUSTERS = [[f'package{i}/subpackage_number_{i}', (i % 17) + 1] for i in range(48)]


@pytest.mark.parametrize('clusters', [FIXTURE_CLUSTERS, STRESS_CLUSTERS],
                         ids=['fixture', 'stress'])
def test_packages_layout_is_compact_and_labels_fit(clusters):
    """The packed map must stay near a screen aspect ratio for a small repo and for a
    much larger one, the cluster boxes must not overlap, and every drawn label must fit
    inside its own box (the width comes from the content, never from the viewport)."""
    out = viewer_node.node(viewer_node.block('pure layout geometry')
                           + GEOMETRY_HARNESS.replace('__CLUSTERS__', json.dumps(clusters)))
    ratio = out['w'] / out['h']
    assert 0.7 <= ratio <= 2.6, f'aspect ratio {ratio:.2f} for {len(clusters)} clusters'
    assert not out['overlap'], 'two cluster boxes overlap'
    for label in out['labels']:
        assert label['width'] <= label['room'] + 1e-6, label
        assert label['shown'] == label['full'] or label['shown'].endswith('…'), label
