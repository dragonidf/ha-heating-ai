"""KWS transport failure is not a trip and does not authorize a new start."""
import importlib.util
from pathlib import Path
import unittest

_PATH = Path(__file__).resolve().parents[1] / "custom_components/heating_ai_legacy/kws_readiness.py"
_SPEC = importlib.util.spec_from_file_location("resilience_kws_readiness", _PATH)
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
KWSReadiness = _MOD.KWSReadiness
KWSRestorePolicy = _MOD.KWSRestorePolicy


def rows(at, *, relay="on", fault="off", code=0, status="on", voltages=(220., 230., 225.)):
    data = {
        "relay": {"at": at, "value": relay},
        "status": {"at": at, "value": status},
        "fault": {"at": at, "value": fault, "fault_code": code},
    }
    data.update({phase: {"at": at, "value": v} for phase, v in zip("abc", voltages)})
    return data


class KWSLinkResilienceTests(unittest.TestCase):
    def qualified(self):
        guard = KWSReadiness()
        self.assertFalse(guard.evaluate(1000, "on", True, rows(1000), grid_epoch=800)["ready"])
        self.assertTrue(guard.evaluate(1121, "on", True, rows(1121), grid_epoch=800)["ready"])
        return guard

    def test_return_does_not_reuse_old_phase_or_fault_samples(self):
        guard = KWSReadiness()
        guard.evaluate(995, "off", False, {})
        guard.evaluate(1000, "on", False, rows(990))
        guard.evaluate(1030, "on", True, rows(1030))
        for key in ("a", "fault"):
            with self.subTest(key=key):
                r = rows(1150)
                r[key]["at"] = 990
                self.assertFalse(guard.evaluate(1150, "on", True, r)["ready"])
        self.assertTrue(guard.evaluate(1151, "on", True, rows(1151))["ready"])
        r = rows(1600)
        for key in ("relay", "status", "fault"):
            r[key]["at"] = 1151
        self.assertTrue(guard.evaluate(1600, "on", True, r)["ready"])

    def test_new_grid_epoch_requalifies_even_without_an_observed_grid_off(self):
        guard = KWSReadiness()
        guard.evaluate(1000, "on", True, rows(1000), grid_epoch=900)
        self.assertTrue(guard.evaluate(1121, "on", True, rows(1121), grid_epoch=900)["ready"])
        # Contact OFF→ON occurred between evaluations. Before this fix, the
        # previous epoch's voltage and KWS status could still pass.
        report = guard.evaluate(1130, "on", True, rows(1121), grid_epoch=1129)
        self.assertFalse(report["ready"])
        self.assertFalse(report["continue_allowed"])
        self.assertEqual(report["grid_since"], 1129)
        self.assertFalse(guard.evaluate(1249, "on", True, rows(1249), grid_epoch=1129)["ready"])
        self.assertTrue(guard.evaluate(1250, "on", True, rows(1250), grid_epoch=1129)["ready"])

    def test_real_return_epoch_counts_reports_before_first_controller_sample(self):
        guard = KWSReadiness()
        guard.evaluate(1000, "off", False, {})
        # The contact changes at 1030; the device reports at 1035 and the
        # controller first sees the restored inputs at 1045.
        self.assertFalse(guard.evaluate(1045, "on", True, rows(1035), grid_epoch=1030)["ready"])
        sample = rows(1165)
        for key in ("fault", "relay", "status"):
            sample[key]["at"] = 1035
        report = guard.evaluate(1165, "on", True, sample, grid_epoch=1030)
        self.assertEqual(report["grid_since"], 1030)
        self.assertTrue(report["ready"])

    def test_voltage_data_gap_does_not_invent_a_grid_return(self):
        guard = KWSReadiness()
        guard.evaluate(1000, "on", True, rows(1000), grid_epoch=900)
        self.assertTrue(guard.evaluate(1120, "on", True, rows(1120), grid_epoch=900)["ready"])
        gap = guard.evaluate(1121, "unknown", False, {}, grid_epoch=900, contact_on=True)
        self.assertFalse(gap["ready"])
        self.assertFalse(gap["continue_allowed"])
        self.assertEqual(gap["grid_since"], 900)
        sample = rows(1122)
        sample["fault"]["at"] = 1120
        self.assertFalse(guard.evaluate(1122, "on", True, sample, grid_epoch=900)["ready"])
        sample = rows(1242)
        sample["fault"]["at"] = 1120
        self.assertTrue(guard.evaluate(1242, "on", True, sample, grid_epoch=900)["ready"])

    def test_fresh_fault_can_stop_even_while_voltage_stabilizes(self):
        guard = KWSReadiness()
        guard.evaluate(1000, "off", False, {})
        before = rows(999, fault="on", code=2)
        self.assertFalse(guard.evaluate(1001, "on", False, before)["hard_stop"])
        now = rows(1002, fault="on", code=2)
        self.assertTrue(guard.evaluate(1002, "on", False, now)["hard_stop"])
        missing = rows(1003, fault="unknown", code=None)
        self.assertFalse(guard.evaluate(1003, "on", False, missing)["hard_stop"])

    def test_reload_does_not_spend_diagnosis_timer_on_healthy_prior_grid(self):
        report = KWSReadiness().evaluate(1500, "on", True, rows(1500), grid_epoch=800)
        self.assertEqual(report["reset_remaining_seconds"],120)
        self.assertFalse(report["diagnosis_overdue"])

    def test_short_gap_retains_only_continuity(self):
        for delay in (5, 30, 60, 180, 300):
            with self.subTest(delay=delay):
                guard = self.qualified()
                report = guard.evaluate(1121+delay, "on", True, {})
                self.assertEqual(report["reason"], "kws_link_unknown")
                self.assertFalse(report["ready"])
                self.assertTrue(report["continue_allowed"])

    def test_gap_expiry_cannot_be_extended_by_polling(self):
        guard = self.qualified()
        for delay in (5, 30, 60, 180, 300):
            self.assertTrue(guard.evaluate(1121+delay, "on", True, {})["continue_allowed"])
        self.assertFalse(guard.evaluate(1422, "on", True, {})["continue_allowed"])
        self.assertFalse(guard.evaluate(1721, "on", True, {})["continue_allowed"])

    def test_link_recovery_no_new_power_reset_delay(self):
        guard = self.qualified()
        self.assertTrue(guard.evaluate(1150, "on", True, {})["continue_allowed"])
        self.assertTrue(guard.evaluate(1155, "on", True, rows(1155))["ready"])

    def test_trip_or_manual_off_cancels_continuity_even_if_other_rows_missing(self):
        for negative in (
            {"fault": {"at": 1150, "value": "on", "fault_code": 2}},
            {"relay": {"at": 1150, "value": "off"}},
            {"status": {"at": 1150, "value": "standby"}},
            {"a": {"at": 1150, "value": 189.}},
        ):
            with self.subTest(negative=negative):
                guard = self.qualified()
                report = guard.evaluate(1150, "on", True, negative)
                self.assertFalse(report["ready"])
                self.assertFalse(report["continue_allowed"])
                self.assertFalse(guard.evaluate(1151, "on", True, {})["continue_allowed"])
                self.assertFalse(guard.evaluate(1152, "on", True, rows(1152))["ready"])

    def test_grid_loss_voltage_loss_and_restart_clear_continuity(self):
        for grid, volts in (("off", True), ("unknown", True), ("on", False)):
            with self.subTest(grid=grid, volts=volts):
                guard = self.qualified()
                self.assertFalse(guard.evaluate(1150, grid, volts, {})["continue_allowed"])
                self.assertFalse(guard.evaluate(1151, "on", True, {})["continue_allowed"])
        self.assertFalse(KWSReadiness().evaluate(1150, "on", True, {})["continue_allowed"])

    def test_confirmed_link_timestamp_not_tick_time(self):
        guard = self.qualified()
        self.assertTrue(guard.evaluate(1250, "on", True, rows(1121))["ready"])
        self.assertFalse(guard.evaluate(1422, "on", True, {})["continue_allowed"])

    def test_manual_off_is_not_automatic_reclose_permission(self):
        guard = self.qualified()
        report = guard.evaluate(1150, "on", True, rows(1150, relay="off", status="off"))
        self.assertEqual(report["reason"], "kws_relay_off")
        self.assertFalse(report["ready"])
        self.assertFalse(report["continue_allowed"])
        self.assertEqual(report["kws_relay_state"], "off")


