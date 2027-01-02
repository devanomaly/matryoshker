# Matryoshker data contract — v2

This document is the complete reference for every file format, CLI and module that
makes up the Matryoshker pipeline, and for the JSON object the viewer reads. Other
parts of the project (pipeline code, viewer code, fixtures, tests, README) are written
from this document; when they disagree with it, this document wins and the other side
is the bug.

Contract version: **2** (2026-09). It supersedes the v1.3 contract described in the
Portuguese README of earlier releases. Section 15 lists every difference.

Conventions used below:

- `snake_case` names are JSON keys or CLI flags exactly as they must appear.
- "stderr" means diagnostics; "stdout" means the one-line counters that scripts print
  on success. Nothing else goes to stdout.
- "MUST" / "MUST NOT" are hard requirements for the implementation; "SHOULD" is a
  recommendation for data authors.
- Paths inside all JSON files use `/` as separator, are relative to the root of the
  repository being mapped (the *target repo*) and never start with `./`. The
  pipeline normalizes `\` to `/` and strips a leading `./` wherever it reads a path.

---

## 1. Pipeline overview

```
target repo (read-only)
  │
  ├─ 1. extractor/extract.mjs  (Node 22, tree-sitter, deterministic, offline)
  │       └─ <extract-out>/scan-output.json, im-output.json, es-output.json
  │
  ├─ 2. pipeline/prep_data.py  (config + use-case registry)
  │       └─ data.json   {meta, files, imports, ucs}
  │
  ├─ 3. pipeline/prep_extra.py (entry points + call edges)
  │       └─ extra.json  {nfiles, entry_points, calls}
  │
  └─ 4. pipeline/inject.py     (string-replaces __MATRYOSHKER_DATA__ in viewer/template.html)
          └─ matryoshker.html  (self-contained; the embedded object is data.json + extra.json)

pipeline/build.py runs 1→4 in one command. Each step also works standalone.
```

Inputs owned by the user of the tool:

| File | Purpose | Reference |
|---|---|---|
| `config/<repo>.json` | categories, classification rules, UI language, hop path prefixes, entry-point parsers | section 3, `schemas/config.schema.json` |
| `data/<repo>/usecases.json` | versioned use-case registry (canonical file name `usecases.json`) | section 4, `schemas/usecases.schema.json` |

Principles that every implementation MUST keep:

1. `pipeline/` is pure Python standard library (3.10+). No third-party runtime
   dependency, ever.
2. The viewer is one HTML file with zero external dependencies except the Google Fonts
   `<link>`. Its CSS colors live in three theme blocks (`:root`, the guarded
   `prefers-color-scheme: dark` block, `:root[data-theme="dark"]`); a color defined in
   only one block is a bug.
3. No script writes into the target repository. Everything is written under
   `--out` / `--extract-out`.
4. The injection placeholder is `__MATRYOSHKER_DATA__` and never changes.
5. Anything specific to one repository (categories, prefixes, routes, framework
   conventions) lives in `config/`, `data/` or a parser module — never in the viewer.

### 1.1 The file index invariant

Every cross-reference in the embedded object (`imports`, `ucs[].hops[].i`,
`entry_points[].i`, the keys of `calls` and `calls[].x[][1]`) is an **integer index into
`files`**. `files[k]` is the k-th entry of `es-output.json` → `results`, in file order,
after path normalization. `prep_data.py` and `prep_extra.py` MUST build this index the
same way (iterate `results` in order, `norm_path` each `path`, skip nothing). To make a
mismatch impossible to miss, `extra.json` carries `nfiles` and `inject.py` refuses to
merge when it differs from `data.json` → `meta.nfiles` (section 8).

---

## 2. Extractor outputs consumed by the pipeline

`extractor/extract.mjs <repoRoot> --out <dir> [--exclude "p1,p2"] [--lang <language>]`
writes three files into `<dir>`. The pipeline reads only these fields:

`es-output.json` (extract-structure):

```
{ "scriptCompleted": true, "filesAnalyzed": N, "filesSkipped": [path...],
  "results": [ { "path": "src/x.py", "totalLines": 120,
                 "classes":   [ { "name": "Foo", "startLine": 3, "endLine": 40, "methods": ["run", "stop"] } ],
                 "functions": [ { "name": "main", "startLine": 42, "endLine": 60 } ],
                 "exports":   [ { "name": "Foo" } ],
                 "callGraph": [ { "caller": "Foo.run", "callee": "helper", "lineNumber": 12 } ] } ] }
```

- `classes`, `functions`, `exports`, `callGraph` may be absent or `null` (treated as empty).
- A `functions` entry may be a bare string in older extractions (treated as `[name, 0, 0]`).
- `scan-output.json` (`{ "files": [ { "path", "language", "sizeLines", "fileCategory" } ], "totalFiles": N }`)
  is read only by `suggest_config.py`.

`im-output.json` (extract-import-map): `{ "importMap": { "src/a.py": ["src/b.py", ...] } }`.
Edges whose source or destination is not in `results` are ignored; self-imports are ignored.

---

## 3. Config file: `config/<repo>.json`

JSON object. Schema: `schemas/config.schema.json` (draft-07). A config MAY carry a
`"$schema"` key for editor support; the pipeline ignores it.

### 3.1 Keys

| Key | Type | Default | Meaning |
|---|---|---|---|
| `repo` | string, non-empty | **required** | Display name. Also part of the viewer's `localStorage` key `mtk:<repo>@<commit>`. |
| `commit` | string | `"?"` | Commit the map was built from (short SHA recommended). Shown in the header; part of the `localStorage` key. |
| `date` | string | `""` | Build/snapshot date shown in the header. ISO `YYYY-MM-DD` recommended; displayed verbatim. |
| `lang` | `"en"` \| `"pt-BR"` | `"en"` | Viewer UI language (section 13). Any other value → stderr warning, `"en"` used. |
| `categories` | array of category objects | `[]` | Ordered list; drives colors and the legend (3.2). |
| `rules` | array of `[prefix, category_id]` pairs | `[]` | Path classification, first match wins (3.3). |
| `fallback_category` | string | `"other"` | Category of files no rule matches and that are not tests. |
| `test_path_marker` | string \| null | `"/tests"` | Substring that marks test files. `""` or `null` disables the check. |
| `test_category` | string | `"tests"` | Category assigned when `test_path_marker` matches. |
| `hop_path_prefixes` | array of strings | `[]` | Folders a cited path is also looked for in (section 5.3). |
| `python_roots` | array of strings | `[]` | Folders, relative to the repository root (`"."` is the root), that are on Python's import path although nothing in the repository says so: a `PYTHONPATH` set by a Dockerfile, a `sys.path` change in a settings file, the folder the program is started in. Tried in order, ahead of the standard library, and a file under one of them is taken to be started there (8.2). |
| `entry_points` | object `{ "parsers": [...] }` | absent | Route parsers to run (section 6.3). Absent or `parsers: []` → no parser runs. |

Aliases and deprecated keys:

| Key | Status | Rule |
|---|---|---|
| `data` | v1 alias of `date` | Accepted silently. If both `date` and `data` are present, `date` wins. |
| `urls_files` | **deprecated** (v1) | Accepted with the stderr warning `warning: config key "urls_files" is deprecated; use entry_points.parsers` and mapped to one parser entry `{"name": "django-drf", "files": <urls_files>, "route_prefix": "", "ignore_views": []}`. If `entry_points` is also present, `urls_files` is ignored (warning says so). |
| any other key | unknown | stderr `warning: config: unknown key "<key>" ignored`. The JSON Schema is stricter (`additionalProperties: false`) so that editors flag typos. |

Validation performed by `pipeline/config.py` (`load_config`), all fatal (exit 1) unless
marked warning:

- file missing / not UTF-8 / invalid JSON / top level not an object;
- `repo` missing or empty;
- `categories[n]` not an object with a non-empty string `id`, or duplicate `id`;
- `rules[n]` not a 2-element array of strings, or empty prefix;
- `hop_path_prefixes[n]` not a non-empty string;
- `python_roots` not an array, or `python_roots[n]` not a non-empty relative path that
  stays inside the repository;
- `entry_points` not an object, `entry_points.parsers` not an array, a parser entry
  without a string `name`, or a `name` that is not registered (section 6.3);
- warning: a category id used in `rules`, `fallback_category` or `test_category` that
  is not declared in `categories` (the viewer paints undeclared categories gray).

### 3.2 Category object

```
{ "id": "domain", "label": "Domain", "gray": false, "muted": false }
```

| Key | Type | Default | Meaning |
|---|---|---|---|
| `id` | string, non-empty, unique | required | Value stored in `files[].g`. |
| `label` | string | `id` | Legend text. |
| `gray` | boolean | `false` | Neutral color (gray slot) instead of a palette slot. |
| `muted` | boolean | `false` | Hidden by default; the header toggle reveals it (tests, typically). |

Color assignment (viewer, deterministic): walking `categories` in order, the first six
non-gray categories get palette slots 1..6, every later non-gray category shares slot 6;
gray categories get gray slots 1, 2, then 2 again. A file whose `g` is not in
`categories` is painted with gray slot 1 and labelled with its raw id.

### 3.3 Rules

`rules` is an ordered list of `[prefix, category_id]`. `prep_data.py` classifies each
file path as:

1. the category of the first rule whose `prefix` satisfies `path.startswith(prefix)`;
2. else `test_category` if `test_path_marker` is non-empty and `test_path_marker in path`;
3. else `fallback_category`.

Authors SHOULD end prefixes with `/` (`"src/app/"`) so that `src/app` does not also
capture `src/apple`. Put the more specific prefix first (`suggest_config.py` orders
its draft that way).

### 3.4 Example

```json
{
  "$schema": "../schemas/config.schema.json",
  "repo": "library-catalog",
  "commit": "a1b2c3d",
  "date": "2026-09-05",
  "lang": "en",
  "categories": [
    { "id": "api",     "label": "API" },
    { "id": "domain",  "label": "Domain" },
    { "id": "infra",   "label": "Infrastructure" },
    { "id": "other",   "label": "Other", "gray": true },
    { "id": "tests",   "label": "Tests", "gray": true, "muted": true }
  ],
  "rules": [
    ["src/api/", "api"],
    ["src/domain/", "domain"],
    ["src/infra/", "infra"]
  ],
  "fallback_category": "other",
  "test_path_marker": "/tests",
  "test_category": "tests",
  "hop_path_prefixes": ["src/"],
  "entry_points": {
    "parsers": [
      { "name": "django-drf", "files": ["src/api/urls.py"], "route_prefix": "/v1",
        "ignore_views": ["Spectacular"] }
    ]
  }
}
```

---

## 4. Use-case registry: `data/<repo>/usecases.json`

JSON **array** of use-case objects. Schema: `schemas/usecases.schema.json`. An empty
registry is `[]`. The registry is the collective source of truth: the viewer never
writes it; local status drafts made in the viewer are exported as a JSON snippet to be
applied via pull request.

### 4.1 Keys

| Key | Type | Default | Read by the pipeline? |
|---|---|---|---|
| `name` | string, non-empty, **unique in the file** | **required** | yes → `ucs[].name`; the viewer keys local status drafts by it |
| `actor` | string | `""` | yes → `ucs[].actor` |
| `goal` | string | `""` | yes → `ucs[].goal` |
| `entry_points` | array of entry-point citations (strings, section 5.2) | `[]` | yes → merged into `entry_points` (section 6) |
| `hops` | array of hop citations (strings, section 5.1), in execution order | `[]` | yes → `ucs[].hops` |
| `frames` | array of frame objects (4.4): the call stack behind the hops | absent | yes → `ucs[].frames` (7.4), **optional**: a registry without it produces exactly the bytes it always did |
| `rules` | array of strings (business rules touched) | `[]` | yes → `ucs[].rules` |
| `seam_crossing` | boolean | `false` | yes → `ucs[].seam` |
| `status` | status value (4.2) | `"inferred"` | yes → `ucs[].status` |
| `async_legs` | array | `[]` | no (documentation) |
| `failure_paths` | array | `[]` | no (documentation) |
| `tests` | array | `[]` | no (documentation) |
| any other key (`notes`, `preconditions`, `documented`, ...) | any | — | no; ignored without warning |

v1 aliases, accepted transparently (no warning). When both the canonical key and the
alias are present, the canonical key wins:

| v1 key | v2 key |
|---|---|
| `nome` | `name` |
| `ator` | `actor` |
| `objetivo` | `goal` |
| `regras_envolvidas` | `rules` |

Fatal (exit 1) registry errors, raised by `pipeline/usecases.py` (`load_usecases`):
file missing / not UTF-8 / invalid JSON; top level not an array; an element that is
not an object; an element with neither `name` nor `nome` (or an empty one); two
use-cases with the same resolved `name`. Non-string items inside `hops`, `entry_points`
or `rules` are a fatal error too (`--ucs: use-case "<name>": hops[2] must be a string`).

### 4.2 Status values

Canonical values and their v1 aliases:

| Canonical (v2) | v1 alias(es) | Meaning |
|---|---|---|
| `human-verified` | `verificado-humano` | a human re-read the hops and blessed them — **never set by an agent, never a default** |
| `agent-verified` | `verificado-agente` | structured/checked by an agent pipeline (its ceiling) |
| `inferred` | `inferido` | written without a complete re-read |
| `hypothesis` | `hipotese`, `hipótese` | not yet confirmed against the code |
| `outdated` | `desatualizado` | the code contradicts it (keep it; the divergence is information) |

`outdated` is the one status that excuses a citation the code no longer has: `check.py`
(10.7) does not check such a use-case, and `--strict` (10.3, 10.4) does not fail because of
it. Under every other status each hop, entry point and frame has to exist, and the map lists
the ones that do not (`ucs[].broken`, 7.4).

The pipeline maps aliases to the canonical value silently. Any other value →
`warning: UC <name>: unknown status "<value>", using "inferred"`. `data.json` and the
viewer only ever contain canonical values.

### 4.3 Example

```json
[
  {
    "name": "Librarian registers a new book",
    "actor": "Librarian",
    "goal": "Add a title to the catalog so members can borrow it",
    "entry_points": [
      "http: POST /v1/books (src/api/views.py:BookViewSet)",
      "command: src/domain/commands.py:RegisterBook — RegisterBookHandler.handle"
    ],
    "hops": [
      "src/api/views.py:BookViewSet.create — validates the payload and dispatches",
      "src/domain/commands.py:RegisterBookHandler.handle — central rule",
      "src/domain/isbn.py:validate_isbn13 — branch: ISBN-13, checksum over 12 digits",
      "src/domain/isbn.py:validate_isbn10 — branch: legacy ISBN-10, X allowed as check digit",
      "src/infra/repositories.py:BookRepository.add — persists the aggregate"
    ],
    "async_legs": [],
    "failure_paths": ["duplicate ISBN → 409"],
    "rules": ["ISBN must be unique"],
    "tests": ["tests/api/test_books.py::test_create"],
    "seam_crossing": false,
    "status": "inferred",
    "notes": "free text, ignored by the pipeline"
  }
]
```

The two `branch:` hops are siblings, not a sequence: the handler picks one validator by
ISBN length and both reconverge on `BookRepository.add`. The viewer draws them as level
`3a` / `3b` side by side, with `add` at level 4 (§5.1).

### 4.4 `frames` — the call stack behind the hops (optional)

`hops` is the story of a flow: the steps worth telling, in execution order, flat.
`frames` is the same flow as the call stack it really is — every step the story skipped,
each one pointing at the frame that called it. The two coexist: a use-case with `frames`
keeps its hops and its levels view, and gains a second reading of the same flow.

A frame is an object, not a string:

| Key | Type | Default | Meaning |
|---|---|---|---|
| `id` | string, non-empty, unique in the use-case | **required** | how other frames name this one |
| `parent` | string (an `id`) or `null` | `null` | the frame that called this one; `null` opens a stack |
| `edge` | one of the seven kinds below | `"call"` | how execution got here from `parent` |
| `edge_note` | string | `""` | **required with `edge: "other"`**: what the boundary is |
| `hop` | hop citation, the grammar of §5.1 | **required** | which file and symbol this frame is |
| `role` | string | `""` | what the frame does, truncated at `ROLE_MAX_LEN` |
| `registry` | string | `""` | free text tying the frame back to the flat registry (`hop 3`, `frame only`, …). Never parsed: the viewer prints it verbatim |
| `status` | status value (4.2), aliases accepted | the use-case's status | the epistemic status of **this frame**. It excuses nothing: the citation of an `outdated` frame has to exist like any other, unless the whole use-case is `outdated` |
| `status_reason` | string | `""` | why. The prefix `mock:` means "executed with mocked data" — it is a note, not a sixth status |
| any other key | any | — | kept in the file, ignored by the pipeline |

`frames` must be an array when present; any other type is a fatal input error (§11,
`--ucs: use-case "<name>": frames must be an array of frame objects`). A `null` or an
absent key means the use-case declares no frames.

**Edge kinds.** `entry` (nothing called it), `call` (an ordinary synchronous call),
`queue` (published to a queue), `on_commit` (armed to run when the unit of work
commits), `worker` (a worker process picked the job up), `inbound` (something outside
the system called in), `other` (anything else — it must say what in `edge_note`).
`worker` and `inbound` reopen the stack at depth 0: execution resumes in another
process. An unknown edge is coerced to `other` with a warning (§11).

**One parent per frame.** A frame names exactly one caller, so `frames` is a tree, never
a graph. Two flows converging on one consumer (two producers, one worker) are written by
duplication: the consumer appears once under each producer, as two frames with the same
`hop` and different `id`s, and the author marks the second as folded in `registry` so the
subtree is not repeated. A use-case is one story with one trigger; two producers are
usually two stories, and the file panel already joins them. A `parents` array would turn
depth and proof from derived values into choices, and is deliberately not offered.

**An inherited method cites the class that declares it.** A view that inherits
`record_audit` from a mixin gets a frame citing `common/mixins.py:AuditMixin`, with
`record_audit` in `role` — the citation must name a symbol the file really declares,
or §5.4 warns about it. When the declaring class lives outside the repository (a
framework base class), there is no file to cite: the frame cites the inheriting class
alone, again with the method in `role`.

**No line numbers.** A citation is `path:Symbol`, never `path:120`. A line moves with
the next edit; the evidence for an edge (which line of the parent calls the child)
belongs in a commit-dated artifact outside the registry, not in a file meant to survive
refactors.

**Frames are a derived reading of the code, not a second thing to curate.** They are
produced outside this repository — by an agent or a script reading the code — and this
tool ships no generator: it resolves, checks and draws what it is given. They go stale
the moment the code moves, so re-produce a use-case's frames when a file one of its hops
cites changes. `--strict` (§10.3) catches part of that staleness and only part: it fails
on a frame whose **file** is gone (dropped), on a symbol a Python file is proved not to
have (§5.4), on a frame detached from its stack, and on a hop no frame cites, in any
use-case that is not marked `outdated`. It does **not** fail on a symbol that was only
looked for in the extractor's lists (an `unverified symbol` warning, §5.4) nor on a `fail`
proof (§7.4), which is a finding to read, not a gate.
Nothing in the pipeline or the viewer holds a list of file names, symbol names or flows
that a human has to keep current.

**Three rules are warned about, never enforced**: an `other` edge without an
`edge_note`, a line reference in a frame citation, and an `entry` edge on a frame that
has a parent. The frame is kept and drawn; the warning (§11) is for the author.

```json
{
  "name": "Customer checks a basket out",
  "hops": ["orders/api/views.py:CheckoutView — audits the request and delegates"],
  "frames": [
    { "id": "S1", "parent": null, "edge": "entry",
      "hop": "orders/api/views.py:CheckoutView",
      "role": "post — audits the request and delegates", "registry": "hop 1" },
    { "id": "S2", "parent": "S1", "edge": "call",
      "hop": "orders/common/mixins.py:AuditMixin",
      "role": "record_audit — inherited by CheckoutView", "registry": "frame only" }
  ]
}
```

---

## 5. Citation grammar and resolution

A *citation* is the fragment `path/file.ext[:Symbol]` that ties a line of the registry
to a file of the extraction. Hops and entry points share the regex, the file finder
and the reporting format; they differ only in what surrounds the citation.

### 5.1 Hop citation

```
"<path/file.ext>[:<Symbol>] — <role>"
```

- `—` is the em dash (U+2014). ` - ` (hyphen) and ` – ` (en dash, U+2013) are accepted;
  authors SHOULD standardize on the em dash.
- `<Symbol>` SHOULD be `Class.method`, `Class` or `function`. `:123` and `:123-145`
  (line references) are accepted and kept verbatim as the symbol text. `()` after a
  symbol is stripped.
- `<role>` is free text describing what the hop does (14 words or fewer recommended);
  it is truncated at **140 characters** (`ROLE_MAX_LEN`).

**Role prefixes.** A role MAY open with one of four words followed by a colon. The word
is matched case-insensitively and only at the very start of the role, so `picks the
branch: left or right` is ordinary prose, not a prefix.

| Prefix (en) | Prefix (pt) | Derived `hops[].k` | Meaning |
|---|---|---|---|
| `branch:` | `ramo:` | `"branch"` | a sibling: one of N alternatives chosen at the preceding hop |
| `seam:` | `costura:` | `"seam"` | the hop crosses a seam — disk, HTTP, subprocess, a human step |

The prefix stays inside `r` verbatim (§7.4); the derived kind is emitted separately so
the viewer never re-parses role text and the vocabulary lives in `pipeline/usecases.py`
alone. A registry with no prefixes emits no `k` at all and its `data.json` is byte for
byte what it was before fan-out existed.

**Fan semantics.** `hops` stays a flat array in execution order; the fan is derived from
adjacency:

- **selector** — the last non-`branch` hop before a run of `branch` hops;
- **siblings** — the *consecutive* run of `branch` hops. The whole run occupies **one
  level**, drawn side by side;
- **reconvergence** — the next non-`branch` hop, which receives one edge from each
  sibling.

**Numbering is by level, not by hop.** The selector is level N-1, every sibling is level
N and is labeled `Na`, `Nb`, `Nc`, the reconvergence is level N+1. A registry with one
hop per level — which is any registry without role prefixes — therefore numbers `1..N`,
exactly as before. Edges are the cartesian product between consecutive levels, which
covers selector→fan (1×N), fan→reconvergence (N×1) and step→step (1×1) with one rule;
two fans are never adjacent by construction, so N×M cannot arise. A run of length 1 is
still a fan: it is drawn off the main line, so a lone `branch:` between two ordinary hops
does not read as a step.

**Limitations, deliberate in this version.**

- **No nesting.** A `branch:` hop cannot itself open a sub-fan.
- **Two independent adjacent lateral alternatives merge into one fan of two.** Adjacency
  is all the grammar has. To express them separately, put a non-branch hop between them.
- **A sibling that actually terminates mid-chain is still drawn reconverging.** An error
  path is not a step toward the next hop, and the registry has no way to say so.
- **The map overlay is file-level** and dedups consecutive hops of the same file, so a
  fan whose siblings live in the selector's own file cannot appear there. The Flow panel
  is hop-level and does show it.

### 5.2 Entry-point citation

```
"[<kind>: ][<label> ]<path/file.ext>[:<Symbol>][ — <text>]"
```

- `<kind>` is one of `http`, `command`, `event`, `cli`, `cron`, `other`,
  case-insensitive, followed by `:`. No prefix → kind `other`. The prefix MUST be at the
  very start; `http://...` is not a kind prefix (see the regex below).
