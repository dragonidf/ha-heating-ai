# SDD ledger — plan: docs/superpowers/plans/2026-12-01-night-planning-069.md

Pre-flight: Task 2 consumes Task 1's regression fixtures; Task 3 consumes Task 2's canonical opportunity output; Task 4 consumes Task 3's published reserve fields. Existing `adaptive_auto_safe()` and runtime memory are the stable execution boundary.

Ruling: `heating_069_precheck.py` is not present in the cloned repository or workspace — use the exact values supplied in the request for a reconstruction fixture and label it non-archival; cost if wrong is inability to compare against the missing external script.

Verification: focused regressions, `make check`, `make test` (951 Python + 81 JS), reconstructed cold/AUTO A/B, archive benchmark, and Marketplace package build passed. Browser smoke is blocked by the missing Chromium binary; native HA smoke is blocked by the missing `homeassistant` package. No production install or restart performed.

