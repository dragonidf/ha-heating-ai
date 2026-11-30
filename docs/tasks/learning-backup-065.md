# Heating AI 0.6.5 — scoped learning release

Owner approved splitting the release after backup generation experiments remained unsafe. Issue #91 / PR #92. Baseline `5125e1da38b8433edd0611f6ece6b69f8c468f0e`. All backup experiments and their evidence remain at `f53794ff0866fede1fbb68bd978ef753dff0ee7e`, branch `work/066-backup-checkpoint` for 0.6.6. No experimental backup or ledger/storage changes ship in 0.6.5. Known pre-existing backup race is unresolved; no claim of backup compatibility.

Retained: physical outdoor report age <=90 minutes for adaptive evidence only, original weather/forecast/electrical guards, current rejection reasons, separate last analysis reasons, source label and thermostat calibration cohort, History AUTO status. No change to active model, physical guards, learning promotion requirements, isolated outage proof or planner. The existing AUTO validation remains mandatory.

Local targeted tests: 6/6 against exact baseline and prior candidate packages, including AST equivalence of unaffected storage methods, temperature qualification, voltage guards and source calibration. Python compile and JS syntax passed. Changed source blob identities matched local results. Full checkout unavailable (DNS); run all GitHub CI jobs on the new SHA before release. CPU acceptance remains pending for this exact split candidate. Do not claim a supervised backup fix.

Rollback: reinstall verified 0.6.4 package, preserve current private data and owner-controlled restart. No new storage format. Production installation remains subject to CI, resource acceptance, safe maintenance and explicit owner restart.
