"""prep_extra.py — builds extra.json: the entry points and the resolved call edges.

Usage:
  python pipeline/prep_extra.py --es es-output.json --imports im-output.json --out extra.json \
      [--config config/<repo>.json] [--ucs data/<repo>/usecases.json] [--repo <target repo>] [--strict]

Entry points come from three sources, merged in this order: the route parsers listed
in the config, the entry points declared by the use-cases, and — for a use-case with
no resolvable declared entry point — its first resolved hop. Entries landing on the
same file and symbol collapse into one that keeps the declared label, the route a
parser observed and the names of the use-cases involved (docs/data-contract.md,
section 6.2).

Call edges: with --repo, the Python files are read with `ast` and every edge names the
declaration it reaches (pyindex.py). Without it, and for other languages, the callee text
the extractor recorded is resolved against the symbols of the same file (internal) or
against the exports of the imported files (cross-file), and builtins are skipped.

Reference: docs/data-contract.md, sections 6, 8 and 10.4.
"""
import argparse
import json
import os
import re

try:
    from _common import kb, norm_path, read_json, warn, warn_python_version, write_text
    from config import load_config
    from entry_points import get_parser, merge_entry_points
    from pyindex import PyIndex, declaration
    from prep_data import add_missing_declarations
    from usecases import (KINDS, load_usecases, make_file_finder, missing_symbol,
                          report_citations, report_total, resolve_use_case)
except ImportError:  # run as a module: python -m pipeline.prep_extra
    from pipeline._common import (kb, norm_path, read_json, warn, warn_python_version,
                                  write_text)
    from pipeline.config import load_config
    from pipeline.entry_points import get_parser, merge_entry_points
    from pipeline.prep_data import add_missing_declarations
    from pipeline.pyindex import PyIndex, declaration
    from pipeline.usecases import (KINDS, load_usecases, make_file_finder,
                                   missing_symbol, report_citations, report_total,
                                   resolve_use_case)

# Builtins and common exceptions: calls to these names never become edges.
SKIP = {'len', 'range', 'list', 'dict', 'set', 'str', 'int', 'float', 'print', 'enumerate', 'zip',
        'isinstance', 'getattr', 'setattr', 'hasattr', 'super', 'sorted', 'min', 'max', 'sum',
        'any', 'all', 'type', 'id', 'abs', 'round', 'open', 'format', 'repr', 'iter', 'next',
        'map', 'filter', 'tuple', 'bool', 'vars', 'Exception', 'ValueError', 'TypeError', 'KeyError'}

IDENTIFIER = re.compile(r'[A-Za-z_]\w*')

# How many leading identifiers of a call expression are tried against the exports of
# the imported files (`a.b.c()` -> a, b, c).
MAX_CALLEE_IDS = 3

# Exit code used when --strict is given and at least one entry-point citation or route
# was dropped, or the symbol of one is proved missing.
STRICT_EXIT = 3


def parse_args():
    ap = argparse.ArgumentParser(
        description='Builds extra.json: the entry points and the resolved call edges.')
    ap.add_argument('--es', required=True, metavar='FILE',
                    help='output of the extractor (extract-structure)')
    ap.add_argument('--imports', required=True, metavar='FILE',
                    help='output of the extractor (import map)')
    ap.add_argument('--config', default=None, metavar='FILE',
                    help='repo config; provides entry_points.parsers and hop_path_prefixes')
    ap.add_argument('--ucs', default=None, metavar='FILE',
                    help='versioned use-case registry (declared entry points and hops)')
    ap.add_argument('--repo', default=None, metavar='DIR',
                    help='target repository root: joined with the files a parser declares, '
                         'and read again to resolve Python calls')
    ap.add_argument('--out', required=True, metavar='FILE',
                    help='path of the extra.json to write')
    ap.add_argument('--strict', action='store_true',
                    help=f'exit {STRICT_EXIT} when an entry-point citation or route was dropped, '
                         'or a cited symbol is missing')
    return ap.parse_args()


