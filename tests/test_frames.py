"""test_frames.py — the call stack behind a use-case's hops (data-contract 4.4, 7.4).

Everything here runs against `tests/fixtures/stack-frames/`: a small English repo
(`repo/orders/…`) and the extraction the real extractor produced from it, committed
beside it. The registry of that fixture exercises the five proof states, the status
ceiling and every edge kind but `on_commit` (which has its own parametrized case
below), so these tests assert on a build of real code rather than on hand-written
index arithmetic.

One test needs `node` (it re-runs the extractor to prove the committed extraction is
still what the extractor emits, and that the function-body import really is invisible
to it); every other test is pure Python.

Reference: docs/data-contract.md, sections 4.4, 5.5, 7.4, 10.3 and 11.
"""
import json
import os
import re
import subprocess
import sys

import pytest

from conftest import REPO_ROOT, skip_without_node, skip_without_node_binary

from pipeline import prep_data, usecases
from pipeline.usecases import ROLE_MAX_LEN
from pipeline.config import load_config

FIXTURE = os.path.join(REPO_ROOT, 'tests', 'fixtures', 'stack-frames')
FIXTURE_REPO = os.path.join(FIXTURE, 'repo')
ES = os.path.join(FIXTURE, 'es-output.json')
IM = os.path.join(FIXTURE, 'im-output.json')
CONFIG = os.path.join(FIXTURE, 'config.json')
USECASES = os.path.join(FIXTURE, 'usecases.json')

# The use-case of the fixture registry that carries frames, and the one that does not.
WITH_FRAMES = 0
WITHOUT_FRAMES = 1


def read(path):
    with open(path, encoding='utf-8') as fh:
        return json.load(fh)


@pytest.fixture(scope='module')
def extraction():
    """files, imports and the file finder of the fixture extraction."""
    config = load_config(CONFIG, '--config')
    files, path_index = prep_data.build_files(read(ES), prep_data.build_categorizer(config))
    imports = prep_data.build_imports(read(IM), path_index)
    return files, imports, usecases.make_file_finder(path_index, config['hop_path_prefixes'])


def index_of(files, path):
    """Index of `path` in the extraction, so a test never hardcodes a number."""
    for n, record in enumerate(files):
        if record['p'] == path:
            return n
    raise AssertionError(f'{path} is not in the fixture extraction')


def build(extraction, registry_path):
    """Run the pipeline over one registry file; returns (ucs, totals)."""
    files, imports, find_file = extraction
    totals = {'hops': 0, 'dropped': 0, 'use_cases': 0}
    ucs = prep_data.build_ucs(usecases.load_usecases(registry_path, '--ucs'),
                              files, find_file, totals, imports)
    return ucs, totals


def write_registry(tmp_path, entries, name='usecases.json'):
    path = tmp_path / name
    path.write_text(json.dumps(entries), encoding='utf-8')
    return str(path)


def one_uc(frames, hops=(), status='inferred', name='UC'):
    """A registry with a single use-case carrying `frames`."""
    return [{'name': name, 'status': status, 'hops': list(hops), 'frames': frames}]


def frames_of(ucs, index=WITH_FRAMES):
    return ucs[index]['frames']


def by_id(frames):
    return {f['id']: f for f in frames}


# ---------------------------------------------------------------------------
# the fixture registry, built end to end
# ---------------------------------------------------------------------------

def test_every_fixture_frame_resolves_to_the_file_it_cites(extraction):
    files, _, _ = extraction
    ucs, _ = build(extraction, USECASES)
    cited = [files[f['i']]['p'] for f in frames_of(ucs)]
    assert cited == ['orders/api/views.py', 'orders/common/mixins.py',
                     'orders/services/checkout.py', 'orders/services/checkout.py',
                     'orders/gateway/payments.py', 'orders/common/queue.py',
                     'orders/tasks/notify.py', 'orders/models/order.py',
                     'orders/api/views.py']


def test_a_frame_emits_exactly_the_fourteen_contract_keys(extraction):
    ucs, _ = build(extraction, USECASES)
    for frame in frames_of(ucs):
        assert tuple(frame) == prep_data.FRAME_KEYS, (
            'a frame emits exactly the keys of data-contract 7.4, in that order')


def test_depth_comes_from_the_parent_chain_and_a_worker_reopens_at_zero(extraction):
    ucs, _ = build(extraction, USECASES)
    depths = {f['id']: f['d'] for f in frames_of(ucs)}
    assert depths == {'S1': 0, 'S2': 1, 'S3': 1, 'S4': 2, 'S5': 2, 'S6': 2,
                      'S7': 0, 'S8': 1, 'S9': 0}, (
        'S7 is a worker frame: it reopens the stack at 0 although its parent sits at 2, '
        'and S8 is one call deeper than S7')


def test_the_five_proof_states_all_appear_in_the_fixture(extraction):
    ucs, _ = build(extraction, USECASES)
    proofs = {f['id']: f['proof'] for f in frames_of(ucs)}
    assert proofs == {'S1': 'entry',        # no parent
                      'S2': 'import',       # views.py imports mixins.py
                      'S3': 'import',
                      'S4': 'same_file',    # both in checkout.py
                      'S5': 'import',
                      'S6': 'import',
                      'S7': 'fail',         # worker picked up by job name: nothing static ties it
                      'S8': 'fail',         # a plain call with no import edge
                      'S9': 'unprovable'}   # an inbound call: no oracle in the pipeline
    oks = {f['id']: f['ok'] for f in frames_of(ucs)}
    assert oks['S7'] is False and oks['S8'] is False
    assert all(ok for fid, ok in oks.items() if fid not in ('S7', 'S8'))


