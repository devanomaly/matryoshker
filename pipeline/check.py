#!/usr/bin/env python3
"""check.py — does the use-case registry still describe the code? For CI and pre-commit.

Usage:
  python pipeline/check.py [--repo .] [--ucs docs/matryoshker/usecases.json] [--config FILE]
      [--exclude "p1,p2"] [--lock FILE] [--html FILE]
  python pipeline/check.py ... --seal            # record the code the verified ones describe

It needs git, Python and nothing else: no Node, no extraction, no network, no model. The
answer is a function of the files alone, so the same commit always gives the same one.

Three questions, each stricter than the one before:

  1. Does every citation resolve? A hop, a frame or an entry point that names a file or a
     symbol the code no longer has fails the check, whatever the status says.
  2. Is the cited code still the code that was verified? Asked only when a lock file
     exists: it holds a fingerprint of every symbol a verified use-case cites.
  3. Was the published map built from this registry? Asked only with --html.

A use-case marked `outdated` is not checked: it already says what a failure would say.
That is the way out when a citation cannot be fixed right away, and it is visible on the
map. The check never edits a status.

Exit codes: 0 clean, 3 something is stale, 1 bad input. Reference: docs/data-contract.md,
section 10.7.
"""
import argparse
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import textwrap

try:
    from _common import norm_path, read_json, warn, write_text
    from config import load_config
    from prep_data import LINE_REF
    from pyindex import PyIndex
    from usecases import (canonical_status, load_usecases, make_file_finder,
                          parse_entry_point, parse_hop)
except ImportError:  # run as a module: python -m pipeline.check
    from pipeline._common import norm_path, read_json, warn, write_text
    from pipeline.config import load_config
    from pipeline.prep_data import LINE_REF
    from pipeline.pyindex import PyIndex
    from pipeline.usecases import (canonical_status, load_usecases, make_file_finder,
                                   parse_entry_point, parse_hop)

STALE_EXIT = 3
VERIFIED = ('human-verified', 'agent-verified')
LOCK_VERSION = 1

# Where a repository that keeps its own registry is expected to have it.
DEFAULT_UCS = 'docs/matryoshker/usecases.json'


def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description='Fails when the use-case registry no longer describes the code.')
    ap.add_argument('--repo', default='.', metavar='DIR', help='repository root (default: .)')
    ap.add_argument('--ucs', default=None, metavar='FILE',
                    help=f'use-case registry (default: <repo>/{DEFAULT_UCS})')
    ap.add_argument('--config', default=None, metavar='FILE',
                    help='repo config, for hop_path_prefixes (default: config.json next to --ucs)')
    ap.add_argument('--exclude', default='', metavar='PATTERNS',
                    help='comma-separated patterns the map is built without')
    ap.add_argument('--lock', default=None, metavar='FILE',
                    help='fingerprints of the verified code (default: usecases.lock.json next '
                         'to --ucs, when it exists)')
    ap.add_argument('--html', default=None, metavar='FILE',
                    help='a built map; fails when it was built from another registry')
    ap.add_argument('--seal', action='store_true',
                    help='write the fingerprints of every verified use-case and exit')
    return ap.parse_args(argv)


def repo_files(repo, exclude):
    """Tracked files of the repository ('/' separators), or every file outside git.

    The index, not the working tree, decides what exists: in a pre-commit hook a file
    being deleted by the commit is already gone, and an untracked one does not count.
    """
    try:
        listed = subprocess.run(['git', '-C', repo, 'ls-files', '-z'], capture_output=True,
                                check=True).stdout.decode('utf-8', 'surrogateescape')
        files = [f for f in listed.split('\0') if f]
    except (OSError, subprocess.CalledProcessError):
        files = []
        for folder, dirs, names in os.walk(repo):
            dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d != 'node_modules')
            files += [norm_path(os.path.relpath(os.path.join(folder, n), repo))
                      for n in sorted(names)]
    patterns = [p.strip() for p in exclude.split(',') if p.strip()]
    return [f for f in files if not any(fnmatch.fnmatch(f, p) for p in patterns)
            and os.path.isfile(os.path.join(repo, *f.split('/')))]


