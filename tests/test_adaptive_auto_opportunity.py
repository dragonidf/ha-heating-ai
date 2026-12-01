"""Conditional AUTO opportunities are not an unconditional heat plan."""
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from copy import deepcopy
from heating_model import DEFAULT_MODEL, forecast_upper_power, heating_cycle
from heating_stability import adaptive_auto_safe


class AdaptiveAutoSafetyTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2026,12,1,23,0,tzinfo=ZoneInfo("Europe/Kyiv"))
        self.stamp=self.now.timestamp()
        self.model=dict(DEFAULT_MODEL,floor_air=.0284,room_loss=.0082,
                        floor_decay=.2488,heat_gain=1.0368,validated=True,version=9)
        self.settings=dict(start="23:00",end="07:00",strategy="Тільки в дозволені години",
            target=21.5,lower=21.,upper=22.5,night_target=21.,night_lower=20.5,night_upper=22.,
            sleep_start="23:00",sleep_end="06:30",split_comfort=True,
            actuator=dict(action="off",changed_at=self.stamp-1800,safety_stop=False),
            outage_schedule=dict(mode="normal",valid=True,outages=[]),
            modulation_profile=dict(physical_mode="auto",source_schema="kws_auto_v1",
                power_source="kws_phases",assumption="electrical_auto_estimate",
                validated=False,electrical_validated=True,observed_upper_kw=9.84))
        cycle=heating_cycle(self.now,self.settings)
        self.offer=dict(conditional=True,created_at=self.stamp,model_version=9,
            cycle_start=cycle["cycle_start"],cycle_end=cycle["cycle_end"],
            upper_kw=9.84,intervals=[dict(start=self.stamp,end=self.stamp+3600)])

    def check(self,settings=None,offer=None,room=20.,floor=21.,probe=21.,fire=0.,now=None,limit=50.):
        return adaptive_auto_safe(now or self.now,room,floor,probe,-8.,fire,self.model,[],
            settings or self.settings,self.offer if offer is None else offer,limit)

    def test_cold_live_measurement_uses_opportunity_without_reducing_upper_bound(self):
        self.assertEqual(forecast_upper_power(self.settings["modulation_profile"]),9.84)
        self.assertTrue(self.check())
        self.assertEqual(forecast_upper_power(self.settings["modulation_profile"]),9.84)

    def test_upper_return_fire_and_coast_veto(self):
        self.assertFalse(self.check(room=22.))
        self.assertFalse(self.check(probe=50.))
        self.assertFalse(self.check(floor=49.,probe=49.))
        self.assertFalse(self.check(room=21.9,floor=40.,probe=40.))
        self.assertFalse(self.check(room=21.8,fire=40.))
        self.assertFalse(self.check(probe=40.,limit=39.))

    def test_stale_wrong_epoch_unvalidated_or_non_auto_offer_is_not_permission(self):
        for patch in (dict(created_at=self.stamp-601),dict(model_version=8),
                      dict(cycle_end=self.offer["cycle_end"]+3600),dict(upper_kw=6.),
                      dict(intervals=[]),dict(conditional=False),dict(equipment_version=99)):
            self.assertFalse(self.check(offer=dict(self.offer,**patch)))
        for patch in (dict(electrical_validated=False),dict(physical_mode="fixed_6"),
                      dict(observed_upper_kw=10.)):
            s=deepcopy(self.settings);s["modulation_profile"].update(patch)
            self.assertFalse(self.check(settings=s))

    def test_outage_dwell_budget_and_safety_stop_are_hard_vetoes(self):
        for patch in (dict(outage_schedule=dict(valid=True,mode="scheduled",outages=[
                          dict(start=self.stamp+300,end=self.stamp+3600)])),
                      dict(actuator=dict(action="off",changed_at=self.stamp-60,safety_stop=False)),
                      dict(actuator=dict(action="off",changed_at=self.stamp-1800,safety_stop=True)),
                      dict(cycle_energy_budget=dict(remaining_kwh=.5))):
            self.assertFalse(self.check(settings=dict(self.settings,**patch)))


if __name__=="__main__":
    unittest.main()