- `<label>` is the text between the kind prefix and the citation, e.g. `POST /v1/books`.
- `<text>` after the separator is free text.
- The label of the resulting entry point is, in order of precedence: `<label>` if
  non-empty; else `<text>` if non-empty; else the use-case `name`.

Examples (all valid):

```
"http: POST /v1/books (src/api/views.py:BookViewSet)"       kind http,    label "POST /v1/books",  symbol BookViewSet
"command: src/domain/commands.py:RegisterBook — register"    kind command, label "register",        symbol RegisterBook
"src/jobs/nightly.py:rebuild_index"                          kind other,   label = use-case name,  symbol rebuild_index
"POST /v1/books (src/api/views.py:BookViewSet)"              kind other (v1 form still works)
```

### 5.3 Parsing algorithm (normative)

Constants (module `pipeline/usecases.py`):

```python
CITATION = re.compile(r'([\w/.\-]+\.\w+)\s*(?::\s*([\w.\-]+(?:\(\))?|\d+(?:-\d+)?))?')
KIND_PREFIX = re.compile(r'^\s*(http|command|event|cli|cron|other)\s*:(?!//)\s*', re.I)
LEAD_TRIM = re.compile(r'\s*[(\[{]*\s*$')                 # trailing "(" of "label (file.py:X)"
TAIL_TRIM = re.compile(r'^\s*[)\]}]*\s*(?:[—–-]\s*)?')  # ")", then one separator
SEPARATOR = re.compile(r'\s-\s|[—–]')                   # between two paths (5.1)
ROLE_MAX_LEN = 140
KINDS = ('http', 'command', 'event', 'cli', 'cron', 'other')   # also the sort order
```

For one raw string `s`:

