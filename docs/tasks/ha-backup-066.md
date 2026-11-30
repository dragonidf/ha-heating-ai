# Heating AI 0.6.6 — HA backup (#93)

Baseline: released 0.6.5 `48db810678e253d688d91ad81b1d5ede8d22d9ed`. Previous failed generation prototype retained at `f53794ff0866fede1fbb68bd978ef753dff0ee7e` on `work/066-backup-checkpoint`.

## Stage 1 — archive retention barrier (not ready for release)

Reuse prior archive-only pause/barrier and existing hard capacity limit. Stage only temporary diagnostic files in HA's documented excluded .cache directory. Preserve controller, learning, ordinary state saves, telemetry writes and command journal unchanged. Source blob IDs of production and climate matched exact local package transformations; Python AST comparison preserved state/control/learning methods and critical_ledger.py byte-for-byte. Five isolated archive tests passed against the exact patched package (Python TAR, retention/resume, cancellation/reload, denied packing, bounded archive bytes). Full repository test run and actual HA/SecureTar not available in the local environment; branch must pass final CI before release.

## Remaining gates

- SecureTar separately reproduces WAL/SHM disappearance and state.json shortening between stat and open. Archive barrier alone does not fix either. Do not deploy this stage as a complete backup fix.
- HA 2026.11.3 backup manager calls integration pre/post hooks and walks the config tree using a fixed EXCLUDE_FROM_BACKUP filter; no integration-specific arbitrary snapshot path was found in that interface. Do not use unsupported monkey patches or store the sole durable copy in disposable cache.
- Need a bounded, coherent, durable snapshot/restore mechanism with ongoing safety-critical command logging; cannot delete immutable files while reader may hold their path. Reject unbounded generation-per-write design. Include aborted/hung backup, crash, restored archive, model/energy/evidence consistency, rollback, real SecureTar and Supervisor proof.
- Do not merge/release/install until all acceptance gates #93 pass. No version bump until complete candidate.


## Stage 2 — bounded standalone-file experiment (offline only)

12/12 isolated Python tests passed against the original CriticalLedger code, including two reproduced TAR stat/open races, shrinking/growing valid padded JSON, actual SQLite restoration and boot fencing, complete STOP/echo sequence, failed publication, repeated backup, identical read-only status, cache loss and 30 repeated mutations with one durable file. The final test deliberately demonstrates that independently complete files can still be from different revisions.

Prototype: preallocate real SQLite free pages to 1024 x 4096 bytes (no unsupported raw padding), use original WAL/FULL/checksum/identity/CAS transaction code on a staged copy during backup, close sidecars, fsync then atomically replace the original standalone DB and fsync directory. Status reads immutable read-only DB without copy. No new durable generations, no sole acknowledged data in cache. Original ledger can read the restored file. Local diagnostic wall p95 status 0.591/0.336/0.537 ms (base/during/after), fence 3.740/5.708/2.746 ms, preparation 23.871 ms (100 reads + writes each; not calibrated CPU/RSS acceptance). Actual integrated lifecycle unproven. Permanent 4 MiB DB and 4 MiB copied per mutating transaction during backup are tradeoffs.

JSON fixed-size padding proof is conditional on payload cap; overflow leaves previous file intact, which is not an acceptable production persistence policy without a guaranteed bound. Cross-file consistent cut remains unproven. Core 2026.11.3 and Supervisor restore source clear config before extraction, but missing .cache marker alone is not positive restore evidence: ordinary cache loss must never rewind acknowledged commands. Post-backup cancellation while TAR executor may still run requires verification. No actual HA/SecureTar/Supervisor proof, no production change, no merge/release. Local experiment/test/checkpoint ZIP saved in chat as heating-ai-066-backup-stage2.zip SHA256 3db1f54b7854143f17090c44650ad817568efbaf6664988c02258dbe43641132. Only this checkpoint is committed at stage 2, not the experimental adapter.

Next: prove a consistent recoverable snapshot strategy and distinguish restore from ordinary startup without relying solely on disposable markers; prove capacity bounds and actual backup lifecycle before integrating any experimental storage. Do not repeat already-passing archive barrier work.

## Owner-approved narrow release scope — 30 Nov 2026

The owner accepted the limited archive-retention and transient-staging fix after 914 Python and 80 JS tests plus native Core and archive CI passed on `8c3f6c2ac0bee98845327c7dc6739e2692bc2c5d`. The broad acceptance gates above remain open, not waived as solved. No new storage format or experimental adapter ships. Actual Core/SecureTar diagnostics still reproduce durable file length races and premature post-backup on cancellation. Verify exact release CI, Marketplace installation, owner-performed restart, controller health and explicitly agreed control backup. Do not restore onto live HA to test. Retain issue #93 for unresolved full-consistency follow-up.
