"""usecases.py — loading, aliasing and citation resolution for the use-case registry.

This module has no CLI. It is imported by prep_data.py, prep_extra.py and check.py so all
three read `data/<repo>/usecases.json` exactly the same way: same key aliases, same status
aliases, same citation grammar, the same file finder and one answer to what a citation
resolves to (`resolve_use_case`). Fatal problems are raised as
SystemExit('<flag>: <message>'), where <flag> is the CLI argument the caller passed
(usually '--ucs'), so the message points at the right argument.

Reference: docs/data-contract.md, sections 4 and 5.
"""
import hashlib
import json
import re
from typing import NamedTuple, Optional

try:
    from _common import norm_path, read_json, warn
    from pyindex import declaration, method_owners
except ImportError:  # imported as part of the package: from pipeline.usecases import ...
    from pipeline._common import norm_path, read_json, warn
    from pipeline.pyindex import declaration, method_owners

# A citation: "file.ext" optionally followed by ":Symbol", ":method()", ":123" or
# ":123-145". Used for hops and for entry points alike (data-contract 5.3).
CITATION = re.compile(r'([\w/.\-]+\.\w+)\s*(?::\s*([\w.\-]+(?:\(\))?|\d+(?:-\d+)?))?')

# A symbol that is a line reference (":120", ":120-145") instead of a name.
LINE_REF = re.compile(r'^\d+(?:-\d+)?$')

# Entry-point kind prefix, e.g. "http: ". The (?!//) keeps "http://host/x" from
# being read as a kind prefix.
KIND_PREFIX = re.compile(r'^\s*(http|command|event|cli|cron|other)\s*:(?!//)\s*', re.I)

# Trailing "(" of a label such as 'POST /v1/books (views.py:X)'.
LEAD_TRIM = re.compile(r'\s*[(\[{]*\s*$')

# Leading ")" after the citation, then one role separator: em dash (U+2014),
# en dash (U+2013) or a plain hyphen.
TAIL_TRIM = re.compile('^' + r'\s*[)\]}]*\s*(?:[' + chr(0x2014) + chr(0x2013) + r'-]\s*)?')

# A role separator between two paths (data-contract 5.1): what follows it is free text.
SEPARATOR = re.compile('\\s-\\s|[' + chr(0x2014) + chr(0x2013) + ']')

# Role prefix of a hop, e.g. "branch: " / "ramo: ". Recognized in English and in
# Portuguese, case-insensitively, and only at the very start of the role text
# (data-contract 5.1). The prefix stays inside the role; the derived kind is
# emitted separately as hops[].k so the viewer never re-parses role text.
ROLE_PREFIX = re.compile(r'^(branch|ramo|seam|costura)\s*:\s*', re.I)

# Role prefix word -> canonical hops[].k value.
ROLE_KINDS = {'branch': 'branch', 'ramo': 'branch', 'seam': 'seam', 'costura': 'seam'}

# The role of a hop (and the free text of an entry point) is truncated here.
ROLE_MAX_LEN = 140

# Entry-point kinds, in the order the viewer groups them.
KINDS = ('http', 'command', 'event', 'cli', 'cron', 'other')

# Canonical status values, in the order the viewer cycles through them.
STATUSES = ('human-verified', 'agent-verified', 'inferred', 'hypothesis', 'outdated')

DEFAULT_STATUS = 'inferred'

# v1 (Portuguese) status values, still accepted in registries written before v2.
STATUS_ALIASES = {
    'verificado-humano': 'human-verified',
    'verificado-agente': 'agent-verified',
    'inferido': 'inferred',
    'hipotese': 'hypothesis',
    'hipótese': 'hypothesis',
    'desatualizado': 'outdated',
}

# v1 (Portuguese) key names, mapped to the canonical v2 keys. When both are present
# the canonical key wins.
KEY_ALIASES = {
    'nome': 'name',
    'ator': 'actor',
    'objetivo': 'goal',
    'regras_envolvidas': 'rules',
}

# Keys the pipeline reads, with the default applied when they are missing.
DEFAULTS = {
    'actor': '',
    'goal': '',
    'entry_points': (),
    'hops': (),
    'rules': (),
    'seam_crossing': False,
}

