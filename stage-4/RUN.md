# Exposure — stage 4

Pure Python 3.12 standard library: no `pip install`, no compiler, no network at build or run time.

## Build and start

```sh
docker build -t exposure-stage4 .
docker run --rm -e PORT=8080 -p 8080:8080 exposure-stage4
```

`GET http://localhost:8080/health` answers `200 {"status":"ok"}` as soon as the journal is
replayed (well under a second for a full quarter). Open `http://localhost:8080/dashboard` for the
operations dashboard (no token in the URL; paste the ops token into the page).

State lives in `/data/journal.log` inside the container (`DATA_DIR` to relocate, or
`EXPOSURE_JOURNAL` for the file itself). It survives `docker restart`, including `docker kill -s
SIGKILL` followed by `docker start`; mount a volume on `/data` to keep it across `docker rm`.

## Without Docker

```sh
PORT=8080 DATA_DIR=./data python main.py
python -m unittest discover -s tests -t .      # in-process checks, no sockets
```

## What stage 4 adds

| Surface | Where |
|---|---|
| `POST /advisories/{id}/amendments` (ranges and/or severity) and `/withdrawal`; `amended_day` / `withdrawn_day` on every advisory; a withdrawn advisory is `409 withdrawn` for amend, withdraw and flag and exposes nothing | `src/domain.py` (`amend`, `withdraw`), `src/validation.py` |
| `since` on an exploit flag (`422` outside 0..day, `409 before_publication`) | `src/domain.py` (`flag_exploited`) |
| Time is *moments* `(day, acceptance number)`: a scan may be dated up to 14 days below the highest accepted day and is inserted where its moment belongs; the deployment's exposures are worked out again moment by moment | `src/models.py` (scans in moment order), `src/timeline.py` (`build`), `src/domain.py` (`scan`, `rebuild`) |
| `fix_by` follows the advisory's severity on the day read (`opened_day` + §9 days) | `src/domain.py`, `src/history.py` |
| `known` with `as_of` on `GET /exposures` and `GET /summary`: the requests accepted before the first one dated above `known` (only late scans and late flags can differ, so only deployments that received a late scan are rebuilt, without it) | `src/history.py`, `State.cutoff` |
| `POST /acceptances`; `accepted_until` on every exposure; accepted exposures weigh 0, are not overdue, and are left off rule 4's list | `src/domain.py` (`accept`, `weight`), `src/planview.py`, `src/joint.py` |
| Taking over a stage-3 export (format version 4; `inherited` marks the rows an older service wrote: no late scans there, and no scan or `known` below the day they end) | `src/engine.py`, `src/storage.py` |
| Dashboard: an "Accepted" column | `src/ui/` |

## What stage 3 adds

| Surface | Where |
|---|---|
| `requires` on releases (up to 10, same ecosystem, no self, no repeats; always shown, `[]` when none) | `src/validation.py`, `src/domain.py` (`release`), `src/requirements.py` |
| `via` on every exposure: the top-level packages that reach the exposure's package (cycles give `[]`) | `src/requirements.py` (`reach`, memoised per running map), `src/domain.py` (`exposure_row`) |
| Rule 3's third sentence and the replaced rule 4: a deployment's upgrades are valid *together* (requirements of and on upgraded packages hold); a plan takes fewer than `slots` only when no valid set of one deployment's upgrades would close an exposure | `src/planning.py` (`DepPlan`, `Planner`, set search), `src/policy.py` (`finish`) |
| `as_of` on `GET /exposures`, `GET /summary`, `GET /deployments/{id}` (end of that day) | `src/history.py`; timelines kept by `src/domain.py` (settings, scans, exposure open/close/version) |
| Taking over a stage-2 export (releases require nothing; the quarter continues; `as_of` floor = highest accepted day of the document) | `src/engine.py` (format version 3, `floor`), `src/storage.py` |
| Dashboard: `Via` column and an optional "As of day" box | `src/ui/` |

## What stage 2 adds

| Surface | Where |
|---|---|
| Ecosystems `plain`, `wren`, `heron`, `crane`; a package is `(ecosystem, name)`; every record names its ecosystem | `src/versions.py`, `src/validation.py`, `src/domain.py` |
| Per-ecosystem version grammar and order; two spellings of one version are one version (a version parses to a comparable key, and every rule compares keys) | `src/versions.py` |
| Slots: upgrades of a non-`plain` package to one version share one slot | `src/policy.py` (`slot_cost`) |
| `POST /yanks`, `POST /freezes` | `src/domain.py`, `src/api.py` |
| Taking over a stage-1 export (`POST /_test/import`) | `src/engine.py` (`ACCEPTED_VERSIONS`, `strip_plain`) |
| `GET /dashboard` (self-contained page) and `GET /dashboard/data` | `src/ui/`, `src/api.py` |

