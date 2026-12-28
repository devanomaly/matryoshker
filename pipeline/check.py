#!/usr/bin/env python3
"""check.py — does the use-case registry still describe the code? For CI and pre-commit.

Usage:
  python pipeline/check.py [--repo .] [--ucs docs/matryoshker/usecases.json] [--config FILE]
      [--exclude "p1,p2"] [--lock FILE] [--require-lock] [--html FILE]
  python pipeline/check.py ... --seal            # record the code the verified ones describe

It needs git, Python and nothing else: no Node, no extraction, no network, no model. The
answer is a function of the files alone, so the same commit always gives the same one.

Three questions, each stricter than the one before:

  1. Does every citation resolve? A hop, a frame or an entry point that names a file or a
     symbol the code no longer has fails the check, whatever the status says.
  2. Is the cited code still the code that was verified? Asked only when a lock file
     exists: it holds a fingerprint of every symbol a verified use-case cites.
  3. Was the published map built from this registry? Asked only with --html. It compares
     what the registry put in the map, not the extracted graph.

A use-case marked `outdated` is not checked: it already says what a failure would say.
That is the way out when a citation cannot be fixed right away, and it is visible on the
map. It is the only one: the status of a frame excuses nothing. The check never edits a
status.

Exit codes: 0 clean, 3 something is stale, 1 bad input. Reference: docs/data-contract.md,
section 10.7.
"""
import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tokenize

try:
    from _common import norm_path, read_json, warn, write_text
    from config import load_config
    from entry_points import merge_entry_points
    from gitignore import ignore_filter
    from prep_data import LINE_REF, build_ucs
    from prep_extra import collect_from_usecases
    from pyindex import PyIndex, declaration, method_owners
    from usecases import load_usecases, make_file_finder, parse_entry_point, parse_hop
except ImportError:  # run as a module: python -m pipeline.check
    from pipeline._common import norm_path, read_json, warn, write_text
    from pipeline.config import load_config
    from pipeline.entry_points import merge_entry_points
    from pipeline.gitignore import ignore_filter
    from pipeline.prep_data import LINE_REF, build_ucs
    from pipeline.prep_extra import collect_from_usecases
    from pipeline.pyindex import PyIndex, declaration, method_owners
    from pipeline.usecases import (load_usecases, make_file_finder, parse_entry_point,
                                   parse_hop)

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
                    help='comma-separated gitignore patterns the map is built without')
    ap.add_argument('--lock', default=None, metavar='FILE',
                    help='fingerprints of the verified code (default: usecases.lock.json next '
                         'to --ucs, when it exists)')
    ap.add_argument('--require-lock', action='store_true',
                    help='fail when there is no lock file, so that deleting it is not a way out')
    ap.add_argument('--html', default=None, metavar='FILE',
                    help='a built map; fails when it was built from another registry')
    ap.add_argument('--seal', action='store_true',
                    help='write the fingerprints of every verified use-case and exit')
    return ap.parse_args(argv)


def git_files(folder, *paths):
    """What git tracks under a folder, relative to it, or None outside git."""
    try:
        listed = subprocess.run(['git', '-C', folder, 'ls-files', '-z', '--', *paths],
                                capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return [f for f in listed.decode('utf-8', 'surrogateescape').split('\0') if f]


def repo_files(repo, exclude):
    """The files of the repository the map is built from ('/' separators).

    They are the ones git tracks, or every file outside git, less the ones the extractor
    leaves out (gitignore.py). The index, not the working tree, decides what exists: in a
    pre-commit hook a file being deleted by the commit is already gone, and an untracked
    one does not count. A symbolic link is not a file of the repository, nor is anything
    reached through one: it may lead anywhere on the machine that runs the check.
    """
    files = git_files(repo)
    if files is None:
        files = []
        for folder, dirs, names in os.walk(repo):
            dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d != 'node_modules')
            files += [norm_path(os.path.relpath(os.path.join(folder, n), repo))
                      for n in sorted(names)]
    ignored = ignore_filter(repo, [p.strip() for p in exclude.split(',') if p.strip()])
    linked = {'': False}

    def through_link(path):
        if path not in linked:
            linked[path] = through_link(path.rpartition('/')[0]) or \
                os.path.islink(os.path.join(repo, *path.split('/')))
        return linked[path]

    return [f for f in files if not ignored(f) and not through_link(f)
            and os.path.isfile(os.path.join(repo, *f.split('/')))]