# Keys whose items must all be strings.
STRING_LISTS = ('entry_points', 'hops', 'rules')

# Why a citation is listed as broken in the map (`ucs[].broken[].why`, data-contract 7.4).
BROKEN_CODES = ('no_citation', 'leading_slash', 'no_file', 'ambiguous_file', 'no_symbol',
                'ambiguous_symbol')


class Reason(str):
    """Why a citation does not hold: the sentence for stderr, with its code for the map."""

    def __new__(cls, code, text):
        reason = super().__new__(cls, text)
        reason.code = code
        return reason


def canonical_status(value, name, report=True):
    """Map a raw status to its canonical value, warning once about unknown ones."""
    if isinstance(value, str):
        text = value.strip()
        if text in STATUSES:
            return text
        if text in STATUS_ALIASES:
            return STATUS_ALIASES[text]
    if value is None or value == '':
        return DEFAULT_STATUS
    if report:
        warn(f'warning: UC {name}: unknown status "{value}", using "{DEFAULT_STATUS}"')
    return DEFAULT_STATUS


def load_usecases(path, label='--ucs', report_status=True):
    """Read the registry and return use-cases with canonical keys and status.

    Extra keys (notes, preconditions, async_legs, ...) are preserved untouched; the
    pipeline ignores them. `report_status` exists so that the second script reading
    the same registry in one build does not print the same warnings twice.
    """
    raw = read_json(path, label)
    if not isinstance(raw, list):
        raise SystemExit(f'{label}: expected a JSON array of use-cases, got {type(raw).__name__}')

    ucs, seen = [], {}
    for n, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise SystemExit(f'{label}: use-case [{n}] must be an object, got {type(entry).__name__}')

        uc = dict(entry)
        for alias, canonical in KEY_ALIASES.items():
            if alias in uc:
                value = uc.pop(alias)
                uc.setdefault(canonical, value)

        name = uc.get('name')
        if not isinstance(name, str) or not name.strip():
            raise SystemExit(f'{label}: use-case [{n}] needs a non-empty "name" (v1 alias: "nome")')
        name = name.strip()
        uc['name'] = name
        if name in seen:
            raise SystemExit(f'{label}: duplicate use-case name "{name}" (entries [{seen[name]}] and [{n}])')
        seen[name] = n

        for key, default in DEFAULTS.items():
            if uc.get(key) is None:
                uc[key] = list(default) if isinstance(default, tuple) else default
        for key in STRING_LISTS:
            value = uc[key]
            if not isinstance(value, list):
                raise SystemExit(f'{label}: use-case "{name}": {key} must be an array of strings')
            for k, item in enumerate(value):
                if not isinstance(item, str):
                    raise SystemExit(f'{label}: use-case "{name}": {key}[{k}] must be a string')
        # `frames` is optional (data-contract 4.4); when present it is an array of frame
        # objects. Anything else is a fatal input error (11), never a traceback downstream.
        if uc.get('frames') is not None and not isinstance(uc['frames'], list):
            raise SystemExit(f'{label}: use-case "{name}": frames must be an array of frame objects')
        uc['seam_crossing'] = bool(uc['seam_crossing'])
        uc['status'] = canonical_status(uc.get('status'), name, report_status)
        ucs.append(uc)
    return ucs


def make_file_finder(path_index, hop_path_prefixes=()):
    """Resolve a cited path against the index of extracted files.

    A path is exact: it is the file at that path, or the file at that path behind one of
    the configured prefixes, and never a file of the same name somewhere else. It has to be
    one file: when the path exists as written and behind a prefix, or behind two prefixes,
    none is chosen, or deleting one would hand the citation over to the other. Returns
    (index, None) on success or (None, reason) when the citation has to be dropped
    (data-contract 5.3).
    """
    prefixes = [p if p.endswith('/') else p + '/' for p in hop_path_prefixes]

    def find_file(path):
        hits = [p for p in dict.fromkeys([path] + [prefix + path for prefix in prefixes])
                if p in path_index]
        if len(hits) == 1:
            return path_index[hits[0]], None
        if hits:
            return None, Reason('ambiguous_file', 'ambiguous path with hop_path_prefixes: '
                                f'{", ".join(hits[:-1])} and {hits[-1]} exist')
        basename = path.split('/')[-1]
        same = [p for p in path_index if p == basename or p.endswith('/' + basename)]
        hint = f'; {same[0]} has the same name' if len(same) == 1 else ''
        return None, Reason('no_file', f'file not found in the extraction{hint}')

    return find_file