def test_the_failing_frame_names_both_files_in_its_reason(extraction):
    ucs, _ = build(extraction, USECASES)
    failing = by_id(frames_of(ucs))['S8']
    assert failing['why'] == ('orders/tasks/notify.py does not import '
                              'orders/models/order.py in the import graph')


# ---------------------------------------------------------------------------
# proof by edge kind: a publisher names the task it publishes
# ---------------------------------------------------------------------------

NOTIFY = 'orders/tasks/notify.py:send_receipt'
ORDER = 'orders/models/order.py:Order.mark_paid'


def proof_of(extraction, tmp_path, edge, parent=NOTIFY, child=ORDER):
    """Proof of a two-frame stack whose second frame enters through `edge`."""
    frames = [{'id': 'A', 'parent': None, 'edge': 'entry', 'hop': parent},
              {'id': 'B', 'parent': 'A', 'edge': edge, 'hop': child}]
    if edge == 'other':
        frames[1]['edge_note'] = 'a boundary the graph cannot see'
    ucs, _ = build(extraction, write_registry(tmp_path, one_uc(frames)))
    return by_id(frames_of(ucs))['B']


@pytest.mark.parametrize('edge', ['queue', 'on_commit'])
def test_a_queue_or_on_commit_edge_the_publisher_does_not_import_fails(
        extraction, tmp_path, edge):
    """Publishing a task or arming a commit hook names the task class in the code."""
    frame = proof_of(extraction, tmp_path, edge)
    assert frame['proof'] == 'fail'
    assert frame['ok'] is False
    assert 'does not import' in frame['why']


def test_a_worker_frame_outside_the_publisher_file_and_its_imports_fails(
        extraction, tmp_path):
    frame = proof_of(extraction, tmp_path, 'worker')
    assert frame['proof'] == 'fail'
    assert 'worker' in frame['why']


def test_a_worker_frame_in_the_publisher_file_is_proven_by_the_file(extraction, tmp_path):
    frame = proof_of(extraction, tmp_path, 'worker',
                     parent='orders/services/checkout.py:CheckoutService.place',
                     child='orders/services/checkout.py:validate_items')
    assert frame['proof'] == 'same_file'


def test_a_queue_edge_the_publisher_imports_is_proven_by_the_graph(extraction, tmp_path):
    frame = proof_of(extraction, tmp_path, 'queue',
                     parent='orders/services/checkout.py:CheckoutService.place',
                     child='orders/common/queue.py:enqueue')
    assert frame['proof'] == 'import'


@pytest.mark.parametrize('edge', ['inbound', 'other'])
def test_only_inbound_and_other_edges_are_unprovable(extraction, tmp_path, edge):
    frame = proof_of(extraction, tmp_path, edge)
    assert frame['proof'] == 'unprovable'
    assert frame['ok'] is True


def test_an_other_edge_keeps_its_note_and_a_mock_reason_keeps_its_prefix(extraction):
    ucs, _ = build(extraction, USECASES)
    gateway = by_id(frames_of(ucs))['S5']
    assert gateway['e'] == 'other'
    assert gateway['en'].startswith('into the payment provider')
    assert gateway['sr'].startswith('mock:'), (
        "the mock: prefix is a note inside status_reason, not a status value")
    assert gateway['st'] in usecases.STATUSES


def test_a_registry_without_frames_emits_no_frames_key(extraction):
    ucs, _ = build(extraction, USECASES)
    assert 'frames' not in ucs[WITHOUT_FRAMES], (
        'frames is optional: a use-case that declares none must be byte for byte '
        'what it was before frames existed')
    assert 'frames' in ucs[WITH_FRAMES]


def test_the_fixture_registry_reports_nothing_on_stderr(extraction, capsys):
    build(extraction, USECASES)
    assert capsys.readouterr().err == '', (
        'the committed fixture must build clean: every hop is a frame, every citation '
        'resolves and every symbol is declared')


# ---------------------------------------------------------------------------
# status ceiling
# ---------------------------------------------------------------------------

def test_a_frame_never_outranks_its_use_case_even_through_an_alias(extraction, tmp_path):
    """The fixture's S4 asks for `verificado-agente` under an `inferred` use-case."""
    ucs, _ = build(extraction, USECASES)
    assert by_id(frames_of(ucs))['S4']['st'] == 'inferred'

    registry = write_registry(tmp_path, one_uc(
        status='hypothesis',
        hops=['orders/api/views.py:CheckoutView — enters'],
        frames=[{'id': 'A', 'parent': None, 'edge': 'entry',
                 'hop': 'orders/api/views.py:CheckoutView',
                 'status': 'verificado-humano'}]))
    built, _ = build(extraction, registry)
    assert frames_of(built)[0]['st'] == 'hypothesis', (
        'human-verified through its v1 alias is still capped at the use-case status')


def test_a_frame_below_the_use_case_keeps_its_own_status(extraction):
    ucs, _ = build(extraction, USECASES)
    assert by_id(frames_of(ucs))['S8']['st'] == 'outdated', (
        'the ceiling only ever lowers a status')


def test_a_frame_without_a_status_inherits_the_use_case(extraction):
    ucs, _ = build(extraction, USECASES)
    assert by_id(frames_of(ucs))['S1']['st'] == ucs[WITH_FRAMES]['status'] == 'inferred'


# ---------------------------------------------------------------------------
# what is dropped, and what only warns
# ---------------------------------------------------------------------------