## Layout

| Path | Role |
|---|---|
| `main.py` | entry point: open journal, rebuild state, serve |
| `src/server.py` | single-thread `selectors` event loop speaking keep-alive HTTP/1.1 (own request parser; 50 requests in flight are 50 short back-to-back requests, not 50 thread wake-ups) |
| `src/api.py` | routing, auth (401), roles (403), path ids and body ids (404), body (422) in spec order |
| `src/validation.py`, `src/versions.py` | strict schemas; ecosystems, version keys, ranges, names |
| `src/engine.py` | one lock; repeated key -> stale time -> state; journaling; export/import |
| `src/models.py`, `src/timeline.py` | records (deployment, advisory, exposure) and the moment-by-moment rebuild of a deployment's exposures |
| `src/domain.py` | state and deterministic rules (exposures, scans, yanks, freezes, tokens, plans, summary) |
| `src/releases.py` | per-package sorted release index with bit masks of the releases that close an advisory (yanked ones masked out) |
| `src/policy.py` | the plan policy seam (`PLAN_POLICY` = `joint`, `baseline` = the starting policy); `finish` enforces rules 3 and 4 on whatever a policy returns |
| `src/joint.py` | the active policy: day-by-day priced greedy (exact weight saved until the next free patch day, lazy marginal gain, prophylaxis in spare slots) plus at most one rule-3-legal dependency bundle by value per slot |
| `src/planview.py` | what a policy sees (open exposures by rank, windows, gaps) and the plan's work meter: step and node counters bound the work, so a plan never depends on a clock or hash order |
| `src/planning.py` | the rules a plan must obey and the machinery that completes a plan to a fixed point of them: per-deployment `DepPlan` (rule 3 incl. requirements), `Planner` (single upgrades by rank, then the smallest valid set of one deployment's upgrades that closes an exposure) |
| `src/requirements.py` | requirement ranges, `broken` (rule 3 sentence), `reach` (`via`) |
| `src/history.py` | `as_of`: validation, cached snapshots of past days, summary and deployment as they stood |
| `src/storage.py` | checksummed append-only journal file: `append` only queues, a response's `wait` writes everything queued with one `write` (group commit), a background thread flushes the whole pages written so far (`sync_file_range`; every flush but the idle one leaves out the page being appended to) in the next quiet moment (0.5 s without a write) or at the latest every 30 s, `fdatasync`s the rest after 3 s without a write, and zero-fills and flushes the next 4 MiB of file space ahead of the log, so neither a flush nor a page the kernel is writing out competes with a request |
| `src/ui/` | dashboard HTML/CSS/JS, inlined into one document at first request (nothing loaded from any other host) |

## Dashboard

`/dashboard` needs no token. Paste the ops token and press **Open**: the page reads
`GET /dashboard/data` (the summary and the first 50 exposures of the chosen ecosystem, read
together, as `GET /summary` and `GET /exposures` would show them). Any other token — unknown or a
team's — shows `dashboard-error` and no part of the fleet; the data endpoint answers `200` with
`ok: false` in that case so a wrong token is a message on the page, not an error in the browser's
console. **Refresh** reads again with the token and ecosystem in the page; changing the ecosystem
reads again as well.

## Durability model

Each accepted mutation, and each first response including refusals, is one journal record
(`[len][crc32][json]`). The record is `write()`n before the response is sent, so it is in the
kernel page cache and survives SIGKILL / `docker kill` / OOM of the process. A background thread
flushes the file in the next quiet moment (at the latest every 30 s; the page being appended to once the log is idle). Set `EXPOSURE_FSYNC=ack` to make every
response wait for that flush as well (also safe against power loss).
A torn tail record fails its checksum and is dropped at startup. Startup replays the journal,
rebuilding state; the idempotency table keeps each response exactly as it was sent.
`GET /_test/export` is the reset body plus that journal and the earliest readable day (`floor`) with a checksum (format version 4);
`POST /_test/import` replays it (or a stage-2 / stage-1 export, versions 2 / 1: every release requires nothing, every package keeps its ecosystem, the
recorded responses kept byte for byte, and `as_of` may not name a day before the document's highest accepted day) against a fresh state and only swaps it in (atomic file
replace) if every recorded response reproduces.
