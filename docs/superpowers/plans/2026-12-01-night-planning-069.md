# Heating AI 0.6.9 — нічне планування Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Preserve and execute the validated conditional AUTO night reserve when a bounded, physically safe partial scenario reduces the forecast thermal deficit.

**Architecture:** Keep `stable_plan()`, `replay()`, `refine_night_plan()`, and `attach_auto_opportunity()` as the only planning path. Revalidate the opportunity after background replay, keep physical execution behind the existing runtime safety gate, and expose only derived fields to the existing UI.

**Tech Stack:** Python unittest/pytest-compatible tests, native Home Assistant package build, Node frontend tests, existing Makefile and release tooling.

**Spec:** `docs/superpowers/specs/2026-12-01-night-planning-069-design.md`

## Global Constraints

- Base commit is `f301afe8036b4481ebc864cd23a98c97c3d7ba11` / v0.6.8.
- Do not change thermal coefficients, learning, KWS, archive, energy counters, model state, or user configuration.
- Keep single-flight/background execution and do not run the full optimizer on every sensor update.
- Keep AUTO upper safety estimate at 9.84 kW and require `adaptive_auto_safe()` immediately before execution.
- Generated UI assets must be rebuilt with `python tools/build_ui.py`; do not hand-edit generated files.
- Release only after A/B evidence, full tests, version/changelog update, and a production verification plan.

## Review Focus

- Background replay must not silently discard `adaptive_auto_opportunity`; test the full adapter path.
- Current grid loss must stop commands without vetoing future mathematical planning; test both states.
- Partial interval acceptance must not spend budget twice or double-count energy; test budget and accounting.
- A stale/restarted plan must not become a physical permission; test offer freshness/model/cycle checks.
- UI must distinguish conditional reserve from actual heat and show a specific unused-time reason.

### Task 1: Reproduce the three regressions

**Files:**
- Modify: `tests/test_background_control.py`
- Modify: `tests/test_adaptive_auto_opportunity.py`
- Modify: `tests/test_full_night_variant.py`

**Interfaces:**
- Consumes: existing `background_plan()`, `stable_plan()`, `refine_night_plan()`, `attach_auto_opportunity()`.
- Produces: failing regression tests for background reserve retention, planning under current safety stop, and partial interval acceptance.

- [x] Add tests that fail on v0.6.8: reserve exists in `stable_plan()` but survives background replay and reaches `planned_adaptive_night`; partial candidate is accepted when full candidate is rejected; current `safety_stop` does not prevent future planning.
- [x] Run focused tests and record the expected failures.

### Task 2: Fix bounded night search and conditional opportunity

**Files:**
- Modify: `apps/heating_ai/heating_stability.py`
- Modify: `tests/test_adaptive_auto_opportunity.py`
- Modify: `tests/test_full_night_variant.py`

**Interfaces:**
- Consumes: `replay()`, `heat_runs()`, `full_night_variant()`, `night_gap_variants()`, `adaptive_auto_safe()`.
- Produces: a bounded `attach_auto_opportunity()` that returns the best validated partial reserve and diagnostics/reason.

- [x] Remove only the early `safety_stop` veto from `refine_night_plan()`; retain actuator checks inside replay and all runtime vetoes.
- [x] Replace all-or-nothing AUTO attachment with full → longest gap → bounded partial candidates, using 15/5-minute steps only within the existing deadline and minimum session/pause rules.
- [x] Compare each candidate against the same nominal main-plan model, enforce upper/energy/day/night/comfort constraints, and retain the best verified result on timeout.
- [x] Add explicit `adaptive_auto_opportunity` absence/rejection reason fields without claiming unproven physical impossibility.
- [x] Run focused tests and confirm RED→GREEN.

### Task 3: Revalidate and publish the background result

**Files:**
- Modify: `apps/heating_ai/heating_climate.py`
- Modify: `apps/heating_ai/heating_ui.py`
- Modify: `tests/test_background_control.py`
- Modify: `tests/test_history_async_dispatch.py`

**Interfaces:**
- Consumes: Task 2's canonical `attach_auto_opportunity()` output.
- Produces: final forecast/reference/runtime state with a current, validated conditional offer.

- [x] After current-input replay and `apply_search_diagnostics()`, call `attach_auto_opportunity()` on the fresh result, then create the reference from that result.
- [x] Preserve stale-result rejection, plan IDs, input checks, single-flight behavior, and no synchronous optimizer path.
- [x] Ensure `planned_adaptive_night` is replaced/cleared from the final published forecast and runtime sees only that current offer.
- [x] Add full-chain assertions for safe execution, stale/unsafe rejection, grid-off command suppression, no duplicate commands, and no duplicate energy accounting.

### Task 4: Expose diagnostics in the existing UI and add the reconstruction fixture

**Files:**
- Modify: `frontend/src/20-panel-views.js`
- Modify: `tests/frontend.test.mjs`
- Create: `tests/heating_069_precheck.py`
- Modify: `VERSION`, `CHANGELOG.md`
- Regenerate: `frontend/heating-panel.js`, `apps/heating_ai/heating_ui_assets.py`

**Interfaces:**
- Consumes: `morning_reserve.adaptive_auto_opportunity` and unused-time reason fields.
- Produces: compact plan/history display and reproducible non-archival acceptance scenario.

- [x] Show available minutes, main planned minutes, conditional reserve, unused minutes, expected minimum, and concrete unused reason; retain existing conditional styling and actual/planned/outage chart lanes.
- [x] Add frontend assertions that conditional reserve is not rendered as actual consumption.
- [x] Encode the supplied 01.12 values as a reconstruction check and label it as such.
- [x] Rebuild generated assets and bump release metadata without changing model/state data.

### Task 5: Full verification, A/B, review, and release preparation

**Files:**
- Create: `docs/validation/heating-069-validation.md`
- Modify: `docs/superpowers/plans/2026-12-01-night-planning-069.md`

- [x] Run focused, all Python, JS, native HA, browser UI, archive/backup, and performance checks.
- [x] Run identical-input A/B comparison v0.6.8 vs candidate: median, p95, max planner time and CPU/RSS; require CPU regression ≤5% and restart overhead ≤5 seconds.
- [x] Run `make check test`, inspect generated hashes, and verify no forbidden files changed.
- [x] Perform fresh whole-branch code review and fix Critical/Important findings with RED→GREEN tests.
- [ ] Create the PR from the release branch; merge/release/install only after the user’s stated authorization gate and then verify the published production forecast/runtime/model after restart.

## Risks and Mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| Replaying with current actuator state rejects future sessions | Reserve disappears again | Keep actuator in replay for physical candidate validation but remove only the planner's early veto; add regression test. |
| Partial search accepts too much heat | Comfort/budget/energy regression | Compare against same nominal baseline, enforce all current constraints, bounded deadline, and runtime `adaptive_auto_safe()`. |
| Generated UI drift | Marketplace mismatch | Run `build_ui.py` and frontend tests; review generated digest. |
| Missing attached precheck script | Exact fixture mismatch | Use the values in the request and mark the result reconstruction, not archive replay. |