def test_a_frame_whose_citation_does_not_resolve_is_dropped_and_reported(
        extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'A', 'parent': None, 'edge': 'entry', 'hop': 'orders/api/views.py:CheckoutView'},
        {'id': 'B', 'parent': 'A', 'edge': 'call', 'hop': 'orders/nowhere/gone.py:Missing'}]))
    ucs, totals = build(extraction, registry)
    assert [f['id'] for f in frames_of(ucs)] == ['A']
    err = capsys.readouterr().err
    assert 'UC UC: 1/2 frames resolved' in err
    assert '  dropped [file not found in the extraction]: orders/nowhere/gone.py:Missing' in err
    assert totals['frames_dropped'] == 1


def test_dropping_a_frame_cascades_to_its_whole_subtree(extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'A', 'parent': None, 'edge': 'entry', 'hop': 'orders/api/views.py:CheckoutView'},
        {'id': 'B', 'parent': 'A', 'edge': 'call', 'hop': 'orders/nowhere/gone.py'},
        {'id': 'C', 'parent': 'B', 'edge': 'call', 'hop': 'orders/models/order.py:Order'},
        {'id': 'D', 'parent': 'C', 'edge': 'call', 'hop': 'orders/models/order.py:Order.total'}]))
    ucs, totals = build(extraction, registry)
    assert [f['id'] for f in frames_of(ucs)] == ['A'], (
        'C lost its parent with B, and D lost its parent with C: a detached frame must '
        'not be silently redrawn as a root of the stack')
    err = capsys.readouterr().err
    assert '  dropped [parent "B" not in frames]: orders/models/order.py:Order' in err
    assert '  dropped [parent "C" not in frames]: orders/models/order.py:Order.total' in err
    assert totals['frames_dropped'] == 3


def test_a_frame_pointing_at_a_parent_that_never_existed_is_dropped(extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'A', 'parent': None, 'edge': 'entry', 'hop': 'orders/api/views.py:CheckoutView'},
        {'id': 'B', 'parent': 'TYPO', 'edge': 'call', 'hop': 'orders/models/order.py:Order'}]))
    ucs, _ = build(extraction, registry)
    assert [f['id'] for f in frames_of(ucs)] == ['A']
    assert 'dropped [parent "TYPO" not in frames]' in capsys.readouterr().err


def test_an_unknown_edge_warns_and_becomes_other_instead_of_a_false_red(
        extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'A', 'parent': None, 'edge': 'entry', 'hop': 'orders/api/views.py:CheckoutView'},
        {'id': 'B', 'parent': 'A', 'edge': 'websocket',
         'hop': 'orders/models/order.py:Order'}]))
    ucs, _ = build(extraction, registry)
    frame = frames_of(ucs)[1]
    assert frame['e'] == 'other'
    assert frame['proof'] == 'unprovable', (
        'coercing an unknown edge to call would paint a red that the registry never '
        'claimed: views.py does not import order.py')
    assert ('warning: UC UC: frame B: unknown edge "websocket", using "other"'
            in capsys.readouterr().err)


def test_a_duplicate_frame_id_keeps_the_first_and_warns(extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'A', 'parent': None, 'edge': 'entry', 'hop': 'orders/api/views.py:CheckoutView'},
        {'id': 'A', 'parent': None, 'edge': 'entry', 'hop': 'orders/models/order.py:Order'}]))
    ucs, _ = build(extraction, registry)
    frames = frames_of(ucs)
    assert len(frames) == 1 and frames[0]['s'] == 'CheckoutView'
    assert 'warning: UC UC: duplicate frame id "A", keeping the first' in capsys.readouterr().err


def test_a_frame_with_an_undeclared_symbol_is_kept_and_warned_like_a_hop(
        extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'A', 'parent': None, 'edge': 'entry',
         'hop': 'orders/api/views.py:CheckoutView.deleted_method'}]))
    ucs, _ = build(extraction, registry)
    assert len(frames_of(ucs)) == 1, 'an undeclared symbol warns, it never drops the frame'
    err = capsys.readouterr().err
    assert ('unverified symbol [CheckoutView.deleted_method not declared in '
            'orders/api/views.py]') in err
    assert 'sym_ok' not in json.dumps(ucs), 'the result of that check is not stored'


# ---------------------------------------------------------------------------
# the invariant: every hop is a frame
# ---------------------------------------------------------------------------

def test_a_hop_with_no_frame_is_reported(extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(
        hops=['orders/api/views.py:CheckoutView — enters',
              'orders/models/order.py:Order.mark_paid — never made it into the stack'],
        frames=[{'id': 'A', 'parent': None, 'edge': 'entry',
                 'hop': 'orders/api/views.py:CheckoutView'}]))
    _, totals = build(extraction, registry)
    err = capsys.readouterr().err
    assert ('  hop without frame [no frame cites orders/models/order.py:Order.mark_paid]: '
            'orders/models/order.py:Order.mark_paid — never made it into the stack') in err
    assert totals['unframed_hops'] == 1


def test_a_hop_without_a_symbol_matches_any_frame_of_its_file(extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(
        hops=['orders/services/checkout.py — the whole file is the step'],
        frames=[{'id': 'A', 'parent': None, 'edge': 'entry',
                 'hop': 'orders/services/checkout.py:validate_items'}]))
    _, totals = build(extraction, registry)
    assert totals['unframed_hops'] == 0
    assert 'hop without frame' not in capsys.readouterr().err