class Code:
    """What the repository declares, read on demand."""

    def __init__(self, repo, files):
        self.repo, self.files = repo, files
        self._some, self._all, self._text = {}, None, {}

    def text(self, path):
        if path not in self._text:
            with open(os.path.join(self.repo, *path.split('/')), encoding='utf-8',
                      errors='replace') as fh:
                self._text[path] = fh.read()
        return self._text[path]

    def _index(self, path):
        if path not in self._some:
            self._some[path] = PyIndex(self.repo, [path], quiet=True)
        return self._some[path]

    def node(self, path, symbol):
        """The syntax node of a symbol in a Python file, or None."""
        module = self._index(path).modules.get(path)
        if module is None:
            return None
        if '.' in symbol:
            owner, _, method = symbol.rpartition('.')
            info = module.classes.get(owner)
            return info.methods.get(method) if info else None
        if symbol in module.classes:
            return module.classes[symbol].node
        if symbol in module.functions:
            return module.functions[symbol]
        return next((c.methods[symbol] for c in module.classes.values()
                     if symbol in c.methods), None)

    def missing(self, path, symbol):
        """Why a cited symbol is not in the file, or None when it is.

        Python is answered from the syntax tree, an inherited method included. For any
        other language the name must at least appear in the file as a whole word.
        """
        if not symbol or LINE_REF.match(symbol):
            return None
        if path.endswith('.py') and path in self._index(path).modules:
            if self.node(path, symbol) is not None:
                return None
            owner, _, method = symbol.rpartition('.')
            if owner and owner in self._index(path).modules[path].classes:
                if self._all is None:
                    self._all = PyIndex(self.repo, self.files, quiet=True)
                if self._all.find_method(path, owner, method):
                    return None
            return f'{symbol} is not declared in {path}'
        last = symbol.split('.')[-1]
        if re.search(rf'(?<!\w){re.escape(last)}(?!\w)', self.text(path)):
            return None
        return f'{symbol} does not appear in {path}'

    def fingerprint(self, path, symbol):
        """A digest of the cited code: the symbol when it is found, else the whole file.

        Indentation, blank lines, trailing spaces and lines that are only a comment do
        not count. It is text, not a syntax tree, so every Python version agrees on it.
        """
        source = self.text(path)
        node = self.node(path, symbol) if path.endswith('.py') and symbol else None
        if node is not None:
            first = min([node.lineno] + [d.lineno for d in node.decorator_list])
            source = '\n'.join(source.splitlines()[first - 1:node.end_lineno])
        lines = [line.rstrip() for line in textwrap.dedent(source).splitlines()]
        kept = [line for line in lines if line and not line.lstrip().startswith('#')]
        return hashlib.sha256('\n'.join(kept).encode('utf-8')).hexdigest()[:16]


def citations(uc):
    """(kind, raw citation) of everything a use-case cites; outdated frames are left out."""
    out = [('hop', raw) for raw in uc['hops']] + [('entry point', raw)
                                                  for raw in uc['entry_points']]
    for frame in uc.get('frames') or []:
        if isinstance(frame, dict) and \
                canonical_status(frame.get('status') or uc['status'], uc['name'],
                                 False) != 'outdated':
            out.append(('frame', str(frame.get('hop') or '')))
    return out


def examine(uc, code, find_file):
    """(problems, {cited 'path:symbol'}) of one use-case."""
    problems, cited = [], []
    for kind, raw in citations(uc):
        parse = parse_entry_point if kind == 'entry point' else parse_hop
        found, reason = parse(raw, find_file)
        if found is not None:
            path = code.files[found['i']]
            symbol = (found.get('symbol') if kind == 'entry point' else found['s']) or ''
            reason = code.missing(path, symbol)
            if reason is None and (path, symbol) not in cited:
                cited.append((path, symbol))
        if reason is not None and (kind, reason, raw) not in problems:
            problems.append((kind, reason, raw))
    return problems, cited


def fingerprints(cited, code):
    return {path + (':' + symbol if symbol else ''): code.fingerprint(path, symbol)
            for path, symbol in sorted(cited)}


