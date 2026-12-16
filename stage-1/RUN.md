# Exposure — stage 1

Pure Python 3.12 standard library: no `pip install`, no compiler, no network at build or run time.

## Build and start

```sh
docker build -t exposure-stage1 .
docker run --rm -e PORT=8080 -p 8080:8080 exposure-stage1
```

`GET http://localhost:8080/health` answers `200 {"status":"ok"}` as soon as the journal is
replayed (well under a second for a full quarter).

State lives in `/data/journal.log` inside the container (`DATA_DIR` to relocate, or
`EXPOSURE_JOURNAL` for the file itself). It survives `docker restart`, including `docker kill -s
SIGKILL` followed by `docker start`; mount a volume on `/data` to keep it across `docker rm`.

## Without Docker

```sh
PORT=8080 DATA_DIR=./data python main.py
python -m unittest discover -s tests -t .      # in-process checks, no sockets
```

## Layout

| Path | Role |
|---|---|
| `main.py` | entry point: open journal, rebuild state, serve |
| `src/server.py` | threaded stdlib HTTP/1.1 keep-alive socket layer |
| `src/api.py` | routing, auth (401), roles (403), path ids (404), body (422) in spec order |
| `src/validation.py`, `src/versions.py` | strict schemas, versions/ranges/names |
| `src/engine.py` | one lock; repeated key -> stale time -> state; journaling; export/import |
| `src/domain.py` | state and deterministic rules (exposures, scans, tokens, plans, summary) |
| `src/policy.py` | the plan policy (`PLAN_POLICY`): baseline of spec section 14 behind `PlanView`; `finish` enforces rules 3 and 4 on whatever a policy returns |
| `src/storage.py` | checksummed append-only journal file, background group-commit `fdatasync` |

## Durability model

Each accepted mutation, and each first response including refusals, is one journal record
(`[len][crc32][json]`). The record is `write()`n before the response is sent, so it is in the
kernel page cache and survives SIGKILL / `docker kill` / OOM of the process. A background thread
`fdatasync`s the file continuously (group commit). Set `EXPOSURE_FSYNC=ack` to make every
response wait for that flush as well (also safe against power loss; costs one device flush per
response batch, which was 20-70 ms on the Docker Desktop VM used for development).
A torn tail record fails its checksum and is dropped at startup. Startup replays the journal,
rebuilding state and the idempotency table. `GET /_test/export` is the reset body plus that
journal with a checksum; `POST /_test/import` replays it against a fresh state and only swaps it
in (atomic file replace) if every recorded response reproduces.
