# Changelog

All notable changes to this project are documented in this file.

## [Unreleased]

### Added

- **A freshness gate for the registry.** `pipeline/check.py` fails when a use-case cites a
  file or a symbol the code no longer has, whatever its status; marking it `outdated` is
  the way out. It needs Python and git, no Node and no extraction. `.pre-commit-hooks.yaml`
  and `action.yml` make it one line in another repository. Opt-in on top of it: `--seal`
  fingerprints the code each verified use-case cites, and a later change to that code fails
  the check until someone re-reads it; `--require-lock` makes that mandatory. Data contract,
  section 10.7.
- **The gate checks what a name means once its module has run**, seals every statement
  behind it without touching a string, excuses only a use-case marked `outdated` as a whole
  (and so does `--strict`), applies only the exclusion files the commit carries, and no
  longer takes a comment for a symbol. The map lists the citations that broke
  (`ucs[].broken`).
- **One rule says what a citation resolves to**, for the build, `--strict` and the gate.
  `--strict` now fails on a symbol a Python file does not have, and an entry point that
  names one is marked instead of offering a call tree. `del A.run` or `A.run = None` after
  the class takes the method away; a seal covers every test a declaration sits under and
  which branch of each it is in, so a lock with a declaration under an `if`, a `try`, a
  `with`, a `match` or a loop has to be sealed again. `check.py --html` compares every
  citation as written, in order: rebuild the map once. A registry, config or lock that is
  a symbolic link is refused.
- **A seal covers a declaration that starts where the header of its branch ends**: a
  decorated function that is the first statement under an `if` or a `try`, and a statement
  written on the line of the header and continued below. A lock that cites one has to be
  sealed again.
- **The gate reads an exclusion pattern that ends in `/**/`, or that has a backslash before
  a slash, as the extractor does**: `a/**/` leaves out everything under `a`, so a citation
  into it fails the gate as it fails `--strict`, and `a\/` leaves out nothing in `a`, so a
  citation into it passes both.
- **The action takes `config` and `lock`**, for a config or a lock file that is not beside
  the registry, as the hook takes `--config` and `--lock`.
- **Search finds routes and use-cases**, ranks exact names first, finds a route from a
  pasted URL and always says how many results it left out. The entry points panel gains a
  filter, and the routes of one view are folded under it.
- **Every scene can be drawn as a tree**: folders, files, symbols, call trees and use-cases.
  Lines are as thick as the imports or calls they stand for, a click on a box or a line
  explains it, a double click starts the tree there, and Ctrl+F finds a box even in a
  closed branch. A tree draws one line into each box, so the page always says how many
  of the links it draws, and a click on a box draws its own. Data contract, section 13.8.
- **A button puts the boxes back** after they were dragged or opened, in a tree or on the map.
- **Help**, in the header: what the levels, the concepts, the statuses and the lines mean, and
  what the mouse and the keyboard do.