1. Normalize: `s = norm_path(s)` (`\` → `/`). Entry points only: match `KIND_PREFIX`;
   if it matches, `kind = group(1).lower()` and `s` becomes the remainder, else
   `kind = "other"`.
2. Candidates: `list(CITATION.finditer(s))`. If empty → **dropped**, reason
   `no file citation`.
3. Candidates that start with `/` are discarded (an address in a label, a URL). If none is
   left → **dropped**, reason `a path is written from the repository root, without a
   leading "/"`. The citation is the **first** candidate left. In an entry point, when that
   one has no symbol, a later candidate that has one and opens a parenthesis wins, unless
   `SEPARATOR` comes between the two: `GET report.csv (views.py:Export)` cites
   `views.py:Export`, `app.py — delegates (views.py:Export)` cites `app.py`. **The text
   alone decides**, never which files exist: if the cited file is gone, the citation is
   dropped, and a file its explanation mentions does not take its place. Then `path = norm_path(group(1))` and `find_file(path)`; no
   file → **dropped** with its reason.
4. `symbol = (group(2) or '').rstrip('()')`; hops store it as `s` (`""` when absent),
   entry points store it as `symbol` (`null` when absent).
5. `head = LEAD_TRIM.sub('', s[:match.start()]).strip()`;
   `tail = TAIL_TRIM.sub('', s[match.end():], count=1).strip()[:ROLE_MAX_LEN]`.
   Hops: `r = tail` (`head` is ignored). Entry points: label per 5.2 using `head`, `tail`.

This is a superset of the v1 behavior for well-formed hops (`citation — role`), and
additionally keeps the role when the separator is missing and skips path-looking
tokens inside labels (`/v1/books.json (views.py:X)`).

`find_file(path)` (built by `make_file_finder(path_index, hop_path_prefixes)`) looks for
`path` exactly as written and for `prefix + path` with each prefix of
`config.hop_path_prefixes` (a `\` in a prefix is read as `/`, and a prefix without a
trailing `/` gets one appended before joining). Then:

- exactly one of them is a file of the extraction → `(index, None)`;
- more than one is → `(None, "ambiguous path with hop_path_prefixes: <a> and <b> exist")`.
  None is chosen, not even the one written in full: if it were, deleting it would hand the
  citation over to the other without a word. Rename one of the files, or drop the prefix
  and write the paths from the root;
- none is → `(None, "file not found in the extraction")`.

**A path is exact.** It is never a file of the same name in another folder, and a bare file
name is a file at the root (or right behind a prefix). When a single file elsewhere has
that name the reason says so (`; other/views.py has the same name`), and that file is
never used.

Every reason of this section is a `Reason`: the sentence, plus a short code (`no_citation`,
`leading_slash`, `no_file`, `ambiguous_file`) that the map keeps (`ucs[].broken`, 7.4).

Matching is case-sensitive and uses the paths exactly as the extractor wrote them.

### 5.4 Symbol verification

What a citation resolves to is said in one place, `usecases.resolve_use_case`, for
`prep_data.py`, `prep_extra.py` and `check.py` alike: no file of the map (dropped, 5.3); the
whole file, when it names no symbol; a symbol the file has; a symbol the file is **proved**
not to have; or a symbol that was only looked for where nothing is proved. Numeric line
references are not checked by the build.

- **A Python file read from `--repo`** is answered the way `check.py` answers (10.7): the
  name has to mean a class, a function or a method **once the module has run**. `A.b` is a
  method `b` that class `A` declares, or inherits from a class of the repository; `X` is a
  class or a function `X` of the module, else the method `X` of the one class that declares
  it (when several do: `X is a method of A and B in <path>: write the class too`). A name
  the module deletes, gives another value or imports over is not declared any more, and
  neither is a method a later statement of the module deletes or gives another value
  (`del A.b`, `A.b = None`); one a branch may still leave declared is. A branch under a
  test that is a literal (`if False:`) is read the way Python runs it.
- **Any other file** — another language, a build without `--repo`, a file Python cannot
  parse — is answered from the extractor's lists in `files[i]`: `A.b` → class `A` exists
  and `b` is in its methods; `X` → a class `X`, a function `X` or a method `X` of any
  class exists.

A miss does **not** drop the hop; it prints
`  unverified symbol [<symbol> not declared in <path>]: <raw hop>`. The hop still appears
on the map, so authors must fix it in the registry. A miss of the first kind is a proof
(`usecases.missing_symbol`, a `Reason` with the code `no_symbol` or `ambiguous_symbol`): the
map lists it (`ucs[].broken`, 7.4), an entry point that names it says so and leads nowhere
(`broken`, 6.1), and `--strict` fails on it (10.3, 10.4). A miss of the second kind is the
stderr line and nothing more. The symbols of frames (7.4) and of entry points are checked
the same way; for an entry point only the first kind is reported.

### 5.5 Reporting (stderr) and totals

Per use-case, printed only when the use-case has at least one dropped citation, one
unverified symbol or, in its `frames` block (§7.4), one hop that no frame cites:

```
UC <name>: <resolved>/<total> hops resolved
  dropped [<reason>]: <raw hop>
  unverified symbol [<symbol> not declared in <path>]: <raw hop>
UC <name>: <resolved>/<total> entry points resolved
  dropped [<reason>]: <raw entry point>
  unverified symbol [<symbol> not declared in <path>]: <raw entry point>
UC <name>: <resolved>/<total> frames resolved
  dropped [<reason>]: <raw frame citation>
  unverified symbol [<symbol> not declared in <path>]: <raw frame citation>
  hop without frame [no frame cites <path>[:<symbol>]]: <raw hop>
```

Then, only when something was dropped:

```
total: <resolved>/<total> hops resolved (<dropped> dropped in <n> use-cases)
total: <resolved>/<total> frames resolved (<dropped> dropped in <n> use-cases)
total: <resolved>/<total> entry points resolved (<dropped> dropped in <n> use-cases)
```

The `entry points` block comes from `prep_extra.py`, the other two from `prep_data.py`.

Dropped citations, and symbols proved missing, never change the exit code (0) unless
`--strict` is given (section 10), and then only those of a use-case that is not marked
`outdated` (4.2). A
dropped entry-point citation is kept in the registry as documentation only: it produces no
node. Whatever was dropped is also in the map, under its use-case (`ucs[].broken`, 7.4).

---

## 6. Entry points

An *entry point* is a place where execution enters the codebase: an HTTP route, a
command handler, an event consumer, a CLI command, a scheduled job. HTTP endpoints are
one kind among several; a project that prototypes use-cases before routes has entry
points and no `urls.py`. The v1 `endpoints` key no longer exists.

### 6.1 Shape in the embedded object

```
"entry_points": [ { "label": "POST /v1/books/{id}/borrow", "kind": "http", "i": 12,
                    "symbol": "BookViewSet", "route": "/v1/books",
                    "ucs": ["Member borrows a copy of a title"] } ]
```

| Key | Type | Meaning |
|---|---|---|
| `label` | string, non-empty | What the panel shows. A label a use-case author declared, when there is one; else the route a parser produced; else the use-case name. |
| `kind` | `"http"` \| `"command"` \| `"event"` \| `"cli"` \| `"cron"` \| `"other"` | Group in the panel. |
| `i` | integer, `0 <= i < nfiles` | File where execution enters. Everything the viewer does with an entry point starts from this index. |
| `symbol` | string \| null | Declaring symbol (view class, handler, function) when known. A method of a Python file cited without its class is written `Class.method`, as the call edges name it (6.2). |
| `route` | string \| null | The route a parser produced for this entry point — its own, or the one of the class it is a method of. `null` when no parser contributed. Kept next to `label` so turning a parser on never destroys a written label. |
| `ucs` | array of strings | Names of the use-cases this entry point belongs to (they declared it, or it is their first-hop fallback), in registry order, each at most once. `[]` when only parsers contributed. |
| `also` | array of strings, optional | The other routes the same symbol is mounted at. Absent when there is one. |
| `via` | string, optional | Set when `symbol` is inherited: where the behavior is really declared — `Class.method` of a file of the map, or the name of a framework class. |
| `vi` | integer, optional | File of `via`, when it is in the map. |
| `routes` | array of `[place, address, verbs]`, `[place, address, verbs, rx]` or `[place, address, verbs, "", under]`, optional | Every address a parser gave for this symbol: its place in the order the framework tries them, the address, and the HTTP methods it answers there (`[]` when not known). `rx` is there only when the address as it reads does not say exactly what it takes: the pattern of 6.5, or `""` when no pattern can say it. `under` comes after an empty `rx` when the address itself is not what the source shows: the pattern of the part that is known (6.5). The same address may come twice with two patterns. The search decides with it which entry answers an address (13.7). |
| `broken` | `"no_symbol"` \| `"ambiguous_symbol"`, optional | Set when a use-case cites `symbol` and the file is proved not to have it (5.4): the registry names that place, and nothing can be drawn from it. Such an entry never has `via`, `vi` or `runs`. An entry that cites a whole file (`symbol: null`) never has it. |
| `runs` | array of `[file, symbol]`, optional | Set when `symbol` is inherited: the methods of the project that serving it runs on the same object — its declaration and the hooks reached from it, each where it is declared. Its call tree starts there (13.4). |

### 6.2 Sources and merge (normative)

Three optional sources, merged **in this order**:

1. **Route parsers** listed in `config.entry_points.parsers`, in config order, each
   producing entries in file order (section 6.3).
2. **Declared entry points** of every use-case (`entry_points[]`, section 5.2), use-cases
   in registry order, citations in declaration order. Unresolved citations are dropped
   with a stderr report and never produce a node. One whose symbol is proved missing
   (5.4) is kept, with `broken`. Each declared entry carries the name of the use-case
   that declared it.
   In a Python file read from `--repo`, a cited method is named by the declaration the
   citation was checked against (5.4), so that its call tree starts at code: one cited by
   its name alone (`app.py:work`) gets its class (`Owner.work`), and one its class
   inherits (`app.py:Sub.hook`) keeps the class that was cited, the one of the object,
   and says where the method is declared in `via` and `vi`. The fallback below is named
   the same way.
3. **Fallback**: for every use-case with **zero resolvable declared entry points**
   (including use-cases with an empty `entry_points`), its **first resolved hop** becomes
   an entry point with `kind: "other"`, `label` = use-case `name`, `symbol` = the hop's
   symbol or `null` when empty. A use-case with no resolved hop contributes nothing.
   The fallback entry carries the use-case name too, and `broken` when the symbol of
   that hop is proved missing.

Merge rule: entries are grouped by the key `(i, symbol or "")`; every group becomes
**one** entry point that keeps what each source knows, instead of discarding all but the
first. With the source precedence **declared > parsers > fallback**:

| Field | Rule |
|---|---|
| `i`, `symbol` | the group key; identical in every member by construction |
| `label` | the label of the first member of the most precedent source present. A hand-written declaration wins over a generated route; a fallback label (the use-case name) never overrides either. |
| `kind` | the kind of the first member, in source precedence order, whose kind is not `"other"`; `"other"` when every member is `"other"`. An unprefixed declaration therefore does not demote a parser's `http`, while an explicit `command:` on the same symbol does. |
| `route` | the route a parser gave for the key (its `route`, else its label), or — when `symbol` is `Class.method` — the one it gave for `(i, "Class")`. `null` when no parser contributed. |
| `also` | every other route the parsers gave for the same key, in order. |
| `via`, `vi`, `runs` | those of the first member that has them; none when the entry is `broken`. |
| `broken` | that of the first member that has it. |
| `routes` | those of every parser member, in order. |
| `ucs` | the names of the use-cases that declared the entry point or contributed it as a fallback, in registry order, each name at most once. |

The merged entry keeps the list position of its first member (parsers, then declared,
then fallback); the position only decides ties the sort below cannot break.

Finally sort by `(KINDS.index(kind), route or label, label, symbol or "", i)`; the sort
is stable. Sorting on the route first keeps the entry points of one parsed route
together — the viewset the router mounted and each of its methods a use-case declared —
instead of scattering them by their labels.

Between `collect_from_usecases` and the merge, a declared or fallback entry carries its
use-case name in the internal key `uc` and the position of that use-case in the loaded
registry in the internal key `ucpos`. `ucs` is ordered on `ucpos`, not on the order the
merge meets the contributions: the merge walks the whole declared list before the whole
fallback list, so a use-case that comes first in the registry but contributes through
the fallback would otherwise be named after a later one that declared the entry point.
Neither key is ever emitted.

Consequences to document for users:

- Turning a route parser on never replaces a label a use-case author wrote: the parser's
  route is kept in `route` and the declared `label` stands. The same registry shows the
  same labels with and without a parser.
- Two use-cases whose first hop is the same file and symbol still share one fallback
  entry point, labelled with the first use-case's name — but both names appear in `ucs`.
- Two use-cases declaring the same `(i, symbol)` share one entry point labelled with the
  first declaration's label; both names appear in `ucs`.
- A class-level route from a parser and a method-level entry a use-case declared on the
  same class are different keys and stay two entries — deliberately, since they are two
  different places to enter. They share the same `route`, so the panel shows them
  together and says which route each belongs to.

The merge lives in `pipeline/entry_points/__init__.py: merge_entry_points(...)` and is
invoked by **`prep_extra.py`**, which is the only script that emits `entry_points`
(section 10.4). `prep_data.py` does not know about entry points. Both scripts read the
registry through the same `pipeline/usecases.py` loader, file finder and
`resolve_use_case`, so citations resolve identically; `prep_extra.py` resolves hops with reporting **silenced** (`prep_data.py`
already reported them) and reports only entry-point citations and parser drops.

### 6.3 Parser interface

Package `pipeline/entry_points/`:

```
pipeline/entry_points/__init__.py   PARSERS = {'django-drf': django_drf}; get_parser(name); merge_entry_points(...)
pipeline/entry_points/django_drf.py parse(files, class_file, options, index=None, repo_root=None) -> (entries, outside, drops)
pipeline/entry_points/portable.py   rewrite(pattern, whole=False): a Python pattern as text JavaScript reads alike (6.5)
```

- `get_parser(name)` returns the module or raises
  `SystemExit('--config: unknown entry-point parser "<name>"; available: django-drf')`
  (the list is `sorted(PARSERS)`; exit 1).
- `parse(files, class_file, options)`:
  - `files`: list of absolute paths to the source files to scan — the config entry's
    `files`, each joined with the target repo root (`prep_extra --repo`). A missing file
    is fatal (`--config: entry_points.parsers[n].files: file not found: <path>`).
  - `class_file`: `dict[str, str]` mapping each **top-level class name** found in the
    extraction to the (normalized, repo-relative) path that declares it; on duplicates
    the first file in extraction order wins.
  - `options`: the config entry minus `name` and `files`. A parser MUST ignore options
    it does not know and print `warning: parser <name>: unknown option "<key>"`.
  - returns `(entries, outside, drops)`, all of that run and of no other. `entries` is a
    list of `{"label": str, "kind": str, "path": str, "symbol": str|None}`
    where `path` is a value taken from `class_file` (so it always maps to an index).
    `prep_extra.py` turns `path` into `i`. A parser never sees or invents file indices.
    `kind` MUST be one of `KINDS` (6.1); `prep_extra.py` validates it and, for anything
    else, prints `warning: parser <name>: unknown kind "<k>", using "other"` and coerces
    it to `other` — the viewer renders only the six declared groups, so an unvalidated
    kind would silently drop the entry point from the panel.
  - five optional keys go through to 6.1: `route` (when the label says more than the
    route), `via`, `via_path` (a path, turned into `vi`), `runs` (`(path, symbol)`
    pairs, whose paths are turned into indices) and `routes`, whose places a parser counts
    from zero; `prep_extra.py` moves them after the places of the parsers before it.
  - `outside` lists the routes that code outside the extraction answers, in the form of
    `routes` and counted with them. They become `outside_routes` (section 8).
  - a parser reports what it could not map as
    `parser <name> (<file>): dropped [<reason>]: <what>` on stderr and continues; `drops`
    is how many it reported.

A module that sets `USES_INDEX = True` also receives `index` (the `PyIndex` of the
extraction, section 8.2) and `repo_root` as keyword arguments. One that does not is called
with the three arguments above.

Config entry for a parser (`config.entry_points.parsers[n]`):

| Key | Type | Default | Meaning |
|---|---|---|---|
| `name` | string | required | Registry name. Unknown → fatal, listing available parsers. |
| `files` | array of strings (paths relative to the target repo root) | `[]` | Files the parser scans. For `django-drf`, `[]` means the whole url configuration, found through `ROOT_URLCONF`; when there is none either, it warns and produces nothing. |
| `route_prefix` | string; `""` or starting with `/` | `""` | Where the routes of a listed file start when the project does not say (6.4). A trailing `/` is stripped. |
| `ignore_views` | array of strings | `[]` | A view whose class name contains any of these substrings is left off the map silently. It keeps its place in `outside_routes`. |
| other keys | any | — | Parser-specific; unknown ones warn. |

### 6.4 The `django-drf` parser

Reads the url configuration with `ast`. Nothing is imported or executed: the target
project does not need to be installed. The answer aimed at is the one Django's own resolver
would give. `tests/test_django_urls.py` holds it to a table of a fixture that has one of each
shape below, and `tests/test_truth_django.py` loads small projects in the installed Django
and REST framework and compares the answers, a 404 included.

**Where it starts.** Every settings module's `ROOT_URLCONF` is followed, which gives each
file its real mount. `files` then *filters*: only routes that pass through a listed file
are kept, and an empty `files` keeps them all. A listed file that no root reaches starts at
`route_prefix`. For a file the root does reach, `route_prefix` is ignored with a warning,
because the project already says where it is mounted.

**What it follows.** `path`, `re_path` and `url`; `include()` of a module, a list, a
`(patterns, app_name)` pair or a router, named directly or through a constant: one that is
imported, built from other constants with `+` or an f-string, or read from `settings` when
one settings module of the project gives it. The pair is a tuple, as Django has it: a list
is a list of patterns, whatever its length. Lists built with `+`, `+=`, `.append`,
`.extend` or a comprehension, changed with `.insert`, `.pop`, `.clear`, `.reverse`, `del` or
an assignment to an index or a slice, each with the meaning Python gives it (negative and
out-of-range indexes included), or made again from what they were
(`urlpatterns = format_suffix_patterns(urlpatterns)`). A list is one list under every name
it is given (`backup = urlpatterns`): a change through any of them counts, a change to a
copy (`urlpatterns + []`, `[*urlpatterns]`) does not, and a name that gets another list
later still means the first one where it was included before. F-strings and constants in a
route; `if` and `try` at module level; views that are classes, functions,
`X.as_view({"get": "list"})` or wrapped by a decorator call; converters registered with
`register_converter`. Routers under any variable name, imported from another file,
registered in a loop, nested (`Nested*Router`) or merged through `registry.extend`: the
registrations of the other router, with the routes the router that received them builds.
`path`, `include`, `action` and `api_view` are recognized by where they come from, so an
alias counts and a homonym does not. HTTP methods may be in a constant.

**Router classes.** A router gives the standard routes only when the `get_urls` that runs
is the REST framework's own, and the patterns of those routes only when the constructor
is: a `SimpleRouter` or a `DefaultRouter`, by whatever name the module imports it, or a
class of the project with no other base outside the project and no `__init__` of its own.
The routes of a router made any other way (a class of a library, a name the source does
not resolve) are emitted with an empty `rx`, at the address the source shows. One whose
class is a `Nested*Router` hangs them off its parent's registration, read from
`parent_router` and `parent_prefix`, by name or by position, and from `lookup`; a part the
call does not show reads `{}` in the address. A class of the project that defines
`get_urls` is read when
it builds one list in a straight line (literals, `+`, `+=`, `.append`, `.extend`, `.insert`,
a second name for the list, a helper function or method of the project):
`super().get_urls()` there is what the next
class in the method resolution order gives, at any depth and through mixins, and
`super(Class, self)` and `Parent.get_urls(self)` are followed the same way. A
`DefaultRouter` adds its index view and, to every route, the same route with a format
suffix; `include_root_view`, `include_format_suffixes`, `trailing_slash` and
`use_regex_path` are read. Any other `get_urls`, and one that ends in a class of a
library, is not guessed (see what is left out).

**In what order.** Routes come out as Django tries them; the extra actions of a viewset
come in the order of their names, which is how the framework lists them, inherited and
overridden ones included. One whose address an earlier pattern always takes never answers
and is not emitted: the same pattern, or `<pk>/` before `new/`. Only certain cases count: a
pattern under an `if` or a `try`, or under a prefix Django matches once
(`<path:p>/`, `(?:a|ab)`), takes nothing from the ones after it. A pattern that code outside
the extraction answers takes its addresses like any other, and one that also answers with
a format suffix is never left out for its address alone. When a change to a list puts a
pattern at a place the source does not give (`insert` at a computed index), stderr says
where, and the pattern is emitted with an empty `rx`: it hides nothing and nothing hides it.
So is a pattern under a prefix the source does not show: one given to `i18n_patterns` or
to a decorator, a route of a router that is not made by the REST framework's own
constructor (a nested one included), a viewset registered at a prefix or looked up by a
pattern that is not literal. Such a route says how its pattern begins (`under`, 6.5): the
prefix Django had matched where the source stopped showing it, which is the mount of the
list, of the `include` or of the router.

**What it emits**, all of `kind` `http`:

- one entry per mounted class, labelled with its route, `symbol` = the class;
- one per method it serves, labelled `VERB /route`, `symbol` = `Class.method`: the
  standard actions of a viewset, `@action` and its `.mapping`, `get`/`post`/… of a plain
  view, inherited ones included (`via`), limited by `http_method_names`. Verbs that reach
  the same method are joined: `PUT, PATCH /books/<pk>`. An `@action` needs a `detail` that
  is `True` or `False`, written there or in a constant: it decides the address;
- one per function view, with the verbs of `@api_view` when it has them.

A regular expression is shown as a route: `(?P<pk>[^/.]+)` becomes `<pk>`, `(?:en|pt)/`
becomes `(en|pt)/`, and what has no name keeps its text, `<[0-9]+>/`. What may be absent is
left out. A trailing slash is not always the project's. That address is for reading; what
the pattern really takes travels beside it as `rx` (6.5).

**What answers outside the project.** A pattern whose view no file of the extraction holds
— a view of the framework or of a package, the index of a `DefaultRouter`, a lambda, a view
named in `ignore_views` — is an item of `outside_routes` (section 8), in its place. A
subtree the parser cannot see into — an included package, `admin.site.urls`, `static(...)`,
anything it could not follow — is two items with an empty `rx`: its mount, and its mount
followed by `<path:rest>`. Their text is what is known of them; they say `under` only when
the mount itself hangs under a prefix the source does not show.

An inherited method also says what it `runs`: methods reached through `self` and `super()`,
looked up from the mounted class, so an override counts and the version it replaces does
not. Where each search starts, and what a nested function runs, is read as for the call
edges (8.2). Naming a method without calling it does not count. Where the way goes through the
framework, the parser holds a table of its classes and of what each of their methods calls
(`update` calls `get_object`, `get_serializer` and `perform_update`). The tests ask the
installed classes, without the table, what every method a handler can reach calls on its
object, and compare. It lists what may run, not what a given request does run, and it
starts at the handler: what the framework runs before it for every request (`dispatch`,
`initial`, the permission and throttle checks) is not listed.

**What it says it left out.** A view that is not in the extraction is dropped (6.3). A
route into an installed package (the admin, a schema view) is listed on stderr as *leading
outside the extraction* and is not a drop: no file of the map could show it, even when a
class of the project has the same name. Also listed, and not drops: patterns in a list
that nothing mounts, routes an earlier one always takes, changes to a list that leave a
place unknown, and routes whose HTTP methods the source does not say (they are on the map,
without a verb).

What is mounted and cannot be followed is a drop, named by its mount and its line, and
none of its routes is guessed: an `include` of a name made at run time or of what a function
computes, a member of a url list that is no pattern the parser reads, a list or a router
that holds itself, a router class that redefines how its routes are built (`routes`,
`get_routes`, a `get_urls` that is not a straight line or that calls into a class of a
library). Each keeps its place as a subtree the parser cannot see into. Two more are drops
that leave such a subtree at the first place they could hold. A statement that names a url
list and is none of the changes above (a function given the list, a loop over something
the source does not list, a `while`) may have changed it in any way: the subtree is in
front of the list, and the patterns the list had go out with an empty `rx`. When all it
does with the list is `.append`, `.extend` or `+=`, the subtree comes after those patterns
and they keep their place. An `@action` whose `detail` is computed has no route: the
subtree is under the prefix of its viewset, where the actions on the whole list come. No
source stops the build: should the parser itself fail on a member of a list, that member
alone is lost, as a drop whose reason starts with `the parser failed on it`. A condition on
a setting's value is not evaluated: every branch is read.

### 6.5 What an address takes: `rx`

An address such as `/obj/<pk>/` is for reading. Whether a typed address is one of its
addresses is a question for the pattern behind it, and a page has no Python to ask. So a
route carries, when its address alone would mislead, the source of a regular expression
that **Python's `re` and a JavaScript `RegExp` (with no flag, or with `u`) read alike**.

- It has no anchors and no leading slash: an address belongs to the route when the whole
  of it, after its first `/`, matches (`re.fullmatch(rx, address[1:])`,
  `new RegExp('^(?:' + rx + ')$').test(address.slice(1))`). Matching is case-sensitive.
- **Absent** (an item of three): the address says it all, read this way and no other: text
  stands for itself; `<name>` and `<str:name>` are one or more characters other than `/`;
  `<int:name>` is `[0-9]+`; `<slug:name>` is `[-a-zA-Z0-9_]+`; `<uuid:name>` is a lower-case
  UUID; `<path:name>` is one or more characters other than a line break.
- **`""`**: there is a pattern and it has no such form. The route may answer addresses
  its text does not show and refuse some that it shows; a reader takes it for a candidate
  and concludes nothing from it. The same holds for a route whose place is not known and
  for a subtree the parser cannot see into (6.4).
- **`""` followed by `under`** (an item of five): the address is not what the source shows
  either, so its text says nothing of what the route takes. `under` is a pattern of the
  same kind for the part that is known, matched at the start only: the route may answer any
  address that begins with it (`re.match(under, address[1:])`,
  `new RegExp('^(?:' + under + ')').test(address.slice(1))`), and no other. An empty `under`
  is any address.

`pipeline/entry_points/portable.py` writes it from the pattern as the parser of `re`
itself reads it, so an escape or a class means what Python means:

| In the pattern | In `rx` |
|---|---|
| `(?P<pk>...)`, `(...)` | `(?:...)`: a group is not needed to match |
| `\d`, `\s` | the decimal digits, the white space of Unicode's Basic Multilingual Plane, listed; `[0-9]` and the ASCII ones under `(?a)` |
| `.` | `[^\n]`; `[\s\S]` under `(?s)` |
| `$` at the end, `\Z` | the end, or the line break before it; the end |
| `(?x)` | the pattern without its layout |
| `\w`, `\b`, `(?i)`, `(?m)`, `(?L)`, a look-behind, a back-reference, a conditional, an atomic or possessive form, a character outside that plane, a converter whose pattern the source does not give or whose `to_python` may refuse what the pattern takes | none: `rx` is `""` |

What Django does around the pattern is part of it. `re_path` searches, so a pattern with
no `^` begins with `[\s\S]*?`, and a view's pattern with no `$` ends with `[\s\S]*`.
`path()` takes the whole address, converters included. A converter of the project counts
when its `regex` is a literal and its `to_python` only returns what it is given; any other
may raise `ValueError`, which sends Django on to the next route, and it is neither run nor
guessed. A prefix
is matched once before what hangs under it is tried, and never again in another way: one
that could match in two ways is written `(?=(prefix))\1(?:)`, the only use `rx` makes of a
capturing group and of a back-reference. A router's route has in `rx` what its address
leaves out: the end of its urls, `lookup_value_regex` or `lookup_value_converter`, and the
format suffix when there is one.

A character outside the Basic Multilingual Plane is one character to Python and may be two
to JavaScript: `rx` is exact for addresses that have none.

---

## 7. `data.json` — output of `prep_data.py`

```
{
  "meta":    { ... },                     section 7.1
  "files":   [ ... ],                     section 7.2
  "imports": [ [src, dst], ... ],         section 7.3
  "ucs":     [ ... ]                      section 7.4
}
```

Serialized with `json.dumps(ensure_ascii=False, separators=(',', ':'))`.

### 7.1 `meta`

| Key | Type | Source | Viewer use |
|---|---|---|---|
| `contract` | integer, always `2` | constant | none (reserved for tooling; the viewer MUST NOT fail on it) |
| `repo` | string | `config.repo` | header line; `localStorage` key |
| `commit` | string | `config.commit` | header line; `localStorage` key |
| `date` | string | `config.date` (or `data`) | header line |
| `lang` | `"en"` \| `"pt-BR"` | `config.lang` | selects `UI_STRINGS[lang]`; `<html lang>` |
| `categories` | array of category objects | `config.categories`, verbatim | legend, colors, muted toggle. Empty array ⇒ the viewer derives one gray category per distinct `files[].g` (same as a missing key) |
| `nfiles` | integer | `len(files)` | cross-check with `extra.json.nfiles` in `inject.py` |
| `nimports` | integer | `len(imports)` | informational |
| `nucs` | integer | `len(ucs)` | informational |

### 7.2 `files`

Array; index = file identity (1.1).

```
{ "p": "src/api/views.py", "n": 120, "g": "api",
  "c": [ ["BookViewSet", 10, 80, ["list", "create"]] ],
  "f": [ ["healthcheck", 84, 90] ] }
```

| Key | Type | Meaning |
|---|---|---|
| `p` | string | normalized path |
| `n` | integer | `totalLines` (0 when absent) |
| `g` | string | category id (3.3) |
| `c` | array of `[name, startLine, endLine, [method, ...]]` | classes |
| `f` | array of `[name, startLine, endLine]` | free functions |

The viewer derives from `files`: the Packages layout (cluster key = first two path
segments, `(root)` for files at the root), the search index, the Symbols scene.

### 7.3 `imports`

Array of `[source_index, target_index]`, deduplicated (each pair at most once), in
`importMap` order, no self-loops. With `--repo`, the imports of a Python file come from its
syntax tree instead (8.2): the ones inside functions count, and
`from package import Name` leads both to the package's `__init__` and to the file that
declares `Name`. The viewer derives out/in adjacency (detail panel,
Context edges aggregated per cluster with thickness `1 + log2(n)` and hidden below 2
imports, the entry-point lens = BFS of depth 2 over out-edges, the `impIn` centrality).

### 7.4 `ucs`

```
{ "name": "Librarian registers a new book", "actor": "Librarian", "goal": "…",
  "seam": false, "rules": ["ISBN must be unique"], "status": "inferred",
  "hops": [ { "i": 12, "s": "BookViewSet.create", "r": "validates the payload and dispatches" },
            { "i": 18, "s": "validate_isbn13", "r": "branch: ISBN-13, checksum over 12 digits", "k": "branch" } ],
  "sum": "5d1f0c2a9b7e4c36" }
```

| Key | Type | Source |
|---|---|---|
| `name` | string | registry `name` (alias `nome`) |
| `actor` | string | `actor` (`ator`), `""` default |
| `goal` | string | `goal` (`objetivo`), `""` default |
| `seam` | boolean | `bool(seam_crossing)` |
| `rules` | array of strings | `rules` (`regras_envolvidas`) |
| `status` | canonical status | `status` after alias mapping |
| `hops` | array of `{i, s, r}` plus optional `k` | resolved hops only, in registry order; `s` is `""` when the citation had no symbol |
| `sum` | string | a digest of what the registry says of this use-case (`usecases.told`): its name, status, actor, goal, rules, seam, and every hop, entry point and frame **as written**, in order, whether it resolves or not. `check.py --html` compares it (10.7) |
| `frames` | array, optional | the resolved call stack (below) |
| `broken` | array, optional | the citations that did not hold (below) |

`hops[].k` is derived from the role prefix of §5.1 and is one of `"branch"` or `"seam"`.
It is **omitted** when the role has no prefix, so a registry that uses none gains no
key. `r` is unaffected: it keeps the prefix verbatim, which is what
the detail panel shows an author fixing the registry file. Consumers that do not care
about fan-out can ignore `k` entirely.

Registry order is preserved. A use-case with zero resolved hops is still emitted (it
shows in the panel with `Hops (0)`). The viewer derives `ucByFile` (reverse index
file → use-cases, the same join as the overlay, so both directions agree by
construction) and the `ucCount` centrality.

#### `ucs[].broken` — the citations that did not hold

Present **only** when a citation of the use-case did not hold when the map was built. Each
item is one citation, as the registry writes it:

```
"broken": [ { "k": "hop", "c": "src/api/old_views.py:BookViewSet.create — validates", "why": "no_file" },
            { "k": "entry", "c": "http: POST /v1/books (src/api/views.py:BookView)", "why": "no_symbol" } ]
```

| Key | Type | Source |
|---|---|---|
| `k` | `hop` \| `entry` \| `frame` | which list of the use-case the citation is in |
| `c` | string | the citation as written: the hop, the entry point, or the `hop` of the frame |
| `why` | one of the codes below | why it did not hold |

| Code | When |
|---|---|
| `no_citation` | the text cites no file (5.3, step 2) |
| `leading_slash` | the path starts with `/` (5.3, step 3) |
| `no_file` | no file of the map is at that path |
| `ambiguous_file` | with `hop_path_prefixes`, the path is more than one file of the map (5.3) |
| `no_symbol` | the file is Python, was parsed from `--repo`, and does not declare the name once the module has run (5.4) |
| `ambiguous_symbol` | a bare name that is a method of several classes of that Python file (5.4) |

The codes are `BROKEN_CODES` of `pipeline/usecases.py`. Items come in the order hops, entry
points, frames, and within each in the order of the registry. A citation that did not
resolve is in `broken` and nowhere else. One
whose symbol is missing is still a hop, an entry point or a frame of the map: its file is
there to open. **Only what was proved is listed**: without `--repo`, in a file Python cannot
parse, or in any other language, an undeclared symbol is the stderr line of 5.4 and nothing
more. A frame dropped for its place in the stack (no `id`, a parent that is not there) is
not a citation that broke: it is listed only when its citation did not hold either.

A use-case marked `outdated` has its `broken` list like any other: that is where the
divergence it announces can be read. The list is derived from the code, like the `proof` of
a frame, so `check.py --html` does not compare it (10.7). The viewer shows it in the
use-case panel (13.5).

#### `ucs[].frames` — the resolved call stack

Present **only** when the registry entry declared `frames` (4.4) and at least one of
them resolved. A use-case without it is byte for byte what it was before frames
existed, and every consumer that ignores the key keeps working.

```
{ "id": "S3", "parent": "S1", "e": "call", "i": 12, "s": "CheckoutService.place",
  "r": "the central rule of the flow", "d": 1, "reg": "hop 2", "st": "inferred",
  "en": "", "sr": "", "proof": "import",
  "why": "the parent file imports the child file (extractor import graph)", "ok": true }
```

| Key | Type | Source |
|---|---|---|
| `id` | string | registry `id` |
| `parent` | string or `null` | registry `parent` (`""` becomes `null`) |
| `e` | edge kind (4.4) | registry `edge`; an unknown one is `other` plus a warning |
| `i` | integer | file index of the resolved citation |
| `s` | string | symbol of the citation, `""` when it had none |
| `r` | string | registry `role`, truncated at `ROLE_MAX_LEN` |
| `d` | integer | depth, derived: `0` for a root and for `worker`/`inbound`, else `parent.d + 1` |
| `reg` | string | registry `registry`, verbatim |
| `st` | canonical status | registry `status` (default: the use-case's), aliases mapped, then capped at the use-case status |
| `en` | string | registry `edge_note` |
| `sr` | string | registry `status_reason` |
| `proof` | `entry` \| `same_file` \| `import` \| `unprovable` \| `fail` | derived (below) |
| `why` | string | the sentence behind `proof`, shown on hover |
| `ok` | boolean | `proof != "fail"`, for a consumer that only wants a flag |

Those fourteen keys are the whole record, in that order. There is no evidence field and
no symbol-verification flag: an undeclared frame symbol is reported on stderr exactly
like an undeclared hop symbol (§5.4), not stored.

**The five proof states**, evaluated in this order against the import graph of §7.3:

| `proof` | When |
|---|---|
| `entry` | the frame has no parent |
| `same_file` | parent and child are the same file |
| `import` | `[parent.i, child.i]` is an edge of `imports` |
| `unprovable` | none of the above and `e` is `inbound` or `other`: a call from outside the code, or a boundary the author had to name in `edge_note`, is not something the import graph can speak about |
| `fail` | none of the above: a `call`, `queue` or `on_commit` edge whose parent file does not import the child file, or a `worker` frame that is neither in its publisher's file nor in a file the publisher imports |

`fail` is the only red state, and it is a real finding: the edge exists in the story but
not in the structure — a dynamic dispatch, an import inside a function body, a package
re-export, a task picked up by name, or a frame that is simply wrong. Publishing to a
queue and arming a commit hook are held to the same standard as a plain call because
both name the task class in the publisher's code; only `inbound` and `other` cross a
boundary no oracle in this pipeline can see.

**The invariant: every hop is a frame; not every frame is a hop.** A hop matches a frame
when both cite the same file index and the same symbol. The hop may be the coarser of
the two — a story names the class, a stack names the method: a hop citing `A` matches a
frame citing `A.b`, and a hop whose citation had no symbol matches any frame of that
file. The converse does not hold: a hop citing `A.b` is not matched by a frame citing
only `A`. A hop no frame cites is reported on stderr
(§5.5 shape, §11 line kinds) and, under `--strict`, exits 3 like a dropped citation. The
converse is not checked: a frame the flat registry never mentioned is the point of the
feature. The check applies only to use-cases that carry `frames`.

**A frame status never rises above its use-case's.** `STATUSES` runs from the strongest
claim to the weakest, and the emitted `st` is whichever of the two sits later in it. A
frame with no status inherits the use-case's. This makes the flat registry the ceiling
of everything derived from it: no regeneration can promote a use-case by promoting its
parts.

**What is dropped.** A frame whose citation does not resolve is dropped with the reason
of §5.3, like a hop. A frame whose `parent` is not among the kept frames is dropped too,
cascading through its subtree, with the reason `parent "<id>" not in frames` — a frame
detached from its stack would otherwise be silently redrawn as a root. A frame whose
parent chain never reaches a root — a parent cycle, or a frame that names itself — is
dropped with the reason `parent chain of "<id>" never reaches a root`: such a stack has
no top to draw from, and `d` is undefined for it. An item of `frames` that is not an
object is dropped (`frame must be an object`), and so is a frame without an `id`
(`frame without an "id"`); a repeated `id` keeps the first and warns. Every drop counts
toward `--strict`. `worker` and `inbound` restart the depth at 0 but are still frames of
their parent's stack: they need a parent chain that reaches a root like any other.

**Frames do not feed the reverse index.** `ucByFile` — and with it *Use-cases passing
here* and the use-case count of the Stars ranking (13.6) — is joined on `hops[].i` alone.
Hops are what an author chose to tell; frames are derived from the code, and counting
them would turn a curated signal into a measure of how deep a call stack happens to be. A
file that appears only as a frame is therefore reachable from the stack view and from the
detail panel's frame list, but clicking it on the map does not list the use-case under
*Use-cases passing here*. The file panel's link back to the active use-case (13.5) is
what keeps that click from being a dead end.

---

## 8. `extra.json` — output of `prep_extra.py` — and injection

```
{ "nfiles": 240,
  "entry_points": [ { "label": "POST /v1/books/{id}/borrow", "kind": "http", "i": 12,
                      "symbol": "BookViewSet", "route": "/v1/books",
                      "ucs": ["Member borrows a copy of a title"] } ],
  "calls": { "12": { "n": [ ["BookViewSet.create", "validate", 31] ],
                     "x": [ ["BookViewSet.create", 40, "RegisterBookHandler.handle", 33],
                            ["BookViewSet.create", 52, "ReindexTask", 35, {"k": "ref"}] ] } } }
```

| Key | Type | Meaning |
|---|---|---|
| `nfiles` | integer | number of extracted files, for the index cross-check |
| `entry_points` | array (section 6.1) | merged, deduplicated, sorted |
| `calls` | object keyed by file index **as a string** | only files with at least one edge appear |
| `calls[i].n` | array of `[caller, callee, line]` or `[caller, callee, line, extra]` | internal edges: callee is a class, method or function of the same file |
| `calls[i].x` | array of `[caller, target_index, symbol, line]` or the same plus `extra` | cross-file edges: `symbol` is declared in `files[target_index]` |
| `outside_routes` | array of `routes` items (6.1), optional | addresses that code outside the extraction answers (6.4). They take addresses in the same order as the `routes` of the entry points, by `place`, and lead to no file. Absent when there is none. |

`extra`, present only when it says something: `k: "ref"` marks a symbol that is named and
not called there (a class passed as an argument, listed in an attribute), or an inherited
`__init__` that may not run (8.2); `via` lists what
was called through it when the edge leads to a class (`delay` on a task class whose base is
a library's), to a function (`delay` on a task function) or to an inherited method;
`self` says that every call behind the edge is made
on the object the caller itself runs on, so the class of that object decides which method
runs: `true` through `self` or `cls`, `"super"` when one of them goes through `super()` or a
base class that is named and given `self`; `on` lists the classes of the object for which
the call leads there, each as `[file index, "Class"]`: two classes of the same name in two
files are two classes. On an edge with `self` they are classes of the caller's own object,
listed when other classes make the call lead somewhere else, or out of the map. On any other edge they are the
classes of the object the method was called on, listed when one of them is not the class
that declares it. `k` and `via` together say that what ran was the attribute and not the
symbol: `target.__name__.upper()` names `target` and runs `str.upper`, `tool.run()`
on a `tool: Tool` whose subclasses have a `run` of their own names `Tool`, and `Sub.make()`
with `make` declared in `Base` names `Sub` and runs `Base.make` (8.2).

Who resolves the edges depends on the file. **A Python file, when `--repo` is given**, is
read by `pyindex.py` (8.2). **Every other file** goes through the name matching that
follows.

Name matching (unchanged from v1): the callee expression is split into identifiers;
`self.x` uses `x`; the first identifier is looked up in the same file, then up to the
first three identifiers are looked up in the exports of imported files; names in the
builtin skip list (`len`, `dict`, `print`, `Exception`, ...) never become edges; one edge
per `(caller, root identifier)` per file.

**The name matching is tuned for Python.** Two of its constants are Python-specific and
are not configurable in contract v2: `prep_extra.SKIP` lists Python builtins and common
Python exceptions, and the only receiver stripped from a call expression is `self`. The
extractor parses many more languages, and for those the call edges are noisier (a
language's own builtins are not skipped) or thinner (`this.method()` resolves on
`this`, not on `method`). Files, imports, symbols and use-case hops are language-neutral;
only `calls` carries this bias. Making the skip list and the receiver aliases
(`self`, `this`, ...) config keys is a candidate for a later contract version.

The viewer derives from `calls`: the Symbols scene edges, the call tree of the Flow
scene (13.4), *Calls* and *Called by* (13.7) and the `callIn` centrality.

`inject.py` merges:

- `data.entry_points = extra.get('entry_points', [])` and `data.calls = extra.get('calls', {})`;
- without `--extra`, both keys are still written as `[]` / `{}` so the embedded object
  always has all six keys;
- `data.outside_routes = extra.outside_routes` when `extra.json` has the key, and no key
  otherwise;
- if `extra.nfiles` is present and `!= data.meta.nfiles` → fatal:
  `--extra: nfiles=<a> does not match --data meta.nfiles=<b> (different extractions?)`.

The payload is serialized with `ensure_ascii=False`, then every `<` is replaced by
`\u003c` so the JSON can neither close the `<script>` tag hosting it nor open a comment
inside it, and the placeholder
`__MATRYOSHKER_DATA__` is replaced by it. A template without the placeholder is fatal.

### 8.1 The embedded object (what the viewer reads)

```
DATA = { meta, files, imports, ucs, entry_points, calls }
```

The viewer reads it as `JSON.parse(document.getElementById('data').textContent)` and
MUST tolerate `entry_points` and `calls` being absent (default `[]` / `{}`) and
`meta.categories` being absent or empty. A seventh key, `outside_routes` (section 8), is
there only when a parser found some.

### 8.2 `pyindex.py` and the viewer's graph core

`PyIndex(repo_root, paths)` parses every Python file of the extraction with the standard
library's `ast` and answers four questions: which files a file imports, what it declares,
what it calls, and which class an inherited method belongs to. It never imports or runs the
target. It also adds declarations the extractor does not see (a class under `if`, `try` or
`with` at module level) to the symbols of the file.

- A name is followed through local variables, imports at any depth, aliases, `__init__`
  re-exports, `import *`, `self`, `cls`, `super()`, annotations and constructor calls. An
  inherited method leads to the class that declares it, in Python's own resolution order;
  an attribute that hides it (`go = None`) ends the search. A class has what its module
  leaves it: a method a later statement deletes or gives another value (`del A.go`,
  `A.go = None`) is not one of the class any more, for an edge, for `runs` (6.4) and for
  a citation (5.4) alike. What the module runs while it is imported (its own statements,
  the bodies of its classes, decorators and defaults) may read the attribute before that
  statement: a read that found something else behind the name than the module leaves
  makes no edge, and is reported with the names that have several meanings.
- What a name means is what was last bound to it where it is read, not anywhere in the file:
  order, branches, loops, parameters and the scopes of functions, classes, lambdas and
  comprehensions count. `tests/test_truth_python.py` runs each case and compares.
- **Code that may not run binds nothing for sure.** What `:=` binds in a later operand of
  `and` / `or`, on one side of a conditional expression, in the third term of `a < b < c`,
  inside a comprehension past its first iterable, in an `assert` (left out by `python -O`)
  or in the guard of a `case` is one possible value of the name next to the one it had. A
  `while` loop ends on its test, and a guard that fails hands what it bound to the next
  `case`. A `finally` runs on every way out of its `try`, an exception or a `return` from
  anywhere in it as much as its end: a name the statement binds may hold there what it
  held before and anything it was given inside. Where the test of an `if`, a `while` or a conditional expression held, every
  operand of its `and` ran; where it failed, every operand of its `or` did. A name given
  `a if test else b` or `a or b` may be either.
- **The object wins over the annotation.** `obj: Base = Child()` is a `Child`, for a local
  name, `self.part: Base = Child()`, a class attribute and the default of a dataclass
  field alike; a constructor argument that replaces that default is not seen. The
  annotation speaks when the value is not an object made in sight: a parameter, the result
  of a call into a library, a function known by its `->` only; or a factory, a class that
  may make an object of another one (`book: Book = BookFactory()`) and is not a `Book`.
- **An annotation does not choose among implementations.** An object known as `Base` by
  its annotation may be of any subclass. With one implementation in the project the call
  has its edge, to the class that declares the method. When a subclass gives the name a
  meaning of its own, no method gets an edge: the call leaves a mention of the annotated
  class (`k: "ref"`, `via: ["run"]`), and the place and the candidates are reported.
  Unlike `super()`, where the class of the object the tree is about settles it, nothing on
  the map says which object arrives there, so one edge per candidate would draw calls that
  do not happen. The same holds for an attribute a subclass sets again.
- A call through `self`, `cls` or `super()` depends on the class of the object. With several
  possible targets there is one edge for each, with the classes it holds for (`on`): for
  `self.go()`, the `go` the class itself finds and the one of every class that inherits the
  code and finds another. A class with no `go` of its own (a mixin) still gets the edges of
  the classes that use it. All of them carry `self` (section 8). A property is not a target.
- **Where the search starts is read in one place**, for these edges and for `runs` (6.4).
  `self.go()` starts at the class of the object, `super().go()` past the class the code is
  in, `super(Class, self).go()` past `Class`, all three in the resolution order of the
  object; `Base.go(self)`, with `Base` one of the bases, is the `go` of `Base` whatever the
  object. A `super(...)` whose class the source does not give (`super(type(self), self)`)
  makes no edge, and is reported with the names that have several meanings. All of this is
  for Python's own `super`: where the method, a function around it or the module gave the
  name a value (`super = Other`, a parameter), a call of it is a call of that value. That
  includes `super = builtins.super`: `super().go()` then draws no call, where
  `from builtins import super` does.
- A method called on another object says the class of that object when it is not the one
  that declares the method (`Sub().list()` with `list` declared in `Base`:
  `on: [[2, "Sub"]]`, `Sub` being declared in `files[2]`). The class it was called on gets
  a mention (`k: "ref"`, `via: ["list"]`): it is named there, and calling one of its
  methods makes no object. The edge is a call only when the same caller calls the class too.
- **A method the object may hold another value for is a mention.** `self.go = other` in a
  method of its classes hides their `go` on the object once that has run, and whether it
  has where `obj.go()` is read is not in the source: the method is named (`k: "ref"`), not
  said to run, and the place is reported with the method and each value assigned, by its
  declaration (`tools.py:other`) or, when it has none (a parameter, `None`,
  `wrap(self.go)`), as it is written. A `self.go()` is read for every class that inherits
  the code: its edge holds for the classes that assign nothing (`on`), and is a mention
  when there is none. `cls.go()`, `super().go()` and `Base.go(self)` look the method up
  on a class, whatever the object holds, and stay calls. A property with a setter takes
  the assignment itself and is read as without it. Not seen: an assignment from outside
  the class (`obj.go = other`), through `setattr`, in a tuple
  (`self.go, self.n = other, 1`) or on a first parameter that is not named `self`. A
  nested function that reads the `self` of the method assigns to this object. One with a
  `self` parameter of its own is taken to assign to another object: handed the method's
  own (`patch(self)`, `def patch(self=self)`), its assignment is not seen either, and the
  method stays a call.
- **An edge to a class without `k` says that the class is called**, which runs its
  constructor. The one the class declares is read off that edge (13.4). One it inherits
  from a class of the map (`__new__`, `__init__`) is found as any inherited method is and
  has an edge of its own: `Sub()` with `__init__` declared in `Base` has an edge to `Sub`
  and one to `Base.__init__` with `on: [[2, "Sub"]]`. When the class has a `__new__` of
  the map, its own or an inherited one, that edge to `Base.__init__` is a mention
  (`k: "ref"`): `__new__` may return an object of another class, and Python then runs no
  `__init__`.
- A caller is `Class.method`, a function, the class (for code in its body) or `<module>`.
  A nested function or a lambda belongs to the one that contains it, **and declaring it
  does not run it**. Its decorators and defaults run where it is declared. Its body counts
  as run when its host calls it (`inner()`, by any name it was given, or where it is
  written), runs it through an attribute as for any function (`inner.delay()`), or gives it
  to Python's own `sorted`, `min`, `max`, `map` or `filter`, or to Django's
  `transaction.on_commit`, which calls it when the transaction is saved. One that is only
  returned, kept or handed to anything else (a wrapper a decorator returns, a callback for
  a function of the project) leaves mentions (`k: "ref"`) of what it would call: who runs
  it, and whether, is not in the host. A comprehension or a generator expression is read as part of its host.
- One edge per `(caller, target)`; `isinstance` and its like are not uses. An edge reached
  both on the caller's own object and on another one says neither `self` nor `on`.
- **A call on an attribute is a call of the attribute.** `target.__name__.upper()` leaves a
  mention of `target` (`k: "ref"`) with `via: ["__name__.upper"]`: it is listed under
  *Calls* and *Called by* as a mention, drawn dashed and not followed (13.4). The function
  itself counts as run through `__call__`, `__wrapped__` and `__func__`, and, when it has a
  decorator, through what a task queue adds to it: `delay`, `apply_async`, `apply`, `s`,
  `si`, `signature`, `subtask`, `map`, `starmap`, `chunks`, `run`, `send`,
  `send_with_options`, `enqueue`, `aenqueue`, `defer`, `defer_async`, `schedule`,
  `call_local`, `kiq`, `remote`, `spawn`, `submit`. Those keep a plain edge with `via`, so
  a dispatched task stays in the call tree. A class stays called through anything but
  Python's data about it (`__name__`, `__doc__`, `__dict__`, ...).
- **A name that cannot be followed makes no edge.** An untyped parameter, a value taken
  from a dictionary, `getattr` with a computed name: the map shows nothing rather than a
  guess, so a missing edge is not proof that nothing is called. A name or an expression
  that may mean two declarations (an import in each branch of an `if`, a choice between two
  functions, a method two classes implement) has no edge either. Nor has one inherited
  method read on an object of either of two classes (`Left().go if flag else Right().go`):
  what `go` calls on its own object depends on the class, so the method is a mention
  (`k: "ref"`) with both classes in `on`. Those, and names that go
  through too many modules, are counted on stderr by `prep_extra.py`, each with its place
  and its candidates, a method by the class it was read on. The map itself does not show
  them yet.
- A file that does not parse (Python 2, a template) is reported once and falls back to the
  name matching.

**Where an absolute import leads.** `import a.b` is looked up along the folders Python
would have on its path, in this order, and the first that holds `a` as a file or as a
package with `__init__.py` answers for the whole name:

1. the folder the program is started in. That is one of the folders that hold the
   importer: its own (or the one above its outermost package), each folder above that
   holds Python of its own, up to the repository root, and, for a file with
   `if __name__ == "__main__":` inside a package, the folder of the file;
2. the folders of `python_roots` (3.1), in order;
3. what packaging metadata installs, wherever the importer is, when exactly one such
   folder answers: the folders named by setuptools (`package-dir`, `packages.find.where`
   in `pyproject.toml`, `setup.cfg` or `setup.py`), Poetry (`packages`, `from`) or Hatch
   (`packages`, `sources`); with none of those keys, `src/` beside the project file when
   there is one, else the folder of the project file. A `pyproject.toml` counts when it
   has `[project]`, `[build-system]` or a table of one of those tools;
4. bare folders (no `__init__.py`) of that name in the folders of steps 1 and 2, after
   every regular package. They answer together: the next name of the import is looked for
   in each of them, in the same order and by the same rule, so a file or a package with
   `__init__.py` in a later one goes ahead of a bare folder in an earlier one.

**Which folder the program is started in is not in the source**, so each candidate of
step 1 is tried by itself, and the answers must be the same file. `service.py` at the root
and another beside the importer are two answers: started at the root Python finds the
first, started in the folder of the importer the second. Two cases are settled. A file
pytest runs (`test_*.py`, `*_test.py`, `conftest.py`) is started in its nearest candidate,
and only such a file has pytest's `pythonpath` (`pytest.ini`, `tox.ini`, `setup.cfg`,
`pyproject.toml`, for the files under the folder of the file that sets it) after
`python_roots`: what the tests alone can import is not a target of the application. And a
file under a folder of `python_roots` is started in the nearest such folder, so listing
`"."` says that the program is started at the root.

A name of the standard library (`sys.stdlib_module_names` of the Python that builds the
map) is Python's own: only a file or a package of steps 1 and 2 takes it, as it would by
standing ahead of the library on the path, and nothing takes the modules Python has
loaded before it looks at a project (`sys`, `os`, `io`, `time`, ...). **An import whose
target depends on where the program is started, and a file of the right name in a folder
that none of this puts on the path, make no edge**: `prep_data.py` says on stderr which
imports those are, with the files each may mean and the folders to list in `python_roots`
(`imports: N imports name a module the repository has in a folder that may not be on the
import path of the file, ...`). `tests/test_truth_python.py` starts a fresh Python on each
layout and compares.

In the viewer, the block between the sentinels `graph core` in `viewer/template.html`
turns `calls` into both directions of every edge, builds the call trees and ranks the
search. It is a set of pure functions with no DOM, run by `tests/test_viewer_graph.py`
under bare `node`. *Calls* of one symbol and *Called by* of another are read off the same
edge, so they cannot disagree.

---

## 9. Module layout of `pipeline/` after the change

```
pipeline/
  __init__.py          empty; makes `python -m pipeline.<script>` work
  _common.py           read_json / read_text / write_text / norm_path / warn / warn_python_version / kb
  config.py            load_config(path) -> dict with defaults applied, aliases resolved, deprecations warned
  usecases.py          load_usecases(path) -> list; CITATION & co.; make_file_finder; parse_hop; parse_entry_point;
                       resolve_use_case(uc, find_file, missing) -> [Resolved(kind, raw, file, symbol, why,
                       code, parsed)] (5.4);
                       missing_symbol(index, path, symbol); told(uc) -> the digest of 7.4
  pyindex.py           PyIndex(repo_root, paths): imports, declarations, inheritance, calls (8.2)
  pyflow.py            Flow(tree): the bindings each name of one file may have where it is read (8.2)
  pyroots.py           the folders an import may start from: the layout, packaging metadata, pytest (8.2)
  pyframeworks.py      what a framework adds about who runs a function: task queues, `on_commit` (8.2)
  gitignore.py         ignore_filter(repo, exclude): what the extractor leaves out, for check.py (10.7)
  entry_points/
    __init__.py        PARSERS, get_parser(name), merge_entry_points(parsed, declared, fallback) -> list
    django_drf.py      parse(files, class_file, options)
    portable.py        rewrite(pattern): a Python pattern as text JavaScript reads alike (6.5)
  prep_data.py         CLI (section 10.3)
  prep_extra.py        CLI (section 10.4)
  inject.py            CLI (section 10.5)
  build.py             CLI orchestrator (section 10.6)
  check.py             CLI (section 10.7)
  suggest_config.py    CLI (section 10.2)
```

Rules for the modules:

- every script keeps the `try: from _common import ... except ImportError: from pipeline._common import ...`
  pattern so that both `python pipeline/x.py` and `python -m pipeline.x` work;
- `config.py` and `usecases.py` have no CLI; they raise `SystemExit('<flag>: <message>')`
  with the flag name they were given (`--config`, `--ucs`) so messages point at the
  right argument;
- all text is English: identifiers, docstrings, comments, messages.

`load_config` returns a dict with **every** key of 3.1 present (defaults applied,
`date` resolved, `urls_files` folded into `entry_points`), so callers never call
`.get` with a default again. `load_usecases` returns use-cases with canonical keys and
canonical status, extra keys preserved.

---

## 10. CLI reference

Common to every Python script: `argparse`; `-h/--help`; a stderr warning (never a
failure) when the interpreter is older than 3.10; fatal errors are printed as
`<flag>: <message>` (exit 1); bad command-line syntax exits 2 (argparse); one summary
line on stdout on success. Scripts never modify their inputs.

### 10.1 `extractor/extract.mjs` (Node 22+, unchanged)

```
node extractor/extract.mjs <repoRoot> --out <dir> [--exclude "p1,p2"] [--lang <language>]
```

`--exclude`: comma-separated gitignore-style patterns. `--lang`: keep only files of one
extractor language id (`python`, `typescript`, ...); omit for all. Exit 1 on any failed
step, with `extract.mjs failed: <reason>`. Requires `npm ci --ignore-scripts` once in
`extractor/`.

### 10.2 `pipeline/suggest_config.py`

```
python pipeline/suggest_config.py --scan <scan-output.json> --repo <name> [--out <config.json>]
```

Emits a **draft** v2 config: keys in this order — `repo`, `commit` (`"ADJUST"`),
`date` (`""`), `lang` (`"en"`), `categories`, `rules`, `fallback_category` (`"other"`),
`test_path_marker`, `test_category` (`"tests"`), `hop_path_prefixes` (the detected
monolith directories with a trailing `/`, sorted; else `[]`). It emits neither
`entry_points` nor `urls_files`. Without `--out` the JSON goes to stdout; with it,
stdout gets `categories=N rules=N dirs=N -> <out> (NKB)`. The `dir | files | language`
table and the "draft generated" notice go to stderr.

### 10.3 `pipeline/prep_data.py`

```
python pipeline/prep_data.py --es <es-output.json> --imports <im-output.json> \
    --config <config.json> [--ucs <usecases.json>] [--repo <target repo root>] --out <data.json> [--strict]
```

| Flag | Required | Meaning |
|---|---|---|
| `--es` | yes | extract-structure output |
| `--imports` | yes | import-map output |
| `--config` | yes | repo config (section 3) |
| `--ucs` | no | use-case registry; without it `ucs = []` |
| `--repo` | no | target repo root; its Python files are read again for their imports and declarations (8.2). `build.py` always passes it |
| `--out` | yes | `data.json` to write (parent directory must exist) |
| `--strict` | no | exit 3 if any hop or frame was dropped, the symbol of one is proved missing (5.4), or any hop has no frame, in a use-case that is not marked `outdated` |

stdout: `files=N imports=N ucs=N hops=N [frames=N ]-> <out> (NKB)` where `hops` counts
resolved hops only and `frames`, present only when a registry declared frames (4.4),
counts resolved frames only. stderr: section 5.5.

### 10.4 `pipeline/prep_extra.py`

```
python pipeline/prep_extra.py --es <es-output.json> --imports <im-output.json> --out <extra.json> \
    [--config <config.json>] [--ucs <usecases.json>] [--repo <target repo root>] [--strict]
```

| Flag | Required | Meaning |
|---|---|---|
| `--es`, `--imports`, `--out` | yes | as above; `--out` is `extra.json` |
| `--config` | no | provides `entry_points.parsers`, `hop_path_prefixes` and `python_roots`; without it no parser runs and no prefixes are tried |
| `--ucs` | no | registry for sources 2 and 3; without it only parsers contribute |
| `--repo` | when any parser declares `files` | target repo root the parser files are joined with, and whose Python files are read again to resolve calls (8.2); fatal `--repo: required because entry_points.parsers declares files` otherwise |
| `--strict` | no | exit 3 if any parser route was dropped, or if an entry-point citation was dropped or names a symbol that is proved missing (5.4) in a use-case that is not marked `outdated` |

The v1 flag `--urls` is removed (argparse rejects it); use `entry_points.parsers`.

stdout: `entry_points=N calls: internal=N cross=N -> <out> (NKB)`.
stderr: section 5.5 for entry points, parser drops (6.3), and — whenever `N > 0` —
one breakdown line `entry points: <a> from parsers, <b> declared, <c> fallback, <d> duplicates merged`.

### 10.5 `pipeline/inject.py`

```
python pipeline/inject.py --template viewer/template.html --data <data.json> [--extra <extra.json>] --out <matryoshker.html>
```

stdout: `<out>: NKB`. Fatal: missing placeholder; `nfiles` mismatch (section 8).

### 10.6 `pipeline/build.py`

```
python pipeline/build.py --repo <target repo path> --config config/x.json \
    [--ucs data/x/usecases.json] [--out matryoshker.html] [--extract-out out] \
    [--lang <extractor language>] [--exclude "p1,p2"] [--template viewer/template.html] \
    [--node node] [--skip-extract] [--strict]
```

| Flag | Default | Meaning |
|---|---|---|
| `--repo` | required | target repository root (read-only) |
| `--config` | required | repo config |
| `--ucs` | none | use-case registry |
| `--out` | `matryoshker.html` | final HTML |
| `--extract-out` | `out` | directory for `scan/im/es-output.json`, `data.json` and `extra.json` (created if missing) |
| `--lang` | none | passed to `extract.mjs --lang` (source language filter — **not** the UI language, which is `config.lang`) |
| `--exclude` | none | passed to `extract.mjs --exclude` verbatim |
| `--template` | `<matryoshker root>/viewer/template.html` | viewer template |
| `--node` | `node` | Node executable |
| `--skip-extract` | off | reuse `<extract-out>/es-output.json` and `im-output.json` (fatal if missing) |
| `--strict` | off | forwarded to `prep_data` and `prep_extra` |

`<matryoshker root>` is the parent directory of `pipeline/`, resolved from
`build.py`'s own location, so the command works from any current directory.

Steps, as subprocesses (`sys.executable` for the Python ones), each announced on
stderr as `build.py: step k/4 <name>` with the child's stdout and stderr passed
through unchanged (so the same counters appear):

1. `node <root>/extractor/extract.mjs <repo> --out <extract-out> [--exclude ..] [--lang ..]`
2. `prep_data.py --es .. --imports .. --config .. [--ucs ..] --out <extract-out>/data.json`
3. `prep_extra.py --es .. --imports .. --config .. [--ucs ..] --repo <repo> --out <extract-out>/extra.json`
4. `inject.py --template .. --data .. --extra .. --out <out>`

Before step 1: `--repo` must be an existing directory; `<root>/extractor/node_modules`
must exist (else `build.py: extractor dependencies missing; run "npm ci --ignore-scripts" in extractor/`);
the Node executable must be found (else `build.py: node executable not found: <node>`).
A failing step stops the build with `build.py: step k/4 <name> failed (exit <code>)` and
**build.py exits with that same non-zero code**; its own failures exit 1. Nothing is
written to `--out` unless all four steps succeed.

### 10.7 `pipeline/check.py` — the freshness gate

```
python pipeline/check.py [--repo .] [--ucs docs/matryoshker/usecases.json] [--config <config.json>] \
    [--exclude "p1,p2"] [--lock <usecases.lock.json>] [--require-lock] [--html <map.html>] [--seal]
```

Answers whether a registry still describes the code. Needs Python and git: no Node, no
extraction, no network. The same commit always gives the same answer.

| Flag | Default | Meaning |
|---|---|---|
| `--repo` | `.` | repository root. Its files are the ones git tracks (staged ones included), or, when it is not a git repository, every file outside the folders the extractor never enters there (`node_modules`, `.git`, `.svn`, `.hg`, `__pycache__`). A symbolic link is not one of them, nor is anything behind one. Git gives the names and the work tree the content, so a file added with `git add -N`, or staged in part, is answered here as the work tree has it, and only a check on a clone of the commit sees what the commit carries |
| `--ucs` | `<repo>/docs/matryoshker/usecases.json` | registry |
| `--config` | `config.json` beside `--ucs`, when it exists | for `hop_path_prefixes` and `python_roots` |
| `--exclude` | none | the gitignore patterns the map is built without: a citation into them is not found. The extractor's own list and the `.understandignore` files of the commit are applied too (below) |
| `--lock` | `usecases.lock.json` beside `--ucs`, when it exists | fingerprints of verified code |
| `--require-lock` | off | fail when there is no lock file, so that deleting it is not a way out |
| `--html` | none | a built map to compare with the registry |
| `--seal` | off | write the fingerprints and exit. A lock path that is the registry, the config or the map of `--html`, under any name, is refused (exit code 1) |

1. **Citations.** Every hop, entry point and frame must name a file that exists (5.3) and,
   when it names a symbol, one that file has. A line reference must be inside the file. The
   status does not matter, neither the use-case's nor a frame's, with one exception: a
   use-case that is `outdated` as a whole is not checked, and the summary counts those.
   - **Python**: the name must still mean a class, a function or a method once its module
     has run (5.4). `del run`, `run = None`, an import of the same name or any other
     statement that gives the name another value takes the declaration away;
     `run = cache(run)`, a decorator such as `@run.setter` and a branch that may or may not
     run keep it. A branch whose test is a literal (`if False:`) is not one of those: it
     is read the way Python runs it. A method the class deletes is the one it inherits; one
     it replaces with another value is gone. The same holds for a statement of the module
     that comes after the class: `del A.run` leaves what `A` inherits, `A.run = None` leaves
     nothing. What is done through `delattr`, `setattr` or another name for the class is
     not followed. A bare name that is a method of several classes fails, naming them. A
     name cited in a file that does not parse fails; the file itself, or lines of it, can
     still be cited.
   - **Any other language**: the name must occur in the file as a whole word. Comments do
     not count where the file extension says how they are written (`//` and `/* */`, `#`,
     `--`, `<!-- -->` and the scripts of a page), and only where it is safe to tell: a
     marker inside a string, or a comment that never closes, is left in, because failing on
     code that is there is worse than missing a comment. One case goes the other way: a
     `<!--` written inside the markup itself (an attribute value) hides a script up to the
     next `-->`. This is a search, not a proof, and the summary says how many citations
     passed that way.
