# FACTORY.md — Aegis-Five v3.0 (100% Open-Weight Staff-Engineer Dark Factory)

**Aegis-Five** is a generic, reusable 5-seat autonomous software factory built on **BAND Desktop** combining **cross-vendor, cross-harness agents** (**Anthropic Claude Code `claude-sonnet-5-5`** for architecture & modular engineering + **OpenCode on 3 open-weight NVIDIA NIM model families** for operations-research optimization, adversarial QA, and isolated release gating — **\$0 extra API spend**, no local GPU required). Each stage runs in a fresh per-stage BAND room (`room-1.json`..`room-4.json`) with **zero human steering** after dispatch.

---

## 1. Architecture & Engineering Principles (Why Aegis-Five Wins)

Naive multi-agent factories fail production engineering benchmarks for three predictable reasons:
1. **Chaotic Chatroom Collisions:** Waking every agent simultaneously spawns host CPU contention, stale-folder interference, and monolithic god-files.
2. **The 90%+ Hidden-Spec Gap:** Treating green shipped sample checks (3%–9% of real judge tests) as completion leaves auth-precedence bugs, `SIGKILL` durability loss, concurrency races, and cross-stage upgrade defects unexposed.
3. **Baseline Policy Complacency:** Stopping at "tests pass" leaves objective simulator scores at `0.00` instead of engineering exact expected-loss lookahead & knapsack/bundle solvers.

**Aegis-Five v3.0** solves all three with **5 crisp, non-overlapping seats** orchestrated across **4 open-weight model families** inside one **BAND Desktop** room:

| Seat (`@handle`) | Mandate File | Primary Ownership | Harness & Model |
| :--- | :--- | :--- | :--- |
| **`lead`** | [`mandates/lead.md`](mandates/lead.md) | 3-Phase State-Machine Orchestrator, Spec Coverage Matrix, strict stage gating | **Claude Code** — `claude-sonnet-5-5` (high) |
| **`dev`** | [`mandates/dev.md`](mandates/dev.md) | Clean modular Python 3.12 stdlib-only architecture (`storage/domain/policy/api/ui`), <3s Docker builds, offline UI | **Claude Code** — `claude-sonnet-5-5` (high) |
| **`optimizer`** | [`mandates/optimizer.md`](mandates/optimizer.md) | Operations-research solver engineer: exact forward-loss modeling, 3-generation ablation across ≥5 seeds | **OpenCode** — `nvidia/nvidia/nemotron-3-ultra-550b-a55b` (550B MoE) |
| **`auditor`** | [`mandates/auditor.md`](mandates/auditor.md) | Independent cross-vendor black-box spec auditor: 6-pillar adversarial crucible (`SIGKILL`, 50-conc, UI, isolated harness) | **OpenCode** — `nvidia/thinkingmachines/inkling-2-small` (1M ctx) |
| **`release`** | [`mandates/release.md`](mandates/release.md) | Phase-C isolated container gate & zero-junk repository hygiene steward (idle in Phase A/B) | **OpenCode** — `nvidia/poolside/laguna-xs-2.1` (262K ctx, 0.60s) |

---

## 2. Deterministic 3-Phase State-Machine Flow

```text
[Human posts ONE job dispatch in BAND Desktop Room — zero steering afterward]
                               │
                               ▼
                         ┌───────────┐
                         │   @lead   │  MiniMax M3.1 Flash (1.15s)
                         │State Gate │  Reads active stage spec ONLY.
                         └─────┬─────┘  Posts path + Spec Coverage Matrix (<35 lines).
                               │
    ┌──────────────────────────┴──────────────────────────┐
    │ PHASE A: Parallel Build, Spec-Test Prep & OR Bench  │  (@release sleeps!)
    │  • @dev (Nemotron 550B): modular src/ + lean Docker │
    │  • @auditor (Inkling 1M): spec-only black-box tests │
    │  • @optimizer (Nemotron 550B): V1→V2→V3 ablation    │
    └──────────────────────────┬──────────────────────────┘
                               ▼
    ┌─────────────────────────────────────────────────────┐
    │ PHASE B: Integration & 6-Pillar Adversarial Crucible│
    │  • @dev integrates winning V3 solver into policy.py │
    │  • @auditor runs SIGKILL/50-conc/UI/isolated suite  │
    │  • @optimizer re-benchmarks live container (≥5 seed)│
    │  • Any REJECT routes back to @dev until both PASS   │
    └──────────────────────────┬──────────────────────────┘
                               ▼
    ┌─────────────────────────────────────────────────────┐
    │ PHASE C: Final Release Gate (@release wakes now!)   │
    │  • @release (Laguna 262K): zero-junk hygiene scan + │
    │    WSL2 --mode isolated clean-container check       │
    └──────────────────────────┬──────────────────────────┘
                               │ CLEARED
                               ▼
                 @lead freezes stage-N/ & opens stage-(N+1)
```

