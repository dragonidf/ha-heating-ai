"""Incremental room-physics adaptation, independent of electrical availability."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import heating_learning_windows as learning
import heating_model as model_module

MODEL=dict(floor_air=.02839661755318365,room_loss=.008192,floor_decay=.248832,
           heat_gain=1.0368,fire_gain=.025,version=7,validated=True)
NOW=datetime(2026,12,1,8,tzinfo=timezone.utc)
EQUIPMENT=(19,'auto')


def window(start,field='room_loss',ratio=1.15,invalid=False):
    floor=20.5 if field=='room_loss' else 29.
    w=dict(start=start,end=start+1800,day=datetime.fromtimestamp(start,timezone.utc).date().isoformat(),
           room_start=20.,room_end=20.,floor=floor,steps=[[300.,-8.,None,0.,floor]]*6,
           heat=0.,idle=0.,sun=0.,manual=False,equipment=[6,*EQUIPMENT],
           return_conditioned=True,off_grid=True)
    actual={**MODEL,field:MODEL[field]*ratio}
    w['room_end']+=learning._errors([w],actual)[0]
    if invalid:
        w['steps']=[[300.,None,None,0.,floor]]*6
    return w


class Incremental(unittest.TestCase):
    def test_same_day_new_evidence_and_no_duplicate(self):
        stamp=NOW.timestamp()
        windows=[window(stamp-7200),window(stamp-3600,'floor_air',1.25)]
        update=learning.adapt_room_coefficients(windows,MODEL,{},NOW,EQUIPMENT)
        self.assertIsNotNone(update)
        self.assertEqual(set(update['proposed']),{'room_loss','floor_air'})
        self.assertGreater(update['proposed']['room_loss'],MODEL['room_loss'])
        self.assertGreater(update['proposed']['floor_air'],MODEL['floor_air'])
        self.assertTrue(learning.promotion_allowed(MODEL,MODEL,update['proposed'],update['evidence'],{},NOW))
        newer={**MODEL,**update['proposed'],'version':8}
        checkpoint=dict(adaptive_watermarks=update['evidence']['watermarks'],
                        last_incremental_at=stamp,promotion_day=NOW.date().isoformat(),changes_history=[])
        next_now=NOW+timedelta(hours=2)
        self.assertIsNone(learning.adapt_room_coefficients(windows,newer,checkpoint,next_now,EQUIPMENT))
        windows+=[window(stamp+600)]
        second=learning.adapt_room_coefficients(windows,newer,checkpoint,next_now,EQUIPMENT)
        self.assertGreater(second['proposed']['room_loss'],newer['room_loss'])
        self.assertNotIn('floor_air',second['proposed'])
        self.assertTrue(learning.promotion_allowed(newer,newer,second['proposed'],second['evidence'],checkpoint,next_now))
        self.assertFalse(learning.promotion_allowed(newer,newer,second['proposed'],second['evidence'],checkpoint,NOW+timedelta(hours=1)))

    def test_one_bad_window_does_not_discard_others(self):
        stamp=NOW.timestamp()
        update=learning.adapt_room_coefficients(
            [window(stamp-9000),window(stamp-6000,invalid=True),window(stamp-3000)],MODEL,{},NOW,EQUIPMENT)
        self.assertEqual(update['metrics']['incremental']['room_loss']['windows'],2)

    def test_actual_worker_during_blackout(self):
        stamp=NOW.timestamp()
        windows=[window(stamp-7200),window(stamp-3600,'floor_air',1.25)]
        with TemporaryDirectory() as d:
            p=Path(d)/'evidence.json'
            learning.save_evidence(p,dict(windows=windows,forecasts=[],comparisons=[],report={}))
            result=learning.run_learning(p,[],[],MODEL,{'promotion_day':NOW.date().isoformat()},
                                         NOW,True,dict(mode='auto',equipment=19,eligible=True))
            self.assertEqual(result.get('reason'),'incremental_temperature_update',result)
            self.assertEqual(set(result['proposed']),{'room_loss','floor_air'})
            self.assertTrue(all(s[2] is None for w in learning.load_evidence(p)['windows'] for s in w['steps']))

    def test_outage_and_inactive_local_offset_across_midnight(self):
        start=datetime(2026,11,30,23,30,tzinfo=timezone.utc).timestamp()
        rows=[]
        for i in range(13):
            stamp=start+i*300
            rows.append(dict(ts=stamp,room=20-i*.02,room_reported_at=stamp,
                report_verified=i in (0,12),room_valid=True,source='Вітальня',epoch='same',
                thermal_model_version=7,equipment_version=19,boiler_power_mode='auto',
                grid='off',power=None,power_quality='unknown',voltage_qualified=False,
                manual_extra_active=False,execution='idle',fire=.8,fire_valid=True,fire_active=False,
                outside=-8.,**{'return':21.},thermal_inputs_ok=True,astronomical_night=True))
        w,=learning.build_observation_windows(rows,timezone.utc)['windows']
        self.assertTrue(w['return_conditioned'])
        self.assertTrue(w['off_grid'])
        self.assertTrue(all(s[2] is None for s in w['steps']))
        rows[6]['fire_active']=True
        self.assertEqual(learning.build_observation_windows(rows,timezone.utc)['windows'],[])

    def test_provisional_auto_uses_only_electrically_validated_same_equipment(self):
        c=dict(physical_mode='auto',source_schema='kws_auto_v1',power_source='kws_phases',
               equipment_version=19,electrical_validated=True,electrical_holdout_days=2,
               holdout_minutes=72,observed_upper_kw=9.3,
               bands=[dict(return_min=24,return_max=26,return_c=25,power_kw=6.)])
        p=model_module.power_profile('auto',{'candidates':{'auto':c}},None,19,kws=True)
        self.assertEqual(model_module.modulation_power(25.,p),6.)
        self.assertEqual(model_module.forecast_upper_power(p),9.3)
        self.assertIsNone(model_module.certified_upper_power(p))
        self.assertFalse(p['validated'])
        self.assertEqual(model_module.modulation_power(25.,model_module.power_profile(
            'auto',{'candidates':{'auto':c}},None,20,kws=True)),3.)
        c['electrical_validated']=False
        self.assertEqual(model_module.modulation_power(25.,model_module.power_profile(
            'auto',{'candidates':{'auto':c}},None,19,kws=True)),3.)

    def test_incremental_shares_rolling_budget(self):
        active = dict(MODEL)
        value = active["room_loss"]
        state = {"changes_history": [
            {"at": NOW.timestamp() - day * 86400, "changes": {"room_loss": [value/1.01, value]}}
            for day in range(1, 6)
        ]}
        evidence = dict(status="accepted", incremental=True,
                        watermarks={"room_loss": NOW.timestamp() - 60})
        self.assertFalse(learning.promotion_allowed(active, active,
                         {"room_loss": value*1.005}, evidence, state, NOW))

    def test_pending_incremental_keeps_collecting_without_replacing_baseline(self):
        stamp = NOW.timestamp()
        windows = [window(stamp-7200), window(stamp-3600, "floor_air", 1.25)]
        with TemporaryDirectory() as d:
            p = Path(d)/"evidence.json"
            learning.save_evidence(p, dict(windows=windows, forecasts=[], comparisons=[], report={}))
            checkpoint = {"monitoring": {"version": MODEL["version"], "at": stamp-3600,
                                        "incremental": True, "strata": {}},
                          "prior_model": {**MODEL, "room_loss": MODEL["room_loss"]*.99}}
            result = learning.run_learning(p, [], [], MODEL, checkpoint,
                                           NOW, True, dict(mode="auto", equipment=19, eligible=True))
            self.assertEqual(result["reason"], "post_promotion_monitoring")
            self.assertEqual(result["independent_validation"]["checks"]["3"]["n"], 0)
            self.assertEqual(result["independent_windows"], 2)
            self.assertNotIn("proposed", result)

            checkpoint["monitoring"]["checks"]=[
                dict(start=stamp-offset, end=stamp-offset+horizon*3600,
                     day="2026-12-01", horizon=horizon, old_error=.04, shadow_error=.05, valid=True)
                for horizon in (1,3) for offset in (28000,14000)]
            ready = learning.run_learning(p, [], [], MODEL, checkpoint,
                                          NOW, True, dict(mode="auto", equipment=19, eligible=True))
            self.assertEqual(ready["independent_validation"]["status"], "passed")
            self.assertEqual(ready["reason"], "incremental_temperature_update")

    def test_drift_ledger_outlives_ui_history_and_includes_rollback(self):
        now = NOW.timestamp()
        prior = {"at": now-29*86400, "changes": {"room_loss": [.01, .011]}}
        rollback = {"at": now, "changes": {"room_loss": [.011, .01]}}
        ledger = learning.drift_ledger({"changes_history": [prior]}, now, rollback)
        self.assertEqual(len(ledger["events"]), 2)
        self.assertAlmostEqual(learning.drift_totals(ledger["events"], NOW, 30)["room_loss"],
                               .1 + .001/.011)
        self.assertEqual(ledger["complete_from"], now)
        self.assertEqual(len(learning.drift_ledger({"drift_ledger": ledger}, now+2*86400)["events"]), 1)

    def test_drift_budget_preserves_native_downgrade_round_trip(self):
        now = NOW.timestamp()
        a = {"at": now-7*86400, "changes": {"floor_air": [.035, .03605],
                                             "room_loss": [.008, .00808]}}
        old = {"at": now-1800, "changes": {"floor_air": [.03605, .0371315]}}
        undo = {"at": now-60, "changes": {"floor_air": [.0371315, .03605]}}
        duplicate = {"at": a["at"], "changes": {"room_loss": (.008, .00808),
                                                 "floor_air": (.035, .03605)},
                     "reason": "incremental_temperature_update", "version": 31}
        stored = learning.drift_ledger({
            "changes_history": [a, {"at": now-31*86400, "changes": old["changes"]}]}, now)
        state = {"drift_ledger": stored, "changes_history": [duplicate, old, undo]}
        merged = learning.drift_ledger(state, now, undo, reconcile_legacy=True)
        self.assertEqual([r["at"] for r in merged["events"]], [a["at"], old["at"], undo["at"]])
        self.assertAlmostEqual(learning.drift_totals(merged["events"], NOW, 7)["floor_air"],
                               .03 + .03 + .03/1.03)
        self.assertEqual(merged["complete_from"], now)
        state["drift_ledger"] = merged
        self.assertEqual(merged, learning.drift_ledger(state, now, reconcile_legacy=True))
        self.assertFalse(learning.model_drift_allowed({**MODEL, "floor_air": .03605},
                                                     {"floor_air": .03605 * 1.005}, state, NOW))

    def test_evicted_legacy_movements_hold_only_until_unknown_prefix_ages_out(self):
        now = NOW.timestamp()
        head = {"at": now-9*86400, "status": "accepted", "version": MODEL["version"],
                "changes": {"floor_air": [.0282, MODEL["floor_air"]]}}
        baseline = {"generation": MODEL["version"], "changes_history": [head]}
        ledger = learning.drift_checkpoint(baseline, MODEL, head["at"], reconcile_legacy=True)
        oldest = now-8*86400
        rows = [{"at": oldest+i*7200, "status": "insufficient_data", "version": MODEL["version"]+1,
                 "changes": {}} for i in range(96)]
        new_model = {**MODEL, "version": MODEL["version"]+1, "room_loss": MODEL["room_loss"]*1.01}
        old_written = {"generation": new_model["version"], "changes_history": rows, "drift_ledger": ledger}
        upgraded = learning.drift_checkpoint(old_written, new_model, now, reconcile_legacy=True)
        self.assertEqual(upgraded["uncertain_through"], oldest)
        self.assertEqual(upgraded["events"], [ledger["events"][0]])
        state = {**old_written, "drift_ledger": upgraded}
        proposal = {"room_loss": new_model["room_loss"]*1.005}
        end = NOW + timedelta(days=22)
        self.assertFalse(learning.model_drift_allowed(new_model, proposal, state, end))
        self.assertTrue(learning.model_drift_allowed(new_model, proposal, state, end+timedelta(seconds=1)))
        with TemporaryDirectory() as d:
            path=Path(d)/"evidence.json"
            learning.save_evidence(path,dict(windows=[window(now-3600,"floor_air",1.25)],
                                             forecasts=[],comparisons=[],report={}))
            outcome=learning.run_learning(path, [], [], new_model, state, NOW, True,
                                          dict(mode="auto",equipment=19,eligible=True))
            self.assertEqual(outcome["reason"],"drift_history_incomplete")
            self.assertEqual(outcome["independent_windows"],1)
            self.assertNotIn("proposed",outcome)

        restarted = learning.drift_checkpoint(state, new_model, now+3600, reconcile_legacy=True)
        self.assertEqual(restarted["uncertain_through"], oldest)
        aged = learning.drift_checkpoint(old_written, new_model, now+30*86400, reconcile_legacy=True)
        self.assertIsNone(learning.drift_history_hold_until({"drift_ledger": aged}, now+30*86400))

    def test_drift_watermark_never_holds_first_upgrade_and_recovers_short_history(self):
        now=NOW.timestamp()
        model={**MODEL, "version": 9}
        old_event={"at":now-600,"version":8,"status":"accepted","changes":{"room_loss":[.008,.00805]}}
        state={"generation":8,"changes_history":[old_event]}
        ledger=learning.drift_checkpoint(state,model,now-480,reconcile_legacy=True)
        self.assertNotIn("uncertain_through",ledger)
        rollback={"at":now-240,"version":8,"status":"rolled_back","changes":{"room_loss":[.00805,.008]}}
        short={**state,"changes_history":[old_event,rollback],"evidence_after":rollback["at"],"drift_ledger":ledger}
        roundtrip=learning.drift_checkpoint(short,{**model,"version":8},now,reconcile_legacy=True)
        self.assertNotIn("uncertain_through",roundtrip)
        self.assertEqual(len(roundtrip["events"]),2)
        empty={**short,"changes_history":[]}
        unknown=learning.drift_checkpoint(empty,{**model,"version":8},now,reconcile_legacy=True)
        self.assertEqual(unknown["uncertain_through"],now)
        cold_boot=learning.drift_checkpoint({"generation":8},model,now,reconcile_legacy=True)
        self.assertNotIn("uncertain_through",cold_boot)

    def test_drift_history_hold_does_not_block_qualified_solar_shadow(self):
        from unittest.mock import patch
        thermal = dict(status="evaluated", coefficients={"floor_air": MODEL["floor_air"]*1.005},
                       holdout_start=NOW.date().isoformat(), equipment=[19,"auto"])
        now=NOW.timestamp()
        power=dict(mode="auto",equipment=19,eligible=True)
        solar=dict(status="holdout_passed",coefficient=.1)
        with TemporaryDirectory() as d, patch.object(learning, "evaluate_windows", return_value=thermal), \
                patch.object(learning, "promotion_evidence", return_value={"status":"accepted"}), \
                patch.object(learning, "solar_evidence", side_effect=lambda *a: dict(solar)):
            active=learning.run_learning(Path(d)/"active.json",[],[],MODEL,{},NOW,True,power)
            held=learning.run_learning(Path(d)/"held.json",[],[],MODEL,
                {"drift_ledger":{"events":[],"complete_from":now,"uncertain_through":now}},NOW,True,power)
        self.assertFalse(active["solar"]["risk_eligible"])
        self.assertTrue(active["proposed"])
        self.assertNotIn("proposed",held)
        self.assertTrue(held["solar"]["risk_eligible"])
        self.assertEqual(held["reason"],"drift_history_incomplete")