def require_tracked(repo, path, label):
    """Refuse a file of the repository that a commit would not carry.

    With it the check would answer one thing here and another where the commit is checked
    out. A registry kept outside the repository is the caller's business.
    """
    folder, name = os.path.split(os.path.abspath(path))
    root, real = os.path.realpath(repo), os.path.realpath(path)
    if not os.path.isfile(path) or not os.path.abspath(path).startswith(
            os.path.abspath(repo) + os.sep):
        return
    if not real.startswith(root + os.sep):
        raise SystemExit(f'{label}: {path} is a link that leads outside the repository')
    if git_files(folder, name) == []:
        raise SystemExit(f'{label}: {path} is not tracked by git, so no one else would see it: '
                         'run "git add" on it')


# What a byte that is not UTF-8 becomes when a file is read (surrogateescape): one
# character each, so that two different bytes never read the same.
NOT_UTF8 = re.compile('[\udc80-\udcff]')


def text_lines(source):
    """({line number: text} of the lines of a Python source that are code, {the numbers of
    the lines that start inside a string}).

    Blank lines, lines that are only a comment and trailing spaces are left out. A line
    inside a string is part of the string and stays exactly as it is: its start is text,
    not indentation.
    """
    lines = source.split('\n')
    kept = {n: line.rstrip() for n, line in enumerate(lines, 1) if line.strip()}
    opened, inside = [], set()
    # the tokenizer only has to say where comments and strings are: the columns of a
    # line do not change when a byte it could not read is given a letter
    readable = io.StringIO(NOT_UTF8.sub('x', source)).readline
    for token in tokenize.generate_tokens(readable):
        kind, (first, column), (last, _) = tokenize.tok_name[token.type], token.start, token.end
        if kind == 'COMMENT' and not lines[first - 1][:column].strip():
            kept.pop(first, None)
        elif kind in ('FSTRING_START', 'TSTRING_START'):      # Python 3.12 splits an f-string
            opened.append(first)
        elif kind in ('FSTRING_END', 'TSTRING_END'):
            first = opened.pop()
        if kind in ('STRING', 'FSTRING_END', 'TSTRING_END'):
            # the last line of the string goes on with code: only its end is trimmed
            kept.update({n: lines[n - 1] for n in range(first, last)})
            kept[last] = lines[last - 1].rstrip()
            inside.update(range(first + 1, last + 1))
    return kept, inside


def file_lines(text):
    """The lines of a file as an editor numbers them: only a line feed ends one."""
    lines = text.split('\n')
    return lines[:-1] if lines[-1] == '' else lines


