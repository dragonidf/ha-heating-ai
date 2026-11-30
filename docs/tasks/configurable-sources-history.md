# Heating AI 0.6.4

[Issue #89](https://github.com/dragonidf/ha-heating-ai/issues/89). Base v0.6.3 at `dbac9cb1b84b49ba2b5aaea7394870e6ab2e1b1e`.

- [x] Adapt the supplied source-mapping, options and History draft to the exact base.
- [x] Add locale labels, read-only current source links and an explicit rollback to the imported binding.
- [x] Keep issued forecast accuracy and paired persistence evidence separate by room/source mapping, model, physical mode, equipment revision and forecast conditions.
- [x] Local build, Python/JS, native options and Chromium checks.
- [x] Full-ring A/A and A/B runtime check with identical command sequence.
- [ ] Browser and package CI for the exact PR commit.
- [ ] Publish and stage the verified package. The owner restarts Core.
- [ ] Select the new room entity separately when the loaded integration exposes source options. Check the heartbeat, active writer, KWS, model and History through that change.

## Where settings live

- The panel continues to expose the existing HA controls for mode and automatic permission, manual heat, comfort bands and sleep periods, heat windows and strategy, and fireplace and fan controls.
- The existing revisioned system settings cover tariffs/budget policy, schedules and reserve planning, weather and sensor freshness, fireplace thresholds, boiler power modes and authorized KWS recovery. Validated fields and persisted receipts continue to use the current editor.
- Source selectors and the existing voltage and isolation options are under the Heating AI integration in Home Assistant. The panel lists effective source bindings and links to that editor. One editor writes each kind of setting.
- Writer authorization, hardware bindings, ledgers, model coefficients, protection algorithms, energy counters and archive internals retain their existing control boundary.

## Evidence and rollback

Keep the checksum-protected imported configuration intact. Settings are optional overrides, resolved at setup through the native config-entry lifecycle and guarded from circular, uninspectable dependencies. Return and fireplace inputs require a physical sensor and its heartbeat. Derived room temperature is usable for control when the existing freshness and safety checks pass. To enter the independent report stream a changed aggregate also needs a recent matching physical temperature observation. Clock-only and thermostat-only recomputations do not qualify.

The new source mapping receives a distinct evidence cohort. Past forecasts and decisions remain in storage. A pending check or plan cannot cross a source change. Roll back the bindings using the option to restore imported sources, or choose the previous entity. The current learned coefficients, energy cursors and stored archive are preserved throughout. Package rollback targets v0.6.3 and leaves runtime data in place.

The History chart uses completed, deduplicated reports rather than forecasts reconstructed after the fact. Persistence uses the measured temperature known when the original forecast was issued. The displayed percentage compares model and baseline on the same paired reports. The shaded tolerance is a display guide. No paired sample means the benchmark remains unavailable. Conditional 36/48-hour projections remain advisory.

Deployment notes and private entity identifiers belong in the owner's HA session.

## Verification checkpoint

- Local Python: 893 tests. JavaScript: 80 tests. Native HA 2026.11 used the real options flow and selectors for initial save, an unsafe dependency, and rollback. Package includes the source-mapping module and builds reproducibly.
- Chromium acceptance checks compact settings, 320/1440 px History in both color schemes, existing diagnostics and multiple widths/touch. GitHub CI also verifies WebKit.
- Full-ring A/A and A/B against v0.6.3, pinned to one CPU, 50 measured groups per process. CPU p95 of the tick was 1.667 / 1.856 / 1.642 ms. Peak RSS was 42,904 / 42,908 / 43,120 KiB. Aggregation and training stayed within the A/A span and are noisy at this scale. Control command sequence was identical. Samples were synthetic; the live source's raw report cadence and independent paired forecast metrics still need post-install observation.
