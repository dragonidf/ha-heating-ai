# 0.6.8 candidate — night deficit and KWS recovery

Base v0.6.7. First candidate: bounded maximum-night replay retaining all existing safety checks; preserve a fully checked local improvement on timeout; use Recorder executor for one-time import; accept cleared KWS standby only after the full stable reset delay and witnessed undervoltage trip; retain witnessed trip during a bounded OFF→unknown→ON transition. No automatic relay close on reboot without proof. No changes to production or physical protection limits.

Acceptance still required: full Python/JS and HA smoke tests, CPU benchmark vs v0.6.7, exact live-night replay with actual weather and model, diagnose upper AUTO bound using measured evidence without weakening safety, restart/outage replay and durable proof design, release and installation only after acceptance.
