# Heating AI 0.6.9 — validation record

Date: 2026-12-01. Base: production 0.6.8, merge `f301afe8036b4481ebc864cd23a98c97c3d7ba11`.

## Functional result

- `stable_plan()` creates the conditional AUTO opportunity.
- `background_plan()` replays the result, revalidates the opportunity on the fresh forecast, and publishes it in both forecast and plan reference.
- A temporary supply stop no longer vetoes future mathematical planning; the current physical command remains blocked.
- Full AUTO candidates are tried first. When budget rejects the full candidate, admissible partial sessions remain available.
- `adaptive_auto_safe()` and the existing dispatch protections remain required immediately before execution.
- A stale or unqualified opportunity is removed and receives a concrete rejection reason.

The reconstructed 01.12 fixture (`tools/heating_069_precheck.py`) produced 450 available minutes, 329 minutes in the main plan, and 121 conditional minutes. It is explicitly not a private-archive replay.

## Automated checks

- `make check`: passed.
- `make test`: passed — 951 Python tests and 81 JavaScript tests.
- `python tools/check_night_opportunity.py <v0.6.8-tree>`: passed for fixed cold and reconstructed AUTO cases; no deficit regression; conditional AUTO reserve is present.
- `python tools/benchmark_online_archive.py --entries 100000`: passed; exact restart reads preserved, maintenance promoted the packed archive.
- Marketplace package: 56 files, version 0.6.9, SHA-256 `12465230c7e98cff41cf751c9e3434c6f7906e01ea3bc7c79f4de08c3a4be2c4`.
- Frontend unit suite: 81/81 passed.

## A/B and performance

Planner A/B on identical scheduled/unknown inputs showed the scheduled `stable_plan` CPU median at approximately +1.7% for the candidate; RSS stayed at about 31.5 MiB. The reconstructed AUTO check had no deficit regression and used the available conditional window.

Controlled single-CPU runtime measurement used 30 randomized triplets. Aggregate daily CPU median changed from 8.3386 s to 8.4589 s (+1.06%); p95 changed −4.37%; maximum changed −4.74%. The benchmark classified individual small operations as inconclusive noise, while exact command sequences matched and RSS passed.

## Environment-limited checks

- Playwright browser smoke could not start because the environment has no `/usr/lib/chromium/chromium`; JavaScript UI tests passed.
- Native HA 2026 smoke could not start because the environment does not have the `homeassistant` Python package; the complete mocked native/archive/backup suite in `make test` passed.

PR #99 is merged into main. Release and Marketplace publication are intentionally performed by the post-merge Tests workflow; Home Assistant installation and restart remain pending.