2. **The lock**, only when the file exists. `--seal` writes, for each `human-verified` or
   `agent-verified` use-case, a fingerprint of each citation: the source of the symbol, or of
   exactly the lines cited, or of the file when neither is given. Outside Python a cited
   name is sealed as the whole file, comments included: any edit to that file fails the
   check. In Python, lines that are only a comment, blank lines, trailing spaces and outer
   indentation do not count, for a named symbol or a whole file. Cited lines, and a file
   that does not parse, are sealed as plain text, where a trailing space is a change. The
   text of a string always counts, exactly: a line inside one is never re-indented or
   trimmed. Bytes that
   are not UTF-8 are kept apart, so a file in another encoding is still compared byte by
   byte; only the line ends of the three systems read the same. Every statement still behind
   the name is part of the fingerprint: the getter of a property and its setter, each branch
   that declares it, what wraps it or may replace it, and with each of them the line of
   every `if`, `try`, `except`, `with`, `match`, `case` and loop it sits under, and
   which branch of each it is in, in order: the test that chooses between two declarations
   is part of what was read, and so is the side of it the declaration is on. The
   fingerprint also carries the file
   and qualified name of what was found whenever the citation does not spell them: an
   inherited method names the class that declares it, and a method cited by its bare name
   names its class, so the same code under another class is a change. From then on the check
   also fails when sealed code changed, when a verified use-case was never sealed, when a
   citation was added or taken out after sealing, and when a sealed use-case left the
   registry. Sealing again is how someone says they re-read it; the diff of the lock file
   shows which ones.
