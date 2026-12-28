"""prep_data.py — builds the viewer's data.json from the structural extraction.

Usage:
  python pipeline/prep_data.py --es es-output.json --imports im-output.json \
      --config config/<repo>.json [--ucs data/<repo>/usecases.json] [--repo <target repo>] \
      --out data.json [--strict]

Inputs:
  --es       output of the extractor's extract-structure step (deterministic)
  --imports  output of the extractor's import-map step
  --config   repo config: {repo, commit, date, lang, categories, rules, ...}
  --ucs      versioned use-case registry (optional)
  --repo     target repository root (optional): its Python files are read again to add the
             imports the extractor leaves out (function bodies, package re-exports)
Output: the JSON {meta, files, imports, ucs} the viewer reads.

Use-case hops that do not resolve (unreadable citation, or a file outside the
extraction) are dropped, and every drop is reported on stderr with its reason plus a
per-use-case summary. A hop whose symbol is not declared in the file it points at is
kept but reported too. A use-case may also carry `frames`, the call stack behind its
hops: frames resolve like hops, every hop must be cited by one, and the edge between
a frame and its parent is checked against the import graph. The exit code stays 0
unless --strict is given.

Reference: docs/data-contract.md, sections 7 and 10.3.
"""
import argparse
import json
import re

try:
    from _common import kb, norm_path, read_json, warn, warn_python_version, write_text
    from config import load_config
    from pyindex import PyIndex, declaration, method_owners
    from usecases import (ROLE_MAX_LEN, STATUSES, Reason, canonical_status, load_usecases,
                          make_file_finder, parse_hop, report_citations, report_total,
                          resolve_use_case)
except ImportError:  # run as a module: python -m pipeline.prep_data
    from pipeline._common import (kb, norm_path, read_json, warn, warn_python_version,
                                  write_text)
    from pipeline.config import load_config
    from pipeline.pyindex import PyIndex, declaration, method_owners
    from pipeline.usecases import (ROLE_MAX_LEN, STATUSES, Reason, canonical_status,
                                   load_usecases, make_file_finder, parse_hop,
                                   report_citations, report_total, resolve_use_case)

# Contract version written into meta; see docs/data-contract.md.
CONTRACT = 2

# A hop symbol that is a line reference (":120", ":120-145") instead of a name.
LINE_REF = re.compile(r'^\d+(?:-\d+)?$')

# Exit code used when --strict is given and a citation or a frame was dropped, or a
# hop has no frame.
STRICT_EXIT = 3

# The totals --strict looks at. What a use-case marked `outdated` adds to them is also
# counted under totals['excused'], and does not fail the build: the status already says it.
STRICT_KEYS = ('dropped', 'frames_dropped', 'unframed_hops')


def parse_args():
    ap = argparse.ArgumentParser(
        description="Builds the viewer's data.json from the structural extraction.")
    ap.add_argument('--es', required=True, metavar='FILE',
                    help='output of the extractor (extract-structure)')
    ap.add_argument('--imports', required=True, metavar='FILE',
                    help='output of the extractor (import map)')
    ap.add_argument('--config', required=True, metavar='FILE',
                    help='repo config: {repo, commit, date, lang, categories, rules, ...}')
    ap.add_argument('--ucs', default=None, metavar='FILE',
                    help='versioned use-case registry (optional)')
    ap.add_argument('--repo', default=None, metavar='DIR',
                    help='target repository root; adds the Python imports the extractor omits')
    ap.add_argument('--out', required=True, metavar='FILE',
                    help='path of the data.json to write')
    ap.add_argument('--strict', action='store_true',
                    help=f'exit {STRICT_EXIT} when a hop or a frame was dropped, or a hop has no frame')
    return ap.parse_args()


def build_categorizer(config):
    """Return the function that maps a file path to its configured category."""
    rules = [(prefix, category) for prefix, category in config['rules']]
    fallback = config['fallback_category']
    test_marker = config['test_path_marker']
    test_category = config['test_category']

    def categorize(path):
        for prefix, category in rules:
            if path.startswith(prefix):
                return category
        if test_marker and test_marker in path:
            return test_category
        return fallback

    return categorize


