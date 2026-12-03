# Heating AI 0.6.15 · Night priority

Base `ffc82a207d66d9e702a2ccf724b180e295f7a66c` (v0.6.14, PR #105).
Target branch `fix/0615-night-priority`. The draft PR head is the verified candidate.
Scope: [Issue #104 follow-up](https://github.com/dragonidf/ha-heating-ai/issues/104#issuecomment-7372311215).
Live read confirmed verified 0.6.14 and the selected night-priority strategy.

## Contract

- The existing night-only search still runs first. Daytime starts need a current or imminent lower-limit shortfall within the daytime period, using the floor response as the lead and the next night as its cap. Non-material deficit changes within the 0.01 °C·h ranking precision no longer beat every reduction in daytime heat. Remaining cycle budgets still bound executable choices.
- Provisional AUTO tries the full nominal night, then combines individually replayed gaps before trying their shorter variants. Shorten daytime tails only when paired nominal replay stays within 0.02 °C·h per period and 0.05 °C of the original minimum. Revalidate the retained executable schedule separately with existing upper-power, duration, outage and budget checks. The bounded search may still leave a gap.
- The single public projection includes the conditional night intervals. Those intervals stay in the existing adaptive offer, outside the executable segments/anchor and measured-energy/accuracy cohorts. A live AUTO request still needs current KWS measurements and the existing upper-power short-run plus coast check. A rejected active request prompts a normal replan. The authority revision and morning boundary prevent reusing a superseded daytime schedule.
- No new worker or timer. Strict-window and all-day planning semantics are retained. Production was read-only.

## Numerical comparison

Synthetic reconstruction `tests/test_night_priority_intent.py`, not the private incident archive. Rounded model, fixed outside −5 °C, a daytime interruption, no known night interruption, provisional nominal AUTO and 9.84 kW live upper-power bound. The baseline and candidate combined scenarios were replayed on identical nominal inputs and horizon. Deficits run to the reserve assessment, while minutes and energy use the visible 24 h.

| Scenario | Deficit pre-night / night / after, °C·h | Minutes pre-night / night / after | kWh pre-night / night / after | Room min–max, °C | Schedule conditional, min |
| --- | ---: | ---: | ---: | ---: | ---: |
| No heating | 27.920 / 27.631 / 108.918 | 0 / 0 / 0 | 0 / 0 / 0 | 15.91–19.82 | 0 |
| Full available night only | 27.920 / 18.882 / 29.006 | 0 / 480 / 0 | 0 / 47.79 / 0 | 17.61–20.02 | 421 |
| 0.6.14 combined nominal | 9.844 / 0.216 / 1.208 | 291 / 285 / 24 | 30.07 / 29.45 / 2.48 | 19.71–21.49 | 250 |
| 0.6.15 combined nominal | 9.844 / 0.435 / 0.000 | 285 / 420 / 0 | 29.45 / 43.40 / 0 | 19.71–22.35 | 366 |

The full night in a cold house without daytime heating is useful but cannot repair the earlier deficit. The combined replay rejected the full night with the proposed daytime sessions under its constraints. A remaining 60 minutes is unallocated by this bounded search. Adaptive AUTO increases from 150 to 255 minutes. The adaptive and schedule-conditional counts overlap. The conservative underlying trajectory peaks at 22.508 °C on the base and 22.501 °C on the candidate. Live AUTO checks retain the 9.84 kW bound. The nominal forecast is conditional.

## Checks and handoff

- Red-before reproduced missing integrated intent and lower night coverage. Focused regressions cover the cold day, warm day, blocked night at fixed 3/6/9, conditional reference/dispatch safety and unchanged existing control suites.
- Local `make check test`: 980 Python and 85 JavaScript. Packaged HA 2026.11 native smoke passed worker ready/no-solution, strategy matrix and simulated command-boundary checks. Its synthetic backup mutation diagnostics and small test archive limitation are separate from the planner result.
- Pinned A/A/B across five samples per variant after an initial run. CPU p95 in seconds, base/control/candidate: scheduled 0.755/0.759/0.772, unknown 0.428/0.396/0.481, reconstruction 3.396/3.936/3.658. Wall figures are within 0.013 s of CPU. Scheduled/unknown outputs match. The ±5% CPU gate remains inconclusive due to A/A spread in unknown/reconstruction; the measured scheduled run is +2.3%. Full-ring synthetic tick CPU p95 1.687/1.595/1.641 ms; peak RSS 44,436/44,440/44,408 KiB; command trace identical. These do not measure a live HA restart or physical heat.
- Check the draft's exact-head CI. Resolve the resource uncertainty or obtain an explicit release decision. After authorization, merge, verify main CI and the Marketplace package/checksum, make a consistent backup, then install. The owner restarts HA. Verify live night priority, the necessity of each daytime session, reasons for gaps, and actual KWS heating after ordinary supply recovery. An exact historical replay, live heater acceptance and production restart timing remain unverified.