class KWSRestorePolicyTests(unittest.TestCase):
    def outage(self):
        policy = KWSRestorePolicy()
        policy.observe(1000, {"grid_state": "on", "ready": True,
                              "kws_relay_state": "on", "kws_status": "on"}, True)
        policy.observe(1015, {"grid_state": "off", "ready": False,
                              "kws_relay_state": "off", "kws_fault_state": "on",
                              "kws_fault": 2, "kws_fault_at": 1015}, True)
        return policy

    @staticmethod
    def restored(**overrides):
        return {
            "grid_state": "on", "ready": False, "voltage_qualified": True,
            "kws_link_fresh": True, "kws_relay_state": "off", "kws_status": "off",
            "kws_fault_state": "off", "kws_fault": 0,
            "grid_since": 1030, "stable_since": 1030,
            "kws_relay_at": 1149, "kws_status_at": 1149, "kws_fault_at": 1149,
            "kws_phases_v": [220., 230., 225.], **overrides
        }

    voltage = {"recovery_low_v": 201, "recovery_high_v": 250,
               "phases_v": [220., 230., 225.]}

    def test_waits_hardware_delay_and_clear_fault(self):
        p = self.outage()
        bad = self.restored(kws_fault_state="on", kws_fault=2, kws_status="standby")
        p.observe(1123, bad, True)
        self.assertFalse(p.eligible(1123, bad, self.voltage, 120))
        self.assertFalse(p.eligible(1150, bad, self.voltage, 120))
        healthy = self.restored(kws_relay_at=1122, kws_status_at=1122, kws_fault_at=1122)
        self.assertFalse(p.eligible(1123, healthy, self.voltage, 120))  # yesterday: 93s
        self.assertTrue(p.eligible(1150, healthy, self.voltage, 120))

    def test_one_attempt_no_retry_and_dispatch_recheck(self):
        p = self.outage()
        r = self.restored()
        p.observe(1150, r, True)
        self.assertTrue(p.eligible(1150, r, self.voltage, 120))
        self.assertTrue(p.claim())
        self.assertFalse(p.eligible(1150, r, self.voltage, 120))
        self.assertTrue(p.eligible(1150, r, self.voltage, 120, claimed=True))
        self.assertFalse(p.eligible(1150, self.restored(kws_fault_state="on", kws_fault=2),
                                    self.voltage, 120, claimed=True))
        p.finish(False)
        self.assertFalse(p.claim())
        self.assertFalse(p.eligible(1160, r, self.voltage, 120, claimed=True))

    def test_manual_off_and_other_fault_are_hard_vetoes(self):
        p = self.outage()
        p.manual_intent("turn_off")
        self.assertFalse(p.eligible(1150, self.restored(), self.voltage, 120))
        p = self.outage()
        p.observe(1050, self.restored(kws_fault_state="on", kws_fault=3), True)
        self.assertFalse(p.eligible(1150, self.restored(), self.voltage, 120))

    def test_unknown_or_stale_is_not_permission(self):
        for key, value in (("grid_state", "unknown"), ("kws_link_fresh", False),
                           ("kws_fault", "unknown"), ("kws_fault_at", 1029),
                           ("kws_relay_at", 1029), ("kws_status_at", 1029),
                           ("kws_phases_v", [220., 255., 225.])):
            with self.subTest(key=key):
                p = self.outage()
                self.assertFalse(p.eligible(1150, self.restored(**{key:value}), self.voltage, 120))
        self.assertFalse(self.outage().eligible(1150, self.restored(), self.voltage, None))

    def test_no_reclose_from_boot_or_without_observed_prior_on(self):
        p = KWSRestorePolicy()
        p.observe(1015, {"grid_state": "off", "ready": False}, True)
        self.assertFalse(p.eligible(1150, self.restored(), self.voltage, 120))
        p = self.outage()
        p.observe(1031, {"grid_state": "unknown"}, True)
        self.assertFalse(p.eligible(1150, self.restored(), self.voltage, 120))

    def test_short_unknown_gap_preserves_only_witnessed_outage(self):
        p = self.outage()
        p.observe(1030, {"grid_state": "unknown"}, True)
        self.assertFalse(p.eligible(1150, self.restored(), self.voltage, 120))
        self.assertFalse(p.claim())
        p.observe(1040, self.restored(grid_since=1040), True)
        report = self.restored(grid_since=1040, stable_since=1040,
                               kws_relay_at=1160, kws_status_at=1160, kws_fault_at=1160)
        self.assertTrue(p.eligible(1161, report, self.voltage, 120))
        p = self.outage()
        p.observe(1030, {"grid_state": "unknown"}, True)
        p.observe(1151, {"grid_state": "unknown"}, True)
        self.assertFalse(p.eligible(1300, self.restored(grid_since=1152), self.voltage, 120))
        self.assertFalse(p.claim())

    def test_standby_requires_cleared_fault_and_full_stable_reset_delay(self):
        p = self.outage()
        r = self.restored(kws_status="standby", stable_since=1100)
        self.assertFalse(p.eligible(1150, r, self.voltage, 120))
        r = self.restored(kws_status="standby", stable_since=1030)
        self.assertTrue(p.eligible(1150, r, self.voltage, 120))
        self.assertFalse(p.eligible(1150, self.restored(kws_status="standby",
                        kws_fault_state="on", kws_fault=2), self.voltage, 120))
        self.assertFalse(KWSRestorePolicy().eligible(1150, r, self.voltage, 120))
        p.manual_intent("turn_off")
        self.assertFalse(p.eligible(1150, r, self.voltage, 120))

    def test_witnessed_blackout_needs_no_recorded_voltage_trip(self):
        p = KWSRestorePolicy()
        p.observe(1000, {"grid_state": "on", "ready": True,
                         "kws_relay_state": "on"}, True)
        p.observe(1015, {"grid_state": "off", "ready": False,
                         "kws_relay_state": "off", "kws_fault_state": "off"}, True)
        self.assertFalse(p.eligible(1149, self.restored(), self.voltage, 120))
        self.assertTrue(p.eligible(1150, self.restored(), self.voltage, 120))
        self.assertTrue(p.claim())
        p.finish(False)
        self.assertFalse(p.claim())

    def test_witnessed_blackout_waits_for_late_voltage_stability(self):
        p = KWSRestorePolicy()
        p.observe(1000, {"grid_state": "on", "ready": True,
                         "kws_relay_state": "on"}, True)
        p.observe(1015, {"grid_state": "off", "ready": False,
                         "kws_relay_state": "unavailable", "kws_fault_state": "unknown"}, True)
        p.observe(1030, self.restored(voltage_qualified=False, stable_since=None), True)
        p.observe(2000, self.restored(voltage_qualified=False, stable_since=None), True)
        report = self.restored(stable_since=2100, kws_relay_at=2219,
                               kws_status_at=2219, kws_fault_at=2219)
        p.observe(2219, report, True)
        self.assertFalse(p.eligible(2219, report, self.voltage, 120))
        self.assertTrue(p.eligible(2220, report, self.voltage, 120))
        self.assertTrue(p.claim())

    def test_blackout_waits_for_known_contact_without_phase_but_not_unknown_contact(self):
        for contact_on in (True, False):
            with self.subTest(contact_on=contact_on):
                p = KWSRestorePolicy()
                p.observe(1000, {"grid_state": "on", "ready": True,
                    "kws_relay_state": "on"}, True)
                p.observe(1015, {"grid_state": "off", "ready": False,
                    "kws_relay_state": "unavailable"}, True)
                for stamp in (1030, 1200, 2100):
                    unknown = self.restored(grid_state="unknown", grid_contact_on=contact_on,
                        voltage_qualified=False, stable_since=None)
                    p.observe(stamp, unknown, True)
                    self.assertFalse(p.eligible(stamp, unknown, self.voltage, 120))
                    self.assertFalse(p.claim())
                report = self.restored(grid_since=2101, stable_since=2101,
                    kws_relay_at=2221, kws_status_at=2221, kws_fault_at=2221)
                p.observe(2221, report, True)
                self.assertEqual(p.eligible(2221, report, self.voltage, 120),contact_on)
                self.assertEqual(p.claim(),contact_on)

    def test_blackout_does_not_restore_manually_off_or_disabled_supply(self):
        for case in ("manual_off", "disabled", "unknown_prior", "non_voltage_alarm"):
            with self.subTest(case=case):
                p = KWSRestorePolicy()
                p.observe(1000, {"grid_state": "on", "ready": case != "unknown_prior",
                                 "kws_relay_state": "off" if case == "unknown_prior" else "on"}, True)
                if case == "manual_off":
                    p.manual_intent("turn_off")
                p.observe(1015, {"grid_state": "off", "ready": False,
                                 "kws_relay_state": "unavailable", "kws_fault_state": "unknown"}, True)
                if case == "non_voltage_alarm":
                    p.observe(1040, self.restored(kws_fault_state="on", kws_fault=3), True)
                p.observe(1150, self.restored(), case != "disabled")
                self.assertFalse(p.eligible(1150, self.restored(), self.voltage, 120))
                self.assertFalse(p.claim())

    def test_expired_isolated_trip_and_stale_fault_do_not_authorize(self):
        p = KWSRestorePolicy()
        p.observe(1000, {"grid_state": "on", "ready": True,
                         "kws_relay_state": "on"}, True)
        p.observe(1015, {"grid_state": "on", "ready": False,
                         "kws_relay_state": "off", "kws_fault_state": "on",
                         "kws_fault": 2, "kws_fault_at": 1015}, True)
        self.assertTrue(p.voltage_only)
        self.assertFalse(p.eligible(1800, self.restored(
            kws_relay_at=1799, kws_status_at=1799, kws_fault_at=1799),
            self.voltage, 120))
        p = self.outage()
        self.assertFalse(p.eligible(1400, self.restored(
            kws_relay_at=1399, kws_status_at=1399, kws_fault_at=1100),
            self.voltage, 120))

    def test_witnessed_blackout_waits_for_late_fresh_equipment_without_expiry(self):
        p = self.outage()
        r = self.restored(kws_link_fresh=False)
        p.observe(1150,r,True)
        self.assertFalse(p.eligible(1150,r,self.voltage,120))
        stale = self.restored(kws_relay_at=2300,kws_status_at=2300,kws_fault_at=1100)
        p.observe(2300,stale,True)
        self.assertFalse(p.eligible(2300,stale,self.voltage,120))
        fresh = self.restored(kws_relay_at=2400,kws_status_at=2400,kws_fault_at=2400)
        p.observe(2400,fresh,True)
        self.assertTrue(p.eligible(2400,fresh,self.voltage,120))
        self.assertTrue(p.claim())
        p.finish(False)
        self.assertFalse(p.claim())

    def test_witnessed_blackout_survives_second_confirmed_loss_before_attempt_only(self):
        for case in ("pending","attempted","manual_off","non_voltage_alarm"):
            with self.subTest(case=case):
                p = self.outage()
                r = self.restored()
                p.observe(1150,r,True)
                self.assertTrue(p.eligible(1150,r,self.voltage,120))
                if case == "attempted":
                    self.assertTrue(p.claim())
                    p.finish(False)
                elif case == "manual_off":
                    p.manual_intent("turn_off")
                elif case == "non_voltage_alarm":
                    p.observe(1160,self.restored(kws_fault_state="on",kws_fault=3),True)
                p.observe(1170,{"grid_state":"off","ready":False,
                    "kws_relay_state":"unavailable"},True)
                r = self.restored(grid_since=3000,stable_since=3000,
                    kws_relay_at=3120,kws_status_at=3120,kws_fault_at=3120)
                p.observe(3120,r,True)
                self.assertEqual(p.eligible(3120,r,self.voltage,120),case=="pending")
                self.assertEqual(p.claim(),case=="pending")


    def test_restart_outage_cleared_standby_requires_manual_confirmation(self):
        p = KWSRestorePolicy()
        p.observe(1000, {"grid_state":"off","ready":False}, True)
        p.observe(1030, {"grid_state":"unknown"}, True)
        r = self.restored(kws_status="standby", diagnosis_overdue=True,
                          kws_relay_at=1500, kws_status_at=1500, kws_fault_at=1500)
        p.observe(1500, r, True)
        self.assertEqual(p.status, "manual_confirmation_required")
        self.assertFalse(p.eligible(1500, r, self.voltage, 120))
        self.assertFalse(p.claim())
        p.observe(1510, self.restored(ready=True, kws_relay_state="on", kws_status="on"), True)
        self.assertEqual(p.status, "ready")
        self.assertFalse(p.claim())

    def test_manual_hold_and_active_fault_are_not_manual_confirmation(self):
        p = KWSRestorePolicy()
        p.manual_intent("turn_off")
        p.observe(1500, self.restored(diagnosis_overdue=True), True)
        self.assertEqual(p.status, "manual_hold")
        p = KWSRestorePolicy()
        p.observe(1500, self.restored(diagnosis_overdue=True, kws_fault=3,
                                      kws_fault_state="on"), True)
        self.assertNotEqual(p.status, "manual_confirmation_required")
        self.assertFalse(p.claim())

    def test_native_auto_restore_needs_no_command(self):
        p = self.outage()
        p.observe(1150, self.restored(kws_relay_state="on", kws_status="on", ready=True), True)
        self.assertEqual(p.status, "restored")
        self.assertFalse(p.claim())