def build_symbols(results):
    """Index, per file, the declared classes / methods / functions / exports."""
    symbols = {}
    for path, result in results.items():
        classes = {c['name']: c for c in (result.get('classes') or [])}
        methods = {}
        for c in (result.get('classes') or []):
            for m in (c.get('methods') or []):
                methods.setdefault(m, c['name'])
        funcs = {(f['name'] if isinstance(f, dict) else f) for f in (result.get('functions') or [])}
        exports = {e['name'] for e in (result.get('exports') or [])} | set(classes) | funcs
        symbols[path] = {'classes': classes, 'methods': methods, 'funcs': funcs, 'exports': exports}
    return symbols


def run_parsers(config, repo_root, class_file, path_index, index=None):
    """Run the configured route parsers. Returns their entry points, with file indices, the
    routes that lead outside the map, and how many routes they dropped."""
    parsers = config['entry_points']['parsers'] if config else []
    declares_files = any(parser['files'] for parser in parsers)
    if declares_files and not repo_root:
        raise SystemExit('--repo: required because entry_points.parsers declares files')

    entry_points, outside, drops = [], [], 0
    for n, entry in enumerate(parsers):
        module = get_parser(entry['name'], '--config')
        files = []
        for relative in entry['files']:
            path = os.path.join(repo_root, *norm_path(relative).split('/'))
            if not os.path.isfile(path):
                raise SystemExit(f'--config: entry_points.parsers[{n}].files: file not found: {path}')
            files.append(path)
        options = {k: v for k, v in entry.items() if k not in ('name', 'files')}
        extras = {'index': index, 'repo_root': repo_root} if index is not None and \
            getattr(module, 'USES_INDEX', False) else {}
        # Each parser counts its places from zero; the ones listed first in the config go first.
        start = max([r[0] for e in entry_points for r in e.get('routes', ())]
                    + [r[0] for r in outside], default=-1) + 1
        found, beyond, dropped = module.parse(files, class_file, options, **extras)
        outside += [[start + at, *rest] for at, *rest in beyond]
        drops += dropped
        for parsed in found:
            file_index = path_index.get(parsed['path'])
            if file_index is None:      # a parser only returns paths taken from class_file
                continue
            kind = parsed.get('kind') or 'other'
            if kind not in KINDS:
                # The viewer only renders the six declared groups, so an unknown kind
                # would make the entry point disappear from the panel.
                warn(f'warning: parser {entry["name"]}: unknown kind "{kind}", using "other"')
                kind = 'other'
            entry = {'label': parsed['label'], 'kind': kind,
                     'i': file_index, 'symbol': parsed.get('symbol')}
            for key in ('route', 'via'):
                if parsed.get(key):
                    entry[key] = parsed[key]
            if parsed.get('via_path') in path_index:
                entry['vi'] = path_index[parsed['via_path']]
            runs = [[path_index[p], s] for p, s in parsed.get('runs', ()) if p in path_index]
            if runs:
                entry['runs'] = runs
            if parsed.get('routes'):
                entry['routes'] = [[start + at, *rest] for at, *rest in parsed['routes']]
            entry_points.append(entry)
    return entry_points, outside, drops


def tagged(entry, one, uc, position):
    """An entry point with its use-case and, when the symbol of the citation it comes
    from is proved missing, the code of the reason under `broken`."""
    entry.update(uc=uc['name'], ucpos=position)
    if one.code:
        entry['broken'] = one.code
    return entry