3. **The published map**, only with `--html`: what the map was built from must be what the
   registry says now (the names and their order and, of each use-case, the status, actor,
   goal, rules, seam and every hop, entry point and frame as written, in order, whether
   it resolves or not). The map keeps a digest of that (`ucs[].sum`, 7.4); one built
   before it did has to be built again. It does not say whether the *graph* in it is
   current (files, imports, calls, routes, the proof of a frame, the `broken` list of a
   use-case); only a rebuild does.

A registry, config or lock file inside a git repository must be tracked by it (staged is
enough), else exit code 1: a commit would come without it, and CI would answer something
else than the machine it was written on. For the same reason none of them, nor the map of
`--html`, may be a symbolic link or sit behind one inside the repository (exit code 1,
`<flag>: <path> is a symbolic link, or behind one: ...`): a commit carries the link and not
the file, and a checkout that does not make links reads something else. There
(`core.symlinks=false`) Git writes the link as a plain file holding its target's path. For
these inputs the check does not ask Git which files are links, so it reads that text; a
cited file that Git records as a link still fails.

**Exclusion files.** The extractor reads `.understandignore` at the root and in its data
folder (`.understand-anything/` when the repository has it, else `.ua/`). The check applies
the ones a clean checkout of the commit would have, and no other: a file git does not
track, and one that is a symbolic link or sits behind one (in git or not), is not applied,
and stderr says so (`check: <file> is not tracked by git, so it is not applied`). Which data
folder counts is decided by what git tracks as well. The extractor itself is not changed:
**a local build still applies whatever exclusion file is on the disk**. So a map built on a
machine that has a local `.understandignore` may leave out files, and drop citations, that
the check and a build in CI keep. Commit the file, or pass the same patterns to both with
`--exclude`, to make the two agree.

