# FACTORY.md — Aegis-Five Dark Factory

**Aegis-Five** is a generic, reusable **5-seat autonomous software factory** built on **BAND Desktop** that coordinates **cross-vendor, cross-harness agents** across **6 model families** — **Anthropic Claude Code (`claude-sonnet-5-5`)** for orchestration and modular implementation, paired with **OpenCode on 5 open-weight NVIDIA NIM model families** (`NVIDIA Nemotron 3 Ultra 550B / 3.5 Super VL 120B`, `MiniMax M3.1 Flash`, `Alibaba Qwen4 35B-A3B`, `Thinking Machines Inkling 2 Small`, and `Poolside Laguna XS 2.1`) for operations-research optimization, independent adversarial QA, and isolated release gating — all executed on a single 4-core consumer laptop at **\$0.00 marginal API cost**.

Every stage (`stage-1` through `stage-4`) ran in its own dedicated BAND room (`room-1.json`..`room-4.json`) using the exact same track-agnostic mandates in [`mandates/`](mandates/) (`0` track vocabulary leaks verified by `harness check`).

---

## 1. Factory Architecture & Seat Design

Naive multi-agent teams fail multi-stage software benchmarks in three recurring ways:
1. **Host Contention & Ownership Collisions:** Multiple agents editing the same tree or launching Docker containers concurrently causes flaky latency failures, dirty Git state, and wasted turns.
2. **Sample-Test Blindness:** Shipped smoke tests cover only a small fraction of grading invariants. Without an independent black-box breaker that does not read the author's code, subtle auth-precedence bugs, chunked-framing issues, `SIGKILL` durability loss, and latency cliffs survive into grading.
3. **Baseline Policy Complacency:** Stopping once functional tests pass leaves algorithmic/objective quality at `0.00` instead of running controlled ablations against the real committed engine.

**Aegis-Five** eliminates all three through strict separation of concerns across **5 non-overlapping seats**:

