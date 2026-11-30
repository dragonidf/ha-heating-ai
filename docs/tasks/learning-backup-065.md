# Heating AI 0.6.5

[Issue #91](https://github.com/dragonidf/ha-heating-ai/issues/91). Candidate applied from the supplied patch to v0.6.4 at `5125e1da38b8433edd0611f6ece6b69f8c468f0e`.

## Candidate changes

- Thermal learning qualifies a physical outdoor state up to 90 minutes old using HA's last-reported time. It retains the 30-minute forecast gate, the previous weather fallback boundary, fresh return and room requirements, and the existing continuous evidence fences. A recent repeated physical report advances freshness. A repeated template evaluation alone does not qualify as an independent room observation.
- The primary temperature label follows the selected source. Backup thermostat bias is calibrated only from the matching room-source cohort. A historical bias without the derived-room cohort cannot be refreshed from a single matching reading. The aggregate helper and its offset are untouched.
- History shows live factors independently of the most recent scheduled report, observed rather than applied AUTO minutes, and pending independent checks. The existing forecast chart, paired benchmark, and technical controls remain available.
- The HA backup pause survives an integration reload, drains in-flight diagnostic journal publication, and suspends removal, compression, and shrinking telemetry while the TAR reader enumerates the files. A stuck pre-hook is bounded to five seconds. Pre cancellation releases the pause and post is safe after errors. New atomic staging uses the existing HA backup exclusion for `.cache`. Running the controller is not conditional on availability of that staging, so the fallback is not certified for hot backup.

## Evidence and guard review

- Recorder state transitions across 24 hours for the physical outdoor sensor: 37 numeric entries, 36 gaps, median 30 min, p90 88 min, 17 gaps above 30 min, 3 above 90 min. Maximum adjacent temperature change 0.30 °C. Recorder does not prove identical-value physical reports; live qualification uses `last_reported`. These observations support the scoped tolerance but are not a field A/B of accepted windows.
- Live v0.6.4 reported model v7, 0 qualified thermal windows and 0 verified room reports in the current published analysis after the source change. New provenance-qualified evidence is still needed. No retrospective A/B result inferred from Recorder.
- AUTO: 90 observed intervals / 450.1 min, no independent electrical holdout minutes, 76 insufficient-coverage rejections. Electrical fitting requires complete sessions on distinct days and 85% confirmed coverage with at most 45 s missing per interval. Thermal promotion independently checks heating and after-stop trajectories at both 1 h and 3 h. The existing power-only promotion path is independent of a proposal to change thermal coefficients. None of these guards was bypassed.
- Current KWS fit-only tolerance already permits a short measured gap of up to 45 seconds at ≥85% coverage. Independent validation still uses measured evidence; capacity, manual segments, operating mode, fresh voltage, command/ownership, confirmed return, fireplace residual, solar context and restart continuity gates remain in place.
- The optional outage proof remains disabled in this installation. A configured isolation relay, independently absent grid, absent contradictory voltage/power, continuous proof and valid thermal inputs are required. This contributes thermal evidence only.

## Release checkpoint

- [x] Source patch applied and package includes the actual backup platform.
- [x] Packaging gap fixed: `backup_generations.py`, required by `backup.py` and
  `critical_ledger.py`, is now included in the Marketplace ZIP. Rebuilt package
  contains 57 files; SHA-256 is recorded below.
- [x] Real HA 2026.11 Core backup writer executes pre/post callbacks. Extracted tar contains the old gzip and model under concurrent diagnostic append with the journal at 75% capacity. Staging is excluded. Injected backup error releases the gate and normal retention resumes. Native smoke covers restart, model preservation and voltage recovery.
- [ ] Supervised end-to-end backup/restore, including a physical-command journal transaction during the TAR walk. The same SecureTar `atomic_contents_add` traversal used by Supervisor reproduces `FileNotFoundError` when SQLite closes the last connection after the TAR has enumerated the command ledger WAL or SHM file. The diagnostic-directory fix cannot fence that independent WAL lifecycle. An additional SecureTar exercise reproduced a size mismatch when an atomic replacement of state.json shortened it between TAR metadata collection and open. A hot backup across changing durable files therefore still needs a consistent snapshot mechanism. Keep the candidate as draft until a transaction-safe backup/restore path is proven. Do not suspend command logging or drop the ledger to avoid the error.
- [x] The supplied offline backup proof passes 30/30 tests, including real
  SQLite/TAR race reproductions, cancellation, recovery, model/cursor
  preservation and rollback fencing. Existing repository suites remain the
  previously verified 907 Python / 80 JavaScript tests. The local environment
  cannot import `homeassistant`, so a fresh native HA smoke cannot be rerun here.
  The rebuilt ZIP passes extraction, byte-integrity and compile checks; archive
  shutdown stalled-worker fixture remains 4.02 s.
- [x] GitHub CI on code commit `0e18f28c7cdd90504df339c78b0792d6dc546995`: [Tests including Chromium and WebKit](https://github.com/dragonidf/ha-heating-ai/actions/runs/46400294481), [native candidate package and HA smoke](https://github.com/dragonidf/ha-heating-ai/actions/runs/46400294558), [100,000-entry archive](https://github.com/dragonidf/ha-heating-ai/actions/runs/46400294678). The current local package also contains the backup helper and has SHA-256 `eeb7caa9eb9e427ed52a52ff2a2489b9c62b302c84246c2a0e4c40da1a595120`.
- [ ] Controlled CPU acceptance. Initial pinned full-ring check preserved the complete command sequence. Tick CPU p95 was 2.101 / 1.842 / 2.284 ms (A / A / B). A/A drift of −12.3% makes the +8.7% A/B result inconclusive. RSS was 43,036 / 42,968 / 43,540 KiB.
- Controlled randomized 30-triplet follow-up (full 4,032-row ring, 10 groups per process, one pinned CPU): exact command equivalence. A/B tick p95 −4.17%, but A/A confidence interval −20.8% to +47.6%; CPU gate inconclusive. RSS passed (median 39,790 / 39,792 / 39,792 KiB). A 50-group-per-process follow-up on the first code commit also produced inconclusive CPU evidence: tick A/A p95 −8.99%, A/B −6.84%; A/B 95% upper bound +7.18%. Command sequences matched.
- On the final code commit, 30 triplets × 10 groups with the full ring and one pinned CPU again matched the complete command sequence. Median tick p95 was 1.729 / 1.758 / 1.739 ms (A / A / B). A/A p95 −8.00%, A/B −12.65%, with A/A 95% bounds −31.87% to +9.42%; this does not establish the +5% CPU limit. RSS passed with 39,792 KiB median in all three arms.
- [ ] Merge, release, install and verify only after the above gates. The owner restarts Core. A live backup is a separate decision.

Rollback after any future deployment: stage the verified v0.6.4 Marketplace package and let the owner restart Core. Leave current private data in place. These changes add optional metadata and staging; no archive, energy-cursor or model schema migration is required.

## Step 2 residual decision

The candidate remains Draft and is **not ready for merge**. The immutable
generation prototype protects each individual file, but it does not provide a
cross-file snapshot to Home Assistant's SecureTar reader. The actual
`atomic_contents_add` stat→open sequence still reproduces (a) a missing
SQLite WAL/SHM after the last connection closes and (b) a short/mismatched
`state.json` after an atomic replacement. A long or hung backup can also grow
one generation per write; no bounded policy that preserves safety-critical
writes has been proven. Do not hide this by disabling the command journal,
dropping files, or claiming Supervisor restore coverage. Required next step is
a tested HA-compatible consistent snapshot/restore mechanism plus bounded
storage proof, followed by final CI on the new packaging commit.