def add_missing_declarations(result, index):
    """Add the classes, methods and functions `ast` sees and the extraction lacks.

    The extractor walks the direct children of a module, so a class declared under a
    top-level `if` or `try` is absent from it, and with it from the map and the search.
    What the extractor did record is never changed.
    """
    classes, functions = index.declarations(norm_path(result['path']))
    known = {c['name']: c for c in (result.get('classes') or [])}
    names = {f['name'] if isinstance(f, dict) else f for f in (result.get('functions') or [])}
    for declared in classes:
        record = known.get(declared['name'])
        if record is None:
            result.setdefault('classes', []).append(declared)
        else:
            have = record.setdefault('methods', [])
            have += [m for m in declared['methods'] if m not in have]
    for declared in functions:
        if declared['name'] not in names:
            result.setdefault('functions', []).append(declared)


def build_files(es, categorize):
    """Flatten the structural extraction into file records + a path -> index map."""
    if 'results' not in es:
        raise SystemExit("--es: JSON has no 'results' key (expected the extract-structure output)")

    files, path_index = [], {}
    for result in es['results']:
        path = norm_path(result['path'])
        classes = [[c['name'], c.get('startLine', 0), c.get('endLine', 0), c.get('methods', [])]
                   for c in (result.get('classes') or [])]
        functions = []
        for fn in (result.get('functions') or []):
            if isinstance(fn, dict):
                line_range = fn.get('lineRange') or [fn.get('startLine', 0), fn.get('endLine', 0)]
                functions.append([fn['name'], line_range[0], line_range[1]])
            else:
                functions.append([fn, 0, 0])
        path_index[path] = len(files)
        files.append({'p': path, 'n': result.get('totalLines', 0), 'g': categorize(path),
                      'c': classes, 'f': functions})
    return files, path_index


def build_imports(im, path_index, index=None):
    """Turn the import map into deduplicated [source, target] index pairs.

    With a PyIndex, the imports only `ast` resolves are appended after the extractor's.
    """
    imports, seen = [], set()
    pairs = list(im.get('importMap', {}).items())
    if index is not None:
        pairs += list(index.imports().items())
    for src, dsts in pairs:
        s = path_index.get(norm_path(src))
        if s is None:
            continue
        for dst in dsts:
            t = path_index.get(norm_path(dst))
            if t is None or t == s or (s, t) in seen:
                continue
            seen.add((s, t))
            imports.append([s, t])
    return imports


def unverified_symbol(symbol, record, index=None):
    """Explain why a hop symbol is not declared in the file, or None when it is.

    A Python file the index parsed is answered by it, the way check.py answers: what the
    name means once the module has run, an inherited method included. That answer is a
    proof, so it comes as a Reason, with a code for the map. Any other file is answered
    from the extractor's lists: 'A.b' asks for a class A with a method b; 'X' accepts a
    class, a function or a method of any class. Line references and empty symbols are not
    checked.
    """
    if not symbol or LINE_REF.match(symbol):
        return None
    if index is not None and record['p'] in index.modules:
        if declaration(index, record['p'], symbol):
            return None
        owners = method_owners(index.modules[record['p']], symbol)
        if len(owners) > 1:
            return Reason('ambiguous_symbol', f'{symbol} is a method of '
                          f'{" and ".join(owners)} in {record["p"]}: write the class too')
        return Reason('no_symbol', f'{symbol} not declared in {record["p"]}')
    classes = {c[0]: (c[3] or []) for c in record['c']}
    functions = {f[0] for f in record['f']}
    if '.' in symbol:
        class_name, _, method = symbol.rpartition('.')
        if method in classes.get(class_name, ()):
            return None
    else:
        if symbol in classes or symbol in functions:
            return None
        if any(symbol in methods for methods in classes.values()):
            return None
    return f'{symbol} not declared in {record["p"]}'