def test_a_hop_citing_a_class_matches_a_frame_citing_one_of_its_methods(
        extraction, tmp_path, capsys):
    """A hop is told at the grain of the story, a frame at the grain of the call."""
    registry = write_registry(tmp_path, one_uc(
        hops=['orders/services/checkout.py:CheckoutService — the central rule'],
        frames=[{'id': 'A', 'parent': None, 'edge': 'entry',
                 'hop': 'orders/services/checkout.py:CheckoutService.place'}]))
    _, totals = build(extraction, registry)
    assert totals['unframed_hops'] == 0
    assert 'hop without frame' not in capsys.readouterr().err


def test_a_class_hop_is_not_matched_by_a_class_that_merely_starts_with_its_name(
        extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(
        hops=['orders/models/order.py:Order — the aggregate'],
        frames=[{'id': 'A', 'parent': None, 'edge': 'entry',
                 'hop': 'orders/models/order.py:OrderLine.total'}]))
    _, totals = build(extraction, registry)
    assert totals['unframed_hops'] == 1
    assert 'hop without frame [no frame cites orders/models/order.py:Order]' in (
        capsys.readouterr().err)


def test_a_hop_citing_a_method_is_not_matched_by_a_frame_citing_only_its_class(
        extraction, tmp_path, capsys):
    """The coarser side may be the hop, never the frame."""
    registry = write_registry(tmp_path, one_uc(
        hops=['orders/services/checkout.py:CheckoutService.place — the central rule'],
        frames=[{'id': 'A', 'parent': None, 'edge': 'entry',
                 'hop': 'orders/services/checkout.py:CheckoutService'}]))
    _, totals = build(extraction, registry)
    assert totals['unframed_hops'] == 1
    assert ('hop without frame [no frame cites '
            'orders/services/checkout.py:CheckoutService.place]') in capsys.readouterr().err


def test_a_frame_that_is_not_a_hop_is_never_reported(extraction, capsys):
    """Not every frame is a hop: that asymmetry is the point of the feature."""
    ucs, totals = build(extraction, USECASES)
    hop_pairs = {(h['i'], h['s']) for h in ucs[WITH_FRAMES]['hops']}
    registry_only = [f['id'] for f in frames_of(ucs) if (f['i'], f['s']) not in hop_pairs]
    assert registry_only, 'the fixture must carry frames the flat registry never lists'
    assert totals['unframed_hops'] == 0
    assert 'hop without frame' not in capsys.readouterr().err


def test_use_cases_without_frames_are_not_subject_to_the_invariant(extraction, capsys):
    _, totals = build(extraction, USECASES)
    assert totals['unframed_hops'] == 0, (
        'the second fixture use-case has three hops and no frames at all')
    assert 'frames resolved' not in capsys.readouterr().err


# ---------------------------------------------------------------------------
# what the evidence review asked the suite to pin (PR #17 review, 2026-09)
# ---------------------------------------------------------------------------

def test_the_fixture_exercises_every_edge_kind_but_on_commit():
    edges = {frame.get('edge', 'call') for frame in read(USECASES)[WITH_FRAMES]['frames']}
    assert edges == set(prep_data.FRAME_EDGES) - {'on_commit'}, (
        'the module docstring promises exactly this; on_commit is covered by '
        'test_a_queue_or_on_commit_edge_the_publisher_does_not_import_fails')


def test_a_role_longer_than_the_limit_is_truncated(extraction, tmp_path):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'A', 'parent': None, 'edge': 'entry', 'hop': VIEW, 'role': 'x' * (ROLE_MAX_LEN + 1)}]))
    ucs, _ = build(extraction, registry)
    assert frames_of(ucs)[0]['r'] == 'x' * ROLE_MAX_LEN


def test_an_empty_parent_becomes_null_and_a_bare_file_an_empty_symbol(extraction, tmp_path):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'A', 'parent': '', 'edge': 'entry', 'hop': 'orders/api/views.py'}]))
    ucs, _ = build(extraction, registry)
    frame = frames_of(ucs)[0]
    assert frame['parent'] is None
    assert frame['s'] == ''
    assert frame['d'] == 0 and frame['proof'] == 'entry'


def test_a_non_object_item_and_a_frame_without_an_id_are_dropped_and_counted(
        extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(frames=[
        'not a frame',
        {'parent': None, 'edge': 'entry', 'hop': SERVICE},
        {'id': 'A', 'parent': None, 'edge': 'entry', 'hop': VIEW}]))
    ucs, totals = build(extraction, registry)
    assert [f['id'] for f in frames_of(ucs)] == ['A']
    assert totals['frames_dropped'] == 2, 'both drops count toward --strict'
    err = capsys.readouterr().err
    assert 'dropped [frame must be an object]: not a frame' in err
    assert 'dropped [frame without an "id"]: ' + SERVICE in err


def test_a_worker_frame_inside_a_parent_cycle_is_dropped_with_it(extraction, tmp_path, capsys):
    """Reopening the depth does not exempt a worker from needing a rooted chain."""
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'R', 'parent': None, 'edge': 'entry', 'hop': VIEW},
        {'id': 'A', 'parent': 'B', 'edge': 'call', 'hop': VIEW},
        {'id': 'B', 'parent': 'A', 'edge': 'worker', 'hop': SERVICE}]))
    ucs, totals = build(extraction, registry)
    assert [f['id'] for f in frames_of(ucs)] == ['R']
    assert totals['frames_dropped'] == 2
    assert 'dropped [parent chain of "B" never reaches a root]' in capsys.readouterr().err


# ---------------------------------------------------------------------------
# a stack must reach a root
# ---------------------------------------------------------------------------

