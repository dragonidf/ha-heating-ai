from types import SimpleNamespace
import unittest
from datetime import datetime, timezone
from heating_recovery import forecast_accuracy_periods
import runpy
from pathlib import Path

source_mapping = runpy.run_path(str(Path(__file__).parents[1] / "custom_components/heating_ai_legacy/source_mapping.py"))
validate_source = source_mapping["validate_source"]
source_overrides = source_mapping["source_overrides"]
template_inputs = source_mapping["template_inputs"]

class SourceTests(unittest.TestCase):
    def state(self, value='20.88', unit='°C', dc='temperature'):
        return SimpleNamespace(state=value, attributes={'unit_of_measurement':unit,'device_class':dc})
    def test_valid(self):
        self.assertTrue(validate_source('room','sensor.average_temperature',self.state()))
    def test_unavailable(self):
        self.assertFalse(validate_source('room','sensor.average_temperature',self.state('unavailable')))
    def test_wrong_domain(self):
        self.assertFalse(validate_source('room','switch.kettle',self.state()))
    def test_recursion(self):
        self.assertFalse(validate_source('room','sensor.heating_temperature',self.state()))
    def test_unit(self):
        self.assertFalse(validate_source('room','sensor.x',self.state(unit='W')))
    def test_nonfinite(self):
        self.assertFalse(validate_source('room','sensor.x',self.state('nan')))
    def test_outdoor(self):
        self.assertTrue(validate_source('outside','sensor.outside',self.state('-10')))
    def test_preserve(self):
        original={'room':'sensor.room','thermostat':'climate.kotel','grid':'binary_sensor.grid','min_voltage_v':190}
        result=source_overrides(original, {'room_source':'sensor.mean','thermostat_source':'climate.other','grid_source':'binary_sensor.other'})
        self.assertEqual(result,{**original,'room':'sensor.mean'})
        self.assertEqual(original['room'],'sensor.room')
    def test_room_override_is_opaque(self):
        # No registry or template access is necessary, even for an aggregate.
        cfg=source_mapping["with_source_metadata"](None,{"room":"sensor.original"},
                                                    {"room_source":"sensor.house_mean"})
        self.assertEqual(cfg["room"],"sensor.house_mean")
        self.assertEqual(cfg["observation_templates"],{})
        self.assertNotIn("room_dependencies",cfg)
        self.assertEqual(cfg["original_room"],"sensor.original")

    def test_weather(self):
        self.assertTrue(validate_source('weather','weather.local',self.state('cloudy')))
    def test_static_template_references_include_inactive_branches(self):
        expression = """{% if false %}{{ states.sensor.one.state }}{% endif %}
        {{ state_attr('climate.thermostat', 'current_temperature') }}"""
        self.assertEqual(template_inputs([expression]), {"sensor.one", "climate.thermostat"})

    def test_opaque_references_are_rejected(self):
        for expression in ("{{ states(sensor_id) }}", "{{ states.sensor | list }}",
                           "{{ state_attr('climate.x', 'temperature') }}"):
            with self.subTest(expression=expression):
                self.assertIsNone(template_inputs([expression]))


class BenchmarkTests(unittest.TestCase):
    def test_model_and_persistence_remain_paired_and_source_isolated(self):
        now = datetime(2026, 11, 30, tzinfo=timezone.utc)
        issue = now.timestamp() - 3600
        original = dict(horizon=1, issued_at=issue, actual_at=issue+3600, actual_horizon_hours=1,
                        model_version=7, equipment_version=0, physical_mode="auto",
                        actual_temperature_basis="sensor_report", weather_known=True,
                        schedule_known=True, error=.8)
        paired = dict(original, error=.2, baseline_error=-.4, observation_cohort="new")
        unpaired = dict(paired, issued_at=issue-86400, actual_at=issue+3600-86400,
                        error=1.4, baseline_error=None)
        records = forecast_accuracy_periods([original, paired, unpaired, dict(paired)], now)["groups"]
        by_source = {r["observation_cohort"]: r["periods"]["7"] for r in records}
        self.assertIsNone(by_source[None]["baseline_mae"])
        self.assertEqual(by_source[None]["count"], 1)
        new = by_source["new"]
        self.assertEqual((new["count"], new["baseline_count"], new["days"]), (2, 1, 2))
        self.assertAlmostEqual(new["mae"], .8)
        self.assertAlmostEqual(new["paired_mae"], .2)
        self.assertAlmostEqual(new["baseline_mae"], .4)

if __name__ == "__main__":
    unittest.main()