class Code:
    """What the repository declares, read on demand."""

    def __init__(self, repo, files):
        self.repo, self.files = repo, files
        self._some, self._all, self._text, self._lines = {}, None, {}, {}

    def text(self, path):
        """The text of a file, with the line ends of any system as line feeds.

        A byte that is not UTF-8 stays apart from every other one (NOT_UTF8), so that a
        file in another encoding is still fingerprinted byte by byte.
        """
        if path not in self._text:
            with open(os.path.join(self.repo, *path.split('/')), 'rb') as fh:
                text = fh.read().decode('utf-8-sig', 'surrogateescape')
            self._text[path] = text.replace('\r\n', '\n').replace('\r', '\n')
        return self._text[path]

    def _index(self, path):
        if path not in self._some:
            self._some[path] = PyIndex(self.repo, [path], quiet=True)
        return self._some[path]

    def _whole(self):
        if self._all is None:
            self._all = PyIndex(self.repo, self.files, quiet=True)
        return self._all

    def declaration(self, path, symbol):
        """(file, qualified name, statements) of what a Python citation names, or None.

        The one place that answers it, for the check and for the fingerprint alike: what the
        name means once its module has run (pyindex.declaration). Every file is parsed only
        when a method has to be looked for in the classes the cited one inherits from.
        """
        return declaration(self._index(path), path, symbol, self._whole)

    def missing(self, path, symbol):
        """Why a citation does not hold, or None when it does.

        Python is answered from the syntax tree, an inherited method included; a file that
        does not parse has no answer, and that is a failure. In any other language the name
        must at least appear in the file as a whole word.
        """
        if not symbol:
            return None
        if LINE_REF.match(symbol):
            first, last = line_range(symbol)
            count = len(file_lines(self.text(path)))
            return None if 0 < first <= last <= count \
                else f'{path} has {count} lines, not {symbol}'
        if path.endswith('.py'):
            if path not in self._index(path).modules:
                return f'{path} does not parse as Python {sys.version_info[0]}.{sys.version_info[1]}'
            if self.declaration(path, symbol):
                return None
            owners = method_owners(self._index(path).modules[path], symbol)
            if len(owners) > 1:
                return f'{symbol} is a method of {" and ".join(owners)} in {path}: ' \
                       'write the class too'
            return f'{symbol} is not declared in {path}'
        last = symbol.split('.')[-1]
        if re.search(rf'(?<!\w){re.escape(last)}(?!\w)', self.text(path)):
            return None
        return f'{symbol} does not appear in {path}'

    def _python(self, path, first, last, indent):
        """The code of some lines of a Python file, less the indentation of the first.

        A line that starts inside a string has no indentation to take away.
        """
        if path not in self._lines:
            self._lines[path] = text_lines(self.text(path))
        kept, inside = self._lines[path]
        return [kept[n] if n in inside or kept[n][:indent].strip() else kept[n][indent:]
                for n in range(first, last + 1) if n in kept]

    def fingerprint(self, path, symbol):
        """A digest of the cited code: the symbol or the lines cited, else the whole file.

        Of Python, outer indentation, blank lines, trailing spaces and lines that are only a
        comment do not count. It is text, not a syntax tree, so every Python version agrees
        on it. Every statement that still stands behind the name counts: the getter of a
        property and its setter, each branch that declares it, what wraps it. A citation
        that is not the file and qualified name of what was found carries them, because
        another class taking over is a change even when the code is the same.
        """
        found = self.declaration(path, symbol) if path.endswith('.py') and symbol else None
        where = ''
        if symbol and LINE_REF.match(symbol):
            first, last = line_range(symbol)
            lines = file_lines(self.text(path))[first - 1:last]
        elif found:
            source, name, statements = found
            lines, last = [], 0
            for node in statements:
                first = min([node.lineno] + [d.lineno for d in
                                             getattr(node, 'decorator_list', ())])
                if first > last:                    # not inside the one before
                    lines += self._python(source, first, node.end_lineno, node.col_offset)
                    last = node.end_lineno
            if (source, name) != (path, symbol):
                where = f'@{source}:{name}'
        elif path in self._index(path).modules:
            lines = self._python(path, 1, self.text(path).count('\n') + 1, 0)
        else:
            lines = [self.text(path)]
        return hashlib.sha256('\n'.join(lines).encode('utf-8', 'surrogateescape')
                              ).hexdigest()[:16] + where


def line_range(reference):
    """(first, last) of a line reference: '12' or '12-20'."""
    first, _, last = reference.partition('-')
    return int(first), int(last or first)


def citations(uc):
    """[(kind, raw citation)] of everything a use-case cites.

    The status of a frame does not take its citation out: only the whole use-case
    marked `outdated` is left unchecked.
    """
    return [('hop', raw) for raw in uc['hops']] + \
        [('entry point', raw) for raw in uc['entry_points']] + \
        [('frame', str(frame.get('hop') or '')) for frame in uc.get('frames') or []
         if isinstance(frame, dict)]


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


def compare_lock(name, now, lock, resolved=True):
    """What changed under a verified use-case since it was sealed.

    `resolved` says that every citation holds; when one does not, that is the news, and
    not that the sealed one is missing.
    """
    sealed = lock['use_cases'].get(name)
    if not isinstance(sealed, dict):
        return [('lock', 'verified, but never sealed', name)]
    return [('changed', 'the code is not the one that was verified', key)
            for key, digest in now.items() if key in sealed and sealed[key] != digest] + \
        [('changed', 'cited after the use-case was sealed', key)
         for key in now if key not in sealed] + \
        [('changed', 'sealed, and no longer cited', key)
         for key in sealed if key not in now and resolved]