VIEW = 'orders/api/views.py:CheckoutView'
SERVICE = 'orders/services/checkout.py:CheckoutService.place'


def test_a_parent_cycle_is_dropped_because_it_never_reaches_a_root(extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'R', 'parent': None, 'edge': 'entry', 'hop': VIEW},
        {'id': 'A', 'parent': 'B', 'edge': 'call', 'hop': VIEW},
        {'id': 'B', 'parent': 'A', 'edge': 'call', 'hop': SERVICE}]))
    ucs, totals = build(extraction, registry)
    assert [f['id'] for f in frames_of(ucs)] == ['R'], 'the rooted frame survives, the cycle does not'
    assert totals['frames_dropped'] == 2
    stderr = capsys.readouterr().err
    assert 'dropped [parent chain of "A" never reaches a root]' in stderr
    assert 'dropped [parent chain of "B" never reaches a root]' in stderr


def test_a_frame_that_is_its_own_parent_is_dropped(extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'A', 'parent': 'A', 'edge': 'call', 'hop': VIEW}]))
    ucs, totals = build(extraction, registry)
    assert 'frames' not in ucs[0]
    assert totals['frames_dropped'] == 1
    assert 'dropped [parent chain of "A" never reaches a root]' in capsys.readouterr().err


def test_a_worker_frame_is_still_a_frame_of_its_parents_stack(extraction):
    """Reopening the depth is not the same as being a root: S7 hangs off S6."""
    ucs, totals = build(extraction, USECASES)
    assert by_id(frames_of(ucs))['S7']['parent'] == 'S6'
    assert totals['frames_dropped'] == 0


# ---------------------------------------------------------------------------
# rules of 4.4 that are kept but warned about
# ---------------------------------------------------------------------------

def test_an_other_edge_without_a_note_warns(extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'A', 'parent': None, 'edge': 'entry', 'hop': VIEW},
        {'id': 'B', 'parent': 'A', 'edge': 'other', 'hop': SERVICE}]))
    ucs, _ = build(extraction, registry)
    assert len(frames_of(ucs)) == 2, 'warned, not dropped'
    assert 'warning: UC UC: frame B: edge "other" without an edge_note' in capsys.readouterr().err


def test_a_line_reference_in_a_frame_citation_warns(extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'A', 'parent': None, 'edge': 'entry', 'hop': VIEW},
        {'id': 'B', 'parent': 'A', 'edge': 'call', 'hop': 'orders/services/checkout.py:120'},
        {'id': 'C', 'parent': 'A', 'edge': 'call', 'hop': 'orders/services/checkout.py:10-20'}]))
    ucs, _ = build(extraction, registry)
    assert len(frames_of(ucs)) == 3
    stderr = capsys.readouterr().err
    assert 'warning: UC UC: frame B: line reference "120" in a frame citation' in stderr
    assert 'warning: UC UC: frame C: line reference "10-20" in a frame citation' in stderr


def test_an_entry_edge_with_a_parent_warns(extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'A', 'parent': None, 'edge': 'entry', 'hop': VIEW},
        {'id': 'B', 'parent': 'A', 'edge': 'entry', 'hop': SERVICE}]))
    ucs, _ = build(extraction, registry)
    assert len(frames_of(ucs)) == 2
    assert 'warning: UC UC: frame B: edge "entry" on a frame that has a parent' in capsys.readouterr().err


def test_an_unknown_edge_without_a_note_is_warned_about_once(extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'A', 'parent': None, 'edge': 'entry', 'hop': VIEW},
        {'id': 'B', 'parent': 'A', 'edge': 'rpc', 'hop': SERVICE}]))
    build(extraction, registry)
    warnings = [ln for ln in capsys.readouterr().err.splitlines() if ln.startswith('warning:')]
    assert warnings == ['warning: UC UC: frame B: unknown edge "rpc", using "other"'], (
        'the author never wrote "other": the missing note is not theirs to be blamed for')


def test_a_dropped_frame_is_not_warned_about(extraction, tmp_path, capsys):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'B', 'parent': 'gone', 'edge': 'entry', 'hop': SERVICE}]))
    build(extraction, registry)
    stderr = capsys.readouterr().err
    assert 'dropped [parent "gone" not in frames]' in stderr
    assert 'warning:' not in stderr


def test_the_committed_fixture_triggers_none_of_those_warnings(extraction, capsys):
    build(extraction, USECASES)
    assert 'warning:' not in capsys.readouterr().err


# ---------------------------------------------------------------------------
# one vocabulary, several places: the copies are compared, not trusted
# ---------------------------------------------------------------------------

CONTRACT = os.path.join(REPO_ROOT, 'docs', 'data-contract.md')
SCHEMA = os.path.join(REPO_ROOT, 'schemas', 'usecases.schema.json')
TEMPLATE = os.path.join(REPO_ROOT, 'viewer', 'template.html')


def text_of(path):
    with open(path, encoding='utf-8') as fh:
        return fh.read()


def contract_slice(start, end):
    """The contract text between two anchors, failing with the anchor's name."""
    text = text_of(CONTRACT)
    begin = text.find(start)
    assert begin >= 0, f'anchor not found in docs/data-contract.md: {start!r}'
    stop = text.find(end, begin + len(start))
    assert stop >= 0, f'anchor not found in docs/data-contract.md after {start!r}: {end!r}'
    return text[begin:stop]


# First cell of a table row holding one backticked word, padding tolerated.
ROW_KEY = re.compile(r'^\|\s*`(\w+)`\s*\|', re.M)


