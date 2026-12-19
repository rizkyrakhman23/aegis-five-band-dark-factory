# Aegis-Five Dark Factory — `exposure` Track (Stages 1–4 Cleared)

**Event:** Starfield Labs × BAND — Dark Factory Hackathon (December 14–21, 2026)  
**Track:** `exposure` — **Claimed Stage: `4` (`32/32` isolated checks passing, `share: 1.0`, `overshoot: null`)**  
**Architecture:** Generic 5-seat autonomous software factory (`lead`, `dev`, `optimizer`, `auditor`, `release`) orchestrated inside **BAND Desktop** across **6 model families** (Anthropic Claude Code + 5 open-weight NVIDIA NIM model families via OpenCode) at **\$0.00 marginal API cost** on a single 4-core Windows + WSL2 laptop.

---

## Verified Final Results (All 4 Stages Cleared & Frozen)

| Stage | Frozen Commit SHA | Isolated Harness (`--mode isolated`) | Verified Policy Reduction vs Baseline | Key Engineering Milestone |
| :---: | :---: | :---: | :---: | :--- |
| **Stage 1** | [`f0afffc`](stage-1/) | **8/8 PASS** (`claimed: 1`, `share: 1.0`) | **~53.5%** mean (up to **60.8%** largest) | Bit-mask release index + deadline-aware V4 exact delay-cost solver (`1.3–2.3 s` → `~0.18 s`) |
| **Stage 2** | [`33b0607`](stage-2/) | **20/20 PASS** (`8/8 + 12/12`, `claimed: 2`) | **63.4%** mean (up to **77.8%**) | Single-thread `selectors` HTTP event loop + write-combining journal (`832 ms` → `74.5 ms` 50-way burst), 100% offline Ops Dashboard UI, `SIGKILL` `326/326` byte-exact |
| **Stage 3** | [`93dcd57`](stage-3/) | **26/26 PASS** (`8+12+6`, `claimed: 3`) | **45.4%–73.6%** (`508.6M` vs `931.7M` v5 max-vol) | Whole-page background journal flush + `gc.freeze()` + `O(1)` loss pricing + `dep.twin` deduplication (`0` server handlers `≥0.8 s` across `143,226` max-volume live requests, max `0.795 s`) |
| **Stage 4** | [`f175121`](stage-4/) | **32/32 PASS** (`8+12+6+6`, `claimed: 4`) | **~27%** vs Stage-4 baseline (`142.55M` std mean, `≤715 ms` live vs `7.5 s` baseline) | Amendments, withdrawals, exploited-`since`, 14-day late scans, `known` reads, accepted risk, interrupted upgrades, Stage-3→4 import; **0 human room messages after kickoff** |

All three cumulative cross-stage upgrade paths (`stage-1 → stage-2`, `stage-2 → stage-3`, `stage-3 → stage-4`) passed in `--mode isolated` with zero outbound network access, zero leaks, and zero fabrications.

---

## Repository Layout

```text
.
├── README.md          # Executive summary, verified results & judge quickstart
├── FACTORY.md         # Complete factory architecture, reproducibility, defect traceability,
│                      # real failure recovery logs, and measured cost/token/time telemetry
├── mandates/          # 5 generic, track-agnostic seat mandates (0 exposure vocabulary leaks)
│   ├── lead.md        # Claude Code — claude-sonnet-5-5 (3-Phase State Machine Orchestrator)
│   ├── dev.md         # Claude Code — claude-sonnet-5-5 (Stdlib-only modular engineer & UI)
│   ├── optimizer.md   # OpenCode (NVIDIA NIM) — Operations-research solver & live benchmarker
│   ├── auditor.md     # OpenCode (NVIDIA NIM) — Independent 6-pillar black-box QA breaker
│   └── release.md     # OpenCode (NVIDIA NIM) — Phase-C isolated gate & hygiene steward
├── room-1.json        # Unedited BAND Desktop full-session export — Stage 1
├── room-2.json        # Unedited BAND Desktop full-session export — Stage 2
├── room-3.json        # Unedited BAND Desktop full-session export — Stage 3
├── room-4.json        # Unedited BAND Desktop full-session export — Stage 4
├── usage.json         # Official harness usage telemetry (Claude Code + pre-run Codex sessions)
├── stage-1/           # Frozen self-contained Stage 1 service (Dockerfile, RUN.md, src/, tests/)
├── stage-2/           # Frozen self-contained Stage 2 service + offline browser Operations Dashboard
├── stage-3/           # Frozen self-contained Stage 3 cumulative service
└── stage-4/           # Frozen self-contained Stage 4 final cumulative service
```

---

## Architecture Highlights (App Quality & Operations UI)

- **Zero External Runtime Dependencies:** Every stage builds in `<3 s` from `FROM python:3.12-slim` using Python's standard library only — zero `pip install`, zero external CDNs, 100% reproducible in `--mode isolated`.
- **Clean Modular Decomposition:** Separated into `server.py` (non-blocking `selectors` HTTP/1.1 keep-alive + strict RFC chunked framing), `storage.py` (crash-durable whole-page append-only journal surviving `docker kill -s SIGKILL`), `domain.py` & `versions.py`, `engine.py`, `joint.py` & `policy.py`, `api.py`, and `ui/` (offline single-file Operations Dashboard).
- **Offline Browser Operations Dashboard:** Served directly from the container with zero external fonts/scripts/styles; verified headless via Playwright (`16/16` checks) across desktop and mobile viewports with explicit loading, empty, error, and refresh states.

---

## Judge Verification Quickstart

```bash
# 1. Offline structure, mandate vocabulary-leak, room-export & credential check (expect: ok)
python -B -m harness check . --track exposure

# 2. Full isolated clean-container verification across all 4 stages (expect: 32/32, claimed_stage: "4")
python -B -m harness run --track exposure --repo . --all --mode isolated
```

For the full multi-model orchestration design, exact measured token/cost/time tables, defect-to-commit audit trail, and honest operational failure-recovery logs, see [`FACTORY.md`](FACTORY.md).