def compare_lock(name, now, lock):
    """What changed under a verified use-case since it was sealed."""
    sealed = lock.get('use_cases', {}).get(name)
    if sealed is None:
        return [('lock', 'verified, but never sealed', name)]
    out = [('changed', 'the code is not the one that was verified', key)
           for key, digest in now.items() if key in sealed and sealed[key] != digest]
    return out + [('changed', 'cited after the use-case was sealed', key)
                  for key in now if key not in sealed]


def compare_html(html, ucs, find_file, files):
    """Whether a built map carries the names, statuses and hops of this registry."""
    with open(html, encoding='utf-8') as fh:
        found = re.search(r'<script type="application/json" id="data">(.*?)</script>',
                          fh.read(), re.S)
    if not found:
        raise SystemExit(f'--html: no embedded data in {html}')
    data = json.loads(found.group(1).replace('<\\/', '</'))
    paths = [f['p'] for f in data['files']]
    built = {u['name']: (u['status'], [(paths[h['i']], h['s']) for h in u['hops']])
             for u in data['ucs']}
    now = {}
    for uc in ucs:
        hops = [parse_hop(raw, find_file)[0] for raw in uc['hops']]
        now[uc['name']] = (uc['status'], [(files[h['i']], h['s']) for h in hops if h])
    return [name for name in list(now) + [n for n in built if n not in now]
            if now.get(name) != built.get(name)]


def main(argv=None):
    args = parse_args(argv)
    if not os.path.isdir(args.repo):
        raise SystemExit(f'--repo: not a directory: {args.repo}')
    ucs_path = args.ucs or os.path.join(args.repo, *DEFAULT_UCS.split('/'))
    beside = os.path.dirname(os.path.abspath(ucs_path))
    config_path = args.config or os.path.join(beside, 'config.json')
    config = load_config(config_path, '--config') \
        if args.config or os.path.isfile(config_path) else None
    lock_path = args.lock or os.path.join(beside, 'usecases.lock.json')

    ucs = load_usecases(ucs_path, '--ucs')
    files = repo_files(args.repo, args.exclude)
    find_file = make_file_finder({p: i for i, p in enumerate(files)},
                                 config['hop_path_prefixes'] if config else ())
    code = Code(args.repo, files)

    lock = None
    if not args.seal and (args.lock or os.path.isfile(lock_path)):
        lock = read_json(lock_path, '--lock')
        if not isinstance(lock, dict) or lock.get('version') != LOCK_VERSION:
            raise SystemExit(f'--lock: {lock_path} is not a version {LOCK_VERSION} lock file')

    stale, skipped, sealed, total = [], [], {}, 0
    for uc in ucs:
        if uc['status'] == 'outdated':
            skipped.append(uc['name'])
            continue
        problems, cited = examine(uc, code, find_file)
        total += len(cited)
        if uc['status'] in VERIFIED and (args.seal or lock is not None):
            now = fingerprints(cited, code)
            sealed[uc['name']] = now
            if lock is not None:
                problems += compare_lock(uc['name'], now, lock)
        if problems:
            stale.append(uc['name'])
            warn(f'UC {uc["name"]} [{uc["status"]}]: {len(problems)} stale')
            for kind, why, raw in problems:
                warn(f'  {kind} [{why}]: {raw}')

    if args.html:
        different = compare_html(args.html, ucs, find_file, files)
        if different:
            stale += [n for n in different if n not in stale]
            warn(f'{args.html}: built from another registry; {len(different)} use-cases '
                 f'differ (first: {different[0]}). Rebuild the map.')

    if stale:
        warn(f'check: {len(stale)} of {len(ucs)} use-cases no longer describe the code. '
             'Fix the citation, or set the status to "outdated" until someone does.')
        if lock is not None:
            warn('check: after re-reading a use-case whose code changed, record it with --seal.')
        raise SystemExit(STALE_EXIT)
    if args.seal:
        body = json.dumps({'version': LOCK_VERSION, 'use_cases': sealed}, ensure_ascii=False,
                          indent=1, sort_keys=True) + '\n'
        write_text(lock_path, body, '--lock')
        print(f'sealed {len(sealed)} verified use-cases -> {lock_path}')
        return
    note = f', {len(skipped)} marked outdated and not checked' if skipped else ''
    print(f'check: {len(ucs) - len(skipped)} use-cases, {total} citations, all current{note}')


if __name__ == '__main__':
    sys.exit(main())