def js_object_keys(name):
    """The keys of the top-level `const <name> = {...};` literal of the viewer."""
    match = re.search(r'const %s = \{(.*?)\};' % name, text_of(TEMPLATE), re.S)
    assert match, f'const {name} not found in viewer/template.html'
    return re.findall(r"['\"]?(\w+)['\"]?\s*:\s*[\['\"]", match.group(1))


def test_the_contract_key_table_lists_exactly_the_emitted_keys():
    table = contract_slice('#### `ucs[].frames`', 'Those fourteen keys')
    documented = ROW_KEY.findall(table)
    assert tuple(documented) == prep_data.FRAME_KEYS, (
        'docs/data-contract.md 7.4 must list the emitted frame keys exactly, in order')
    assert len(prep_data.FRAME_KEYS) == 14, 'the contract says "fourteen keys"'


def test_the_contract_proof_table_lists_exactly_the_proof_states():
    table = contract_slice('The five proof states', '`fail` is the only red state')
    documented = ROW_KEY.findall(table)
    assert documented[0] == 'proof', 'the header cell of the table'
    assert tuple(documented[1:]) == prep_data.FRAME_PROOFS
    assert len(prep_data.FRAME_PROOFS) == 5, 'the contract says "five proof states"'


def test_the_fixture_reaches_exactly_the_declared_proof_states(extraction):
    ucs, _ = build(extraction, USECASES)
    assert {f['proof'] for f in frames_of(ucs)} == set(prep_data.FRAME_PROOFS), (
        'the fixture reaches every declared state, so an undeclared one would show here')


def test_the_contract_names_exactly_the_edge_kinds():
    paragraph = contract_slice('**Edge kinds.**', '`worker` and `inbound` reopen')
    # `kind` (what it means): the gloss may start on the next line after a rewrap
    assert tuple(re.findall(r'`(\w+)`\s+\(', paragraph)) == prep_data.FRAME_EDGES


def test_the_schema_edge_enum_is_the_pipeline_edge_list():
    enum = read(SCHEMA)['definitions']['frame']['properties']['edge']['enum']
    assert tuple(enum) == prep_data.FRAME_EDGES


def test_the_viewer_tables_cover_every_edge_and_every_proof():
    assert set(js_object_keys('STACK_GLYPH')) == set(prep_data.FRAME_EDGES)
    assert set(js_object_keys('STACK_PROOF')) == set(prep_data.FRAME_PROOFS)
    # entry and call draw no kind label and `other` shows its note; the rest need a string
    labelled = set(prep_data.FRAME_EDGES) - {'entry', 'call', 'other'}
    assert set(js_object_keys('STACK_EDGE')) == labelled
    html = text_of(TEMPLATE)
    for proof in prep_data.FRAME_PROOFS:
        assert f"'flow.stack.proof.{proof}'" in html
    for edge in labelled:
        assert f"'flow.stack.edge.{edge}'" in html


# ---------------------------------------------------------------------------
# the citations that broke, kept in the map (data-contract 7.4, 13.5)
# ---------------------------------------------------------------------------

BROKEN = [
    {'id': 'A', 'parent': None, 'edge': 'entry', 'hop': 'orders/api/views.py:CheckoutView'},
    {'id': 'B', 'parent': 'A', 'hop': 'orders/nowhere/gone.py:Gone'},
    {'id': 'C', 'parent': 'B', 'hop': 'orders/services/checkout.py:CheckoutService'},
    {'id': 'D', 'parent': 'A', 'hop': '/orders/api/views.py:CheckoutView'},
    {'id': 'E', 'parent': 'A', 'hop': 'nothing cited'},
    {'parent': 'A', 'hop': 'orders/api/views.py:CheckoutView'}]


def test_the_map_keeps_each_citation_that_did_not_resolve_with_its_reason(extraction, tmp_path):
    """Hops, entry points and frames; a frame dropped for another reason is not a citation."""
    registry = [dict(one_uc(BROKEN, ['views.py:CheckoutView', VIEW])[0], entry_points=[
        'http: POST /checkout (orders/api/gone.py:CheckoutView)', 'cli: no file here'])]
    ucs, _ = build(extraction, write_registry(tmp_path, registry))
    assert ucs[0]['broken'] == [
        {'k': 'hop', 'c': 'views.py:CheckoutView', 'why': 'no_file'},
        {'k': 'entry', 'c': 'http: POST /checkout (orders/api/gone.py:CheckoutView)',
         'why': 'no_file'},
        {'k': 'entry', 'c': 'cli: no file here', 'why': 'no_citation'},
        {'k': 'frame', 'c': 'orders/nowhere/gone.py:Gone', 'why': 'no_file'},
        {'k': 'frame', 'c': '/orders/api/views.py:CheckoutView', 'why': 'leading_slash'},
        {'k': 'frame', 'c': 'nothing cited', 'why': 'no_citation'}]
    assert list(ucs[0])[-1] == 'broken'
    assert {b['why'] for b in ucs[0]['broken']} <= set(usecases.BROKEN_CODES)