def broken_citations(kind, dropped, notes=()):
    """What the map keeps of the citations that did not hold (data-contract 7.4).

    Only what was proved: a citation that names no file of the map, and a symbol a parsed
    Python file does not have. Each is {k: kind, c: the citation as written, why: code}.
    """
    return [{'k': kind, 'c': raw, 'why': why.code} for raw, why in [*dropped, *notes]
            if isinstance(why, Reason)]

# --- stack frames (data-contract 7.4) -------------------------------------------
# A use-case may carry `frames`: the same citations as its hops, but each with a
# `parent` and an `edge`, so a flow can be read as the call stack it really is
# instead of a flat list of levels. The pipeline resolves the citation exactly like
# a hop, derives the depth from the parent chain, caps the frame status at the
# use-case status and checks the edge against the extractor's import graph: a
# `call`, `queue` or `on_commit` edge holds when the parent's file imports the
# child's file, or when both are the same file, and a `worker` frame holds under the
# same test against its publisher. Only `inbound` and `other` cross a boundary the
# graph cannot see, so they are reported as not provable instead of red. Frames are a derived reading of the code, produced outside this tool: it
# resolves, checks and draws them, and ships no generator.

# The seven edge kinds a frame may declare (data-contract 7.4).
FRAME_EDGES = ('entry', 'call', 'queue', 'on_commit', 'worker', 'inbound', 'other')

# Edges that reopen the stack at depth 0: execution resumes in another process.
FRAME_REOPEN_EDGES = ('worker', 'inbound')

# The five proof states of an edge, in the order frame_proof() evaluates them.
FRAME_PROOFS = ('entry', 'same_file', 'import', 'unprovable', 'fail')

# The keys of an emitted frame, in the order they are written (data-contract 7.4).
FRAME_KEYS = ('id', 'parent', 'e', 'i', 's', 'r', 'd', 'reg', 'st', 'en', 'sr',
              'proof', 'why', 'ok')


def status_ceiling(status, uc_status):
    """A frame status never rises above the status of its use-case.

    STATUSES is ordered from the strongest claim to the weakest, so the ceiling is
    whichever of the two sits later in it.
    """
    return uc_status if STATUSES.index(status) < STATUSES.index(uc_status) else status


def frame_depth(frame, by_id):
    """Distance of a frame from the root of its stack.

    `worker` and `inbound` reopen the stack in another process, so they restart at
    0. Every frame that gets here reaches a root (build_frames drops the ones that do
    not), so the walk terminates.
    """
    depth, current = 0, frame
    while current['parent'] and current['e'] not in FRAME_REOPEN_EDGES:
        depth += 1
        if depth > len(by_id):  # unreachable while build_frames drops unrooted frames
            raise ValueError(f'frame {frame["id"]}: parent chain does not end')
        current = by_id[current['parent']]
    return depth


def reaches_root(frame, by_id):
    """Whether following `parent` from `frame` ends at a frame that has none.

    False for a frame whose parent is missing and for every member of a parent cycle,
    a frame that names itself included.
    """
    seen, current = set(), frame
    while current['parent']:
        if current['id'] in seen or current['parent'] not in by_id:
            return False
        seen.add(current['id'])
        current = by_id[current['parent']]
    return True


# Edges the import graph has no oracle for: an inbound call comes from outside the
# code, and `other` is by definition a boundary the author had to name in a note.
FRAME_UNPROVABLE_EDGES = ('inbound', 'other')


