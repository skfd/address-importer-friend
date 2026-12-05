# Future work

Design proposals that are **not implemented** and not scheduled. Each file
captures enough context (assumptions, guardrails, data-model sketch, phasing)
that a future implementer can pick it up without re-deriving the reasoning.

Before implementing anything here, re-read the proposal and verify the
assumptions still hold against the current code — these documents are frozen
at the date they were written.

## Index

- [multi-city/](multi-city/) — **design discussion, opened 2026-08-10.** Making
  the address-import family work for cities other than Toronto: core library
  extraction, per-city config contract, capability gating, city onboarding,
  prior-import detection, the collective adjudication layer, and a 42-dataset
  portfolio survey. Spans five sibling repos, not just this one. Start at
  [multi-city/README.md](multi-city/README.md).
- [hosted-instance.md](hosted-instance.md) — **designed 2026-08-16.** Host the
  review UI on a rented VPS for `TronnaLegacy`, Oakville's active local
  mapper: OSM OAuth sign-in, a flat username allowlist, and he runs the whole
  pipeline under his own account. Needs a real auth gate (there is none
  today), per-(user, env) token storage, and two processes for the dev/prod
  switch. Gated on an import proposal (the LWG approved Oakville's licence
  2026-09-14).
- [postcode-enrichment.md](postcode-enrichment.md) — fill `addr:postcode` on
  matched OSM nodes that lack one, sourced from same-address POI nodes.
  First mutation flow in an otherwise create-only pipeline.
- [listing-aware-conflation.md](listing-aware-conflation.md) -- **proposed
  2026-09-15, built 2026-09-16.** Guelph's towers are in OSM as one
  building way listing every unit under addr:unit; _same_address demands unit
  equality, so 176 groups read MISSING and would be duplicated. Containment
  match plus a MATCH_LISTED verdict.
- [unit-shape-overrides.md](unit-shape-overrides.md) — **designed and built
  2026-09-15.** The OSM column it ends with found that 338 of Guelph's 409
  multi-unit groups already have a shape in OSM, which is a conflation problem
  before it is an override problem — see the note at the top of the file.
  Let an operator overrule the collapse-vs-nodes decision at `/units/shapes`. Unlike every other override in the engine this
  changes how many candidates exist — one node becomes fifty-two — so the
  verdict has to reach `_emit_group` before ingest rather than transform tags
  on export, and it must freeze once the group's shape reaches OSM. Phased so
  phase A (record verdicts, nothing reads them) ships alone. The read-only page
  (`f967749e`) and the classifier fix it exposed (`caae7333`) are landed;
  mechanical edit #2, which the OSM column depends on, is prepared in
  `guelph-address-import/mechanical-edits/unit-split/` but not run.
- [osm-pass-speedups.md](osm-pass-speedups.md) — **parked 2026-12-05,
  fast enough.** Four further OSM-refresh speedups after the address filter
  and buildings extract were cut to ~2 min each: the fetch's unexplained
  ~46 min on Thunder Bay, C++ way filtering, one Ontario pass for all
  cities, and folding buildings into the address read.
- [maplibre.md](maplibre.md) — swap the review UI's Leaflet maps for
  MapLibre GL JS (vector tiles, richer styling).
- [no-anchor-osm-buildings.md](no-anchor-osm-buildings.md) — post-import
  MapRoulette challenge for the ~1,580 OSM buildings with
  `addr:housenumber` but no `addr:street`. These can't be matched by
  conflation and are an acknowledged duplicate-creation path
  (`IMPORT_PROPOSAL.mediawiki` § Conflation).
- [source-tag-rewrite.md](source-tag-rewrite.md) — **abandoned (2026-06-03).**
  Idea was to bulk-rewrite `source=City of Toronto Open Data` →
  `addr:source` on imported objects. A pilot showed that tag is a shared
  community convention (used by other mappers/imports for 15+ years), so it
  can't be claimed as ours beyond our own manifest node ids. Kept as a record.
  Since 2026-11-09 new nodes write `source:addr` (the standard key, not
  `addr:source`); a revived rewrite would target that.