def collect_from_usecases(raw_ucs, find_file, totals, missing=None):
    """Declared entry points and first-hop fallbacks, in registry order, each tagged
    with its use-case name and that use-case's position in the registry.

    What a citation resolves to is for usecases.resolve_use_case to say, with `missing`
    as what is known of the symbols. An entry point whose symbol is proved missing is
    kept and says so (`broken`): the registry names that place, and nothing is to be
    drawn from it. --strict counts it, like a dropped one (`totals['stale']`, `['missing']`).
    """
    declared, fallback = [], []
    for position, uc in enumerate(raw_ucs):
        resolved = resolve_use_case(uc, find_file, missing)
        cited = [one for one in resolved if one.kind == 'entry']
        # 'uc' and 'ucpos' travel with the entry only as far as the merge, which
        # records the name in 'ucs' — ordered on the registry position, since the
        # merge walks the whole declared list before the fallback one — so the panel
        # can say which use-cases enter here (data-contract 6.2).
        kept = [one for one in cited if one.file is not None]
        entries = [tagged(one.parsed, one, uc, position) for one in kept]
        dropped = [(one.raw, one.why) for one in cited if one.file is None]
        notes = [(one.raw, one.why) for one in kept if one.code]

        totals['resolved'] += len(entries)
        totals['dropped'] += len(dropped)
        if dropped:
            totals['use_cases'] += 1
        if uc.get('status') != 'outdated':      # that one says so already: --strict lets it be
            totals['stale'] = totals.get('stale', 0) + len(dropped)
            totals['missing'] = totals.get('missing', 0) + len(notes)
        report_citations(uc['name'], 'entry points', len(entries), len(cited), dropped, notes)

        declared.extend(entries)
        hop = next((one for one in resolved if one.kind == 'hop' and one.file is not None),
                   None)
        if not entries and hop:
            fallback.append(tagged({'label': uc['name'], 'kind': 'other', 'i': hop.file,
                                    'symbol': hop.symbol or None}, hop, uc, position))
    return declared, fallback


def at_declaration(entry, index, paths):
    """Name the symbol of a cited entry point the way the call edges name it, so that its
    tree starts at code: what the citation was checked against (pyindex.declaration).

    A method cited by its name alone takes its class. One its class inherits keeps the
    class that was cited, the one of the object, and says where it is declared (`via`,
    `vi`). Nothing changes where the index does not answer: another language, a line
    reference, a symbol that is not there.
    """
    here, symbol = paths[entry['i']], entry['symbol']
    found = symbol and index is not None and declaration(index, here, symbol)
    if not found:
        return
    path, name, _ = found
    if path == here and '.' not in symbol:
        entry['symbol'] = name
    elif (path, name) != (here, symbol):
        entry.update(via=name, vi=paths.index(path))


def indexed_calls(index, path, path_index):
    """(internal, cross) edges of a Python file, resolved by a PyIndex.

    The classes an edge holds for (`on`) are written as [file index, class].
    """
    internal, cross = [], []
    for caller, target, symbol, line, extra in index.calls(path):
        if 'on' in extra:
            extra = dict(extra, on=[[path_index[file], cls] for file, cls in extra['on']])
        tail = [extra] if extra else []
        if target == path:
            internal.append([caller, symbol, line] + tail)
        elif target in path_index:
            cross.append([caller, path_index[target], symbol, line] + tail)
    return internal, cross


def report_gaps(index):
    """Say where the Python index withheld an edge because it could not tell the target.

    The map has no edge there rather than a guess, so without this the reader of the map
    could take the absence for an answer.
    """
    if index.ambiguous:
        spots = [f'{path}:{line} {name} ({" or ".join(sorted(targets))})'
                 for (path, line, name), targets in sorted(index.ambiguous.items())]
        rest = f', +{len(spots) - 5}' if len(spots) > 5 else ''
        warn(f'calls: {len(spots)} names may mean several declarations, so they have no edge: '
             f'{", ".join(spots[:5])}{rest}')
    if index.interrupted:
        warn(f'calls: {index.interrupted} names go through too many modules to follow, '
             'so they have no edge')