def frame_proof(frame, parent, files, edge_set):
    """The proof state of the edge into `frame`, and the sentence explaining it.

    Five states: `entry` (no parent), `same_file`, `import` (the graph has the
    edge), `unprovable` (an `inbound` or `other` edge, which no oracle here can
    speak about) and `fail`. A `call`, a `queue` and an `on_commit` edge are all
    static references to the child in the parent's code, so the graph must back
    them; a `worker` frame runs the class its publisher named, so it sits in the
    publisher's file or in one the publisher imports.
    """
    if parent is None:
        return 'entry', 'entry point of the stack'
    if parent['i'] == frame['i']:
        return 'same_file', 'the parent frame is in the same file'
    if (parent['i'], frame['i']) in edge_set:
        return 'import', 'the parent file imports the child file (extractor import graph)'
    if frame['e'] in FRAME_UNPROVABLE_EDGES:
        return 'unprovable', f"a {frame['e']} edge is not provable by the import graph"
    parent_path, child_path = files[parent['i']]['p'], files[frame['i']]['p']
    if frame['e'] == 'worker':
        return 'fail', (f"the worker frame {child_path} is neither in the publisher's file "
                        f"{parent_path} nor in a file it imports")
    return 'fail', f"{parent_path} does not import {child_path} in the import graph"


def hops_without_frame(hops, hop_raw, frames, files):
    """Every hop of a use-case that no frame cites, as (raw hop, explanation).

    Every hop is a frame; not every frame is a hop. A hop matches a frame when both
    cite the same file and the same symbol. The hop may be the coarser of the two: a
    hop citing `A` matches a frame citing `A.b`, and a hop with no symbol matches any
    frame of its file. The converse does not hold.
    """
    pairs = {(f['i'], f['s']) for f in frames}
    # `A.b` also answers for `A`: the story names the class, the stack names the method.
    pairs |= {(i, s.rsplit('.', 1)[0]) for i, s in pairs if '.' in s}
    anywhere = {f['i'] for f in frames}
    missing = []
    for hop, raw in zip(hops, hop_raw):
        if (hop['i'], hop['s']) in pairs or (not hop['s'] and hop['i'] in anywhere):
            continue
        cited = files[hop['i']]['p'] + (':' + hop['s'] if hop['s'] else '')
        missing.append((raw, f'no frame cites {cited}'))
    return missing