- **The Symbols scene shows who calls the file**, not only what it calls.
- A legend for the solid and dashed edges of the stack view, and an explanation on hover.
- **A `hop_path_prefixes` entry written with `\` is the same folder as with `/`**: a path
  behind it resolves, and one that also exists elsewhere is ambiguous.

### Changed

- **Python calls and imports are read from the syntax tree** (`pipeline/pyindex.py`).
  Imports inside functions, names re-exported by `__init__`, inherited methods and classes
  handed over as arguments (the usual way to dispatch a task) now make edges. *Called by*
  lists callers from other files, and both ends of an edge always show it. The order of
  assignments and the class of the object count, and the build says on stderr which names it
  left without an edge because they may mean two things. Expect more edges and different
  *Stars* on the same code.
- **Routes say nothing where the url configuration does not decide.** A list of two
  patterns given to `include` keeps both; a url list changed through a second name
  (`backup = urlpatterns`), in a module or in a router's `get_urls`, is read as Python runs
  it. A list handed to code that is not followed, an `@action` whose `detail` is computed
  and a converter whose `to_python` may refuse are no longer guessed: the first two are
  drops that leave an unknown in their place, the third an empty `rx`.
- **A router that is not the REST framework's own gives no definite address.** A nested
  router called through an alias, a subclass or keyword arguments keeps its routes under
  the parent's registration, and the routes of any router whose constructor is a library's,
  or the project's own `__init__`, carry an empty `rx` instead of a pattern that was
  guessed.
- **Search names no later route for an address an unread one may take.** A route under a
  prefix the source does not show (a nested router, `i18n_patterns`, a viewset registered
  at a computed prefix) says how its pattern begins (`under`, a fifth item of `routes`), and
  for every address that begins so the page says that this route may answer first, instead
  of naming the fallback written after it. Data contract, sections 6.1, 6.5 and 13.7.
- **Python edges say nothing where the source does not decide.** An object made in sight
  wins over its annotation; an annotation several classes implement leaves a mention of the
  annotated class, a name bound in code that may not run makes no edge, and both are
  reported, as is a method read while its module is imported and changed further down
  (`del A.run`); a call on an attribute of a function is a mention; an absolute import
  leads only where Python would look (new config key `python_roots`). One inherited method
  read on an object of either of two classes (`Left().go if flag else Right().go`) is a
  mention too, and is reported with both. So is a method the object may hold another value
  for (`self.go = other` in a method of its class), reported with that value; a `self.go()`
  keeps its edge for the classes that assign nothing.
- **Python edges follow the object and the start of the program.** `super(Class, self)` and
  a named base start where Python does; `on` tells classes of the same name apart by file; a
  nested function its host does not call leaves mentions, except one given to Django's
  `transaction.on_commit`; an import that depends on where
  the program starts, or on pytest's `pythonpath` outside the tests, has no edge and is reported.
- **Calling a class leads to the constructor that runs.** A constructor inherited from a
  class of the map has an edge of its own (`Base.__init__`, for the class that was called;
  a mention when a `__new__` of the map, which may give another object, comes before it),
  and a class one of whose inherited methods was called is a mention there
  (`k: "ref"`, `via`), so its call tree no longer opens a constructor nothing ran.
- **A citation means the path it says.** `old/views.py:run` used to fall back to any other
  `views.py` when the file was gone; now it is dropped, and the reason names the other file.
  When the cited file is missing, a file mentioned in the role no longer takes its place. A
  bare file name is a file at the root, and with `hop_path_prefixes` a path that is two
  files is dropped as ambiguous. A registry that relied on either has to write the whole path.
- **The `django-drf` parser follows the whole url configuration** instead of matching two
  regular expressions: `include()`, routers under any name, function views, `@action`,
  nested and merged routers, real mount points from `ROOT_URLCONF`. It emits one entry per
  method and route. `files` may be empty; `route_prefix` now applies only to files the
  project does not mount. Expect more entry points.
- **The page opens as a tree, in *Context***. The map of before is one click away, on the
  switch at the top right.
  method and route, in the order Django tries them, and leaves out (and names on stderr)
  the ones Django never reaches. `files` may be empty; `route_prefix` now applies only to
  files the project does not mount. Expect more entry points.
- **A route says what its address takes.** Where the address alone would mislead, a route
  carries a pattern that Python and JavaScript read alike, and addresses answered outside
  the project come in their place as `outside_routes`. A router's own `get_urls`, list
  changes by place and constants in `include` are followed like Django runs them; what
  cannot be followed is a drop, never a silence or a failed build. Data contract, 6.4, 6.5.
- **The call tree of an entry point starts at its method.** Two actions of the same view no
  longer draw the same tree. A name that is only mentioned is a leaf on a dashed line and is
  not followed as a call. It opens at a readable size.
- **A call tree follows the class of the object.** Where the code of a base class says
  `self.go()`, the tree of a subclass draws the `go` of that subclass and not the other one
  as well, at any depth, and *Called by* names the classes each call holds for. A pasted
  address opens the first route that really takes it, and the search says so when that
  route is outside the map or cannot be read.
- **The search claims an address only when a route takes it as typed**, case and final
  slash included; otherwise its first line says that what follows only looks like it. An
  entry point that cites a name its file does not have says why and draws no tree, and two
  classes of one name in two files no longer share a call tree.

### Fixed

- An entry point cited by the name of a method alone (`app.py:work`), or through a class
  that inherits the method (`app.py:Sub.hook`), drew a call tree of one box. The first is
  one entry with `Owner.work`; the second says where the method is declared and starts there.
- A pasted address with `%XX` in it (`/caf%C3%A9/`) was matched as written, not as the
  framework reads it, and opened the route that takes anything instead of `café/`.
- A class declared under `if`, `try` or `with` at module level was missing from the map.
- A name in the code containing `<!--<script>` stopped the map from opening.

## [1.5.0] - 2026-09-18

### Added

- **Added — call-stack frames for a use-case.** A registry entry may now carry `frames`
  beside its `hops`: the same flow, told as the call stack it really is, each frame
  naming the frame that called it and how (`entry`, `call`, `queue`, `on_commit`,
  `worker`, `inbound`, `other`). The pipeline resolves a frame citation exactly like a
  hop, derives its depth from the parent chain, caps its status at the use-case's, and
  checks every edge against the extractor's import graph in five states — `entry`,
  `same_file`, `import`, `unprovable` (an inbound call or an `other` boundary is not
  something an import graph can speak about) and `fail`: a call, a queue publish, a
  commit hook or a worker pick-up the import graph does not back. It also enforces the invariant that every hop is a frame, and
  `--strict` now fails on a hop no frame cites or on a frame that had to be dropped.
  In the viewer, such a use-case still opens as levels; a toggle beside the title swaps
  to the stack view, which draws one indented row per frame with its edge, the
  registry's own words and the edge check, and starts a new stack under a rule when a
  worker picks the flow up. `frames` is optional in every sense: a registry without it
  produces exactly the `data.json` bytes it did before. See `docs/data-contract.md`
  sections 4.4, 7.4 and 13.5, and `tests/fixtures/stack-frames/` for a worked example.

- **Added — onboarding docs.** The README now opens with the question the tool answers,
  links the live demo (`https://devanomaly.github.io/matryoshker/`) with a screenshot of
  a selected use-case, and walks through the viewer in five steps using the controls'
  real names. `docs/first-use-case.md` adds one use-case to the bundled fixture end to
  end — the files read, the entry, why each hop belongs, the status choice, the build
  counters, what a wrong symbol and a wrong file print, what a reviewer checks, and what
  to revisit when the code changes. `CONTRIBUTING.md` gains *What the status labels
  establish* (what the pipeline does and does not check about `human-verified`,
  reviewer identity, freshness, the header's commit) and *Keeping a registry current*;
  `QUICKSTART.md` states which output paths the user controls and how to start with no
  registry. `docs/pt-BR/README.md` and `docs/pt-BR/first-use-case.md` are the current
  Portuguese onboarding path; the v1.3 Portuguese snapshot moved, unchanged, to
  `docs/pt-BR/v1.3/`. The prior-art paragraph moved below the adoption path and no
  longer claims that no other tool offers the combination.

- **Fixture registry: a sixth use-case with a fan-out.** `examples/sample-drf/usecases.json`
  gains *Desk clerk starts a loan and gets one of three outcomes* (`inferred`): the same
  request as *Member borrows a copy of a title*, told from the desk and ending at the
  fork where `LoanService.checkout` picks `MemberSuspended`, `LoanLimitReached` or
  `Loan`, written with the `branch:` and `seam:` role prefixes so the demo — and the
  README's second screenshot — shows a Flow fan (`3a`, `3b`, `3c`) and a dashed seam
  edge. The demo build now reports `ucs=6 hops=38` and `entry_points=9`.

- **Visual review harness** (`tools/visual_review.py`): one command builds the bundled
  fixture with both bundled configs and drives the result in a real browser, writing a
  PNG per named state (14 states across light/dark, `config/example.json` /
  `config/example-ddd.json` and `en` / `pt-BR`) plus a machine-readable `metrics.json`
  and a Markdown `report.md`. `visual_review.py diff` renders the before/after table of
  what a change moved, which is what a pull request should quote. Playwright is a
  development-only dependency, now declared in `requirements-dev.txt`; `pipeline/`, the
  viewer and the pytest suite are unaffected.

- **CI** (`.github/workflows/ci.yml`): a `visual review (ubuntu)` job builds both demo
  maps from the committed golden extraction (no Node), writes the metrics table into the
  run's job summary and uploads the HTML, screenshots and metrics as a workflow
  artifact. It needs no permissions beyond the existing `contents: read`, writes only
  under the runner's temp directory, and carries a 20-minute timeout.

- **Hop fan-out in the Flow scene** (#9). A hop whose role opens with `branch:` / `ramo:`
  is a *sibling* — one of N alternatives chosen at the preceding hop — not a step after
  it. A consecutive run of them now occupies one level, drawn side by side between its
  selector and its reconvergence, with edges as the cartesian product between consecutive
  levels. **Numbering is by level**: the siblings are labeled `Na`, `Nb`, `Nc`. The map
  overlay applies the same grouping.

- **`ucs[].hops[].k`** in `data.json`: `"branch"` or `"seam"`, derived from the role
  prefix (`branch:`/`ramo:`, `seam:`/`costura:`, matched case-insensitively and only at
  the start of the role) and **omitted** when there is none, so the prefix vocabulary
  lives in `pipeline/usecases.py` alone and the viewer never re-parses role text.
  Documented in data-contract §5.1 and §7.4.

- A `seam:` / `costura:` hop's *incoming* edges are drawn dashed; fan edges stay solid,
  and the two compose.

### Fixed

- **The Flow scene now follows the selection you made last.** With a use-case
  active, choosing an entry point (or *call tree from here* in the Symbols scene) updated
  the crumb, the detail panel and the sidebar highlight while Flow kept drawing the
  use-case chain. The use-case overlay and the entry-point lens still coexist everywhere
  else — Context keeps its documented lens precedence — and clearing one makes Flow fall
  back to the other. Clicking an entry point while the Flow scene is open now redraws Flow
  in place instead of jumping to Packages, and a new Flow source refits the view. See
  `docs/data-contract.md` section 13.4.

- **A route parser no longer erases a hand-written entry-point label.** Entry points that
  land on the same file and symbol are now merged instead of collapsed onto the first
  source: the label declared by a use-case wins over the one a parser generated, the
  parser's route is kept in the new `route` field, and the new `ucs` field lists the
  use-cases that enter there. The entry-points panel shows both, and the entry-point
  detail links to each use-case. `meta.contract` stays `2` (see
  `docs/data-contract.md` section 15.1).

- **Stars panel**: a file now needs at least one use-case, one inbound import or one inbound
  call to be listed; the list is no longer padded to 20 with all-zero files, and the badge
  counts what is shown. Rows whose base name repeats show their parent folder. When nothing
  qualifies the panel says so instead of showing an empty box, and a long label wraps
  inside its row instead of overflowing the panel.

- **Entry points panel** starts expanded when the map has entry points (it stays completely
  hidden when it has none).

- **Docs**: README, QUICKSTART, CONTRIBUTING and their Portuguese mirrors under
  `docs/pt-BR/` now state that the generated page makes exactly one external request — the
  Google Fonts `<link>` — and works fully without it.

- **The generated HTML declares its character encoding.** `viewer/template.html` carried
  no `<meta charset>`, while a generated map carries hundreds of non-ASCII bytes — the
  middle-dot separator, em dashes, ellipses, arrows and every accented character of the
  pt-BR `UI_STRINGS` table. A browser therefore had to guess the encoding. Served over
  HTTP without a `charset` in the `Content-Type` — which `QUICKSTART.md` documents as a
  supported way to publish a map — Chromium falls back to windows-1252 and the whole UI
  renders as mojibake (`pan Â· drag`); opened from `file://` the guess is usually right
  but not reliably so. The declaration is now the first line of the template, inside the
  1024-byte window a browser prescans.

- **Packages scene used a sliver of the canvas and its cluster labels overlapped.** The
  clusters were shelf-packed against a hardcoded 1500-unit width, so a typical repo
  produced a single horizontal row (the bundled demo measured 832 × 79 world units,
  a 10.5:1 strip), and the cluster label was drawn with no width constraint, running
  over the neighbouring cluster's label (up to 47px on the bundled demo). Clusters are
  now packed into a compact grid whose shelf width is derived from the packed content
  (total area × a target aspect ratio), each box is as wide as the wider of its node
  grid and its label, and a label that still does not fit is clipped with an ellipsis
  and carries the full name as a tooltip. The bundled demo now measures 464 × 340
  (1.37:1) with no overlap; a synthetic 457-file, 41-cluster repository measures 1.24:1
  instead of 3.41:1, with its worst label overrun down from 122px to zero.

- **Context scene** was packed against its own hardcoded 900-unit width (a 4.8:1 strip
  for the demo, a 0.5:1 column for a large repo); it now uses the same content-derived
  packing (1.66:1 and 1.38:1 respectively) and sizes its boxes with the same
  deterministic text estimate, which also keeps localized file counts and long or East
  Asian folder names clear of the hide-folder `×`.

- **The visual-review harness loads its own `config.py` and `probes.py` by path.**
  Both names are generic, and `pipeline/config.py` already exists: whenever `pipeline/`
  preceded `tools/` on `sys.path`, `from config import RUNS, STATES` resolved to the
  wrong module, and the `try/except ImportError` beside it could not repair that — the
  wrong module was already in `sys.modules`, so the retry raised the same error. Every
  documented invocation put `tools/` first and was unaffected.
- **`metrics.json` schema is now 2.** `by_status` gained an `unknown` bucket, so a
  `metrics.json` written before that has a different key set; `visual_review.py diff`
  now says "rows may not be comparable" instead of showing the added key as though the
  fixture had moved.

### Notes

- **Backward compatible.** The registry format is unchanged and the prefix stays verbatim
  inside `r`. A registry that uses no role prefixes emits no `k`, keeps its `1..N`
  numbering, and produces a byte-identical `data.json`.

- The use-case detail panel is deliberately unchanged: it lists the registry's own lines
  in JSON order, prefix visible, which is what an author needs when correcting the file.

- Known limitations of this version are listed in data-contract §5.1: no nesting; two
  independent adjacent lateral alternatives merge into one fan of two; a sibling that
  terminates mid-chain is still drawn reconverging; the file-level map overlay cannot
  show a fan whose siblings live in the selector's own file.

- **Existing maps.** Cluster base positions changed, so a saved arrangement (`mtk:<repo>@<commit>:pos`, kept
  per commit) will appear moved on an existing map. Node dragging, the per-use-case
  Packages arrangement, the hidden-folder list and the status drafts are unaffected and
  their `localStorage` keys are unchanged.

## [1.4.0] - 2026-09-05

First public release.

This release brings the internal v1.3 pipeline to the v2 data contract
(`docs/data-contract.md`) for open-source use:

- **Entry points**: a repo-agnostic entry-point model (`http`, `command`, `event`,
  `cli`, `cron`, `other`) replaces the v1 Django-only `endpoints` key. Entry points can
  come from a configured route parser, from a use-case's declared `entry_points`, or —
  when a use-case declares none — as a fallback derived from its first resolved hop.
- **`pipeline/entry_points/`**: a small parser registry (`get_parser`,
  `merge_entry_points`) with one bundled parser, `django-drf`, replacing the hardcoded
  `--urls` flag and `/v1/` route prefix.
- **English data-model keys, with v1 Portuguese aliases accepted**: `name`/`actor`/
  `goal`/`rules` (aliases `nome`/`ator`/`objetivo`/`regras_envolvidas`); canonical status
  values `human-verified`/`agent-verified`/`inferred`/`hypothesis`/`outdated` (aliases
  `verificado-humano`/`verificado-agente`/`inferido`/`hipotese`/`desatualizado`).
  Existing v1 registries keep working unchanged.
- **`pipeline/build.py`**: a single-command orchestrator for the whole pipeline
  (extract → prep_data → prep_extra → inject), with `--strict` support and per-step
  stderr announcements.
- **`config.lang`**: the viewer's UI language is now a config field (`en` default,
  `pt-BR` also supported) instead of being hardcoded.
- **`config.hop_path_prefixes`**: citation-resolution prefixes are now configurable per
  repo instead of hardcoded (`v1/`, `src/`) in `prep_data.py`.
- **JSON Schemas** (`schemas/config.schema.json`, `schemas/usecases.schema.json`,
  draft-07) for editor support and CI validation, kept in sync with the data contract.
- **Test suite** (`tests/`): unit tests for the config/use-case loaders, citation
  parsing, entry-point merging and the `django-drf` parser, plus an end-to-end test that
  runs the whole pipeline against a bundled fixture and checks the embedded object.
- **CI** (`.github/workflows/ci.yml`): the test suite runs on Python 3.10 and 3.12, on
  Ubuntu and Windows, on every push and pull request.
- **Public fixture** (`examples/sample-drf/`): a small Django/DRF library-lending app
  with a matching `usecases.json` at every epistemic status, replacing the internal
  target repo used during development. `.github/workflows/pages.yml` builds this
  fixture and publishes it to GitHub Pages.
- Documentation rewritten in English (`README.md`, `QUICKSTART.md`, `CONTRIBUTING.md`);
  the v1.3 Portuguese originals are kept as a snapshot under `docs/pt-BR/`.

See `docs/data-contract.md` section 15 for the complete v1.3 → v2 migration checklist.
