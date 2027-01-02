# Contributing

Matryoshker takes two kinds of contribution — and the second is as important as the
first: **code** (viewer/pipeline) and **data** (use-cases, status blessings, repo
configs). Keeping the team's shared mental model current depends on anyone being able to
feed in new use-cases and bless the existing ones.

## Contributing DATA

### Adding a use-case

First time? [`docs/first-use-case.md`](docs/first-use-case.md) does this once, end to
end, on the bundled fixture — including how to choose the hops and the status. The
reference below is the grammar.

Edit `data/<repo>/usecases.json` (`examples/sample-drf/usecases.json` for the bundled
fixture) and add an entry:

```json
{
  "name": "Member borrows a copy of a title",
  "actor": "Library member",
  "goal": "one sentence",
  "entry_points": [
    "http: catalog/views.py:BookViewSet — POST /api/books/{id}/borrow"
  ],
  "hops": [
    "catalog/views.py:BookViewSet.borrow — reads the member id and asks for a free copy (role, <=14 words)",
    "lending/services/loan_service.py:LoanService.checkout — the central rule of the flow"
  ],
  "async_legs": [], "failure_paths": [], "rules": [], "tests": [],
  "seam_crossing": false,
  "status": "inferred"
}
```

#### Hop grammar

```
"<path/file.ext>[:<Symbol>] — <role>"
```

In **execution order**, separator is the em dash (` — `; ` - ` and ` – ` are also
accepted, but standardize on the em dash), symbol should exist in the file (prefer
`Class.method` over a bare line number).

#### Entry-point grammar

```
"[<kind>: ][<label> ]<path/file.ext>[:<Symbol>][ — <text>]"
```

`<kind>` is one of `http`, `command`, `event`, `cli`, `cron`, `other` (case-insensitive);
omit it and the kind defaults to `other`. Examples:

```
"http: POST /v1/books (src/api/views.py:BookViewSet)"
"command: src/domain/commands.py:RegisterBook — register"
"src/jobs/nightly.py:rebuild_index"
```

Use `entry_points` when a use-case genuinely starts somewhere specific (a route, a
command, a scheduled job); leave it empty and the **first resolved hop** becomes a
fallback entry point automatically (`docs/data-contract.md`, section 6.2) — this is the
normal path for a DDD-first registry with no routes yet.

When a route parser also maps the same file and symbol, your label is the one shown: the
parser's route is kept beside it (the `route` field, shown under the entry in the panel)
and both are merged into one entry point, together with the name of every use-case that
declared it (`docs/data-contract.md`, section 6.2). Declaring an entry point on a method
(`views.py:BookViewSet.list`) of a class the parser registered gives a second,
method-level entry that shares the class's route.

#### Optional: the call stack behind the hops

`hops` is the story of the flow; `frames` is the same flow as the call stack it really
is, including the steps the story skipped. It is an array of objects, each with an `id`,
the `parent` that called it, an `edge` saying how (`entry`, `call`, `queue`,
`on_commit`, `worker`, `inbound`, `other`) and a `hop` citation of the grammar above.
The pipeline derives the depth, caps each frame's status at the use-case's and checks
every edge against the import graph; `--strict` fails on a hop no frame cites. The full
key list and the five edge-proof states are in `docs/data-contract.md` sections 4.4 and
7.4, with a worked example under `tests/fixtures/stack-frames/`.

Frames are a **derived reading of the code, not a second thing to curate**: they are
produced outside this repository (by an agent or a script reading the code — no generator
ships here) and re-produced whenever a file one of the use-case's hops cites changes.
`--strict` catches a frame whose file is gone, a symbol a Python file is proved not to have
and a hop no frame cites; it does not catch a symbol missed in another language (a warning)
or a `fail` edge (a red row to read). Leave the key out entirely and nothing about your build
changes.

#### What `prep_data.py` checks — and what it does not