def build_frames(uc, resolved, files, find_file, imports, totals, index=None, broken=None):
    """Resolve the `frames` of one use-case, or None when it declares none.

    Frames whose citation does not resolve are dropped; a frame whose parent is not
    among the kept frames is dropped with it, cascading; a frame whose parent chain
    never reaches a root (a cycle) is dropped; a duplicate id keeps the first frame
    and warns. Every drop and every hop that no frame cites is reported in the stderr
    block of data-contract 5.5 and counted for --strict; an undeclared symbol and a
    rule of 4.4 that was bent (an `other` edge with no note, a line reference, an
    `entry` edge under a parent) are reported and never fatal. The frame citations that
    did not hold are added to `broken`, when a list is given.
    """
    raw_frames = uc.get('frames') or []
    if not raw_frames:
        return None

    name = uc['name']
    frames, citation_of, dropped, notes, bent = [], {}, [], [], {}
    for raw in raw_frames:
        if not isinstance(raw, dict):
            dropped.append((str(raw), 'frame must be an object'))
            continue
        citation = str(raw.get('hop') or '')
        frame_id = str(raw.get('id') or '')
        if not frame_id:
            dropped.append((citation, 'frame without an "id"'))
            continue
        if frame_id in citation_of:
            warn(f'warning: UC {name}: duplicate frame id "{frame_id}", keeping the first')
            continue
        hop, reason = parse_hop(citation, find_file)
        if hop is None:
            dropped.append((citation, reason))
            continue
        edge, coerced = raw.get('edge') or 'call', False
        if edge not in FRAME_EDGES:
            warn(f'warning: UC {name}: frame {frame_id}: unknown edge "{edge}", using "other"')
            edge, coerced = 'other', True
        parent_id = str(raw.get('parent') or '') or None
        bent[frame_id] = []
        if edge == 'other' and not coerced and not str(raw.get('edge_note') or '').strip():
            bent[frame_id].append('edge "other" without an edge_note')
        if edge == 'entry' and parent_id:
            bent[frame_id].append('edge "entry" on a frame that has a parent')
        if LINE_REF.match(hop['s']):
            bent[frame_id].append(f'line reference "{hop["s"]}" in a frame citation')
        note = unverified_symbol(hop['s'], files[hop['i']], index)
        if note:
            notes.append((citation, note))
        citation_of[frame_id] = citation
        frames.append({'id': frame_id, 'parent': parent_id,
                       'e': edge, 'i': hop['i'], 's': hop['s'],
                       'r': str(raw.get('role') or '')[:ROLE_MAX_LEN],
                       'reg': str(raw.get('registry') or ''),
                       'st': status_ceiling(canonical_status(raw.get('status') or uc['status'],
                                                             name), uc['status']),
                       'en': str(raw.get('edge_note') or ''),
                       'sr': str(raw.get('status_reason') or '')})

    # A frame is only as reachable as its parent: dropping one drops its subtree.
    by_id = {f['id']: f for f in frames}
    orphans = [f for f in frames if f['parent'] and f['parent'] not in by_id]
    while orphans:
        for frame in orphans:
            dropped.append((citation_of[frame['id']],
                            f'parent "{frame["parent"]}" not in frames'))
            del by_id[frame['id']]
        frames = [f for f in frames if f['id'] in by_id]
        orphans = [f for f in frames if f['parent'] and f['parent'] not in by_id]

    # What is left has every parent present, so a frame that still cannot reach a root
    # sits on a parent cycle (or names itself). Such a stack has no top to draw from.
    unrooted = [f for f in frames if not reaches_root(f, by_id)]
    for frame in unrooted:
        dropped.append((citation_of[frame['id']],
                        f'parent chain of "{frame["id"]}" never reaches a root'))
        del by_id[frame['id']]
    frames = [f for f in frames if f['id'] in by_id]

    # Rules of 4.4 that were bent: said once, and only about a frame that is drawn.
    for frame in frames:
        for complaint in bent[frame['id']]:
            warn(f'warning: UC {name}: frame {frame["id"]}: {complaint}')

    edge_set = {(source, target) for source, target in imports}
    for frame in frames:
        parent = by_id.get(frame['parent']) if frame['parent'] else None
        frame['d'] = frame_depth(frame, by_id)
        frame['proof'], frame['why'] = frame_proof(frame, parent, files, edge_set)
        frame['ok'] = frame['proof'] != 'fail'
    frames = [{key: frame[key] for key in FRAME_KEYS} for frame in frames]

    unframed = hops_without_frame(resolved['hops'], resolved['hop_raw'], frames, files)
    report_citations(name, 'frames', len(frames), len(frames) + len(dropped), dropped, notes,
                     [('hop without frame', why, raw) for raw, why in unframed])
    if broken is not None:
        broken += broken_citations('frame', dropped, notes)

    totals['frames'] = totals.get('frames', 0) + len(frames)
    totals['frames_dropped'] = totals.get('frames_dropped', 0) + len(dropped)
    totals['unframed_hops'] = totals.get('unframed_hops', 0) + len(unframed)
    if dropped:
        totals['frame_use_cases'] = totals.get('frame_use_cases', 0) + 1
    return frames
# --- end stack frames ------------------------------------------------------------