def find_citation(text, in_parentheses=False):
    """(match, None) for the fragment of `text` that is the citation, or (None, reason).

    The text alone decides, never which files exist: otherwise deleting the cited file
    would promote whatever file the explanation mentions next. It is the first path that
    does not start with '/', so an address in a label is skipped. In an entry point, a
    parenthesis with a symbol beats a file name that has none and belongs to the label,
    when no role separator comes between them: 'GET report.csv (views.py:Export)'.
    """
    candidates = list(CITATION.finditer(text))
    if not candidates:
        return None, Reason('no_citation', 'no file citation')
    candidates = [m for m in candidates if not m.group(1).startswith('/')]
    if not candidates:
        return None, Reason('leading_slash', 'a path is written from the repository root, '
                                             'without a leading "/"')
    first = candidates[0]
    if in_parentheses and not first.group(2):
        for match in candidates[1:]:
            if match.group(2) and text[:match.start()].rstrip().endswith('(') \
                    and not SEPARATOR.search(text, first.end(1), match.start()):
                return match, None
    return first, None


def role_kind(role):
    """The canonical kind of a role prefix, or None when the role has none.

    Only a prefix counts: "branch: picks a parser" is a branch, "picks the
    branch: left or right" is not (data-contract 5.1).
    """
    match = ROLE_PREFIX.match(role)
    return ROLE_KINDS[match.group(1).lower()] if match else None


def parse_hop(raw, find_file):
    """Parse one hop citation. Returns ({'i', 's', 'r'[, 'k']}, None) or (None, reason).

    `r` keeps the role verbatim, role prefix included; `k` is derived from that
    prefix and omitted when there is none, so a registry without prefixes yields
    exactly the dict this function returned before fan-out existed.
    """
    text = norm_path(raw)
    match, reason = find_citation(text)
    index, reason = find_file(norm_path(match.group(1))) if match else (None, reason)
    if index is None:
        return None, reason
    role = TAIL_TRIM.sub('', text[match.end():], count=1).strip()[:ROLE_MAX_LEN]
    hop = {'i': index, 's': (match.group(2) or '').rstrip('()'), 'r': role}
    kind = role_kind(role)
    if kind:
        hop['k'] = kind
    return hop, None


def parse_entry_point(raw, find_file, default_label=''):
    """Parse one entry-point citation.

    Returns ({'label', 'kind', 'i', 'symbol'}, None) or (None, reason). The label is
    the text before the citation, else the text after it, else `default_label`
    (the use-case name).
    """
    text = norm_path(raw)
    kind = 'other'
    prefix = KIND_PREFIX.match(text)
    if prefix:
        kind = prefix.group(1).lower()
        text = text[prefix.end():]

    match, reason = find_citation(text, in_parentheses=True)
    index, reason = find_file(norm_path(match.group(1))) if match else (None, reason)
    if index is None:
        return None, reason
    head = LEAD_TRIM.sub('', text[:match.start()]).strip()
    tail = TAIL_TRIM.sub('', text[match.end():], count=1).strip()[:ROLE_MAX_LEN]
    symbol = (match.group(2) or '').rstrip('()')
    return {'label': head or tail or default_label, 'kind': kind, 'i': index,
            'symbol': symbol or None}, None


class Resolved(NamedTuple):
    """What one citation of a use-case resolves to (`resolve_use_case`)."""
    kind: str               # 'hop', 'entry' or 'frame'
    raw: str                # the citation as written in the registry
    file: Optional[int]     # index of the file it names; None when it names no file of the map
    symbol: str             # what it names in that file, a line reference included; '' when
    #                         it is the whole file
    why: Optional[str]      # None when it holds: the whole file, or a symbol the file has.
    #                         Else the sentence that says why not
    code: Optional[str]     # of BROKEN_CODES, when `why` is proved: no such file, no such
    #                         symbol, a name that may be several. None when it holds, and
    #                         when the symbol was only looked for where nothing is proved
    parsed: Optional[dict]  # the hop or the entry point as the map writes it; None with no file