- It resolves the hop's **file** against the graph. A hop whose file does not resolve is
  dropped, and the tool prints the hop and the reason on stderr (file not found, or the
  file name is ambiguous), plus a per-use-case summary `N/M hops resolved`. Read the
  stderr: **the exit code is 0 even when every hop of a use-case was dropped**, so "it
  ran without error" proves nothing — what matters is that `hops=` in the final line
  matches what you wrote.
- A symbol after the colon that is not found prints `unverified symbol [...]` on stderr
  and does not drop the hop: `file.py:MethodThatDoesNotExist` still resolves, still counts
  toward the total, and still shows up on the map. `--strict` exits 3 for it when the file
  is Python and the build read it (`--repo`), and the map then lists it as a broken citation.
  In any other file it is only a warning: check the symbol yourself, in the file.
- With none of the accepted separators, the whole line becomes the citation and **the
  role disappears without a warning**. With a separator, the role is truncated at 140
  characters.

Of the fields above, the pipeline reads `name`, `actor`, `goal`, `entry_points`, `hops`,
`rules`, `seam_crossing` and `status` (section 4.1 of `docs/data-contract.md`). The rest
(`async_legs`, `failure_paths`, `tests`, and any extra key such as `notes` or
`preconditions`) are versioned documentation for humans and agents — worth the effort,
but the map does not render them.

### Epistemic status (the rule that is not negotiable)

- A new use-case written by a human without a full re-read: `inferred`.
- A use-case structured or checked by an agent pipeline: **at most** `agent-verified`.
- **`human-verified` only enters when a human has re-read the hops and blesses them —
  never by an agent, never as a default.**
- Found a use-case the code now contradicts? Mark it `outdated` in the PR (do not delete
  it — the divergence itself is information).

The v1 Portuguese status values (`verificado-humano`, `verificado-agente`, `inferido`,
`hipotese`, `desatualizado`) are still accepted as aliases and mapped silently to the
canonical English values above; new entries should use the English values directly.

In the viewer, the status dropdown in the use-case panel is a local draft
(`localStorage`, shown with `· local`); *export local statuses* opens the JSON
`{"<use-case name>": "<status>"}` snippet of your local changes to apply to the registry
via a PR. The versioned registry file is the only collective source of truth.

### What the status labels establish

The rule above is a house rule kept by review. This is what the current pipeline and
viewer actually do, so nobody reads more into a chip than it carries:

- **The registry can say `human-verified` directly.** `pipeline/usecases.py` accepts
  any of the five values (or a v1 alias) from the file and copies it into the map. No
  check asks who set it. The bundled fixture ships one `human-verified` entry that way.
- **Endorsement is not authenticated.** The viewer's dropdown offers `human-verified`
  to anyone as a local draft; the export snippet is plain JSON. Whether a human really
  re-read the hops is established by the pull request that applies the snippet, and by
  nothing else.
- **No reviewer identity, date or evidence is stored.** The registry schema has no such
  field and the viewer renders only the value. Extra keys on an entry (`reviewed_by`,
  `reviewed_on`, `evidence`, anything) are kept in the file and ignored by the pipeline
  (data contract §4.1), so a team may adopt its own; git history of the registry file
  records who changed a status and when.
- **A changed implementation does not change a status.** Every build copies `status`
  as written. The mechanical signals are on stderr: a hop whose *file* no longer
  resolves is **dropped** (`dropped [file not found in the extraction]: …`, and
  `--strict` exits 3), a hop whose *symbol* is no longer declared in its file is
  **warned** (`unverified symbol [...]: …`) but still counted and still drawn. `--strict`
  exits 3 for it too when the file is Python and the build read it (`--repo`). In any other
  file a renamed method under a `human-verified` entry is a warning you must read, not a
  build error; `pipeline/check.py` fails on both.
- **The header's commit and date are config values** (`commit`, `date` in
  `config/<repo>.json`), typed by hand. Nothing reads git. The live demo shows
  `0000000` because that is what `config/example.json` says.
