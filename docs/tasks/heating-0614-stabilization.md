# Heating AI 0.6.14 · Issue #104

Base production v0.6.13 at `f727759444c974444a75a39a9320e71ce50ec40f`. Candidate branch `fix/0614-planning-stabilization`. The draft PR head identifies the exact build under review. Keep the PR in draft until the remaining acceptance evidence is available.

## Reproduction and changes

- Read-only HA confirmed the native version, stale forecast, and separate planning failure described in Issue #104.
- The two numerical passes can both return `None`. The deterministic hot-return fixture reproduces the old exception in `heating_model.plan → search → deficit`. It uses incident-like weather and comfort limits with a synthetic 54 °C return and an already held command. This is a contract reproduction. The exact inputs and inner frame of the live incident were unavailable.
- Candidates from the night, assisted, ordinary, outage and preheat searches can be absent independently. Exhaustion returns a coast projection with the rejected stages, no executable reference and no AUTO offer. It does not contribute to automatic forecast-accuracy or initial-cycle energy cohorts. A power recommendation cannot qualify an exhausted search.
- A material model, policy, schedule, equipment, grid or permission change invalidates pending execution and AUTO authority immediately on the controller cycle. Workers remain single-flight. A materially stale result is discarded before acceptance. Identical heat runs after a strategy change retain their plan ID and publish the current strategy and revision. The optimization anchor still has its own timestamp. Spend-driven cost changes preserve running authority. Changing the configured monthly budget invalidates the old policy. The dispatch boundary also rechecks live strategy, window, comfort and budget helpers for plan-backed heat.
- Worker faults have bounded retry and sanitized type/frame diagnostics. Replay rejection requests a fresh optimization on the next normal retry. A genuinely failed control cycle still uses its existing error path. The panel shows the forecast's current status and does not present stale sessions as upcoming heat.
- No HA writes, release, install, restart, threshold changes, new writer, or new worker cadence were used.

## Dependency map and acceptance status

| Issue #104 | Evidence and boundary |
| --- | --- |
| A1 · Base, live evidence, replay input | Exact SHA and read-only HA verified. The restricted HA file endpoint could not retrieve the private input archive. |
| A2 · Red-before reproduction | Pure optimizer, stable planner and worker contract regressions. The actual packaged spawn process exercises the numerical failure in HA 2026.11. |
| A3 · Dependency audit | Current path: native sources and decisions → physical grid/KWS → validated settings, outages and environmental observations → optimizer and replay → worker results → adapter arbitration → voltage/KWS and command ledger → measured feedback, reports and archive. Learning consumes independently qualified observations; promotion changes the next plan's key. |
| B1 · Nullable search | Night/assisted, ordinary/outage and preheat comparisons tolerate absent candidates and preserve the bounded alternatives. |
| B2 · No executable plan | 24 h coast projection, no planned intervals or offer, search reasons preserved. Live minimum-on and physical vetoes still arbitrate. |
| B3 · Policies and timestamps | All six transitions covered at adapter level. Established day insurance, morning reserve, AUTO and DST fixtures are retained. Packaged process covers all six policy directions with selected on/off/unknown/recovered and AUTO/3/6/9 combinations. |
| B4 · Result/offer authority | Tests cover obsolete strategy results, retained plan ID with identical geometry, changed model/weather/room, and grid loss or manual pause during a job. |
| B5 · Worker and replay | Fault, stale result, timeout and late matching result tests exercise the existing worker. No-solution is handled before the reference is dereferenced. |
| B6 · Status | Independent planning, learning, storage and control health. Forecast has a strategy/revision. Failed plans provide the last meaningful error until a new result is accepted. |
| C1 · Physical authority | Existing native voltage, direct-grid independence, three-phase measurements, readiness, command journal, fallback and manual-energy tests. Native smoke uses simulated services and asserts zero live dispatch for planning jobs. |
| C2 · Outage and recovery | Existing outage/preheat, read-only prediction during blackout, return-of-power and notification checks. Actual recovery on production is pending. |
| C3 · Learning | Existing qualified physical heat/cool, external thermostat, KWS/AUTO, return, aging and independent holdout tests. Historical retraining and verification of the site's thermal holdout need private measurements. |
| C4 · Energy, history, UI and storage | Existing energy-provenance, pooled accuracy, backup, restore and archive tests. Real HA smoke restores the test model and archive. Its generic SecureTar mutation probe still reproduces short-read/invalid JSON when a synthetic file is replaced during archiving. Controlled stalled archive close used 4.005 s and held the writer lease until the worker finished. Whole-HA restart timing and broad backup atomicity require production-equivalent evidence. |
| D1 · Native regression matrix | Native spawn verifies regular and exhausted results and six directed policy/supply/profile combinations. Adapter fixtures additionally exercise delayed worker acceptance, actual dispatch choices and sampling. Production end-to-end feedback remains open. |
| D2 · End-to-end invariants | Integration and unit fixtures verify stale dispatch, heartbeats, no-solution and native voltage. Site-specific measured execution, notifications, learning and storage through a real outage remain pending. |
| D3 · Full suites | Local `make check test`: 976 Python and 85 JS tests. Real HA 2026.11 packaged startup, backup/restore, voltage, spawn and strategy matrix passed. Check GitHub Actions for the exact draft head. |
| D4 · Historical replay | Packaged synthetic comparisons match the base on scheduled, unknown and both DST cases. Matched cold fixed-output and reconstructed AUTO cases retained the same lower-limit deficit. Keep private inputs outside Git. Replay 3–7 days and the December incident when the archive export is available. |
| D5 · Performance | Pinned A/A/B against 0.6.13. A packaged planner run had exact outputs and equal isolated peak RSS (26,108 KiB each). Full-ring runtime held the same simulated command sequence. Median per-block tick p95 was 1.960 → 1.985 ms and median peak RSS 41,152 → 41,228 KiB. Peak RSS passed. A/A timing variance prevented passing the CPU gate. The simulated scheduler fixture also reported a learning-submission limitation. The fitter timing is measured separately from that fixture. Interpret runner timings separately from production restart and whole-host CPU/RAM. |
| D6 · Acceptance and rollback | Rollback target is Marketplace 0.6.13 on the exact base SHA above. Before installation, verify a coordinated state/model/archive/energy/journal backup. |
| Release and live acceptance | Verify the exact candidate, required CI and replay/performance evidence before asking for merge, release or installation. The owner restarts HA. Then verify loaded version, control/learning/storage, strategy/plan, actual KWS feedback after a natural recovery and first-night coverage. |

## Continuation

Finish the missing private replay, exact-head CI and resource checks. Reuse this branch and update this checkpoint with the results. Keep production on the current version until the remaining release gates are closed or the owner explicitly approves an evidence exception.
