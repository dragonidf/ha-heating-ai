# 0.6.8 candidate — night deficit and KWS recovery

Base v0.6.7. First candidate: bounded maximum-night replay retaining all existing safety checks; preserve a fully checked local improvement on timeout; use Recorder executor for one-time import; accept cleared KWS standby only after the full stable reset delay and witnessed undervoltage trip; retain witnessed trip during a bounded OFF→unknown→ON transition. No automatic relay close on reboot without proof. No changes to production or physical protection limits.

Acceptance still required: full Python/JS and HA smoke tests, CPU benchmark vs v0.6.7, exact live-night replay with actual weather and model, diagnose upper AUTO bound using measured evidence without weakening safety, restart/outage replay and durable proof design, release and installation only after acceptance.

## Checkpoint — 1 Dec 2026

Verified commit `b11f16cd7b765490b9e82d1783f057057a7362c6`: 943/943 Python tests on 3.12 and 3.13; 80/80 JS; browser UI; HA production and shadow smoke; archive performance; night A/B. A/B reconstructed AUTO case (not exact private runtime): 334/450 main minutes, 116 conditional extra minutes, unchanged conservative 9.84 kW cap; nominal conditional deficit 43.52126 → 41.988 degree-hours, expected minimum 19.21 → 19.29 °C; median planning CPU 2.4632 → 2.4896 s (+1.07%). Fixed cold case uses all 420 safe minutes, outage excluded. Existing nominal plan remains unchanged in AUTO case.

Additional dispatch hardening: adaptive-only ownership must never retain the ordinary minimum-on hold if its special permission is withdrawn; recheck before service, allow safe normal plan handoff, restrictive marker only. New dispatch tests require fresh CI. Remaining: exact private live-cache replay, verify safe KWS recovery after restart without assuming authorization, version bump/release and installed validation. No production change.