def build_ucs(raw_ucs, files, find_file, totals, imports=(), index=None):
    """Resolve every use-case into the viewer's shape, reporting what did not check out."""
    ucs = []
    for uc in raw_ucs:
        before = {key: totals.get(key, 0) for key in STRICT_KEYS}
        resolved = resolve_use_case(uc, find_file)
        hops, dropped = resolved['hops'], resolved['hops_dropped']

        notes = []
        for hop, raw in zip(hops, resolved['hop_raw']):
            note = unverified_symbol(hop['s'], files[hop['i']], index)
            if note:
                notes.append((raw, note))

        totals['hops'] += len(hops)
        totals['dropped'] += len(dropped)
        if dropped:
            totals['use_cases'] += 1
        report_citations(resolved['name'], 'hops', len(hops), len(hops) + len(dropped),
                         dropped, notes)
        broken = broken_citations('hop', dropped, notes)

        # prep_extra.py reports the entry points that were dropped; a symbol one of them
        # names and the file does not have is only known here
        entries, notes = resolved['entry_points'], []
        for entry, raw in zip(entries, resolved['entry_point_raw']):
            note = unverified_symbol(entry['symbol'] or '', files[entry['i']], index)
            if isinstance(note, Reason):
                notes.append((raw, note))
        report_citations(resolved['name'], 'entry points', len(entries),
                         len(entries) + len(resolved['entry_points_dropped']), (), notes)
        broken += broken_citations('entry', resolved['entry_points_dropped'], notes)

        record = {'name': uc['name'], 'actor': uc['actor'], 'goal': uc['goal'],
                  'seam': uc['seam_crossing'], 'rules': uc['rules'],
                  'status': uc['status'], 'hops': hops}
        frames = build_frames(uc, resolved, files, find_file, imports, totals, index, broken)
        if frames:
            record['frames'] = frames
        if broken:
            record['broken'] = broken
        ucs.append(record)
        if uc['status'] == 'outdated':
            excused = totals.setdefault('excused', {})
            for key in STRICT_KEYS:
                excused[key] = excused.get(key, 0) + totals.get(key, 0) - before[key]
    return ucs


def main():
    warn_python_version()
    args = parse_args()

    es = read_json(args.es, '--es')
    im = read_json(args.imports, '--imports')
    config = load_config(args.config, '--config')
    raw_ucs = load_usecases(args.ucs, '--ucs') if args.ucs else []

    if 'results' not in es:
        raise SystemExit("--es: JSON has no 'results' key (expected the extract-structure output)")
    index = PyIndex(args.repo, [norm_path(r['path']) for r in es['results']],
                    roots=config['python_roots']) if args.repo else None
    if index is not None:
        for result in es['results']:
            add_missing_declarations(result, index)

    files, path_index = build_files(es, build_categorizer(config))
    imports = build_imports(im, path_index, index)

    find_file = make_file_finder(path_index, config['hop_path_prefixes'])
    totals = {'hops': 0, 'dropped': 0, 'use_cases': 0, 'frames': 0, 'frames_dropped': 0,
              'unframed_hops': 0, 'frame_use_cases': 0}
    ucs = build_ucs(raw_ucs, files, find_file, totals, imports, index)
    report_total('hops', totals['hops'], totals['dropped'], totals['use_cases'])
    report_total('frames', totals['frames'], totals['frames_dropped'],
                 totals['frame_use_cases'])

    if args.strict:
        excused = totals.get('excused', {})
        dropped, frames_dropped, unframed = (totals[key] - excused.get(key, 0)
                                             for key in STRICT_KEYS)
        problems = []
        if dropped:
            problems.append(f'{dropped} citations dropped')
        if frames_dropped:
            problems.append(f'{frames_dropped} frames dropped')
        if unframed:
            problems.append(f'{unframed} hops without a frame')
        if problems:
            warn('strict: ' + ', '.join(problems))
            raise SystemExit(STRICT_EXIT)

    data = {'meta': {'contract': CONTRACT, 'repo': config['repo'], 'commit': config['commit'],
                     'date': config['date'], 'lang': config['lang'],
                     'categories': config['categories'], 'nfiles': len(files),
                     'nimports': len(imports), 'nucs': len(ucs)},
            'files': files, 'imports': imports, 'ucs': ucs}
    nbytes = write_text(args.out, json.dumps(data, ensure_ascii=False, separators=(',', ':')))
    # `frames=` only appears for a registry that declares frames, so the counter line
    # of every other build is the one it has always been.
    frames = f" frames={totals['frames']}" if totals['frames'] else ''
    print(f'files={len(files)} imports={len(imports)} ucs={len(ucs)} '
          f"hops={totals['hops']}{frames} -> {args.out} ({kb(nbytes)}KB)")


if __name__ == '__main__':
    main()