It never writes to the registry and never changes a status. It also cannot tell whether a
role, a rule or an order of hops is still true: a green check means the code that was cited
is there (and, with a lock, unchanged), not that the explanation is right.

stdout: `check: N use-cases, N citations, all current`, followed when it applies by
`, N use-cases marked outdated and not checked` and by `; N of them were only found as
text, in a language this check does not parse`. stderr on failure: one
`UC <name> [<status>]: N stale` per use-case with indented `  <kind> [<reason>]: <raw>`
lines. Exit code 3.

Two ways to run it ship with the repository: `.pre-commit-hooks.yaml` (hook id
`matryoshker-check`) and `action.yml` (`uses: devanomaly/matryoshker@<commit SHA>`, inputs
`repo`, `ucs`, `config`, `exclude`, `lock`, `require-lock`, `html`: every flag but `--seal`).
Both leave the defaults to `check.py`, so
they answer the same: the hook inside a commit, with the local files of a work tree around
it, and the action on a clean checkout. In CI, a pull request can change the lock or the registry along with
the code: that is visible in its diff, and only a review can judge it.

---

## 11. Exit codes and stderr rules

| Code | Meaning | Who |
|---|---|---|
| 0 | success — **even when hops or entry points were dropped** | all |
| 1 | fatal input/usage error (`<flag>: <message>`), missing placeholder, index mismatch, unknown parser, build orchestration failure | all |
| 2 | command-line syntax error (argparse) | all Python scripts |
| 3 | `--strict` and at least one citation/route was dropped (`strict: N citations dropped`), a cited symbol is proved missing (`strict: N cited symbols missing`), or, in `prep_data`, a frame was dropped or a hop has no frame (`strict: N frames dropped`, `strict: N hops without a frame`); joined by `, ` when more than one applies. What a use-case marked `outdated` loses is reported and not counted | `prep_data`, `prep_extra`, `build` |
| 3 | a use-case no longer describes the code (10.7) | `check` |
| other | propagated from a failed step | `build.py` |

stderr line kinds, each on its own line, no other prefixes:

- `warning: <message>` — deprecated key, unknown key/option, unknown status or lang,
  undeclared category, missing parser files, and, for frames (4.4),
  `warning: UC <name>: frame <id>: unknown edge "<x>", using "other"`,
  `warning: UC <name>: duplicate frame id "<id>", keeping the first`,
  `warning: UC <name>: frame <id>: edge "other" without an edge_note`,
  `warning: UC <name>: frame <id>: edge "entry" on a frame that has a parent` and
  `warning: UC <name>: frame <id>: line reference "<n>" in a frame citation`;
- `UC <name>: k/n hops resolved` / `UC <name>: k/n entry points resolved` /
  `UC <name>: k/n frames resolved` followed by indented `  dropped [<reason>]: <raw>`
  and `  unverified symbol [...]: <raw>` lines;
- inside the `frames` block only, the indented line kind
  `  hop without frame [no frame cites <path>[:<symbol>]]: <raw hop>` — one per hop of
  the use-case that no frame cites (the invariant of 7.4);
- `parser <name> (<file>): dropped [<reason>]: <what>`;
- `total: ...` summaries and the `entry points: ...` breakdown;
- `build.py: step k/4 <name>` and `build.py: ... failed (exit N)`;
- from `check.py` (10.7): `UC <name> [<status>]: N stale` with indented
  `  <kind> [<reason>]: <raw>` lines, `check: <file> is not tracked by git, so it is not
  applied`, `check: <file> is a symbolic link, or behind one, so it is not applied`, and the
  closing `check: ...` lines;
- the Python-version warning from `_common.warn_python_version`.

Diagnostics are written through `_common.warn`, which degrades non-encodable characters
to `?` instead of crashing on narrow consoles.

---

## 12. Example end-to-end

```bash
cd extractor && npm ci --ignore-scripts && cd ..
python pipeline/build.py --repo ../library-catalog --config config/library-catalog.json \
    --ucs data/library-catalog/usecases.json --out matryoshker.html --lang python
```

Equivalent standalone steps:

```bash
node extractor/extract.mjs ../library-catalog --out out --lang python
python pipeline/prep_data.py  --es out/es-output.json --imports out/im-output.json \
    --config config/library-catalog.json --ucs data/library-catalog/usecases.json --out out/data.json
python pipeline/prep_extra.py --es out/es-output.json --imports out/im-output.json \
    --config config/library-catalog.json --ucs data/library-catalog/usecases.json \
    --repo ../library-catalog --out out/extra.json
python pipeline/inject.py --template viewer/template.html --data out/data.json \
    --extra out/extra.json --out matryoshker.html
```

---

## 13. Viewer requirements (`viewer/template.html`)

The viewer is repo-agnostic and reads only the embedded object of 8.1. This section is
the contract the viewer implementation follows.

The page issues exactly **one** external request: the Google Fonts `<link>` in its
`<head>`. The viewer MUST stay fully functional when that request fails (offline, or a
host CSP that blocks it) — every `font-family` declaration ends in a generic fallback and
no script, style or data comes from the network.

### 13.1 `meta` keys the viewer needs

`repo`, `commit`, `date` (header: `<repo> @ <commit> · <date>`), `lang` (13.2),
`categories` (3.2). `contract`, `nfiles`, `nimports`, `nucs` are ignored.

### 13.2 UI strings

All user-visible text comes from a `UI_STRINGS` table with two entries, `en` and
`pt-BR`, selected by `meta.lang`; an unknown or missing `lang` falls back to `en`, and a
key missing in one language falls back to the `en` text. The viewer sets
`document.documentElement.lang` to the selected value. Placeholders in braces are
substituted by the viewer. Keys and texts:

