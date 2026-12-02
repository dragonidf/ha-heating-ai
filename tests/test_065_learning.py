"""Regression tests for scoped thermal learning and truthful model status."""
import types
import sys
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from datetime import datetime, timezone
from heating_learning_windows import row_reasons
ROOT=Path(__file__).resolve().parents[1]

def load_climate():
    # Match the legacy unit-test I/O boundary, without starting HA/AppDaemon.
    modules={n:types.ModuleType(n) for n in ('appdaemon','appdaemon.plugins',
             'appdaemon.plugins.hass','appdaemon.plugins.hass.hassapi')}
    modules['appdaemon.plugins.hass.hassapi'].Hass=type('Hass',(),{})
    with patch.dict(sys.modules, modules):
        from heating_climate import HeatingClimate
    return HeatingClimate

class TemperatureLearning(unittest.TestCase):
    def test_physical_outside_90_min_but_not_weather_or_stale_sensor(self):
        cls=load_climate();ctrl=types.SimpleNamespace(cfg={'outside':'sensor.outside','weather':'weather.home'},
              temperature_quality={'primary_status':'normal'},fresh=Mock(return_value=True))
        self.assertEqual(cls.learning_input_reasons(ctrl,20.,'Вітальня',True,-2.,'outside',False),())
        ctrl.fresh.assert_called_once_with('sensor.outside',5400)
        ctrl.fresh.reset_mock()
        self.assertIn('outside_stale',cls.learning_input_reasons(ctrl,20.,'Вітальня',True,-2.,'weather',False))
        ctrl.fresh.assert_not_called();ctrl.fresh.return_value=False
        self.assertIn('outside_stale',cls.learning_input_reasons(ctrl,20.,'Вітальня',True,-2.,'outside',False))

    def test_never_relax_missing_or_stale_room_return(self):
        cls=load_climate();ctrl=types.SimpleNamespace(cfg={'outside':'sensor.outside'},
              temperature_quality={'primary_status':'warning'},fresh=Mock(return_value=True))
        reasons=cls.learning_input_reasons(ctrl,20.,'Вітальня',False,None,'outside',False)
        self.assertEqual(set(reasons),{'room_unqualified','return_unqualified','outside_unavailable'})
        self.assertIn('room_unqualified',cls.learning_input_reasons(ctrl,20.,'Термостат · резерв',True,0.,'outside',True))

class LearnerGates(unittest.TestCase):
    def method(self,name):
        import ast
        from heating_model import number
        source=ROOT/'custom_components/heating_ai_legacy/production.py'
        tree=ast.parse(source.read_text())
        cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='NativeController')
        fn=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name==name)
        env={'number':number};exec(compile(ast.Module(body=[fn],type_ignores=[]),str(source),'exec'),env)
        return env[name]

    def test_thermal_tolerance_does_not_relax_electrical_requirements(self):
        fn=self.method('_learning_tick')
        ctrl=types.SimpleNamespace(_learning_thermal_inputs_ok=True,_learning_input_reasons=(),
            power_quality='measured',power_source='kws_phases',planning_grid_state='on',
            voltage_status={'voltage_qualified':True},equipment_status={'ready':True},memory={},
            _learning_zero_now=False,_learning_control_mode='Автоматичне керування',
            raw=lambda key:'Автоматичне керування',_learning_generation=0,_power_learning_generation=0,
            _learning_breaks=set(),_sample_return_qualified=True,last_sample=100)
        fn(ctrl,0.,0.,'Вітальня',False,100,False)
        self.assertTrue(ctrl._learning_current_ok);self.assertEqual(ctrl._learning_current_reasons,())
        ctrl.planning_grid_state='off';ctrl.voltage_status={};ctrl.power_quality='unknown'
        fn(ctrl,None,0.,'Вітальня',False,100,False)
        self.assertFalse(ctrl._learning_current_ok)
        self.assertTrue({'unqualified_outage','unknown_or_unqualified_voltage','unqualified_kws'}<=set(ctrl._learning_current_reasons))

    def test_outage_zero_requires_explicit_isolation_and_no_contradiction(self):
        fn=self.method('_learning_proven_zero_heat')
        ctrl=types.SimpleNamespace(cfg={'power_accounting_method':'kws'},args={'grid_presence_helper':'binary_sensor.grid'},
            planning_grid_state='off',get_state=lambda key:'off',voltage_status={},power_quality='unknown',
            _kws_grid_presence_binding=lambda:('binary_sensor.grid',False),
            _physical_presence=lambda value,inverted=False:value)
        self.assertFalse(fn(ctrl,None))
        ctrl.cfg['boiler_outage_isolation_relay']='switch.energy_meter_kotel'
        self.assertFalse(fn(ctrl,None))
        ctrl.voltage_status={'phases_v':[0,0,0]}
        self.assertTrue(fn(ctrl,None));self.assertFalse(fn(ctrl,3.))
        ctrl.voltage_status={'phases_v':[0,230,0]};self.assertFalse(fn(ctrl,None))
        ctrl.voltage_status={'phases_v':[0,0,0]};ctrl.power_quality='contradictory';self.assertFalse(fn(ctrl,None))

    def test_proven_outage_yields_thermal_window_not_strict_electrical_validation(self):
        from heating_learning_windows import build_observation_windows
        t=datetime(2026,11,30,2,tzinfo=timezone.utc).timestamp()
        rows=[]
        for i in range(13):
            at=t+i*300
            rows.append(dict(ts=at,room=20-i*.02,room_reported_at=at,report_verified=i in (0,12),
                room_valid=True,source='Вітальня',epoch='test',thermal_model_version=7,equipment_version=1,
                boiler_power_mode='auto',grid='off',power=None,power_quality='unknown',power_source='unavailable',
                voltage_qualified=False,manual_extra_active=False,execution='idle',fire=0.,fire_valid=True,
                outside=-2.,**{'return':22.},weather_issue_at=t,solar_factor=0.,thermal_inputs_ok=True,
                zero_heat_provenance='verified_mains_isolation',zero_heat_interval_verified=True))
        report=build_observation_windows(rows,timezone.utc)
        self.assertEqual(report['eligibility_counts']['outage_physics_windows'],1)
        self.assertEqual(report['eligibility_counts']['electrical_intervals'],0)
        self.assertIn('unqualified_outage',row_reasons(rows[0],strict=True))
        for row in rows:row.pop('zero_heat_provenance')
        self.assertEqual(build_observation_windows(rows,timezone.utc)['windows'],[])

class RoomSourceDisplay(unittest.TestCase):
    def test_derived_room_description_uses_entity_name_only_for_primary(self):
        cls = load_climate()
        controller = types.SimpleNamespace(
            cfg={'room': 'sensor.average', 'original_room': 'sensor.old'},
            raw=lambda role, attribute=None: 'Середня температура будинку',
        )
        self.assertEqual(cls.temperature_source_label(controller, 'Вітальня'), 'Середня температура будинку')
        self.assertEqual(cls.temperature_source_label(controller, 'Термостат · резерв'), 'Термостат · резерв')

if __name__ == "__main__":
    unittest.main()
