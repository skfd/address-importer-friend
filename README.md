# address-importer-friend

[GitHub](https://github.com/skfd/address-importer-friend) · MIT licensed

The engine of the address-import family: reads a city's address points from an
[`ontario-address-changes`](https://github.com/skfd/ontario-address-changes)
tracker SQLite DB, conflates them against live OSM data, routes questionable
items to a human reviewer via a web UI, and uploads approved candidates to
OpenStreetMap (dev sandbox by default). Every auto and manual action is
written to an append-only audit log.

This repo holds **only the tool**. Each city is a thin sibling checkout
carrying its `config.toml`, `.env.*`, and `data/` (tool.db, tiles, caches),
selected at launch with `--city-dir`:

| City checkout | Status |
|---|---|
| [`toronto-2-address-import`](https://github.com/toronto-maps/toronto-2-address-import) | Initial import complete (2026-05-13 → 2026-05-28, ~449k addresses); monthly maintenance |
| [`hamilton-address-import`](https://github.com/skfd/hamilton-address-import) | Onboarding — city #2 |

Forked 2026-08-13 from
[`toronto-2-address-import`](https://github.com/toronto-maps/toronto-2-address-import)
with full history — commits before the fork point describe the Toronto
checkout this engine grew out of; its import milestones are tagged
(`import-start`, `import-complete`, `maint-1`, `maint-2`). The multi-city
design discussion lives in [`future-work/multi-city/`](future-work/multi-city/).

## Terminology

**Candidate** and **AddressMatch** are synonyms — both refer to one row from
the input CSV paired with its OSM lookup result, the unit flowing through the
pipeline. Code, DB schema, and templates use `candidate`; discussion and new
docs may use either term. Each one carries three orthogonal axes:

- **`verdict`** — what conflation decided (`MATCH`, `MATCH_FAR`, `MISSING`, `SKIPPED`)
- **`status`** — what the operator decided (`OPEN`, `APPROVED`, `REJECTED`, `DEFERRED`); `AUTO_APPROVED` is a synthetic status the review queue derives for clean MISSING rows that bypass manual review
- **`stage`** — where it sits in the pipeline (`INGESTED`, `CONFLATED`, `CHECKED`, `REVIEW_PENDING`, `APPROVED`, `REJECTED`, `UPLOADED`, `FAILED`, `SKIPPED`)

A **Run** is one execution of the pipeline (produces many candidates) and is
also the unit of upload — one run becomes one OSM changeset.

## Setup

1. **Python 3.11+** (uses `tomllib`).
2. From the project root:
   ```bash
   python -m venv .venv
   .venv\Scripts\activate    # PowerShell / cmd
   pip install -e ../accordeur
   pip install -e .
   ```
   `accordeur` is the family's shared conflation core — the street normalizer
   this engine and `address-beholder` must agree on. It is a sibling checkout
   (<https://github.com/skfd/accordeur>), not a published package, so it is
   installed from its path rather than declared as a dependency.
3. **Register an OAuth2 application** on the OSM dev server:
   - Log into <https://master.apis.dev.openstreetmap.org/>.
   - My Settings → OAuth 2 applications → **Register new application**.
   - Name: anything (e.g. `t2-address-import-dev`).
   - Redirect URI: `http://127.0.0.1:5000/oauth/callback` (OSM rejects `localhost` as non-HTTPS).
   - Permissions: tick **read user preferences**, **modify the map**,
     **comment on changesets**.
   - Save; copy the resulting Client ID and Client Secret.
4. **Create `.env.dev`** (copy `.env.dev.example`) and fill in:
   ```
   OSM_CLIENT_ID=...
   OSM_CLIENT_SECRET=...
   FLASK_SECRET_KEY=<any random string>
   FERNET_KEY=<generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())">
   ```
   For prod, also create `.env.prod` from `.env.prod.example` with a separate
   set of OSM creds (registered on real OSM, not the dev sandbox) and its own
   freshly generated `FERNET_KEY`.
5. Steps 3–4 happen **in the city checkout**, not here: each city dir carries
   its own `.env.dev` / `.env.prod` and `config.toml` (start from
   [`config.example.toml`](config.example.toml)).

## Run

```bash
python run.py --city-dir ../toronto-2-address-import
```

Then visit <http://localhost:5000/>. `--city-dir` (or the `T2_CITY_DIR` env
var, which `python -m t2.*` entrypoints also read) selects the city checkout;
everything the run touches — config, credentials, tool.db, tiles, the OSM
extract — lives there, so two cities can never interleave state.

## Targeting dev vs prod OSM

The tool defaults to the OSM **dev sandbox**
(`master.apis.dev.openstreetmap.org`). The header shows a `DEV` / `PROD`
badge so you always know which server uploads will go to.

Selection is via the `--env` flag on `run.py` (default `dev`):

- **DEV (default):** loads `.env.dev` → `master.apis.dev.openstreetmap.org`
- **PROD:** loads `.env.prod` → `api.openstreetmap.org`

Each server has its own OAuth2 application registry, so a prod run also needs
a prod-side `OSM_CLIENT_ID` / `OSM_CLIENT_SECRET` — register a second app on
<https://www.openstreetmap.org/oauth2/applications> with the same redirect URI.

To launch against prod:

```bash
python run.py --prod        # or: python run.py --env prod
```

That's the only switch — `run.py --prod` is what flips the tool to production.
The standalone CLIs (`scripts/run_one_tile.py`, `python -m t2.run_for_all`,
`osm_refresh`, `tiles_build`, the static-export scripts) never touch the OSM
API for uploads, so they always run against dev and take no `--env` flag.

All config — `OSM_API_BASE`, `OSM_CLIENT_ID`/`OSM_CLIENT_SECRET`,
`OSM_REDIRECT_URI`, `FLASK_SECRET_KEY`, `FERNET_KEY` — is read **only** from
the selected `.env.{dev,prod}` file; the tool reads no environment variables
for these. To point at a different server (a local OSM instance, a staging
host), edit the relevant `.env` file (or create a third one).

OAuth tokens (and transient PKCE verifiers) are stored **outside** the database
in `data/osm_auth.json` (gitignored, Fernet-encrypted), so a published DB
snapshot can never carry credentials. Only one token set is stored at a time, so
switching env requires re-authorizing on the new server. Each env file gets its
own `FERNET_KEY` — they don't need to match.

The Geofabrik extract (Stage 2 read source) is the same in both modes — there
is no dev-server slice from Geofabrik, and the dev sandbox has no realistic
Toronto data anyway. Only the upload target changes.

## Local OSM extract (default source)

Stage 2 reads addresses from a locally-cached city extract instead of
querying Overpass every time. First-time setup:

```bash
python -m t2.osm_refresh
```

The PBF is not downloaded here. Every project under `~/Code` shares one store
of OSM extracts, `~/Code/.osm-data` (override with `OSM_DATA_DIR`), owned by
osm-extracts (`~/Code/osm-extracts`) — clone it beside this repo, or point
`OSM_EXTRACTS_TOOL` at its `osm_extracts.py`. A refresh runs
`osm_extracts.py fetch` for `[osm] pbf_url` (the URL's basename names the region,
`ontario-latest.osm.pbf` → `ontario`), which HEAD-checks Geofabrik and downloads
the Ontario PBF (~1 GB) only if it changed. The refresh then reads
`ontario/latest.json`, filters the dated file it names
(`ontario-2026-10-02.osm.pbf`) to `addr:housenumber`-tagged features clipped to
`[osm] city_bbox` in `config.toml`, and writes `data/osm/<slug>-addresses.json`
(`[city] slug`) + a `meta.json` sidecar recording that file and its sha256. Stage 2
then just bbox-clips that JSON per run — no network, sub-second. The building
outlines the unit-shape auto-judge reads come from the same recorded file; the
store keeps 14 days of extracts (plus the newest two and pins), so once it is pruned they fall back to the
latest and the `/osm` page says the extract wants a refresh.

Re-run whenever you want a fresher snapshot. If the extract was already
filtered from the store's latest PBF, the filter is skipped; pass `--force` to
have the store re-download regardless and re-filter. `--rebuild` re-filters the
recorded PBF without fetching. `--dry-run` only compares the extract with the
store's latest.

You can also trigger a refresh from the web UI at <http://localhost:5000/osm>.
The page shows the extract's freshness, element counts, sha256s, and tails
`data/osm/refresh.log` so you can watch progress. The button spawns the same
CLI as a detached subprocess, so Flask stays responsive while the download
runs.

To fall back to live Overpass queries (e.g. bbox experiments outside
`city_bbox`), set `[osm] source = "overpass"` in `config.toml`.

## Tile layer (run area picker)

Toronto is too big to pick by typing lat/lon, so the tool precomputes a tile
layer you can click on. Generate it once with:

```bash
python -m t2.tiles_build
```

This downloads the polygon layer named by `[city] neighbourhoods_url` — for
Toronto, the City's 158-neighbourhood layer from
[Open Data](https://open.toronto.ca/dataset/neighbourhoods/) — counts active
source addresses inside each polygon, quadtree-splits any neighbourhood with
more than 500 addresses, then merges any tile under 250 addresses into a
border-sharing neighbour (soft ceiling 500, hard ceiling 750) so the operator
never reviews a near-empty tile. The result (~1,300 tiles, 250–750 addresses
each) lands in `data/<slug>/tiles.json` + a `data/<slug>/tiles/meta.json` sidecar.
Regenerate when a new source snapshot lands.

A city with no such layer leaves `neighbourhoods_url` empty. The builder then
skips the download and quadtree-splits `[osm] city_bbox` directly, naming the
tiles after `[city] name`. Same splitting and merging, so tiles stay in the
same 250–750 band; they are just named `Hamilton-1`, `Hamilton-2`, … instead of
after neighbourhoods.

**Freezing the tiles.** A rebuild gives every tile a new id, so the runs made
on the old tiles lose their tile. Once a city has runs to keep, freeze its
tiles instead of rebuilding them:

```toml
[tiles]
frozen = "Import announced 2026-11; runs are tied to these tile ids."
```

`tiles_build` then refuses to run (`--dry-run` still works) and `tiles.json`
stays as it is. New source rows inside a tile still show up in runs: a new run reads
candidates by its tile's polygon at the current snapshot. Only the address
counts shown on `/map` go stale.

The dashboard's **Pick on map** button opens `/map` — click any tile to land
on its detail page, which lists prior runs on that tile and has a "Start new
run" form pre-filled with the tile's bbox. The manual bbox form on the
dashboard remains as an escape hatch for arbitrary rectangles.

## First end-to-end run

1. **Create a run** from the dashboard. Either **Pick on map** and click a
   tile, or type a small downtown rectangle like
   `(43.645, -79.42, 43.665, -79.39)` into the bbox form.
2. On the run page, click the four pipeline buttons in order:
   **Ingest → Fetch OSM → Conflate → Run checks**.
3. Open the **Review queue** — items flagged by any enabled check land here.
   Approve, reject, or defer each. MISSING candidates with no flags are
   auto-approved; MATCH candidates are auto-skipped.
4. Back on the run page, scroll to the **Upload** card and pick one:
   - `Upload to OSM` opens a changeset on the dev server, uploads the
     osmChange diff, and closes the changeset. Visit `/oauth/start` first
     if you haven't authorized yet.
   - `Download .osm (JOSM)` writes a `.osm` file with the run's APPROVED
     candidates; open it in JOSM and upload via JOSM's own auth, then click
     `Mark uploaded (JOSM)` back on the run page.
5. The **Audit log** at `/runs/<id>/audit` shows every event.

## Resumability

Every candidate has a `stage` column. Killing the process mid-run and
restarting is safe — each stage skips work already done:

- Re-running **Ingest** only adds new rows (`INSERT OR IGNORE`).
- Re-running **Fetch** reuses the cached `data/<slug>/osm_current_run<id>.json`.
- Re-running **Conflate** resumes from any candidate still at `INGESTED`.
- Re-running **Checks** skips any `(candidate, check_id, check_version)` that
  already has a result row. Bump a check's `version` in code to force rerun.
- **Uploads** look up prior changesets by their `import:client_token` tag
  before opening a new one.

## How conflation decides

Match targets are **pure address nodes** (`addr:housenumber` + no POI tags) and
**polygons** (ways/relations with an address — typically buildings, including
amenity-tagged footprints like a hospital).

**POI nodes** (nodes carrying `amenity`, `shop`, `office`, `tourism`, `leisure`,
`craft`, `healthcare`, `building`, including any lifecycle-qualified form such
as `disused:amenity` or `amenity:disused` — see `POI_TAG_KEYS` /
`LIFECYCLE_QUALIFIERS` in `t2/conflate.py`) are **ignored** for matching: their address
is a courtesy annotation, not the canonical address feature. When a POI sits at
a MISSING candidate's address, the review UI acknowledges it with a pill, and
any `addr:postcode` on the POI is copied into the proposed upload tags — unless
the source row has a usable postcode of its own, which comes first.

**Source postcodes.** A city whose source publishes postal codes declares
`[source_fields] postcode = "props:<KEY>"` and, obligatorily, a `[postcode]
prefixes` list of the forward sortation areas its codes may start with. At
ingest a value is upper-cased and given its space ("N1H4E2" -> "N1H 4E2") and
nothing else: one that is not a well-formed Canadian postal code, or starts
outside the list, is left off the node and audited as `POSTCODE_REJECTED` (the
`CANDIDATE_INGESTED` event counts them). Only created nodes carry it:
existing OSM objects are neither retagged nor flagged here, whether their
postcode is missing or different — that audit belongs to the city's beholder
dataset, which compares every matched object against the source. A city that
declares no postcode — Toronto, Hamilton — writes exactly what it did before.

**Excluded municipalities.** A city whose layer carries addresses it does not
import declares `[municipality] exclude = [...]` beside `[source_fields]
municipality` (refused without it). Ingest, tile and maintenance alike, skips
rows whose projected municipality is in the list, exact match, and the
`CANDIDATE_INGESTED` event counts them as `municipality_excluded`. Monthly
maintenance drops them too: additions, retirement findings, the `/maintenance`
history counts and the closing report all read the filtered deltas, and the
page says how many it left out. Thunder Bay lists `"FWFN"` (Fort William First
Nation), so `run_for_all` over its `fort-william-first-nation-*` tiles ingests
nothing there. The streets vocabulary still sees those rows. A city that
declares nothing behaves exactly as before.

Even after that filter, a matched "pure address" node can quietly carry
non-address tags (`name`, `ref`, `entrance`). The `potential_amenity` check
flags those with `severity=info` so we can refine the POI filter over time.
Metadata keys like `source`, `opendata:type`, `check_date`, `note` are on an
ignore list inside the check and don't trigger it.

Street-name normalization (`STREET` → `ST`, `AVENUE` → `AVE`, etc. — see
`STREET_SUFFIXES` in `t2/conflate.py`) covers suffix and direction variants
but cannot bridge spelling differences inside the proper-noun part of the
name, including space-vs-no-space splits like source `Deane Field Crescent`
vs OSM signage `Deanefield Crescent`. Conflation calls those MISSING; the
`nearby_street_mismatch` check then flags any MISSING candidate whose OSM
neighbour within ~20 m shares the housenumber under a different street
name, so a reviewer can decide whether to accept the variant or fix the
source. Default radius is in `config.toml` under
`[check_params.nearby_street_mismatch]`.

Once a variant is confirmed, it goes into the city's `[streets.overrides]`
table in its `config.toml`: a source-name → OSM-name table applied at ingest
(format in `config.example.toml`). From then on the candidate carries the OSM
name in `street_raw` (and the upload tag), so it MATCHes the existing OSM
addresses instead of duplicating them under a parallel spelling. Toronto's
entries cover proper-noun spacing (`Deane Field Cres → Deanefield Cres`,
`Golfcrest Rd → Golf Crest Rd`) and one outright suffix correction
(`Kathleen Ave → Kathleen Cres`). Why there is no automatic `alt_name` map,
and how to push a new entry into runs that already exist:
[docs/knowledge/street-overrides.md](docs/knowledge/street-overrides.md).

## Out of scope (possible next phase)

The current pipeline is one-directional: Toronto source → OSM lookup → upload
additions. Two cleanup flows in the opposite direction are **explicitly out of
scope** and left for a later phase. Documented here so reviewers don't assume
they were overlooked.

### Removing OSM addresses absent from the city source

If OSM has an address the city's active snapshot doesn't, we do not flag,
propose, or remove it.

Reasoning — the absence direction is asymmetric. A municipal open-data feed is
authoritative when it asserts an address exists; silence is a weaker signal.
Feeds have refresh lag, known-missing neighborhoods, and retired-address
states that aren't cleanly separable from "never existed." Deleting OSM data
based on absence alone would destroy real addresses on worse evidence than we
accept for additions.

A future phase would need, at minimum: a reverse-sweep stage enumerating OSM
addresses in the run bbox; a separate review queue (not `Candidate` — the
verdicts don't fit); a street-level cross-check to suppress the common case
where the feed is missing a whole street; prioritization by OSM metadata
(`start_date`, last-edit age, `source`); and human-only approval — no
automation, since OSM deletions are high blast radius and hard to reverse.

### Removing `addr:interpolation` ways

OSM `addr:interpolation` ways synthesize housenumbers along a street segment
between two endpoint nodes. When Toronto's per-address points cover the same
segment with real data, the interpolation way is technically redundant. We
still don't touch them.

Reasoning — an interpolation way isn't an address, it's a geometry-anchored
range declaration. Our matching model (housenumber + street + point) doesn't
describe what's being replaced. Replacement needs cross-validation: every
integer in the interpolation range must have a real Toronto point before
removal, otherwise the delete leaves mapped gaps. It's also a bulk structural
edit to OSM, not an address-import operation — different review bar, different
changeset hygiene, different rollback story than what this tool was built for.

A future phase would need: enumeration of `addr:interpolation` ways in the
bbox; coverage check that every integer in the range has a colocated Toronto
point; a proposed delete-way-plus-preserve-endpoints changeset for human
review; and care around tags (`addr:street`, `addr:postcode`) that the
interpolation way carries on behalf of its endpoints.

That phase now exists — as its own pipeline, exactly per the reasoning below:
[`against-interpolation`](https://github.com/skfd/against-interpolation)
enumerates the ways, cross-checks coverage against the Toronto address DB,
and drives removal through human-reviewed MapRoulette tasks rather than
automated edits. It consumes this engine read-only (see
[Downstream consumers](#downstream-consumers)).

### Why defer both

The shipping scope — "get Toronto's missing civic addresses into OSM without
creating duplicates" — has standalone value. Folding cleanup into the same
pipeline expands blast radius and review burden without proportional benefit,
and the two reverse flows have different enough semantics (different data
sources, different review criteria, different failure modes) that they
deserve their own pipelines when we get to them.

## Downstream consumers

External repos import the `t2` package read-only. Their surfaces aren't
covered by this repo's tests, so changes here can break them silently:

- [`against-interpolation`](https://github.com/skfd/against-interpolation) —
  MapRoulette tasks to retire redundant Toronto `addr:interpolation` lines
  (the deferred cleanup phase above). Runs with `T2_CITY_DIR` pointed at the
  `toronto-2-address-import` checkout and uses `source_db.connect_readonly` /
  `latest_snapshot_id` / `expr` (to project its own single-point query
  through Toronto's `[source_fields]` recipe) and `conflate.normalize_street`.
  A weekly scheduled task refreshes it, so a breaking change here surfaces
  there within a week.

## Writing a new check

1. Create `t2/checks/<name>.py` exporting a class that matches the `Check`
   protocol in `t2/checks/base.py`.
2. Register it in `t2/checks/__init__.py`.
3. Restart the app. The new check appears in the run's toggle list.

## Drift back-scan

`scripts/drift_backscan.py` re-evaluates the `match_number_drift` check
against runs that were already conflated — useful for finding OSM positional
drift in runs processed before the check existed. It is read-only: it never
writes to `tool.db` and never creates review items.

```bash
python -m scripts.drift_backscan                       # uploaded runs only
python -m scripts.drift_backscan --status all          # every run
python -m scripts.drift_backscan --min-flags 3         # widen the summary
python -m scripts.drift_backscan --out C:/tmp/d.csv    # custom CSV path
```

It writes one CSV row per flagged candidate (`data/<slug>/drift_backscan.csv` by
default) — matched OSM element, the closer different-numbered OSM element,
and both distances — and prints a console summary of "systemic" runs (those
at or above `--min-flags`) and their drifted streets. The check's `slack_m`
is read from `config.toml`, so the scan matches a fresh pipeline run.

## Monthly maintenance

After the citywide import, the City feed keeps gaining and losing a handful of
civic addresses (the bulk of the daily row churn is internal centreline
metadata that never reaches OSM). The maintenance tool tracks a **watermark
snapshot** and, each month, processes only what changed since — visit
<http://localhost:5000/maintenance> or run the CLI:

```bash
python -m t2.maintenance              # print the delta since the watermark
python -m t2.maintenance --prepare    # also ingest + conflate the additions
python -m t2.maintenance --report     # the closing report for the newest run
python -m scripts.osmose_check --city-dir ../<city>-address-import   # Osmose 2060 on our streets
```

The Osmose check shows what a second pair of eyes sees and conflation can't.
Conflation compares street names upper-cased, so a casing error on the uploaded
`addr:street` is invisible to it. Osmose item 2060 compares exactly. In Guelph,
769 imported addresses carried the City's `Mcelderry` beside OSM's `McElderry`
until 2026-11-17. Each spelling the check lists is one of three things:
- a `[streets] overrides` entry to add;
- a road to fix in OSM;
- a dispute for an OSM note.

See [street-overrides.md](docs/knowledge/street-overrides.md).

- **Additions** (points whose first appearance is after the watermark) become a
  normal run named `maint-snap<N>` and ride the existing
  Conflate → Checks → Review → Upload pipeline. Conflation runs against **live
  Overpass** (the delta is tiny, so no local extract refresh is needed) and
  auto-skips anything already in OSM.
- **Retirements** (points that dropped out of the feed) are **never
  auto-deleted** — feed silence is weak evidence (see *Out of scope* above).
  Each is matched to the live OSM element carrying that address, its edit
  history is pulled from the OSM API for provenance, and the page renders
  JOSM / iD / OSM deep-links so the operator deletes it by hand if warranted.
  The verdict is strict (`pristine_ours` = created by the import and untouched
  since → safe; anything community-created or community-edited → review), with
  a per-element version timeline underneath.
* An address **carried by a building, POI or park** (`address_on_feature`) is
  the judgement case, not the easy one. It used to read "KEEP", which conflated
  two different questions: the feature stays either way, but the City dropped
  the address it carries, so its `addr:*` tags are what is in doubt. Those tags
  are shown inline for exactly that reason — parks and buildings have turned up
  here carrying addresses that were wrong, and settling it took research, not a
  rule.

### Closing a month

Once the additions are uploaded and the retirements dealt with, **Close month**
on `/maintenance` ends it. Closing:

* advances the watermark to **the snapshot that run processed** — never to
  whatever is latest. The City publishes daily, so a month closed a day after
  its run would push the watermark past snapshots the run never looked at, and
  `first_snap > :wm` hides those addresses from every later month. That is the
  #45-vs-#52 gap that cost 31 addresses once already, and the bare "advance
  watermark" button this replaced had exactly that shape;
* reads back from OSM what actually became of the retirements — how many were
  deleted, how many left in place, how many are community-touched or sit on a
  building. `osm_history.analyze` already reports an element as
  `already_deleted` once it is no longer visible, so the outcome is *counted*,
  not claimed, and the operator keeps no ledger. It busts the verdict cache
  first: that cache is keyed on the Overpass file's mtime, which does not move
  when someone deletes an element in JOSM, and the flow is exactly open-page →
  delete → close. The read is best-effort — a bad minute on the OSM API must not
  block a close — and a free-text note is there for anything the counts miss;
* refuses while candidates are still unresolved (`force` overrides), and stays
  gated on the published DB snapshot as before;
* hands back the closing report and what the month still owes outside the
  database: the proposal row, the README total, the changelog line, and a forum
  post if the month was unusual. The DB snapshot is checked live from `kv`
  rather than ticked by hand — a checkbox recording someone's claim is a worse
  record than the thing it claims about.

The watermark is still what *defines* closed; the close record only says when it
was declared and what the retirements came to. A month whose watermark moved
without the close flow reads as closed with no retirement account, which is the
truth. A closed month reports its captured numbers rather than re-reading OSM,
the same durable-over-living rule the feed counts follow — later community edits
must not rewrite what a finished month said.

**Reopen** undoes a close: it rewinds the watermark to where the month started
and drops the close record, so the month can be worked and closed again. Only
the month the watermark currently sits on can be reopened — rewinding further
would reopen every month after it, over windows already uploaded. It is not
gated on the published snapshot: that gate exists to stop a month being
*declared* done with no public record of it, and a rewind makes no such claim.
The published release stays recorded, because it is a true record of a state
that really existed.

**The month arrives as an issue.** Every city checkout carries
`.github/workflows/maintenance-reminder.yml` (copied from
[`scripts/maintenance-reminder.caller.yml`](scripts/maintenance-reminder.caller.yml)),
which calls this repo's reusable workflow on the 1st of each month. It files a
reminder on the city repo: the steps below, the last closed month (the newest
`tool-db-*` release), and what the city's
[ontario-address-changes](https://skfd.github.io/ontario-address-changes/) page
has reported since. It counts nothing: the delta needs local state, so it stays
on `/maintenance`. A city is quiet until its config.toml says the initial import
is done:

```toml
[maintenance]
since = "2026-06-05"
```

A newer reminder closes an older open one. To file one now, run the workflow
by hand from the city repo's Actions tab.

The watermark advances only when the operator confirms it, so a skipped or
aborted month loses nothing. Until the first close stores one, it is derived
from the import: the oldest source snapshot any uploaded import run was built
from (Guelph's gap-fill gives 47). Nothing to set by hand when an import
finishes, and a city that has uploaded nothing has an empty delta. The page
says when the watermark is still derived.
Provenance and history reads always hit **production** OSM
(`api.openstreetmap.org`), independent of the upload `--env`.

After finalizing a month, publish a fresh credential-scrubbed snapshot of the
living DB with `/publish-db <city-dir>` — see *Database snapshots & releases*.

### Closing report

A maintenance month ends in paperwork, not in code: a row in the import
proposal's *Continuous maintenance* table, the running total in the city README,
and — for a month worth announcing — a post on the city's forum thread. All of
it is already in `tool.db`, so `--report` renders it rather than having the
operator retype it out of the web UI:

```bash
python -m t2.maintenance --report                        # newest run, plain summary
python -m t2.maintenance --report 2598                   # a specific run
python -m t2.maintenance --report --format wikitable     # the whole proposal table
python -m t2.maintenance --report --format markdown      # a forum-ready post
python -m t2.maintenance --report --format json
```

The same renders sit on the `/maintenance` page as copy-paste boxes for the
focused run. `--format wikitable` regenerates the *whole* table with the Total
row recomputed — appending a row by hand is how that total goes stale.

Counts come from the run's own candidates (`UPLOADED` / `REJECTED` / `SKIPPED`),
never from re-querying the feed: the source DB is living, and re-asking about a
closed window can return more points than the run ingested. The recomputed feed
delta is still shown, labelled as such.

Until the month is actually closed the report says what is missing —
unresolved candidates, an un-uploaded run, an unpublished DB snapshot, a
watermark still short of the processed snapshot. It reports, it does not
enforce; and it never edits the proposal, the README or the wiki, because each
of those also wants a changelog line only a human can write.

Retirement provenance (`--report` without `--no-retirements`) costs one OSM
history request per matched element, so the web card leaves it out and the
retirements card below it fetches it instead.

## Database snapshots & releases

Each city has one living canonical SQLite `tool.db` — the single source of
truth for what that city's import has pushed to OSM. It lives in the city
checkout as `data/<slug>/tool.db` (gitignored) and is published periodically
as a dated, credential-scrubbed GitHub release asset
(`tool-db-<YYYYMMDD>.db.xz`) **on the city repo**, via the engine's
`/publish-db <city-dir>` command (one definition, any city; `scripts/publish_db.py`
builds the artifact and resolves the target repo from the city checkout's
`origin`). Toronto's DB history and current release live at
[`toronto-2-address-import`](https://github.com/toronto-maps/toronto-2-address-import).

**There is no "final" snapshot.** A city's DB does not freeze when its import
reaches citywide-complete — it keeps growing through monthly maintenance, so the
policy is a dated snapshot per milestone rather than one terminal release. The
two triggers are: after a city's **first production upload** (the first durable
record of what the import pushed), and after **each finalized maintenance
month**. The date stamp is the City-feed publication date of the maintenance
watermark snapshot, not the day you happen to publish.

**The month cannot be closed until its snapshot is published.** Advancing the
watermark is what declares a maintenance month finished, so `/maintenance`
refuses to advance it while the month being closed has no published snapshot —
the rule was documented and skipped anyway (the `maint-snap90` month sat
unpublished for six weeks), so it is a check now. What un-gates it is
`python -m scripts.publish_db --record-published <YYYYMMDD>`, which verifies the
release exists with `gh release view` before recording it in `kv`
(`snapshot.published_*`) — the record means *published*, never *built*. A city
with no GitHub repo yet cannot publish at all, so the page also offers an
explicit "Advance anyway" override; that call belongs to the operator.

A published snapshot is credential-free by construction: OAuth tokens and PKCE
verifiers live outside the DB in `data/osm_auth.json`, not in `tool.db`; the
publish script still runs a belt-and-suspenders `kv` scrub while keeping the
maintenance watermark. A snapshot is a read-only reference; re-pointing the
running tool at it is not the intended use.

**Using a published snapshot**

```bash
# fetch + decompress the latest dated release asset
gh release download tool-db-<YYYYMMDD>
xz -d tool-db-<YYYYMMDD>.db.xz

# query read-only (e.g. which runs were uploaded, and to which changeset)
sqlite3 -readonly tool-db-<YYYYMMDD>.db \
  "SELECT run_id, changeset_id, uploaded_at FROM runs WHERE upload_status='uploaded' LIMIT 5;"
```

The `changesets` / `runs` tables are the source of truth for which addresses are
already live in OSM.

## Data sources & attribution

This tool moves data between three open datasets. Downstream uploads inherit OSM's licence, but the upstream sources each have their own terms:

- **Toronto Open Data** — "Address Points (Municipal) – Toronto One Address Repository", published under the [Open Government Licence – Toronto](https://open.toronto.ca/open-data-licence/). Consumed indirectly via the sibling [`ontario-address-changes`](https://github.com/skfd/ontario-address-changes) project.
- **OpenStreetMap** — © OpenStreetMap contributors, [ODbL 1.0](https://www.openstreetmap.org/copyright). All uploads target the OSM **dev sandbox** (`master.apis.dev.openstreetmap.org`); any future production import must separately comply with the OSMF [import guidelines](https://wiki.openstreetmap.org/wiki/Import/Guidelines) and [contributor terms](https://osmfoundation.org/wiki/Licence/Contributor_Terms).
- **Geofabrik** — Ontario `.osm.pbf` extracts, redistributed under ODbL from OSM.

## License

MIT — see [LICENSE](LICENSE).
