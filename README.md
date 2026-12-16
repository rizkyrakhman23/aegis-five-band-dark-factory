# Aegis-Five Dark Factory

**Event:** Starfield Labs × BAND — Dark Factory Hackathon (December 14–21, 2026)  
**Track:** `exposure`  
**Architecture:** 5-seat **100% open-weight** autonomous software factory (`lead`, `dev`, `optimizer`, `auditor`, `release`) orchestrated inside **BAND Desktop** across **4 frontier open-weight model families** via OpenCode + NVIDIA NIM (\$0 API spend).

## Repository Layout

```text
.
├── README.md          # Overview & judge quickstart
├── FACTORY.md         # Full factory architecture, reproducibility guide, failure handling & cost report
├── mandates/          # 5 generic, track-agnostic seat mandates (Harness + Model declared)
│   ├── lead.md        # Claude Code — claude-sonnet-5-5 (orchestrator)
│   ├── dev.md         # Claude Code — claude-sonnet-5-5 (stdlib-only modular engineer & UI)
│   ├── optimizer.md   # OpenCode — nvidia/nvidia/nemotron-3-ultra-550b-a55b (550B MoE)
│   ├── auditor.md     # OpenCode — nvidia/thinkingmachines/inkling-2-small (1M ctx)
│   └── release.md     # OpenCode — nvidia/poolside/laguna-xs-2.1 (262K ctx)
├── room-1.json .. room-4.json  # Unedited BAND Desktop per-stage room exports
├── usage.json         # Measured model/token telemetry (added on final run)
├── stage-1/           # Self-contained Stage 1 service (Dockerfile + RUN.md + source)
├── stage-2/           # Stage 2 cumulative service + offline browser dashboard
├── stage-3/           # Stage 3 cumulative service
└── stage-4/           # Stage 4 cumulative service
```

## How to Verify (For Judges)

```bash
# 1. Offline gate & mandate check (zero vocabulary leaks, valid room export, no credentials)
python -m harness check . --track exposure

# 2. Isolated offline container check across all completed stages
python -m harness run --track exposure --repo . --all --mode isolated
```

See [`FACTORY.md`](FACTORY.md) for the complete 100% open-weight factory design, seat handoff protocol, failure recovery logs, and measured telemetry.