- **Viewer status drafts live in one browser**, under the `localStorage` key
  `mtk:<repo>@<commit>:st`; they never reach the file and they stop applying when the
  config's `commit` changes. They become a versioned change only when someone pastes
  the exported snippet into the registry and merges it.

### Keeping a registry current

`pipeline/check.py` fails when a citation no longer resolves, as a pre-commit hook or a
GitHub action (README, *Keep the registry honest in CI*). It cannot tell whether the
explanation still holds. The routine for that part:

1. **Same PR.** A change to a file that a use-case cites touches the registry in the
   same pull request — a fixed citation, a new hop, a status set to `outdated`. The
   reverse index in the viewer (*Use-cases passing here* on the file) and
   `grep -n "<path>" data/<repo>/usecases.json` both tell you which entries to look at.
2. **Run the check.** `python pipeline/check.py --repo <repo> --ucs <registry>` names every
   citation to a file or symbol that is gone. A registry with a `usecases.lock.json` also
   fails when the cited code changed: re-read those use-cases, then `--seal`.
3. **Re-read against the extraction.** Select the use-case, open the Symbols scene of
   each hop's file, compare the hop list with *Calls* / *Called by*. Role text that the
   code no longer supports is a human find; nothing warns about it.
4. **Set the status by the rule.** Re-read and correct: keep it. Corrected by you
   without a second reader: `inferred`. Contradicted by the code and not yet rewritten:
   `outdated`, never deleted. A second reader who re-read the hops may bless
   `human-verified` in the PR.
5. **Bump `commit` and `date`** in `config/<repo>.json` before publishing a map, so the
   header says which revision it describes.

[`docs/first-use-case.md`](docs/first-use-case.md) shows the routine on one entry,
including what each kind of mistake prints.

### Adding a new repo

`config/<repo>.json` (copy `config/example.json` or `config/example-ddd.json`) +
`data/<repo>/usecases.json` (may start empty: `[]`). See `docs/data-contract.md` sections
3 and 4 for every key, and `schemas/config.schema.json` /
`schemas/usecases.schema.json` for editor validation.

## Contributing CODE

### Viewer (`viewer/template.html`)

- One single file, **zero external dependencies** (the only tolerated exception is the
  Google Fonts `<link>`; nothing else, no CDN — the artifact CSP forbids it). That `<link>`
  is the page's only network request and the viewer must stay fully functional when it
  fails: keep a generic fallback (`sans-serif`, `monospace`, `system-ui`) at the end of
  every `font-family`. No framework: vanilla SVG + DOM.
- Themes: every color goes through CSS tokens defined in the three theme blocks
  (`:root` light, the guarded `prefers-color-scheme: dark` media query, and
  `:root[data-theme="dark"]`). A color defined in only one block is a bug.
- Category palette: the slot colors were validated (color-vision-deficiency and contrast)
  in both themes — do not change a hex value without revalidating.
- Data arrives through the `__MATRYOSHKER_DATA__` placeholder (the injection point's
  stable internal name — never rename it: `inject.py` aborts if it is missing); the
  viewer knows nothing about any specific repo.
- Repo-specific logic inside the viewer is a defect. It belongs in `config/` or `data/`.
- Layout is deterministic: it may read only the embedded data and the layout constants —
  never the viewport, the clock, randomness, or measured text (`getComputedTextLength`).
  Estimate text width from the character count instead; the saved drag offsets are deltas
  over the base positions and are keyed per commit. The block between the
  `// --- pure layout geometry` markers must stay free of DOM and globals: a test extracts
  it and runs it under node (`tests/test_e2e.py`). The same goes for the block between the
  `// --- tree layout: ` markers (`tests/test_viewer_tree.py`).
- A tree never hides that it hides: whatever link a tree does not draw is counted on screen.

### Pipeline (`pipeline/*.py`)