def compare_html(html, ucs, find_file, files):
    """The use-cases a built map tells differently from this registry.

    Everything the registry puts in a map is compared: names and their order, status, actor,
    goal, rules, hops with role and kind, frames, and the declared entry points. What the
    extraction puts there (files, imports, calls, routes, the proof of a frame, the list of
    the citations that broke) is not.
    """
    with open(html, encoding='utf-8') as fh:
        found = re.search(r'<script type="application/json" id="data">(.*?)</script>',
                          fh.read(), re.S)
    if not found:
        raise SystemExit(f'--html: no embedded data in {html}')
    data = json.loads(found.group(1))
    paths = [f['p'] for f in data['files']]

    def told(uc, names):
        spots = [dict(s, i=names[s['i']]) for s in uc['hops']]
        frames = [dict({k: v for k, v in f.items() if k not in ('proof', 'why', 'ok')},
                       i=names[f['i']]) for f in uc.get('frames') or []]
        return dict({k: v for k, v in uc.items() if k not in ('seam', 'broken')}, hops=spots,
                    frames=frames, seam=bool(uc.get('seam')))

    totals = dict.fromkeys(('hops', 'dropped', 'use_cases', 'resolved'), 0)
    blank = [{'p': p, 'c': [], 'f': []} for p in files]
    with contextlib.redirect_stderr(io.StringIO()):       # examine() has already reported
        built = build_ucs(ucs, blank, find_file, totals)
        declared, fallback = collect_from_usecases(ucs, find_file, totals)
    now = {uc['name']: told(uc, files) for uc in built}
    then = {uc['name']: told(uc, paths) for uc in data['ucs']}
    different = [n for n in list(now) + [n for n in then if n not in now]
                 if now.get(n) != then.get(n)]
    if not different and list(now) != list(then):
        different = [n for n, m in zip(now, then) if n != m]

    entries = {(paths[e['i']], e['symbol']): e for e in data.get('entry_points') or []}
    own = {(files[e['i']], e['symbol']) for e in declared}
    mine = {(files[e['i']], e['symbol']): e
            for e in merge_entry_points([], declared, fallback)}
    for spot in set(mine) | {k for k, e in entries.items() if e.get('ucs')}:
        here, there = mine.get(spot), entries.get(spot)
        same = here and there and here['ucs'] == (there.get('ucs') or []) and (
            spot not in own or here['label'] == there['label']) and (
            here['kind'] == 'other' or here['kind'] == there['kind'])
        if not same:
            different += [n for n in ((here or {}).get('ucs') or []) + (
                (there or {}).get('ucs') or []) if n not in different]
    return different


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

    require_tracked(args.repo, ucs_path, '--ucs')
    if config is not None:
        require_tracked(args.repo, config_path, '--config')
    ucs = load_usecases(ucs_path, '--ucs')
    files = repo_files(args.repo, args.exclude)
    find_file = make_file_finder({p: i for i, p in enumerate(files)},
                                 config['hop_path_prefixes'] if config else ())
    code = Code(args.repo, files)

    lock = None
    if not args.seal and (args.lock or args.require_lock or os.path.isfile(lock_path)):
        require_tracked(args.repo, lock_path, '--lock')
        lock = read_json(lock_path, '--lock')
        if not isinstance(lock, dict) or lock.get('version') != LOCK_VERSION \
                or not isinstance(lock.get('use_cases'), dict):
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
                problems += compare_lock(uc['name'], now, lock, not problems)
        if problems:
            stale.append(uc['name'])
            warn(f'UC {uc["name"]} [{uc["status"]}]: {len(problems)} stale')
            for kind, why, raw in problems:
                warn(f'  {kind} [{why}]: {raw}')

    known = {uc['name'] for uc in ucs}
    for name in (lock['use_cases'] if lock is not None else ()):
        if name not in known:
            stale.append(name)
            warn(f'UC {name}: sealed, and not in the registry any more')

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
    note = f', {len(skipped)} use-cases marked outdated and not checked' if skipped else ''
    print(f'check: {len(ucs) - len(skipped)} use-cases, {total} citations, all current{note}')


if __name__ == '__main__':
    sys.exit(main())
