# 0.6.8 candidate — bounded deficit recovery

Base: v0.6.7. The current safety stop should block actual commands, not prevent comparing later safe heating windows. Try the complete remaining allowed interval (minus operational outage masks) before small local moves. Replay with unchanged risk envelope, storage and temperature limits, minimum on/off times and energy budget; preserve an accepted improvement on timeout. No new control loop or scheduler. At most 24 replays, as before; existing 250 ms deadline remains, with one mandatory candidate check.

Recorder history seed is still one-shot. Run history queries on Recorder's dedicated database executor via HA's event loop; model/window processing remains in the learning worker. Bound the waiting time per query; do not substitute fabricated data.

Do not lower AUTO's conservative 9 kW/observed peak upper bound without independent thermal certification and validated physical stage-envelope evidence. Unknown temperature bands retain their prior. This is a deliberate safety limitation, not a claim that the full night is physically safe. Diagnose rejected fills separately.

Acceptance: Python and JavaScript, native production and browser CI; targeted synthetic cold/night/outage/current grid-off/timeout regressions; compare planner CPU and RSS against v0.6.7; replay private live forecast before production, verify two-hour learning cadence, no regression in physical protections, archive/backup and energy. Production remains unchanged until verified.