def test_a_python_symbol_that_is_not_there_is_kept_only_when_the_source_proves_it(
        extraction, tmp_path, capsys):
    """Without the sources the extractor's lists only warn: they are not a proof."""
    from pipeline.pyindex import PyIndex
    files, imports, find_file = extraction
    registry = usecases.load_usecases(write_registry(tmp_path, [dict(
        one_uc([{'id': 'A', 'hop': 'orders/api/views.py:CheckoutView.gone'}],
               ['orders/api/views.py:CheckoutView.gone', VIEW])[0],
        entry_points=['http: POST /checkout (orders/api/views.py:Gone)'])]))
    totals = {'hops': 0, 'dropped': 0, 'use_cases': 0}
    ucs = prep_data.build_ucs(registry, files, find_file, dict(totals), imports)
    assert 'broken' not in ucs[0]
    assert 'unverified symbol [CheckoutView.gone not declared' in capsys.readouterr().err
    index = PyIndex(FIXTURE_REPO, [f['p'] for f in files], quiet=True)
    ucs = prep_data.build_ucs(registry, files, find_file, dict(totals), imports, index)
    assert ucs[0]['broken'] == [
        {'k': 'hop', 'c': 'orders/api/views.py:CheckoutView.gone', 'why': 'no_symbol'},
        {'k': 'entry', 'c': 'http: POST /checkout (orders/api/views.py:Gone)',
         'why': 'no_symbol'},
        {'k': 'frame', 'c': 'orders/api/views.py:CheckoutView.gone', 'why': 'no_symbol'}]
    assert len(ucs[0]['hops']) == 2 and len(ucs[0]['frames']) == 1, 'the symbol drops nothing'
    err = capsys.readouterr().err
    assert 'UC UC: 1/1 entry points resolved\n  unverified symbol [Gone not declared in ' \
           'orders/api/views.py]: http: POST /checkout (orders/api/views.py:Gone)' in err


def test_the_fixture_registry_has_nothing_broken(extraction):
    ucs, _ = build(extraction, USECASES)
    assert not any('broken' in uc for uc in ucs)


def test_the_contract_lists_exactly_the_reasons_a_citation_breaks_for():
    table = contract_slice('#### `ucs[].broken`', '#### `ucs[].frames`')
    assert tuple(ROW_KEY.findall(table)[3:]) == usecases.BROKEN_CODES
    html = text_of(TEMPLATE)
    for key in ('hop', 'frame', 'entry') + usecases.BROKEN_CODES:
        assert html.count(f"'detail.broken.{key}':") == 2, f'{key}: one string per language'


@pytest.mark.parametrize('lang, kind, reason', [
    ('en', 'entry point', 'the file is not on this map'),
    ('pt-BR', 'ponto de entrada', 'o arquivo não está neste mapa'),
])
def test_the_panel_shows_what_broke_as_text_with_the_reason_and_no_link(
        tmp_path, lang, kind, reason):
    skip_without_node_binary()
    html = text_of(TEMPLATE)

    def lifted(start, end):
        return html[html.index(start):html.index(end, html.index(start)) + len(end)]
    broken = [{'k': 'entry', 'c': 'GET /x (a/<b>gone</b>.py:Run)', 'why': 'no_file'},
              {'k': 'hop', 'c': 'a/b.py:Run.go — "runs"', 'why': 'no_symbol'}]
    script = tmp_path / 'broken.js'
    script.write_text('\n'.join([
        'const META = {lang: %s};' % json.dumps(lang),
        lifted('const UI_STRINGS = {', '\n};\n'),
        'const LANG = META.lang;',
        lifted('function t(key, vars){', '\n}\n'),
        lifted('function esc(s){', '\n'),
        lifted('function brokenRows(u){', '\n}\n'),
        'console.log(JSON.stringify([brokenRows({broken: %s}), brokenRows({hops: []})]));'
        % json.dumps(broken)]), encoding='utf-8')
    done = subprocess.run(['node', str(script)], capture_output=True, text=True,
                          encoding='utf-8')
    assert done.returncode == 0, done.stderr
    shown, nothing = json.loads(done.stdout)
    assert nothing == ''
    assert 'GET /x (a/&lt;b&gt;gone&lt;/b&gt;.py:Run)' in shown and '<b>' not in shown
    assert f'{kind} · {reason}' in shown and '(2)' in shown
    assert 'a/b.py:Run.go — &quot;runs&quot;' in shown
    assert not re.search(r'data-|href|<a\b|<button|onclick', shown), 'nothing there to open'


# ---------------------------------------------------------------------------
# --strict, through the CLI
# ---------------------------------------------------------------------------

def run_prep_data(out, ucs_path, strict=True):
    command = [sys.executable, os.path.join(REPO_ROOT, 'pipeline', 'prep_data.py'),
               '--es', ES, '--imports', IM, '--config', CONFIG, '--ucs', ucs_path,
               '--out', str(out)]
    if strict:
        command.append('--strict')
    # the child degrades what its console cannot encode (_common.warn); asking it for
    # UTF-8 keeps the em dash of a quoted hop readable on a cp1252 Windows runner
    env = dict(os.environ, PYTHONIOENCODING='utf-8')
    return subprocess.run(command, capture_output=True, text=True, encoding='utf-8', env=env)


def test_strict_is_green_on_the_committed_fixture(tmp_path):
    result = run_prep_data(tmp_path / 'data.json', USECASES)
    assert result.returncode == 0, result.stderr
    assert ' frames=9 ' in result.stdout


def test_strict_exits_three_on_a_hop_with_no_frame(tmp_path):
    registry = write_registry(tmp_path, one_uc(
        hops=['orders/api/views.py:CheckoutView — enters',
              'orders/models/order.py:Order.mark_paid — never made it into the stack'],
        frames=[{'id': 'A', 'parent': None, 'edge': 'entry',
                 'hop': 'orders/api/views.py:CheckoutView'}]))
    result = run_prep_data(tmp_path / 'data.json', registry)
    assert result.returncode == prep_data.STRICT_EXIT
    assert 'hop without frame [no frame cites orders/models/order.py:Order.mark_paid]' in result.stderr
    assert 'strict: 1 hops without a frame' in result.stderr