def build_calls(results, symbols, imported, path_index, index=None):
    """Resolve the call graph into internal and cross-file edges.

    A file a PyIndex parsed gets its edges from there; every other one goes through the
    name matching below. Returns (calls, total_internal, total_cross).
    """
    calls = {}
    total_internal = total_cross = 0
    for path, result in results.items():
        if index is not None and path in index.modules:
            internal, cross = indexed_calls(index, path, path_index)
            total_internal += len(internal)
            total_cross += len(cross)
            if internal or cross:
                calls[path_index[path]] = {'n': internal, 'x': cross}
            continue
        own = symbols[path]
        internal, cross, seen = [], [], set()
        for edge in (result.get('callGraph') or []):
            caller = edge.get('caller', '?')
            callee = edge.get('callee', '')
            line = edge.get('lineNumber', 0)
            ids = IDENTIFIER.findall(callee)
            if not ids:
                continue
            root = ids[0]
            if root == 'self' and len(ids) > 1:
                root = ids[1]
            if root in SKIP:
                continue
            key = (caller, root)
            if key in seen:
                continue

            if root in own['methods'] or root in own['funcs'] or root in own['classes']:
                seen.add(key)
                internal.append([caller, root, line])
                total_internal += 1
                continue

            target, target_symbol = None, root
            for candidate in ids[:MAX_CALLEE_IDS]:
                for imported_path in imported[path]:
                    if candidate in symbols[imported_path]['exports']:
                        target, target_symbol = imported_path, candidate
                        break
                if target:
                    break
            if target:
                seen.add(key)
                cross.append([caller, path_index[target], target_symbol, line])
                total_cross += 1

        if internal or cross:
            calls[path_index[path]] = {'n': internal, 'x': cross}
    return calls, total_internal, total_cross


def main():
    warn_python_version()
    args = parse_args()

    es = read_json(args.es, '--es')
    im = read_json(args.imports, '--imports')
    if 'results' not in es:
        raise SystemExit("--es: JSON has no 'results' key (expected the extract-structure output)")

    config = load_config(args.config, '--config') if args.config else None
    # Hops are resolved here exactly as in prep_data.py, but silently: prep_data has
    # already reported them, and only the entry-point citations are news here.
    raw_ucs = load_usecases(args.ucs, '--ucs', report_status=False) if args.ucs else []

    results = {norm_path(r['path']): r for r in es['results']}
    path_index = {p: i for i, p in enumerate(results)}

    index = PyIndex(args.repo, list(results), quiet=True,
                    roots=config['python_roots'] if config else ()) if args.repo else None
    if index is not None:
        for result in results.values():
            add_missing_declarations(result, index)

    symbols = build_symbols(results)
    class_file = {}
    for path, s in symbols.items():
        for class_name in s['classes']:
            class_file.setdefault(class_name, path)

    parsed, outside, parser_drops = run_parsers(config, args.repo, class_file, path_index,
                                                index)

    totals = {'resolved': 0, 'dropped': 0, 'use_cases': 0}
    find_file = make_file_finder(path_index, config['hop_path_prefixes'] if config else ())
    paths = list(results)
    declared, fallback = collect_from_usecases(
        raw_ucs, find_file, totals, lambda i, symbol: missing_symbol(index, paths[i], symbol))
    report_total('entry points', totals['resolved'], totals['dropped'], totals['use_cases'])
    for entry in declared + fallback:
        at_declaration(entry, index, paths)

    entry_points = merge_entry_points(parsed, declared, fallback)
    if entry_points:
        merged_away = len(parsed) + len(declared) + len(fallback) - len(entry_points)
        warn(f'entry points: {len(parsed)} from parsers, {len(declared)} declared, '
             f'{len(fallback)} fallback, {merged_away} duplicates merged')

    problems = [f'{count} {what}' for count, what in (
        (totals.get('stale', 0) + parser_drops, 'citations dropped'),
        (totals.get('missing', 0), 'cited symbols missing')) if count]
    if args.strict and problems:
        warn('strict: ' + ', '.join(problems))
        raise SystemExit(STRICT_EXIT)

    import_map = im.get('importMap', {})
    imported = {p: [d for d in map(norm_path, import_map.get(p, [])) if d in path_index]
                for p in results}
    calls, total_internal, total_cross = build_calls(results, symbols, imported, path_index,
                                                     index)

    if index is not None:
        report_gaps(index)

    extra = {'nfiles': len(results), 'entry_points': entry_points, 'calls': calls}
    if outside:
        extra['outside_routes'] = outside
    nbytes = write_text(args.out, json.dumps(extra, ensure_ascii=False, separators=(',', ':')))
    print(f'entry_points={len(entry_points)} calls: internal={total_internal} '
          f'cross={total_cross} -> {args.out} ({kb(nbytes)}KB)')


if __name__ == '__main__':
    main()