if __name__ == "__main__":
    unittest.main()


class KWSConfiguredReadinessTests(unittest.TestCase):
    def test_configured_limits_and_live_countdown_preserve_fault_and_delay(self):
        guard = KWSReadiness()
        def at(t, **kwargs):
            return guard.evaluate(t, 'on', True, rows(t, voltages=(210., 202., 189.), **kwargs),
                                  grid_epoch=800, minimum_v=185, maximum_v=260, reset_delay=180)
        first=at(1000)
        self.assertEqual(first['reason'], 'kws_reset_pending')
        self.assertEqual(first['reset_remaining_seconds'], 180)
        self.assertEqual(at(1090)['reset_remaining_seconds'],90)
        self.assertFalse(at(1179)['ready'])
        self.assertTrue(at(1180)['ready'])
        self.assertEqual(at(1181, fault='on', code=2)['reason'],'kws_protection')
        self.assertEqual(at(1182)['reset_remaining_seconds'],180)
        guard2=KWSReadiness()
        report=guard2.evaluate(1000,'on',True,rows(1000,voltages=(210.,202.,189.)))
        self.assertEqual(report['reason'],'kws_voltage_unqualified')
        self.assertIn('L3', report['reason_text'])

    def test_voltage_loss_resets_confirmation_and_never_counts_standby_as_ready(self):
        g=KWSReadiness()
        self.assertEqual(g.evaluate(1000,'on',True,rows(1000),grid_epoch=800)['reset_remaining_seconds'],120)
        self.assertFalse(g.evaluate(1100,'on',False,rows(1100))['ready'])
        self.assertEqual(g.evaluate(1110,'on',True,rows(1110))['reset_remaining_seconds'],120)
        report=g.evaluate(1230,'on',True,rows(1230,status='standby'))
        self.assertFalse(report['ready'])
        self.assertIsNone(report['reset_remaining_seconds'])
        self.assertIn('апаратний',report['reason_text'])