| Key | en | pt-BR |
|---|---|---|
| `search.placeholder` | `search endpoint, use-case, class, method, file…` | `buscar endpoint, use-case, classe, método, arquivo…` |
| `search.none` | `nothing found` | `nada encontrado` |
| `search.kind.file` | `file` | `arquivo` |
| `search.kind.class` | `class` | `classe` |
| `search.kind.method` | `method` | `método` |
| `search.kind.function` | `function` | `função` |
| `search.kind.ep` | `entry point` | `ponto de entrada` |
| `search.kind.uc` | `use-case` | `use-case` |
| `search.more` | `+{n} more — keep typing to narrow it down` | `+{n} — continue digitando para afunilar` |
| `search.outside` | `{route} is answered by code outside this map` | `{route} é respondido por código fora deste mapa` |
| `search.unsure` | `{label} may answer this address first: its pattern could not be read` | `{label} pode responder a este endereço antes: o padrão não pôde ser lido` |
| `search.approx` | `nothing on this map is known to answer exactly {route}: what follows only looks like it` | `nada neste mapa responde, com certeza, exatamente a {route}: o que segue é só parecido` |
| `toggle.stars` | `stars` | `estrelas` |
| `panel.entry_points` | `Entry points` | `Pontos de entrada` |
| `kind.http` | `HTTP` | `HTTP` |
| `kind.command` | `Commands` | `Comandos` |
| `kind.event` | `Events` | `Eventos` |
| `kind.cli` | `CLI` | `CLI` |
| `kind.cron` | `Scheduled` | `Agendados` |
| `kind.other` | `Other` | `Outros` |
| `ep.route` | `route {route}` | `rota {route}` |
| `ep.ucs` | `use-cases: {names}` | `use-cases: {names}` |
| `ep.also` | `also at {routes}` | `também em {routes}` |
| `ep.via` | `inherited: declared in {via}` | `herdado: declarado em {via}` |
| `ep.filter` | `filter by route, method or view…` | `filtrar por rota, método ou view…` |
| `ep.more` | `show the routes of this view` | `mostrar as rotas desta view` |
| `panel.stars` | `Stars` | `Estrelas` |
| `star.stats` | `UC {uc}/{total} · imp {imp} · calls {calls}` | `UC {uc}/{total} · imp {imp} · cham {calls}` |
| `stars.none` | `No file qualifies yet — a file appears here once a use-case, an import or a call points at it.` | `Nenhum arquivo se qualifica ainda — um arquivo aparece aqui quando um use-case, um import ou uma chamada aponta para ele.` |
| `panel.usecases` | `Use-cases` | `Use-cases` |
| `badge.seam` | `seam` | `seam` |
| `uc.clear` | `clear selection (Esc)` | `limpar seleção (Esc)` |
| `uc.export` | `export local statuses` | `exportar status locais` |
| `uc.export_n` | `export local statuses ({n})` | `exportar status locais ({n})` |
| `uc.export_title` | `builds the JSON snippet of your local status changes to paste into the repo via PR` | `gera o snippet JSON das alterações locais de status para colar no repo via PR` |
| `crumb.context` | `Context` | `Contexto` |
| `crumb.packages` | `Packages` | `Pacotes` |
| `crumb.flow` | `Flow` | `Fluxo` |
| `crumb.entry_point` | `entry point: {label} ×` | `ponto de entrada: {label} ×` |
| `crumb.entry_point_title` | `clear the entry-point lens` | `limpar a lente do ponto de entrada` |
| `crumb.call_tree` | `call tree: {label} ×` | `árvore de chamadas: {label} ×` |
| `crumb.call_tree_title` | `clear the call tree root` | `limpar a raiz da árvore de chamadas` |
| `crumb.hidden` | `hidden folders: {n} ×` | `pastas ocultas: {n} ×` |
| `crumb.hidden_title` | `restore all hidden folders` | `restaurar todas as pastas ocultas` |
| `map.aria` | `Code map in nested levels: context, packages, file` | `Mapa do código em níveis: contexto, pacotes, arquivo` |
| `zoom.in` | `zoom in` | `aproximar` |
| `zoom.out` | `zoom out` | `afastar` |
| `zoom.fit` | `fit to screen` | `ajustar à tela` |
| `zoom.undo` | `put the boxes back` | `voltar as caixas ao lugar` |
| `hint` | `drag the background = pan · drag a node = arrange (Context/Symbols; Packages with an active UC) · double-click drills down · Esc goes up` | `arraste o fundo = pan · arraste um nó = organizar (Contexto/Símbolos; Pacotes com UC ativo) · duplo-clique desce · Esc sobe` |
| `tip.file` | `{path} · {n} loc` | `{path} · {n} loc` |
| `ctx.files` | `{n} files` | `{n} arquivos` |
| `ctx.hide` | `hide this folder` | `ocultar esta pasta` |
| `ctx.imports_title` | `{a} → {b}: {n} imports` | `{a} → {b}: {n} imports` |
| `file.functions` | `functions` | `funções` |
| `file.calls_other` | `calls into other files` | `chama em outros arquivos` |
| `file.called_from` | `called from other files` | `chamado de outros arquivos` |
| `file.more` | `+{n} files` | `+{n} arquivos` |
| `flow.call_tree_title` | `{label} — call tree (depth {d})` | `{label} — árvore de chamadas (prof. {d})` |
| `flow.empty` | `Select a use-case or an entry point to see the flow as a tree.` | `Selecione um use-case ou um ponto de entrada para ver o fluxo em árvore.` |
| `flow.stack.show` | `view stack` | `ver pilha` |
| `flow.stack.hide` | `view levels` | `ver níveis` |
| `flow.stack.summary` | `stack: {frames} frames · {hops} hops in the registry · {fails} edges with no import-graph edge` | `pilha: {frames} frames · {hops} hops no registro · {fails} arestas sem aresta no grafo de imports` |
| `flow.stack.new_process` | `NEW PROCESS` | `NOVO PROCESSO` |
| `flow.stack.edge.queue` | `queue` | `fila` |
| `flow.stack.edge.on_commit` | `on commit` | `no commit` |
| `flow.stack.edge.worker` | `worker` | `worker` |
| `flow.stack.edge.inbound` | `inbound` | `entrada externa` |
| `flow.stack.legend.call` | `solid: a direct call, in the same process` | `contínua: chamada direta, no mesmo processo` |
| `flow.stack.legend.handover` | `dashed: a handover — the work goes on later or elsewhere (queue, commit hook, worker, outside call)` | `tracejada: passagem de bastão — o trabalho continua depois ou em outro lugar (fila, commit, worker, chamada externa)` |
| `flow.stack.why.queue` | `Handover: published to a queue here; nothing below runs until a worker picks it up.` | `Passagem de bastão: publicado numa fila aqui; nada abaixo roda até um worker pegar.` |
| `flow.stack.why.on_commit` | `Handover: runs only after the database transaction commits.` | `Passagem de bastão: só roda depois do commit da transação no banco.` |
| `flow.stack.why.worker` | `Handover: this frame runs in the worker process, started by what the frame above published.` | `Passagem de bastão: este frame roda no processo do worker, a partir do que o frame acima publicou.` |
| `flow.stack.why.inbound` | `Handover: called from outside the code, in answer to the frame above.` | `Passagem de bastão: chamado de fora do código, em resposta ao frame acima.` |
| `flow.stack.why.other` | `Handover: not a plain call. {note}` | `Passagem de bastão: não é uma chamada comum. {note}` |
| `flow.stack.proof.entry` | `entry` | `entrada` |
| `flow.stack.proof.same_file` | `same file` | `mesmo arquivo` |
| `flow.stack.proof.import` | `the parent imports the child` | `o pai importa o filho` |
| `flow.stack.proof.unprovable` | `not provable by the graph ({edge})` | `não provável pelo grafo ({edge})` |
| `flow.stack.proof.fail` | `no edge in the import graph` | `sem aresta no grafo de imports` |
| `flow.stack.mocked` | `mocked data` | `dado mockado` |
| `detail.title` | `Detail` | `Detalhe` |
| `detail.empty` | `Select a use-case or an entry point on the left, or click a file. Double-click a file to open its symbol map.` | `Selecione um use-case ou um ponto de entrada à esquerda, ou clique num arquivo. Duplo-clique num arquivo abre o mapa de símbolos dele.` |
| `detail.empty_short` | `Select a use-case or an entry point on the left, or click a file.` | `Selecione um use-case ou um ponto de entrada à esquerda, ou clique num arquivo.` |
| `detail.file` | `File` | `Arquivo` |
| `detail.lines` | `{n} lines` | `{n} linhas` |
| `detail.open_symbols` | `open symbol map ⌄` | `abrir mapa de símbolos ⌄` |
| `detail.call_tree_here` | `call tree from here` | `árvore de chamadas a partir daqui` |
| `detail.in_this_uc` | `In this use-case` | `Neste use-case` |
| `detail.classes` | `Classes` | `Classes` |
| `detail.functions` | `Functions` | `Funções` |
| `detail.ucs_here` | `Use-cases passing here ({n})` | `Use-cases que passam aqui ({n})` |
| `detail.ucs_here_note` | `linked by file — sibling routes of the same view share the list` | `vínculo por arquivo — rotas irmãs da mesma view compartilham a lista` |
| `detail.imports` | `Imports ({n})` | `Importa ({n})` |
| `detail.imported_by` | `Imported by ({n})` | `Importado por ({n})` |
| `detail.symbols` | `Symbols` | `Símbolos` |
| `detail.symbols_stats` | `{c} classes · {f} functions · {n} internal calls · {x} external` | `{c} classes · {f} funções · {n} chamadas internas · {x} externas` |
| `detail.symbols_help` | `Click a symbol to highlight its calls. Double-click a dashed box to jump to the called file. Esc goes back to packages.` | `Clique num símbolo para destacar as chamadas dele. Duplo-clique numa caixa tracejada salta para o arquivo chamado. Esc volta aos pacotes.` |
| `detail.symbol` | `Symbol` | `Símbolo` |
| `detail.calls` | `Calls ({n})` | `Chama ({n})` |
| `detail.called_by` | `Called by ({n})` | `Chamado por ({n})` |
| `detail.in` | `in` | `em` |
| `detail.via` | `via {names}` | `via {names}` |
| `detail.on` | `when the object is a {names}` | `quando o objeto é um {names}` |
| `detail.ref` | `mentioned, not called` | `citado, não chamado` |
| `detail.module_level` | `(module level)` | `(nível do módulo)` |
| `detail.hidden` | `+{n} in hidden categories — turn them on in the header` | `+{n} em categorias ocultas — ligue-as no topo` |
| `detail.usecase` | `Use-case` | `Use-case` |
| `detail.seam` | `crosses a seam` | `cruza seam` |
| `detail.status_title` | `local draft; make it official in the repo via PR (export local statuses)` | `rascunho local; oficialize no repo via PR (exportar status locais)` |
| `detail.local` | `· local` | `· local` |
| `detail.hops` | `Hops ({n})` | `Hops ({n})` |
| `detail.frames` | `Stack ({n})` | `Pilha ({n})` |
| `detail.broken` | `Broken citations ({n})` | `Citações quebradas ({n})` |
| `detail.broken.hop` | `hop` | `hop` |
| `detail.broken.frame` | `frame` | `frame` |
| `detail.broken.entry` | `entry point` | `ponto de entrada` |
| `detail.broken.no_citation` | `no file is cited` | `nenhum arquivo é citado` |
| `detail.broken.leading_slash` | `the path starts with "/"` | `o caminho começa com "/"` |
| `detail.broken.no_file` | `the file is not on this map` | `o arquivo não está neste mapa` |
| `detail.broken.ambiguous_file` | `the path is more than one file of this map` | `o caminho é mais de um arquivo deste mapa` |
| `detail.broken.no_symbol` | `the file does not declare this name` | `o arquivo não declara esse nome` |
| `detail.broken.ambiguous_symbol` | `several classes of the file have a method of this name` | `várias classes do arquivo têm um método com esse nome` |
| `detail.rules` | `Rules involved` | `Regras envolvidas` |
| `detail.entry_point` | `Entry point` | `Ponto de entrada` |
| `layout.map` | `map` | `mapa` |
| `layout.tree` | `tree` | `árvore` |
| `layout.aria` | `How to draw this scene` | `Como desenhar esta cena` |
| `tree.hint` | `click a box or a line = details · double-click a box = start there · drag a box = arrange (Shift: only that one) · ↺ = put the boxes back · Ctrl+F = find` | `clique numa caixa ou linha = detalhes · duplo-clique numa caixa = começar nela · arraste uma caixa = arrumar (Shift: só ela) · ↺ = voltar as caixas ao lugar · Ctrl+F = achar` |
| `tree.hint_usecase` | `click a box or a line = details · double-click a box = its symbols · drag a box = arrange (Shift: only that one) · ↺ = put the boxes back · Ctrl+F = find` | `clique numa caixa ou linha = detalhes · duplo-clique numa caixa = seus símbolos · arraste uma caixa = arrumar (Shift: só ela) · ↺ = voltar as caixas ao lugar · Ctrl+F = achar` |
| `tree.root` | `start at` | `começar em` |
| `tree.out` | `what it uses` | `o que usa` |
| `tree.in` | `what uses it` | `quem usa` |
| `tree.down` | `down` | `para baixo` |
| `tree.side` | `sideways` | `para o lado` |
| `tree.complete` | `this tree draws every link` | `esta árvore desenha todas as ligações` |
| `tree.unreached` | `{n} other boxes out of reach` | `outras {n} fora do alcance` |
| `tree.unreached_in` | `{n} other boxes do not lead here` | `outras {n} não chegam aqui` |
| `tree.alone` | `nothing to show in this direction` | `nada a mostrar nesta direção` |
| `tree.open` | `open {n}` | `abrir {n}` |
| `tree.close` | `close` | `recolher` |
| `tree.more` | `+{n} more` | `mais {n}` |
| `tree.more_title` | `show the rest` | `mostrar o resto` |
| `tree.as_root` | `start the tree here` | `começar a árvore aqui` |
| `tree.has` | `contains` | `contém` |
| `tree.runs` | `runs` | `executa` |
| `tree.ref` | `mentions` | `cita` |
| `tree.object` | `object: {name}` | `objeto: {name}` |
| `tree.count` | `{n} of the {all} links between these boxes drawn` | `desenhadas {n} das {all} ligações entre estas caixas` |
| `tree.find` | `find` | `achar` |
| `tree.find.placeholder` | `find in this tree` | `achar nesta árvore` |
| `tree.find.at` | `{n} of {total}` | `{n} de {total}` |
| `tree.find.none` | `Not in this tree.` | `Não está nesta árvore.` |
| `tree.find.closed` | `{n} in closed branches: the arrows open the way.` | `{n} em ramos fechados: as setas abrem o caminho.` |
| `tree.find.map` | `search the whole map` | `buscar no mapa inteiro` |
| `tree.find.prev` | `previous` | `anterior` |
| `tree.find.next` | `next` | `próximo` |
| `tree.find.close` | `close find` | `fechar busca` |
| `help.open` | `help` | `ajuda` |
| `help.title` | `Help` | `Ajuda` |
| `help.intro` | `Folders, files, calls and entry points are read from the code by a program, always the same way. Use-cases and rules are written by a person or an agent, and each use-case says who checked it.` | `Pastas, arquivos, chamadas e pontos de entrada são lidos do código por um programa, sempre do mesmo jeito. Use-cases e regras são escritos por uma pessoa ou um agente, e cada use-case diz quem conferiu.` |
| `help.levels` | `Levels, from the outside in` | `Níveis, de fora para dentro` |
| `help.context` | `Folders, and the imports between them.` | `As pastas e os imports entre elas.` |
| `help.packages` | `Files, and the imports between them.` | `Os arquivos e os imports entre eles.` |
| `help.symbols` | `The classes and functions of one file, and what they call. Open a file to get here.` | `As classes e funções de um arquivo, e o que elas chamam. Abra um arquivo para chegar aqui.` |
| `help.flow` | `What runs, step by step, from an entry point or in a use-case. Choose one on the left.` | `O que roda, passo a passo, a partir de um ponto de entrada ou num use-case. Escolha um à esquerda.` |
| `help.concepts` | `Concepts` | `Conceitos` |
| `help.entry_points` | `Where the outside world calls the code: a route, a command, a scheduled job.` | `Onde o mundo de fora chama o código: uma rota, um comando, uma tarefa agendada.` |
| `help.usecases` | `What someone wants from the system, and the code it goes through. Each step cites a place in the code.` | `O que alguém quer do sistema e o código por onde isso passa. Cada passo cita um lugar no código.` |
| `help.rules` | `The business rules a use-case depends on.` | `As regras de negócio de que um use-case depende.` |
| `help.stars` | `The files most use-cases go through; on a tie, the most imported and called. They say where a change reaches further, not which code is good.` | `Os arquivos por onde mais use-cases passam; no empate, os mais importados e chamados. Dizem onde uma mudança vai mais longe, não qual código é bom.` |
| `help.seam` | `The use-case leaves the process on the way: disk, network, another program or a person.` | `O use-case sai do processo no caminho: disco, rede, outro programa ou uma pessoa.` |
| `help.status` | `Who checked a use-case` | `Quem conferiu um use-case` |
| `help.human` | `A person read the steps again and agreed.` | `Uma pessoa releu os passos e concordou.` |
| `help.agent` | `An agent checked it against the code. No person did yet.` | `Um agente conferiu com o código. Nenhuma pessoa ainda.` |
| `help.inferred` | `Written without reading everything again.` | `Escrito sem reler tudo.` |
| `help.hypothesis` | `Not checked against the code yet.` | `Ainda não conferido com o código.` |
| `help.outdated` | `The code no longer does this.` | `O código já não faz isso.` |
| `help.links` | `Lines` | `Linhas` |
| `help.links_drawn` | `A line is there only when the code shows the link. What is decided while the program runs does not appear.` | `Uma linha só existe quando o código mostra a ligação. O que se decide com o programa rodando não aparece.` |
| `help.links_tree` | `A link in Context is a folder with files that import from another; in Packages, a file that imports another; elsewhere, a call. Each direction counts as one. A tree hangs each box from a single other, so it cannot draw every link. The line at the bottom says how many it draws. Click a box to see its own, dashed; red ones go back up. A thicker line stands for more imports or calls.` | `Uma ligação no Contexto é uma pasta com arquivos que importam de outra; em Pacotes, um arquivo que importa outro; nas demais árvores, uma chamada. Cada sentido conta como uma. A árvore pendura cada caixa em uma única outra, então não dá para desenhar todas. A linha no rodapé diz quantas ela desenha. Clique numa caixa para ver as dela, tracejadas; as vermelhas voltam para cima. Linha mais grossa representa mais imports ou chamadas.` |
| `help.mouse_tree` | `On the tree` | `Na árvore` |
| `help.mouse_map` | `On the map` | `No mapa` |
| `detail.folder` | `Folder` | `Pasta` |
| `detail.files` | `Files ({n})` | `Arquivos ({n})` |
| `link.title` | `Connection` | `Conexão` |
| `link.imports` | `{a} imports {b}` | `{a} importa {b}` |
| `link.calls` | `{a} calls {b}` | `{a} chama {b}` |
| `link.has` | `{a} contains {b}` | `{a} contém {b}` |
| `link.runs` | `{a} runs {b}` | `{a} executa {b}` |
| `link.ref` | `{a} mentions {b}` | `{a} cita {b}` |
| `link.next` | `{a} → {b}` | `{a} → {b}` |
| `link.import_list` | `Imports ({n})` | `Imports ({n})` |
| `link.call_list` | `Calls ({n})` | `Chamadas ({n})` |
| `link.more` | `+{n} more` | `mais {n}` |
| `link.no_calls` | `No call was extracted here: the import may serve a constant, a type or a base class.` | `Nenhuma chamada foi extraída aqui: o import pode servir a uma constante, um tipo ou uma classe base.` |
| `link.ucs_cross` | `Use-cases that take this step ({n})` | `Use-cases que dão este passo ({n})` |
| `link.ucs_both` | `Use-cases on both sides ({n})` | `Use-cases nos dois lados ({n})` |
| `link.ucs_both_note` | `they pass through both ends, not from one to the other` | `passam pelas duas pontas, mas não de uma para a outra` |
| `export.title` | `Export statuses` | `Exportar status` |
| `export.body` | `Local status changes ({n}). Apply them to the status field of the use-cases in the repo's data file (via PR) to make them official:` | `Alterações locais de status ({n}). Aplique-as ao campo status dos use-cases no arquivo de dados do repo (via PR) para oficializar:` |

Not localized (identifiers, not prose): the app title `Matryoshker`, the status values
(chips and `<option>` texts show the canonical value), category labels (they come from
the config), and the cluster key `(root)` for files at the repository root — it is also
a `localStorage` key, so it MUST be the same string in every language.

### 13.3 Entry points panel

- Reads `DATA.entry_points` (default `[]`). When the array is empty the whole section
  (header and list) is hidden — not collapsed, absent from the layout. When it is
  non-empty the section is rendered **open** (the header carries no `closed` class and
  the list is visible); clicking the header collapses and re-expands it.
- Grouped by `kind` in the order of `KINDS` (`http`, `command`, `event`, `cli`, `cron`,
  `other`), each group with a small heading `UI_STRINGS['kind.<kind>']` and its count;
  groups with no entries are not rendered. Entries keep the order of the array.
- Each entry shows `label` and, below it, `symbol` (when not null) and the base name of
  `files[i].p`. When `route` is set and differs from `label`, a third line shows
  `ep.route`, and one with `also` names the other addresses (`ep.also`). When `ucs` holds names other than `label` itself, a fourth line shows
  `ep.ucs` with at most three of them joined by ` · `, followed by `+N` for the rest
  (`+N` is a marker, not prose: it is not localized).
- Entries whose `symbol` is a method of a class that has an entry of its own are nested
  under it and folded; the class entry shows how many there are and opens them
  (`ep.more`).
- Above the list, `ep.filter` narrows it by route, HTTP method, symbol or file while
  typing. It uses the ranking of 13.7 to decide what matches and keeps the panel's order.
- Clicking an entry sets it active (`activeEp`): in the Context scene the lens dims
  every cluster outside the BFS-depth-2 reach of `entry_points[activeEp].i` and labels
  the entry cluster with the entry's `label`; in the Flow scene it becomes the Flow
  source (13.4) and the scene is redrawn in place; in the other scenes the viewer goes
  to Packages, selects and centers file `i`. Choosing an entry point clears `treeRoot`
  and leaves an active use-case untouched (13.4). The crumb `crumb.entry_point` (with
  the label) clears `activeEp` entirely — the lens, the sidebar highlight and, when the
  entry point was the Flow source, the Flow drawing, which then falls back (13.4).
  While the entry point is the Flow source, the Flow scene shows the call tree rooted at
  `i` titled `flow.call_tree_title` with `label = "<label> · <symbol>"` (or just
  `<label>` when `symbol` is null).
- The detail panel for an active entry point (title `detail.entry_point`) shows label,
  kind, the `ep.route` line when `route` differs from the label, symbol, why its citation
  did not hold when it has `broken` (`detail.broken.<why>`, 13.4), the file link
  and — when `ucs` is non-empty — every name in `ucs` under a heading reusing
  `panel.usecases`, each name a link that selects that use-case. A name is looked up in
  `ucs[]` by exact match; a name with no match is rendered as plain text. This list is
  the exact "enters here" link, unlike `detail.ucs_here`, which is the file-level join.
- The viewer MUST tolerate `route` and `ucs` being absent (an `extra.json` written before
  this revision): a missing `route` reads as `null`, a missing `ucs` as `[]`.

### 13.4 Flow source and the call tree launcher

Two selections can be active at the same time: the use-case overlay (`activeUC`) and at
most one call-tree root — either an entry point (`activeEp`, 13.3) or a root launched
from the Symbols scene (`treeRoot`). The two call-tree roots replace each other: setting
one clears the other. The use-case overlay is independent of both, because the Context
scene deliberately combines them (13.3: the entry-point lens wins over the use-case
overlay there).

The Flow scene draws exactly one of them: the one chosen LAST. `flowPick`
(`'uc' | 'ep' | 'tree' | null`) records that choice; it is set when a use-case, an entry
point or a tree root is chosen, and it is not persisted. Before every render the viewer
re-points it at a selection that is still active: a `flowPick` naming a selection that has
been cleared falls back to whichever selection survives (entry point, then tree root, then
use-case), and to `null` when none does. The Flow crumb is visible exactly when
`flowPick !== null`, and `flowPick === null` is what draws `flow.empty`. Changing the Flow
source while the Flow scene is open redraws it and refits the view so the new chain or
tree is on screen; re-rendering the same source (a status change, for example) keeps the
current zoom and pan. Changing the status of the active use-case repaints its detail
panel and never changes the Flow source. The refit is recorded as done only once it
could actually be applied, so a Flow drawn while the map has no layout width (a hidden
or zero-sized container) is refitted on the next render instead of staying off-screen.

State `treeRoot = {i, symbol|null} | null`. The Symbols scene detail panel (file header
and, when a symbol is selected, the symbol panel) offers a button
`detail.call_tree_here` that sets `treeRoot` from the open file (and the selected symbol,
if any), clears `activeEp`, makes the tree the Flow source and opens the Flow scene. When
`treeRoot.symbol` is set, the tree starts at that symbol. The crumb
`crumb.call_tree` (label = base name, `:symbol` appended when present) clears `treeRoot`;
Flow then falls back to the active use-case, if there is one.

**The call tree follows symbols.** Its root is the entry point's `symbol` or the tree root,
even when that calls nothing or the file has no such name: then it is one box. The whole
file is the root only when no symbol is named. An entry point whose citation did not hold
(`broken`, 6.1) has no tree: under its title the Flow scene says why
(`detail.broken.<why>`), and no call of the file is drawn as if it were its own. An inherited method has no code in the
mounted class, so its tree starts at what it `runs` (6.1), or at `via` when it has
no `runs`, plus the body of the mounted class; the other methods of that class stay out. From a symbol it follows the calls inside
the file, collects the cross-file edges it reaches, and repeats from the symbols those
arrive at, three levels deep. Breadth first: each symbol is opened once, at its shortest
distance. A box is a file with the symbols the box above reached in it as its second line, so
a file two others call through different symbols is there twice. A class that is called runs
the constructor it declares, not all its methods; a constructor it inherits has an edge of
its own (8.2), and a class that is only named (`k: "ref"`) runs nothing. A mention (`k: "ref"`) is not a call: it is a leaf on a
dashed line, after the calls, and nothing is followed through it. At most 8 children per node, the rest as `+N`. It opens at a size that can be read, with the root on screen, even when
the far branches then need a pan; a tree that fits is fitted.

**Every method in the tree runs on an object of some class.** A class is the pair of its
file and its name (`on`, section 8) from the root to the last box, so two classes of one
name in two files are two classes; the name alone is only what a tooltip or a row shows. At
the root it is the class of the symbol: the mounted class for an inherited route, the class itself for one of its
methods. A call on the same object (`self`, section 8) keeps that class, however deep, and
of its edges only the ones that hold for it (`on`) are followed, the edges inside the file
and the ones that leave it being one set. A `Sub` therefore runs `Sub.go` where the code of
`Base` says `self.go()`, and not `Base.go` as well. A call on another object starts again
from the class it was made on (`on` of an edge without `self`), else from the class that
declares the method; a class that is called runs its constructor as itself. A method is
opened once for each class it runs on, and the tooltip of its box names that class when it
is not its own (`detail.on`). *Called by* (13.7) lists the same edges, each with the classes
it holds for.

Where the class is not really known, the tree draws what the code says without one: a
`self.go()` leads to the `go` of the class that declares the caller, or nowhere when that
class has none (a mixin), and a `super()` with several targets keeps them all. That is the
case of a tree of a whole file, where each method is read on its own class, and of one opened
at a method, which may belong to a mixin. An entry point says its class, and so does a call
on an object: there, a `super()` none of whose edges is for that class leaves the map.

The Esc order does not depend on the Flow source and stays: search results → selected
symbol → Symbols/Flow scene → entry point or tree root → selected file → active use-case →
Context. `flowPick` is never an Esc rung of its own — Esc clears selections, and the Flow
source follows whatever is left.

### 13.5 Use-cases and status

- Use-case keys are the English ones of 7.4 (`name`, `actor`, `goal`, `seam`, `rules`,
  `status`, `hops`).