def resolve_use_case(uc, find_file, missing=None):
    """A Resolved for each citation of one use-case: hops, entry points, frames, in that order.

    The one place that says what a citation resolves to, for the map, for --strict and
    for check.py. `missing(file index, symbol)` is what the caller knows about the code:
    None when the file has the symbol, a Reason when it is proved not to, a plain
    sentence when that is only a doubt. A Python file is answered by `missing_symbol`
    for all of them. A citation that has a `code` has no target: nothing may be drawn
    from it as if it had one. The status of a frame does not take its citation out: only
    the whole use-case marked `outdated` is excused, and that is for the caller to say.
    """
    cited = [('hop', raw) for raw in uc['hops']] + \
        [('entry', raw) for raw in uc['entry_points']] + \
        [('frame', str(frame.get('hop') or '')) for frame in uc.get('frames') or []
         if isinstance(frame, dict)]
    resolved = []
    for kind, raw in cited:
        if kind == 'entry':
            parsed, why = parse_entry_point(raw, find_file, uc['name'])
        else:
            parsed, why = parse_hop(raw, find_file)
        file, symbol = None, ''
        if parsed:
            file, symbol = parsed['i'], parsed['symbol' if kind == 'entry' else 's'] or ''
        if symbol and missing is not None:
            why = missing(file, symbol)
        resolved.append(Resolved(kind, raw, file, symbol, why,
                                 why.code if isinstance(why, Reason) else None, parsed))
    return resolved


def missing_symbol(index, path, symbol, whole=None):
    """Why a Python file the index parsed does not have a cited symbol, or None.

    The name has to mean a class, a function or a method once the module has run
    (pyindex.declaration). The answer is a proof, so it is a Reason. None as well when
    this is not for the index to say: no index, a file it did not parse, a line reference.
    """
    if index is None or path not in index.modules or LINE_REF.match(symbol) \
            or declaration(index, path, symbol, whole):
        return None
    owners = method_owners(index.modules[path], symbol)
    if len(owners) > 1:
        return Reason('ambiguous_symbol', f'{symbol} is a method of '
                      f'{" and ".join(owners)} in {path}: write the class too')
    return Reason('no_symbol', f'{symbol} not declared in {path}')


# What a use-case says, as far as a map shows it.
TOLD = ('name', 'status', 'actor', 'goal', 'rules', 'seam_crossing', 'hops', 'entry_points',
        'frames')


def told(uc):
    """A digest of what the registry says of one use-case (`ucs[].sum`, data-contract 7.4).

    Of the text alone, every citation in its order, whether or not it resolves: a map
    whose digest is this one was built from this entry, whatever the code was then.
    """
    said = json.dumps([uc.get(key) or None for key in TOLD], ensure_ascii=False,
                      sort_keys=True)
    return hashlib.sha256(said.encode('utf-8')).hexdigest()[:16]


def report_citations(name, kind, resolved, total, dropped, notes=(), extra=()):
    """Print the per-use-case stderr block of data-contract 5.5, when there is one.

    `kind` is the plural noun used in the header ('hops', 'entry points', 'frames');
    `notes` are (raw citation, explanation) pairs for citations that resolved but look
    wrong. `extra` carries (label, explanation, raw) triples for the line kinds a
    caller adds to the block, printed in the same indented `label [why]: raw` shape.
    """
    if not dropped and not notes and not extra:
        return
    warn(f'UC {name}: {resolved}/{total} {kind} resolved')
    for raw, reason in dropped:
        warn(f'  dropped [{reason}]: {raw}')
    for raw, note in notes:
        warn(f'  unverified symbol [{note}]: {raw}')
    for label, why, raw in extra:
        warn(f'  {label} [{why}]: {raw}')


def report_total(kind, resolved, dropped, use_cases):
    """Print the totals line of data-contract 5.5, only when something was dropped."""
    if not dropped:
        return
    warn(f'total: {resolved}/{resolved + dropped} {kind} resolved '
         f'({dropped} dropped in {use_cases} use-cases)')
