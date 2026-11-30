# Heating AI 0.6.6 — HA backup (#93)

Baseline: released 0.6.5 `48db810678e253d688d91ad81b1d5ede8d22d9ed`. Previous failed generation prototype retained at `f53794ff0866fede1fbb68bd978ef753dff0ee7e` on `work/066-backup-checkpoint`.

## Stage 1 — archive retention barrier (not ready for release)

Reuse prior archive-only pause/barrier and existing hard capacity limit. Stage only temporary diagnostic files in HA's documented excluded .cache directory. Preserve controller, learning, ordinary state saves, telemetry writes and command journal unchanged. Source blob IDs of production and climate matched exact local package transformations; Python AST comparison preserved state/control/learning methods and critical_ledger.py byte-for-byte. Five isolated archive tests passed against the exact patched package (Python TAR, retention/resume, cancellation/reload, denied packing, bounded archive bytes). Full repository test run and actual HA/SecureTar not available in the local environment; branch must pass final CI before release.

## Remaining gates

- SecureTar separately reproduces WAL/SHM disappearance and state.json shortening between stat and open. Archive barrier alone does not fix either. Do not deploy this stage as a complete backup fix.
- HA 2026.11.3 backup manager calls integration pre/post hooks and walks the config tree using a fixed EXCLUDE_FROM_BACKUP filter; no integration-specific arbitrary snapshot path was found in that interface. Do not use unsupported monkey patches or store the sole durable copy in disposable cache.
- Need a bounded, coherent, durable snapshot/restore mechanism with ongoing safety-critical command logging; cannot delete immutable files while reader may hold their path. Reject unbounded generation-per-write design. Include aborted/hung backup, crash, restored archive, model/energy/evidence consistency, rollback, real SecureTar and Supervisor proof.
- Do not merge/release/install until all acceptance gates #93 pass. No version bump until complete candidate.
