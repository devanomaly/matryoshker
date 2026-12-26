# Roadmap

These are candidate issues, not commitments with a date. Each is independent; pick
whichever is interesting and open an issue to discuss the approach before a large PR.

## 1. Use-case composer in the viewer

Today, adding a use-case means hand-editing `data/<repo>/usecases.json` and hoping the
hop citations resolve (see `CONTRIBUTING.md` and `docs/data-contract.md` section 5). A
guided form inside the viewer — name/actor/goal/status, hops built by autocomplete over
the graph itself (so a `file:Symbol` pair is validated the moment it is chosen, not after
a `prep_data.py` run) — would remove the unverified-symbol problem at the source and turn
registry authoring into a UI flow. The output would still be a JSON snippet meant for a
PR against the versioned registry; the viewer never writes it directly (section 4 of the
data contract: "the viewer never writes it").

## 2. Done: `pipeline/check.py`

The gate exists, with a pre-commit hook and a GitHub action (section 10.7 of the data
contract). What it does not do yet: tell whether the *graph* inside a published HTML is
current, which takes a rebuild.

## 3. Per-branch generation in CI

`.github/workflows/pages.yml` builds one map (the `main` branch of the bundled fixture)
on every push. Building and hosting one map per branch or per PR — a real
branch-preview workflow — would let reviewers see the map reflect the change being
reviewed, not just what already landed on `main`.

## 4. More entry-point parsers

The only bundled parser is `django-drf` (`pipeline/entry_points/django_drf.py`), which
follows a Django url configuration. Other frameworks (FastAPI, Flask, Express, Rails
routes, ...) are all open. The most useful next one may not be a framework at all: a parser
that reads an **OpenAPI document** would serve any project that publishes one, whatever it
is written in, and would need only a way to tie each operation to a symbol. See `docs/data-contract.md` section 6.3 for the parser interface
(`parse(files, class_file, options) -> list[dict]`) and
`.github/ISSUE_TEMPLATE/new-entry-point-parser.md` for what a proposal should include.