---

## 3. How to Stand Up This Factory Yourself (Reproducibility)

Any engineering team can point **Aegis-Five v3.0** at a completely different multi-stage software benchmark without editing a single word in `mandates/`:

1. **Install BAND Desktop** (`https://docs.band.ai/band-desktop`) and sign in with a free account at `https://app.band.ai/`.
2. **Install OpenCode (`opencode-ai`)** and configure your free NVIDIA NIM API key locally (`opencode auth login -p nvidia`; never commit credentials).
3. **Create 5 Seats in BAND Desktop** with exact handles matching the mandate filenames:
   - `lead` ← `mandates/lead.md` (`nvidia/minimaxai/minimax-m3.1-flash`)
   - `dev` ← `mandates/dev.md` (`nvidia/nvidia/nemotron-3-ultra-550b-a55b`)
   - `optimizer` ← `mandates/optimizer.md` (`nvidia/nvidia/nemotron-3-ultra-550b-a55b`)
   - `auditor` ← `mandates/auditor.md` (`nvidia/thinkingmachines/inkling-2-small`)
   - `release` ← `mandates/release.md` (`nvidia/poolside/laguna-xs-2.1`)
4. **Create One Fresh BAND Room** containing only those 5 seats plus the operator.
5. **Dispatch One Task Message** naming the absolute repository path, active track, checks folder, and isolated harness command — then step back completely until `@lead` posts the final report.
6. **Export Room & Verify:** Download the full unedited room log as `room.json` from BAND Console, generate `usage.json`, and run offline isolated verification.

---

## 4. Failure Catching & Recovery Mechanisms

| Failure Mode | Caught By | Automated Recovery Inside BAND Room |
| :--- | :--- | :--- |
| Subtle spec clause missing from sample checks (auth order, unknown fields, `SIGKILL` durability, 50-conc races) | `@auditor` | Posts minimal repro + violated spec section to `@dev`; blocks Phase C until new SHA passes |
| Naive baseline algorithm leaves large objective/simulator loss | `@optimizer` | Runs single-worker 3-generation ablation across ≥5 seeds, hands exact forward-loss/knapsack spec to `@dev`, re-benchmarks live container |
| External CDN or outbound network dependency (passes host mode, fails isolated mode) | `@auditor` & `@release` | Mandatory `--mode isolated` verification before every stage freeze |
| Stray debug scripts, `.pytest_cache`, nested `.git`, or secrets | `@release` | Issues `HOLD` until clean working tree & hygiene scan report `0 problem(s)` |
| Stage overshoot (early stage prematurely satisfying later stage) | `@lead` & `@release` | Strict sequential spec-gating + next-stage negative probe |

---

## 5. Measured Cost, Time & Telemetry *(Populated After Final Dark-Factory Run)*

> **Note:** All numbers below will be populated strictly from measured `room.json` timestamps, `usage.json`, and OpenCode/NVIDIA NIM telemetry after the official post-kickoff run.

| Stage | Wall-Clock Time | Commits | Defects Caught & Fixed | Normalized Score vs Baseline | Estimated API Cost (USD) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Stage 1 | *TBD on live run* | *TBD* | *TBD* | *TBD* | \$0.00 |
| Stage 2 | *TBD on live run* | *TBD* | *TBD* | *TBD* | \$0.00 |
| Stage 3 | *TBD on live run* | *TBD* | *TBD* | *TBD* | \$0.00 |
| Stage 4 | *TBD on live run* | *TBD* | *TBD* | *TBD* | \$0.00 |
| **Total** | **TBD** | **TBD** | **TBD** | **TBD** | **\$0.00** |