- Pure Python standard library, 3.10+, no third-party runtime dependency ever. CLIs use
  `argparse`. Scripts write only to the paths the user names (`--out`,
  `--extract-out`, whose default `out/` is relative to the current directory) — never
  to a path of their own choosing inside the target repo. A user who points those
  flags inside the target repo gets files there; that is their call, not the script's.
- Every script keeps the
  `try: from _common import ... except ImportError: from pipeline._common import ...`
  pattern so both `python pipeline/x.py` and `python -m pipeline.x` work.
- All text — identifiers, docstrings, comments, CLI messages — is English.

### Adding an entry-point parser

1. Add a module `pipeline/entry_points/<name>.py` exporting
   `parse(files, class_file, options) -> (entries, outside, drops)` (see
   `docs/data-contract.md`, section 6.3, for the exact contract: what `files`, `class_file`
   and `options` are, and the shape of each returned `{"label", "kind", "path", "symbol"}`).
2. Register it in `pipeline/entry_points/__init__.py`'s `PARSERS` dict.
3. Have the parser ignore options it does not recognize, with a
   `warning: parser <name>: unknown option "<key>"` on stderr, and report what it could
   not map as `parser <name> (<file>): dropped [<reason>]: <what>`.
   Return one of the six declared kinds (`http`, `command`, `event`, `cli`, `cron`,
   `other`); `prep_extra.py` warns and coerces anything else to `other`, because the
   viewer renders only those six groups.
4. Add fixtures and tests under `tests/` exercising the parser against a small sample
   file (see the existing `django-drf` tests for the shape).
5. Document the new parser's config keys in `docs/data-contract.md` if you're proposing a
   contract change, or in the module docstring otherwise.

### Visual review harness (`tools/visual_review.py`)

A committed harness that builds the bundled fixture with both configs and drives the
result in a real browser, so the numbers in a PR body are reproducible instead of coming
from a throwaway script:

```bash
pip install -r requirements-dev.txt       # only for this harness; pytest alone is enough
                                          # for the test suite
python -m playwright install chromium     # one-off browser download
python tools/visual_review.py run
```

**What it writes, and where.** Everything goes under `--out`, which defaults to
`visual-review/` at the root of this checkout — a gitignored directory alongside `out/`
and `site/`, removed and recreated on every run, marked with a `.visual-review-out` file
so a crashed run never blocks the next one. Pass `--out /somewhere/else` to put it
anywhere; the harness refuses an `--out` inside the repository being *mapped*
(`examples/sample-drf`), which it never writes to. CI passes a path under the runner's
temp directory, so the checkout it tests is exactly the checkout `actions/checkout` made.

The directory holds the built demo HTML for both configs, one PNG per named state
(19 states × 4 runs — light/dark, `config/example.json` / `config/example-ddd.json`,
`en` / `pt-BR`), `metrics.json` and a Markdown `report.md` (world bounding box and aspect
per scene, drawn node/cluster/edge counts, cluster labels that overrun their box or
overlap another, entry points by kind, stars rows and how many read all zeros, page
errors, external requests, and which sidebar panels are present, open and how many rows
they hold). Run `python tools/visual_review.py list` for the run and state names.

**Where the pieces live.** `tools/visual_review.py` is the harness itself; beside it,
`tools/config.py` holds the run matrix and the canonical state list, and
`tools/probes.py` holds the two blobs of JavaScript that are evaluated inside the page
(they are strings, executed in Chromium, never imported by Python). Adding a state means
editing `config.py` and then `drive()`/`check_state()` in the harness.

Each state drives the UI and then asserts the condition its own name claims, so a change
to which panels start open moves a number in the table instead of breaking the run:
panels are opened by reading their state and clicking only if needed, never by a blind
toggle.

To show what your change moved, run it on the merge base and diff:

```bash
git worktree add /tmp/mtk-base "$(git merge-base HEAD origin/main)"
python tools/visual_review.py run --repo-root /tmp/mtk-base --out /tmp/vr-base
python tools/visual_review.py run --out /tmp/vr-head
python tools/visual_review.py diff --before /tmp/vr-base/metrics.json \
    --after /tmp/vr-head/metrics.json
git worktree remove /tmp/mtk-base
```

Playwright is a development dependency only: `pipeline/`, the viewer and
`python -m pytest -q` never need it. Screenshots are comparable within one environment;
fonts differ between environments (the Google Fonts request succeeds on a networked
runner and fails offline), so do not compare PNGs across machines. CI runs the harness on
every pull request into the runner's temp directory, puts the metrics table in the job
summary and uploads the output — including the built HTML — as a workflow artifact you
can download and open.

### Pre-PR checklist

0. Install the test dependency once: `pip install pytest` (the pipeline itself stays
   pure standard library; pytest is only needed to run the suite). The visual-review
   harness in step 6 needs Playwright and a browser download — install those from
   `requirements-dev.txt` only when you get to it.
1. Run the test suite: `python -m pytest -q` (the root `pytest.ini` points it at
   `tests/` and keeps it out of `examples/`, which is a fixture, not a test target).
2. Build the fixture and check the generated `<script>` parses as JavaScript:

   ```bash
   python pipeline/build.py --repo examples/sample-drf --config config/example.json \
       --ucs examples/sample-drf/usecases.json --out matryoshker.html --lang python
   python -c "import re;h=open('matryoshker.html',encoding='utf-8').read();open('check.js','w',encoding='utf-8').write(re.findall(r'<script>(.*?)</script>',h,re.S)[-1])"
   node --check check.js
   ```

3. Open the HTML and walk through the four scenes — Context, Packages, double-click a
   file for Symbols, and Flow (only visible with a use-case or entry point active) — in
   both themes (light/dark follows the host environment; toggle your system/browser
   preference, or force `data-theme="dark"` / `data-theme="light"` on `<html>` via
   devtools) and, if you touched anything in `UI_STRINGS`, in both languages
   (`config.lang`: `en` and `pt-BR`). Do it in both drawings, **tree** and **map**.
4. If you touched a sidebar panel, check it in both of its states: with data (entry points
   open by default, stars listing only files something points at) and without (a build made
   with no `--ucs`, where the entry-points section is absent and the stars list shows its
   empty-state message).
5. Use-case overlay: select a use-case, check the badges/arrows, and that Esc goes up one
   level at a time until the selection clears.
5. Flow sources: with a use-case selected, click an entry point in the sidebar (and, from
   Symbols, *call tree from here*) and check that Flow draws what you just picked; clear
   it with the crumb `×` and check that Flow falls back to the use-case; check that Esc
   still unwinds one level at a time.
6. Click a file from the overlay and check the *Use-cases passing here* block (the
   reverse index) — it is what breaks first when a hop → file link changes.
6. If you touched `viewer/template.html` or `pipeline/`: install the harness
   dependencies (see above), run `python tools/visual_review.py run`, and paste the
   metrics table (or the merge-base diff) into the PR body. It does not replace steps
   3–5 — those are you *looking* at the map, and no counter catches a map that is
   technically correct and unreadable. The harness makes the numbers you quote
   reproducible, and gives a reviewer 56 screenshots to eyeball.

Small, single-purpose PRs. Describe what changes for the map's user, not only what
changes in the code.

### Documentation in two languages

The English files at the root and under `docs/` are canonical. The current Portuguese
onboarding path is `docs/pt-BR/README.md` and `docs/pt-BR/first-use-case.md`; a PR that
changes what those two cover in English (the purpose, the demo tour, the sample build,
the first-use-case walkthrough, the status boundaries) updates them in the same change,
keeping every command and every promise identical. `docs/pt-BR/v1.3/` is the frozen
v1.3 snapshot and is not updated. The technical reference (`docs/data-contract.md`, the
ADRs, the rest of this file) is English-only.