def test_strict_exits_three_on_a_dropped_frame(tmp_path):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'A', 'parent': None, 'edge': 'entry', 'hop': 'orders/api/views.py:CheckoutView'},
        {'id': 'B', 'parent': 'A', 'edge': 'call', 'hop': 'orders/nowhere/gone.py'}]))
    result = run_prep_data(tmp_path / 'data.json', registry)
    assert result.returncode == prep_data.STRICT_EXIT
    assert 'strict: 1 frames dropped' in result.stderr


def test_strict_exits_three_on_a_parent_cycle(tmp_path):
    registry = write_registry(tmp_path, one_uc(frames=[
        {'id': 'A', 'parent': 'B', 'edge': 'call', 'hop': VIEW},
        {'id': 'B', 'parent': 'A', 'edge': 'call', 'hop': SERVICE}]))
    result = run_prep_data(tmp_path / 'data.json', registry)
    assert result.returncode == prep_data.STRICT_EXIT
    assert 'strict: 2 frames dropped' in result.stderr


@pytest.mark.parametrize('bad', [1, 2.5, 'abc', {}])
def test_frames_that_is_not_an_array_is_a_fatal_input_error_not_a_traceback(tmp_path, bad):
    """Data-contract 11: a bad input exits 1 with `--ucs: <message>`, never a traceback."""
    registry = write_registry(tmp_path, [{'name': 'UC', 'frames': bad}])
    result = run_prep_data(tmp_path / 'data.json', registry, strict=False)
    assert result.returncode == 1
    assert '--ucs: use-case "UC": frames must be an array' in result.stderr
    assert 'Traceback' not in result.stderr


def test_strict_joins_every_reason_it_has(tmp_path):
    registry = write_registry(tmp_path, one_uc(
        hops=['orders/models/order.py:Order.mark_paid — no frame cites me'],
        frames=[{'id': 'A', 'parent': None, 'edge': 'entry', 'hop': VIEW},
                {'id': 'B', 'parent': 'A', 'edge': 'call', 'hop': 'orders/nowhere.py:Ghost'}]))
    result = run_prep_data(tmp_path / 'data.json', registry)
    assert result.returncode == prep_data.STRICT_EXIT
    assert 'strict: 1 frames dropped, 1 hops without a frame' in result.stderr


def test_a_failing_proof_is_a_finding_not_a_gate(tmp_path):
    """`fail` is drawn red and never affects --strict: the registry often cannot fix
    it (the committed fixture carries two on purpose: a worker picked up by name and a
    function-body import), so gating on it would make an honest registry unbuildable
    (data-contract 7.4, 10.3)."""
    result = run_prep_data(tmp_path / 'data.json', USECASES)
    assert result.returncode == 0, result.stderr
    data = read(str(tmp_path / 'data.json'))
    assert [f['id'] for f in data['ucs'][WITH_FRAMES]['frames'] if f['proof'] == 'fail'] == ['S7', 'S8']


def test_without_strict_the_same_registry_exits_zero(tmp_path):
    registry = write_registry(tmp_path, one_uc(
        hops=['orders/models/order.py:Order.mark_paid — never made it into the stack'],
        frames=[{'id': 'A', 'parent': None, 'edge': 'entry',
                 'hop': 'orders/api/views.py:CheckoutView'}]))
    result = run_prep_data(tmp_path / 'data.json', registry, strict=False)
    assert result.returncode == 0, result.stderr
    assert 'hop without frame' in result.stderr, 'reported, but never fatal without --strict'


# ---------------------------------------------------------------------------
# the committed extraction, against the extractor of today
# ---------------------------------------------------------------------------

def test_the_committed_extraction_is_what_the_extractor_still_emits(tmp_path):
    """Re-extract `repo/` and compare, so a stale fixture fails here and nowhere else.

    It also pins the one property the `fail` proof state rests on: the import inside
    `send_receipt`'s body is invisible to the import graph.
    """
    skip_without_node()
    run_dir = tmp_path / 'extraction'
    run_dir.mkdir()
    result = subprocess.run(
        ['node', os.path.join(REPO_ROOT, 'extractor', 'extract.mjs'), FIXTURE_REPO,
         '--out', str(run_dir), '--lang', 'python'],
        capture_output=True, text=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr

    fresh = read(str(run_dir / 'im-output.json'))['importMap']
    assert fresh == read(IM)['importMap'], (
        'tests/fixtures/stack-frames/im-output.json has drifted from repo/; regenerate '
        'it with extractor/extract.mjs (docs/data-contract.md 10.1)')

    assert fresh['orders/tasks/notify.py'] == [], (
        'send_receipt imports Order inside its function body: the import graph must stay '
        'blind to it, which is what makes the S8 frame a real `fail`')
    assert 'orders/models/order.py' in fresh['orders/services/checkout.py'], (
        'a module-level import of the same module is seen, so the blindness above is '
        'about where the import sits, not about the module')

    # whole records, not just their paths: a class that lost a method is drift too
    fresh_records = {r['path']: r for r in read(str(run_dir / 'es-output.json'))['results']}
    committed_records = {r['path']: r for r in read(ES)['results']}
    assert fresh_records == committed_records, (
        'tests/fixtures/stack-frames/es-output.json has drifted from repo/; regenerate '
        'it with extractor/extract.mjs (docs/data-contract.md 10.1)')