- `ST_CYCLE = ['human-verified', 'agent-verified', 'inferred', 'hypothesis', 'outdated']`;
  the CSS status classes are `.st.human-verified` … `.st.outdated`. A `localStorage`
  override whose value is not in `ST_CYCLE` is ignored (v1 drafts written with the
  Portuguese values simply stop applying).
- The export snippet is `{ "<name>": "<canonical status>" }`.
- `localStorage` keys are unchanged: `mtk:<repo>@<commit>:pos`, `:st`, `:hidef`.
- The Flow scene groups `hops` into levels with `groupHops()` per §5.1 and draws each
  level as a row, the siblings of a fan side by side. Fan edges are **solid** — same
  stroke as an ordinary step; a `"seam"` hop's *incoming* edges are **dashed**, and the
  two compose (a sibling that is also a seam is entered dashed while its peers are not).
  The role prefix is dropped from the drawn label — the token up to the first `:` — and
  the pipeline's `k` decides whether there is one to drop, so the vocabulary is not
  duplicated in the viewer.
- A use-case that carries `frames` (7.4) can be read two ways, and **levels is the
  default**: a page load always starts in levels, with a toggle (`flow.stack.show`)
  beside the title of any use-case that has frames. The toggle swaps to the stack view
  and back (`flow.stack.hide`); nothing else in the viewer changes, and a use-case
  without frames never shows the control. The reading chosen last is kept for the rest
  of the session — selecting another use-case with frames opens it in that reading —
  and is not persisted: the stack is only ever reached through the toggle.
- The **stack view** draws one row per frame, indented by `d`, each connected to its
  parent: a `call` edge by a plain L-shaped connector, every other kind dashed in the
  accent with its kind named inside the node (an `other` edge shows its `en` note
  instead). A `worker` or `inbound` frame opens a new stack under a dashed rule labelled
  `flow.stack.new_process`. A legend under the title says what solid and dashed mean, and
  hovering a dashed edge says what kind of handover it is (`flow.stack.why.*`). Right of
  each row: `reg` verbatim — free registry text the
  viewer never parses — and the `proof` state with `why` on hover, `fail` being the only
  one drawn in `--crit`. A `sr` that starts with `mock:` adds `flow.stack.mocked`.
- The stack is fitted with `fitTop()` — width only, never above 1:1, top pinned under
  the crumbs — because a call stack is read top-down, not squeezed into the viewport.
  Every refit goes through it while the stack is drawn, a window resize included.
- The **detail panel** is unaffected: it lists the registry's own lines in JSON order,
  prefix visible, because that is what an author needs when correcting the file. With
  frames it adds a second, indented list under `detail.frames`, one row per frame with
  its edge glyph and its `reg` text. With `broken` (7.4) it adds a third under
  `detail.broken`: each citation as the registry writes it, then what it is and why it did
  not hold (`detail.broken.<k>`, `detail.broken.<why>`). Those rows are plain text and
  open nothing: there is no file, or no symbol, to go to.
- Clicking a node of the Flow scene (a level box or a stack row) opens that file's panel
  in place of the use-case's. While a use-case is active, the file panel opens with
  `detail.usecase` and a link carrying the use-case's name; one click repaints the
  use-case panel, and in the Flow scene the drawing, the stack toggle and the zoom stay as
  they were. From the Symbols scene the same link returns to Packages first, as selecting
  a use-case always has.
- The map overlay applies the same level grouping, but it is file-level and dedups
  consecutive hops of the same file, so a fan whose siblings share the selector's file
  does not appear there (§5.1).

### 13.6 Scene layout (determinism)

The layout of every scene is a pure function of the embedded object. It MUST NOT read the
viewport (`clientWidth`/`clientHeight`, media queries), the wall clock or a random source,
and MUST NOT measure rendered text (`getComputedTextLength`, canvas metrics): the same
data must always produce the same map, because the drag offsets saved in
`mtk:<repo>@<commit>:pos` are deltas over these base positions.

- Packages and Context pack their boxes with a shelf-packing helper whose shelf width is
  derived from the packed content: `max(widest box, sqrt(total area × 1.8))`, where the
  total area sums `(w + column gap) × (h + row gap)` over the boxes. No constant caps the
  width of the map.
- A cluster box is as wide as the wider of its node grid and its label, the label
  contribution being capped (210 units in Packages, 240 in Context). Text width is
  estimated from the character count of the monospace label (East Asian wide code points
  count as two cells), never measured.
- A label that does not fit is clipped with `…` using the same estimate, so a label can
  never leave its own box and two labels can never overlap. The untruncated text stays
  available as an SVG `<title>`: on the label in Packages, and on the box group in
  Context, where it is emitted only when the name was actually clipped, so an untruncated
  box carries no native tooltip repeating the label it already shows.
- `fit()`, `fitTop()` and `centerOn()` are view operations, not layout: they may read
  the viewport.

### 13.6 Stars panel

The panel ranks the files something else points at ("most central"). It is derived
entirely from the embedded object; the pipeline computes nothing for it.

- Candidates are all files whose category is not `muted` (3.2).
- A candidate **qualifies** only when at least one of the three centralities is non-zero:
  `ucCount` (use-cases whose hops touch the file, derived from `ucs`), `impIn` (inbound
  edges in `imports`), `callIn` (inbound cross-file edges in `calls`). A file nothing
  points at never appears, whatever the list length.
- Qualifying files are sorted by `ucCount` desc, then `impIn` desc, then `callIn` desc;
  the sort is stable, so files equal on all three keep file order. At most **20** rows
  are rendered. The ranking is one function of those numbers (`rankStars`), which
  `tests/test_viewer.py` runs on known input; `tools/visual_review.py` fails when the
  rendered rows are not the files that qualify, up to that limit.
- The badge shows the number of rows actually rendered (never a padded 20).
- A row shows the file's base name; when a base name repeats inside the rendered list the
  row shows `<parent folder>/<base name>` instead, and the full path when that still
  repeats. The row's `title` is always the full path. A label too long for the panel wraps
  inside its row instead of overflowing it.
- When nothing qualifies — a legitimate state for a repository with no use-case registry
  yet and no resolvable imports or calls — the section stays visible with badge `0` and
  the list holds the single message `UI_STRINGS['stars.none']`.
- Clicking a row goes to Packages, selects and centers that file. The `stars` header
  toggle (halos in the Packages scene) is a separate feature driven by `ucCount` for
  every file and is not affected by the panel's filter.

### 13.7 Search, and the symbol panel

- The search covers entry points (label, every route, symbol), use-cases (name, actor),
  files, classes, methods and functions. Accents and case do not count. Every word typed
  must match.
- Best match first: exact name, then prefix, then the start of a word inside a name
  (`CamelCase` and `snake_case` are split), then anywhere in it, then the path. Ties go to
  entry points, use-cases, classes, functions, files, methods, in that order, then to the
  shorter label. A file of a muted category loses to an equal match elsewhere.
- **Finding and answering are two questions.** A typed address finds routes by their text,
  loosely: scheme, host and query string are ignored, case, accents and the slashes at the
  ends do not count, a segment such as `12` matches `<pk>`, and an address still being typed
  matches the routes it begins. These are suggestions. Which entry *answers* an address (a
  word that starts with `/`) is decided apart, on the address as the framework reads it off
  a request: as it was typed, with each run of `%XX` that is UTF-8 read once as its
  characters (`%C3%A9` is `é`, `%2F` a slash, `%252F` the text `%2F`) and a run that is not
  UTF-8 left as typed. The items of
  `routes` (6.1) and `outside_routes` are asked in the order of their places, and the first
  that takes it answers. A route takes an address when its `rx` matches it from end to end
  (6.5), or, with no `rx`, when its text does, read as 6.5 reads it: the case and a slash
  at the end count. The entries of the route that answers come first: the one that says the
  HTTP method typed before the address, else the ones that say none.
- When nothing is proved to answer, the list starts with a line that says why, and the
  entry points below it are suggestions: `search.outside` when the first route to take the
  address is one of `outside_routes`; `search.unsure` when a route that may take it comes
  first and cannot be read (its `rx` is `""` or does not compile, or its text has a
  converter this page does not know), for an address its text loosely fits, or, when the
  route says `under` (6.5), for every address that begins with it: no route that comes
  later is named as the one that answers such an address;
  `search.approx` when no route takes the address as typed, when the one that does has no
  entry for the method, or when an entry with no `routes`, hence no place in the order,
  takes it by the text of its `route`: it could come before any other. That line is
  selected, and Enter on it opens nothing: the reader picks an entry below it. `routes` and
  `outside_routes` may both be absent.
- The list shows a limited number of results and always says how many it left out
  (`search.more`). Arrow keys move, Enter opens.
- *Calls* and *Called by* of a symbol list both internal and cross-file edges, each a link
  to the other end; an edge whose other end is in a hidden category is counted
  (`detail.hidden`), and listed as soon as its category is shown. An edge that holds for
  some classes of the object only names up to four of them (`detail.on`), the rest as `+N`. A class answers for its methods. In the Symbols scene the callers in
  other files are drawn on the left as the callees are on the right.

### 13.8 Tree layout

Every scene has two drawings: a **tree** and the **map** the sections above describe. The
page opens in Context, as a tree; the switch `layout.tree | layout.map` changes the drawing
and keeps the scene and the selection. The choice is not persisted.

| Scene | A box is | A line is | It starts at |
|---|---|---|---|
| Context | a folder (cluster key) | imports from one to the other | the chosen folder, else that of the selected file, else the one with most imports |
| Packages | a file | an import, as thick as the calls between the two files | the selected file, else the one with most calls |
| Symbols | a symbol | a call, or *contains* | the open file, or its selected symbol |
| Flow | a symbol, a hop or a frame | a call; the next step; the edge of a frame | the entry point, the tree root, or the use-case |

- **The tree is a view of a graph.** Breadth first from the root, each box once, at its
  shortest distance. A tree draws one line into each box, so the line at the bottom MUST
  say, at all times, how many of the links between its boxes the whole tree draws, closed
  branches included (`tree.count`). In Context and Packages it also counts the folders or
  files outside the tree: those the root does not lead to (`tree.unreached`) or, reading
  *used by*, those that do not lead to the root (`tree.unreached_in`). Clicking a box draws the ones between it and the boxes on screen,
  dashed, and in `--crit` when a link goes back up.
- **The bar** holds where the tree starts, which way it reads and grows, and find.
- **Undo** (`zoom.undo`, above the zoom buttons) shows as soon as something of the drawing
  was moved or opened by hand, and draws it as it was at first. On the map it clears the
  saved arrangement of the scene on screen, and of no other.
- In Context, Packages and Symbols the tree reads either way: what the root uses, or what
  uses it. All of them grow down or sideways.
- At most 8 children per box, the rest behind `tree.more`; it opens as many levels as fit
  in 14 boxes. `+n` opens a branch and `−` closes it.
- Line width grows by the same step each time the number of imports or calls doubles, up to
  a limit.
- In Symbols and Flow, a class that was called goes on to its constructor, and a class handed
  over by a method it inherits (a dispatched task) to its own methods: the inherited method,
  or one it calls, has the name of a handover (`delay`, `apply_async`, `send`,
  `send_with_options`, `enqueue`, `aenqueue`, `defer`, `defer_async`, `schedule`, `kiq`,
  `remote`, `spawn`, `submit`), and it does not call the class back itself. Any other mention
  (`ref`) is a leaf: nothing in it runs because of that. When something further away calls
  it, its box moves there and opens. An inherited route starts at what it `runs` (6.1).
  An entry point whose citation did not hold (`broken`, 6.1) has no tree: the scene says why.
- A call on `self` or `super()` leads where the class of the object takes it (8), and the
  tree carries that class from call to call. A method that runs on an object of another class
  than its own says so (`tree.object`), and is another box: the same code goes elsewhere
  there. In the tree of a whole file nothing says what the objects are, so each of its methods
  is one box and the alternatives of a `super()` are all drawn, as they are from a method that
  was picked, which may belong to a mixin; read backwards, a symbol has all its callers.
  Files of a muted
  category and, in Context, hidden folders stay out.
- A use-case with `frames` (7.4) is drawn as they are declared, handovers dashed and named.
  Without them its hops go level by level (5.1).
- **Click** a box for its panel, a line for the imports and calls behind it and the
  use-cases that go through both ends, told apart by whether they take that very step.
  Double-click a box, or `tree.as_root`, starts the tree there; in a use-case it opens the
  symbols of the file. Dragging moves a box with its branch, or alone with Shift, until
  another tree is drawn: nothing is stored.
- **Ctrl+F** (Cmd+F) finds a box in the whole tree, closed branches included, and the arrows
  open the way to it. On the map it goes to the search of the header. Pressed again inside
  the field, it is the browser's own.
- Choosing a use-case or an entry point in a tree opens its Flow, since a tree has no overlay.
- Esc first closes find, then drops the picked box, then follows the order of 13.4.
- The layout is as deterministic as the rest (13.6). The block between
  `// --- tree layout: ` and `// --- end tree layout ---` has no DOM; `tests/test_viewer_tree.py`
  runs it under node.

### 13.9 Help

`help.open`, in the header, opens a panel in the place of the details that says what the
levels, the concepts, the statuses (4.2) and the lines mean, and what the mouse and the
keyboard do on the tree and on the map. It is the same in every scene, and does not clear
what is selected.

---

## 14. JSON Schemas

- `schemas/config.schema.json` — draft-07, validates `config/<repo>.json` (section 3),
  strict about unknown keys, accepts the `data` alias and the deprecated `urls_files`.
- `schemas/usecases.schema.json` — draft-07, validates `data/<repo>/usecases.json`
  (section 4): a top-level array, each item requiring `name` or `nome`, typed known keys,
  status restricted to canonical values and v1 aliases, extra keys allowed.

The pipeline does not depend on a schema validator (stdlib only); the schemas exist for
editors, CI jobs that choose to install one, and as the reference for fixtures.

---

## 15. Changes from v1.3 (migration checklist)

| Area | v1.3 | v2 |
|---|---|---|
| Config `data` | key | `date` (alias `data` accepted) |
| Config `lang` | — | new, `"en"` default |
| Config `hop_path_prefixes` | hardcoded `v1/`, `src/` in `prep_data.make_file_finder` | config list, default `[]` |
| Config `entry_points.parsers` | — | new; `urls_files` deprecated → mapped with a warning |
| Config defaults | `outros` / `testes` | `other` / `tests` |
| Registry keys | `nome`, `ator`, `objetivo`, `regras_envolvidas` | `name`, `actor`, `goal`, `rules` (aliases accepted) |
| Registry file name | `data/<repo>/ucs.json` | `data/<repo>/usecases.json` (any path works via `--ucs`) |
| Status values | Portuguese | canonical English, aliases mapped |
| Route prefix | `/v1/` hardcoded for `router.register` | `route_prefix` per parser, default `""` |
| Spectacular views | hardcoded skip | `ignore_views` per parser, default `[]` |
| `data.json` `ucs[]` keys | `nome`, `ator`, `obj`, `regras` | `name`, `actor`, `goal`, `rules` |
| `data.json` `meta` | `data` | `date`, plus `lang`, `contract` |
| `extra.json` | `{endpoints, calls}` | `{nfiles, entry_points, calls}` |
| Embedded key `endpoints` | `[{route, view, i}]` | removed; `entry_points` `[{label, kind, i, symbol}]` |
| `prep_extra --urls` | flag | removed; `--config`, `--ucs`, `--repo`, `--strict` added |
| `prep_data` | — | `--strict`; symbol verification warnings |
| `build.py` | — | new single-command pipeline |
| Citation parsing | first separator splits, `.search` | citation anywhere, first resolving candidate, role kept without separator |
| stderr language | Portuguese | English, formats of section 11 |

### 15.1 Revisions within contract 2

`meta.contract` stays `2`: the embedded object only gains keys — none is removed or
retyped — and nothing branches on the number. A consumer written against the first v2
release keeps working, and a viewer of this revision reads an older `extra.json` by
defaulting `route` to `null` and `ucs` to `[]`.

| Date | Change |
|---|---|
| 2026-09 | Entry points: `route` and `ucs` added (6.1); the merge keeps every source's contribution instead of discarding all but the first, so a declared label survives a route parser (6.2); the sort gained `route` as its first text key; the panel shows the route and the declaring use-cases (13.3) with the new UI strings `ep.route` and `ep.ucs` (13.2). |
| 2026-09 | Frames: a use-case may declare the call stack behind its hops (4.4), emitted as the optional `ucs[].frames` (7.4) with a derived depth, a status capped at the use-case's and an edge checked against the import graph in five proof states. A registry without `frames` produces the same `data.json` bytes as before. `--strict` also fails on a dropped frame and on a hop no frame cites (10.3, 11); the Flow scene gains an opt-in stack view behind a toggle (13.5) with the `flow.stack.*` and `detail.frames` UI strings (13.2). |
| 2026-12 | Python files are read again with `ast` when `--repo` is given (8.2): imports inside functions and through `__init__`, inheritance, and classes handed over as arguments; `calls` edges may carry a trailing `extra` object. The `django-drf` parser follows the project's url configuration (6.4) and emits one entry per method; entry points may carry `also`, `via` and `vi` (6.1). New `check.py` (10.7). Viewer: call trees start at the symbol (13.4), ranked search over routes and use-cases (13.7), callers from other files, a legend for dashed edges (13.5). Inherited routes carry `runs` (6.1), so each one has its own call tree, and every parsed route is in `routes` with its place and verbs. A cited path no longer falls back to a file of the same name in another folder (5.3), and a bare file name is a file at the root. A route may carry the pattern of what it takes, or how that pattern begins when its address is not what the source shows (`under`), and `outside_routes` lists the addresses code outside the map answers (6.1, 6.5); an edge may say `self`, whose object decides the method (8); a use-case may list its `broken` citations (7); `python_roots` names import folders (3.1). `<` is embedded as `\u003c` (8). An `extra.json` without the new keys still loads, and a build without `--repo` resolves calls as before. |
| 2026-12 | Citations: one rule says what a citation resolves to, for the build, `--strict` and `check.py` (5.4). `--strict` fails on a symbol a Python file is proved not to have (10.3, 10.4, 11). Entry points may carry `broken` (6.1) and use-cases carry `sum` (7.4), which `check.py --html` compares: a map built before has to be built again. In Python a later `del A.run` or `A.run = None` takes the method away and a literal test is read as Python runs it; a seal also covers the conditions a declaration sits under and the branch of each it is in, so a lock with such a declaration has to be sealed again. `check.py` refuses a registry, config, lock or map that is a symbolic link (10.7). |
| 2026-12 | Viewer: every scene can be drawn as a tree, which is now the default drawing, and the page opens in Context (13.8), with the `layout.*`, `tree.*` and `link.*` UI strings (13.2). The embedded object did not change. |
