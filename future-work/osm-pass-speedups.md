# OSM pass speedups (parked 2026-12-05)

**Parked: the product is fast enough.** Recorded so a later session doesn't
re-derive them. Nothing here is measured beyond what is stated; re-check
against the current code first.

State when parked, after `78bbd874` and `b75c9f4b`: the per-city address
filter (`t2/osm_refresh.py` `_filter`) takes ~125 s on the Ontario PBF
(Thunder Bay 126.5 s, Hamilton 124.1 s, was 448 / 544 s); the buildings
extract (`t2/osm_buildings.py`) ~136 s for Thunder Bay (was ~255 s).

In the order they would be taken up:

1. **The 46 minutes outside the filter.** Thunder Bay's 2026-12-01 refresh
   recorded `total_duration_s` 3244.74 against `filter_duration_s` 448.29;
   Hamilton's 2026-12-02 one ~437 s outside the filter. The rest is mostly
   `osm_store.fetch`, which runs the osm-extracts tool (HEAD check,
   download, its own lock). Cause unknown: slow download, or waiting behind
   another city's refresh on that lock. Start by reading the refresh log and
   the tool's lock handling. The fix probably lives in osm-extracts, not
   here.

2. **Per-way Python calls in the address filter.** `Handler.way` still runs
   for every Ontario way. First time a pass with an empty `way()` to see
   whether the calls or the file read dominate the ~125 s. If the calls do:
   `KeyFilter("addr:housenumber", "addr:interpolation").enable_for(WAY)`
   (a multi-key KeyFilter passes on any key), but that drops the untagged
   member ways of addr multipolygon relations, whose bounds the relation
   centroid needs. Get those in a ways-only read (`Reader` with WAY only
   skips node blocks) with an `IdFilter` on the member IDs from pass 1,
   then look their node refs up in the location store after the main pass
   (`FileProcessor.node_location_storage`). Proof as before: `_filter` on
   the PBF in each city's `meta.json` reproduces `json_sha256` and
   `element_counts`, Thunder Bay plus Hamilton (21 relations).

3. **One Ontario pass for all cities.** Each of ~10 cities reads the whole
   PBF for its own extract. One pass emitting every city's extract replaces
   ~10 two-minute reads with one. Multi-city change: start from
   `multi-city/README.md`, then `DONE.md` / `TODO.md` there.

4. **Fold buildings into the address read.** Saves one full read per
   refresh, but couples two caches that are used separately (buildings only
   feed the unit-shape auto-judge). Only worth it alongside 3.

Not worth doing: publish_db's `VACUUM INTO` is what makes the clean snapshot;
it stays.