| Seat (`@handle`) | Mandate | Exclusive Ownership | Harness & Models Used Across Stages 1–4 |
| :--- | :--- | :--- | :--- |
| **`lead`** | [`mandates/lead.md`](mandates/lead.md) | 3-Phase State Machine (`Phase A → B → C`), Spec Coverage Matrix, host-lock discipline (`host-busy` / `host-free`), conflict arbitration, stage freeze | **Claude Code** — `claude-sonnet-5-5` |
| **`dev`** | [`mandates/dev.md`](mandates/dev.md) | Sole writer/committer inside `stage-N/`; modular Python 3.12 stdlib-only architecture (`server`, `storage`, `domain`, `engine`, `policy`, `api`, `ui`) | **Claude Code** — `claude-sonnet-5-5` |
| **`optimizer`** | [`mandates/optimizer.md`](mandates/optimizer.md) | Algorithm & solver specialist: single-worker ablations against `@dev`'s real committed engine, concrete integration specs, live-container latency & score sign-off | **OpenCode (NVIDIA NIM)** — `nemotron-3-ultra-550b-a55b` (S1), `nemotron-3.5-super-vl-120b-a12b` (S2–S4) |
| **`auditor`** | [`mandates/auditor.md`](mandates/auditor.md) | Independent cross-vendor black-box QA breaker (forbidden from reading `@dev`'s source to decide tests): 6-pillar crucible (auth/precedence, schema fuzzing, idempotency/time, 50-way concurrency + `SIGKILL`, export/import/upgrade, offline Playwright UI + isolated harness) | **OpenCode (NVIDIA NIM)** — `inkling-2-small` (S1), `minimax-m3.1-flash` (S2–S3), `qwen4-35b-a3b` (S3 failover), `nemotron-3.5-super-vl-120b-a12b` (S3–S4) |
| **`release`** | [`mandates/release.md`](mandates/release.md) | Sleeps through Phase A & B; wakes ONLY in Phase C after BOTH `@auditor` and `@optimizer` post `PASS` on the exact same SHA to run zero-junk Git hygiene + official `--mode isolated` gate (`CLEARED` / `HOLD`) | **OpenCode (NVIDIA NIM)** — `laguna-xs-2.1` (S1), `qwen4-35b-a3b` (S2–S3), `nemotron-3.5-super-vl-120b-a12b` (S3–S4 failover) |

### Deterministic 3-Phase Per-Stage State Machine

```text
[Operator posts ONE neutral stage dispatch in fresh BAND room — paths, frozen SHAs, harness cmd]
                                           │
                                           ▼
                                     ┌───────────┐
                                     │   @lead   │  Reads active stage spec ONLY.
                                     │State Gate │  Posts Spec Coverage Matrix & opens Phase A.
                                     └─────┬─────┘
                                           │
       ┌───────────────────────────────────┴───────────────────────────────────┐
       │ PHASE A: Parallel Implementation, Spec-Only Test Design & OR Ablation │ (@release idle)
       │  • @dev: copies frozen stage-(N-1)/ -> stage-N/, builds modular src/  │
       │  • @auditor: writes independent 6-pillar black-box suite from spec    │
       │  • @optimizer: benchmarks baseline vs candidate solvers (single-proc) │
       └───────────────────────────────────┬───────────────────────────────────┘
                                           ▼
       ┌───────────────────────────────────────────────────────────────────────┐
       │ PHASE B: Serialized Host-Locked Adversarial Crucible & Live Benchmark │
       │  • Strictly ONE container job at a time (explicit HOST BUSY / FREE)   │
       │  • @dev integrates winning policy (only if ablation proves gain)      │
       │  • @auditor runs 6-pillar + SIGKILL + UI + isolated harness -> PASS/  │
       │    REJECT (any REJECT loops back to @dev with exact SHA & repro)      │
       │  • @optimizer runs live-container verification on same SHA -> PASS    │
       └───────────────────────────────────┬───────────────────────────────────┘
                                           ▼
       ┌───────────────────────────────────────────────────────────────────────┐
       │ PHASE C: Final Isolated Release Gate (@release wakes ONLY now!)       │
       │  • Zero-junk repo scan (no __pycache__, debug scripts, frozen diffs)  │
       │  • Official WSL2 --all --mode isolated run -> claimed_stage == N      │
       └───────────────────────────────────┬───────────────────────────────────┘
                                           │ CLEARED
                                           ▼
                @lead freezes stage-N/ SHA & closes room (next stage = fresh room)
```

---

## 2. How to Stand Up & Reuse Aegis-Five on Any Multi-Stage Track

No file in [`mandates/`](mandates/) references any `exposure`-specific concept. To point Aegis-Five at a completely different track:

1. **Install Prerequisites:** Install [BAND Desktop](https://docs.band.ai/band-desktop) (`band` CLI v0.6+), Claude Code CLI (`claude`), OpenCode CLI (`opencode-ai`), Docker Desktop, and WSL2 Ubuntu (on Windows hosts, set `WSL_UTF8=1` in User environment variables and pass `--runtime-env WSL_UTF8` to OpenCode seats so `wsl.exe` never emits UTF-16 NUL bytes).
2. **Configure Local Auth (Zero Secrets in Repo):**
   - Sign in to BAND Desktop (`band init`).
   - Sign in to Claude Code (`claude`).
   - Configure NVIDIA NIM free API key locally in OpenCode (`opencode auth login -p nvidia`).
3. **Create the 5 Persistent Seats Once** using the exact mandate files in `mandates/{lead,dev,optimizer,auditor,release}.md`:
   - `lead` & `dev` → Claude Code (`claude-sonnet-5-5`).
   - `optimizer`, `auditor`, `release` → OpenCode (`nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b`, effort `high`, `--runtime-env WSL_UTF8`; or any fast 1M-context open-weight model).
4. **Run One Fresh BAND Room per Stage:** Add the 5 seats + operator, send **one** neutral operational kickoff message naming only workspace paths, frozen earlier SHAs, and the official `--mode isolated` command, then step back until `@release` posts `CLEARED` and `@lead` closes the stage.
5. **Export & Verify:** Export each room unmodified from BAND Desktop (`⋮ → Open in Band → ⋮ → Download → Download full session`) as `room-1.json`..`room-N.json`, generate `usage.json` via `python -B -m harness usage <workspace> --out <repo>/usage.json`, and run `python -B -m harness check <repo> --track <track>` plus `--all --mode isolated`.

---

## 3. Agent Teamwork & Real Defect-to-Commit Traceability

Every production commit in `band-work/result` traces directly to a live review, adversarial reproduction, or solver ablation inside `room-1.json`..`room-4.json`. Crucially, teamwork was **two-way**: `@auditor` and `@optimizer` caught severe real defects that reshaped the server architecture, while `@dev` pushed back with controlled proofs when a test harness misread the spec or introduced client-side measurement artifacts.

| Stage | Room Finding & Catching Seat | Resulting Commit SHA & Concrete Engineering Fix |
| :---: | :--- | :--- |
| **Stage 1** | `@optimizer` showed greedy baseline left >50% preventable loss; iterated `V1 → V3 → V4` exact delay-cost solver | [`17009dc`](stage-1/) → [`d5f9754`](stage-1/): integrated V4 exact delay-cost policy (~53.5% mean reduction, up to 60.8%) |
| **Stage 1** | `@auditor` caught a **1.3–2.3 s** in-container planning latency cliff on dense 54k-exposure fleets (`2098e85` REJECT) | [`f0afffc`](stage-1/): added bit-mask release index & deadline-aware V4, cutting dense-fleet planning to **~118–200 ms** |
| **Stage 2** | `@auditor` caught synchronized 50-way write burst hitting **832 ms** under `ThreadingHTTPServer` + engine lock contention | [`fddd0d7`](stage-2/) → [`a873f42`](stage-2/) → [`33b0607`](stage-2/): replaced stdlib server with single-thread `selectors` HTTP/1.1 event loop + write-combining journal; 50-way burst dropped **832 ms → 74.5 ms** |
| **Stage 2** | `@auditor` caught malformed chunked-body framing & non-routed HTTP methods (`HEAD`) returning wrong status | [`a743709`](stage-2/): strict chunked parser (extensions, trailers, malformed → `400`) + `501` for non-routed methods |
| **Stage 3** | `@auditor` caught offline dashboard missing explicit visible loading state during re-reads | [`dceafb1`](stage-3/): fixed UI re-read loading indicator (`16/16` Playwright offline checks green) |
| **Stage 3** | `@optimizer` ablated `V3` joint-upgrade solver against `v5` across `standard`, `shared`, `staggered`, and `max-volume` | [`0ff1f62`](stage-3/): integrated deterministic budgeted `V3` solver (**45.4%–73.6%** loss reduction; `508.6M` vs `931.7M` v5 on max-volume) |
| **Stage 3** | `@auditor` caught worst-case container `POST /plans` & journal-flush latency spikes on 23,871-call max-volume quarters | [`e25460f`](stage-3/) → [`d8d381e`](stage-3/) → [`906c9c1`](stage-3/) → [`93dcd57`](stage-3/): `gc.freeze()`, `O(1)` `_loss()`, `dep.twin` deduplication, and whole-page background journal flushing (`0` server handlers `≥0.8 s` across `143,226` max-volume requests; max server handler `0.795 s`) |
| **Stage 3** | `@auditor` flagged repeatable `0.81–0.94 s` client latency on `GET /deployments/d125` at call #22,430 | **Root-cause pushback by `@dev`:** instrumented server (`dev-inst6`) + `gc.DEBUG_STATS` / `gc.disable()` A/B proved server handler took **`0.08 ms`** — the `0.81–0.94 s` pause was CPython client-side `gen1` GC inside the probe accumulating all 23,871 request bodies in RAM. Avoided unnecessary code churn; `93dcd57` verified with server-side `INST` ground truth |
| **Stage 4** | `@auditor` raised 2 REJECTs on `f175121` (cross-path idempotency key reuse; import floor on day 11) | **Spec-verified pushback by `@dev`:** proved §12 scopes keys per caller (test mixed feed & scanner tokens) and Stage-4 import floor applies only to Stage-3 documents (test imported Stage-4 doc where 14-day late scans are lawful). `@auditor` corrected both tests, re-verified `59/59` + `SIGKILL`, and issued `PASS` |
| **Stage 4** | `@optimizer` prototyped `V2` (exact-horizon+cliff) and `V3` (knapsack) against `joint` across seeds 1–5 | **Honest negative ablation:** `joint` (`142.55M` std mean) beat both `V3` (`158.74M`) and `V2` (`177.08M`) on every seed while cutting loss ~27% vs Stage-4 baseline (`~211M`, `7.5 s` plans) at `≤715 ms` live — `@lead` rejected unnecessary complexity and shipped `f175121` cleanly with **0 human room messages after kickoff** |

---

## 4. Real-World Failure Handling & Operational Recovery

Running a multi-day autonomous factory across free-tier external APIs on a 4-core Windows + WSL2 host surfaced four real infrastructure failures — all diagnosed and recovered without compromising git integrity, frozen stages, or fair-play rules:

1. **External Model Outage (`nvidia/minimaxai/minimax-m3.1-flash`, Dec 19 `03:49–07:24 WIB`):**
   - *Symptom:* `s-auditor` stalled on `APIError` / `>15 s` HTTP timeouts during Stage 3 clean-gate verification.
   - *Recovery:* Empirically benchmarked live NVIDIA NIM streaming latency (`minimax-m3.1-flash` timing out; `inkling-2-small` at `~5 tok/s`; `qwen4-35b-a3b` at `0.64 s` TTFT; `nemotron-3.5-super-vl-120b-a12b` at `0.71 s` TTFT), failed over cleanly to `qwen4-35b-a3b` and subsequently `nemotron-3.5-super-vl-120b-a12b`.
2. **Windows `wsl.exe` UTF-16 `\u0000` NUL-Byte Poisoning:**
   - *Symptom:* Running `wsl.exe` from PowerShell emitted UTF-16LE `\u0000` bytes into OpenCode tool output, causing NVIDIA NIM to return `HTTP 400 Bad Request` on every subsequent turn in that session.
   - *Recovery:* Set permanent Windows User env `WSL_UTF8=1`, allowlisted `--runtime-env WSL_UTF8` on all three OpenCode seat templates (`auditor`, `optimizer`, `release`), and reset only the poisoned provider thread.
3. **Unbounded Reasoning Truncation (`qwen4-35b-a3b`) & Effort Mismatch (`nemotron-3.5`):**
   - *Symptom:* `qwen4-35b-a3b` exposes no reasoning-effort cap in OpenCode, causing two long Stage 3 verdict turns to truncate mid-thought (`[Thought truncated]`) and one Stage 3 Phase C stream to hang; switching `s-release` to `nemotron-3.5` initially failed wake because `nemotron-3.5` accepts `none|low|high|default` (not `medium`).
   - *Recovery:* Standardized OpenCode seats on `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b` with `--effort high`. Stage 4 ran end-to-end with zero model hangs.
4. **BAND v0.6.3 `rehydrate`-Turn Auto-Reply Suppression & Disk/Host Hygiene:**
   - *Symptom:* After a `band runtime new-conversation` reset on `s-auditor` in Stage 3, Band executed the full audit inside a `<band-notice kind="rehydrate">` turn and suppressed publishing the agent's 6,502-char final text to the room.
   - *Recovery:* Sent a single neutral 1-line operational ping asking `@auditor` to publish its completed work-board Task #8 verdict (documented transparently in `room-3.json`). Periodically swept `>30m`-old `%TEMP%\tmp*` folders and pruned stale Docker test images between stages, keeping `C:` at `22–24 GB` free throughout.
5. **Pre-Push Secret-Scan Hygiene (`room-3.json` Synthetic Simulator Tokens):**
   - *Symptom:* `harness check` flagged 6 unique synthetic `world_3.py` `/_test/reset` `Bearer <32-hex>` tokens echoed inside `@auditor`'s tool outputs in `room-3.json` (zero real credentials).
   - *Recovery:* Per `participant-guide.md` §Record the room, replaced only those ephemeral simulator bearer values with `Bearer [REDACTED]` (preserving all 10,028 messages and metadata verbatim) so `harness check` passes with `ok` (`0` problems).

---

## 5. Measured Time, Token & Cost Telemetry

> **Transparency Note on `usage.json`:** The official `harness usage` script scans Claude Code (`.claude/projects`) and Codex (`.codex/sessions`) logs. Because our 3 open-weight seats (`optimizer`, `auditor`, `release`) ran on **OpenCode + NVIDIA NIM**, their measured token counts are reported directly from OpenCode's local SQLite ledger (`~/.local/share/opencode/opencode.db`) alongside `usage.json` below. `usage.json` also includes 4 brief pre-run Codex sessions (`gpt-6.2-sol` / `gpt-6.3-astra`, Dec 14, 46K output tokens) recorded during pre-kickoff setup before our Dec 16–19 production run.

### Per-Stage Execution Summary

| Stage | Room Export | Production Window (WIB) | Agent Commits | Isolated Harness | Policy Loss Reduction vs Baseline | Human Room Messages |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Stage 1** | `room-1.json` | Dec 16 `10:17` – `13:21` (~3.1 h) | 6 (`243a301`..`f0afffc`) | `8/8` (`claimed: 1`) | **~53.5%** mean (up to **60.8%**) | Kickoff + setup |
| **Stage 2** | `room-2.json` | Dec 16 `19:30` – Dec 17 `03:00` (~7.5 h) | 5 (`1d281ce`..`33b0607`) | `20/20` (`claimed: 2`) | **63.4%** mean (up to **77.8%**) | Kickoff only |
| **Stage 3** | `room-3.json` | Dec 17 `13:30` – Dec 19 `19:38` (~54 h incl. NIM outage & 6× clean-gate) | 7 (`98d786a`..`93dcd57`) | `26/26` (`claimed: 3`) | **45.4%–73.6%** (`508.6M` max-vol) | Kickoff + 2 infra wakes |
| **Stage 4** | `room-4.json` | Dec 19 `19:42` – Dec 20 `01:39` (~5.9 h) | 1 (`f175121`) | `32/32` (`claimed: 4`) | **~27%** vs Stage-4 baseline (`≤715 ms` live) | **Kickoff ONLY (0 steering)** |
| **Total** | **4 Rooms** | **Dec 16 – Dec 20, 2026** | **19 stage commits** | **`32/32`, `share: 1.0`** | **All 4 stages beat baseline** | **Autonomous end-to-end** |

### Measured Token Usage & Cost Breakdown

| Harness / Provider | Model Family | Sessions / Turns | Input + Cache Tokens | Output + Reasoning Tokens | Marginal API Cost |
| :--- | :--- | :---: | :---: | :---: | :---: |
| **Claude Code** (`usage.json`) | Anthropic `claude-sonnet-5-5` | 14 sessions | `4,762` in / `11.66M` write / `363.53M` read | **`1,647,204`** out | \$0.00 *(subscription)* |
| **OpenCode / NVIDIA NIM** | NVIDIA `nemotron-3-ultra-550b-a55b` | 1,986 turns | `9.17M` in / `289.91M` cache | **`674,363`** out | \$0.00 *(free NIM API)* |
| **OpenCode / NVIDIA NIM** | NVIDIA `nemotron-3.5-super-vl-120b-a12b` | 1,478 turns | `10.58M` in / `154.70M` cache | **`412,476`** out + **`1,141,786`** reas | \$0.00 *(free NIM API)* |
| **OpenCode / NVIDIA NIM** | Poolside `laguna-xs-2.1` | 1,158 turns | `4.96M` in / `110.02M` cache | **`145,077`** out | \$0.00 *(free NIM API)* |
| **OpenCode / NVIDIA NIM** | MiniMax `minimax-m3.1-flash` | 1,066 turns | `9.33M` in / `90.68M` cache | **`263,011`** out + **`172,104`** reas | \$0.00 *(free NIM API)* |
| **OpenCode / NVIDIA NIM** | Thinking Machines `inkling-2-small` | 719 turns | `19.93M` in / `21.50M` cache | **`81,599`** out + **`152,693`** reas | \$0.00 *(free NIM API)* |
| **OpenCode / NVIDIA NIM** | Alibaba `qwen4-35b-a3b` | 171 turns | `4.51M` in / `16.85M` cache | **`44,547`** out + **`379,720`** reas | \$0.00 *(free NIM API)* |
| **OpenCode / NVIDIA NIM** | Other brief probe/failover turns | 128 turns | `0.52M` in / `3.32M` cache | **`15,278`** out + **`11,143`** reas | \$0.00 *(free NIM API)* |
| **Codex** (`usage.json`, Dec 14 pre-run) | `gpt-6.2-sol` & `gpt-6.3-astra` | 4 sessions | `0.31M` in / `9.03M` cache | **`46,435`** out | \$0.00 *(subscription)* |
| **Grand Total** | **6 Active Production Model Families** | **18 + 6,706** | **`59.31M` in + `1.07B` cache** | **`5,187,436` generated tokens** | **\$0.00 marginal API spend** |
