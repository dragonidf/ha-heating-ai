"""Opening settings is read-only; explicit edits are bounded and persisted."""
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from unittest.mock import Mock, patch
from copy import deepcopy
from test_adapter_modulation import HeatingClimate
from heating_model import DEFAULT_MODEL
import heating_ui


class SystemSettingsTests(unittest.TestCase):
    def test_thermostat_voltage_settings_are_safe_defaults_on_upgrade(self):
        app=self.app()
        app.memory['system_settings']={'kws_reset_delay':180}
        app.restore_system_settings()
        app.publish_system_settings()
        values=app.published['sensor.heating_system_settings']['values']
        self.assertEqual(values['voltage_thermostat_protection'],'enabled')
        self.assertEqual(values['voltage_thermostat_restore'],'disabled')
        self.assertEqual(values['kws_reset_delay'],180)

    def test_thermostat_voltage_settings_persist_independently(self):
        app=self.app()
        app.memory['equipment_version']=19
        for revision,change in enumerate((
            {'voltage_thermostat_restore':'enabled'},
            {'voltage_thermostat_protection':'disabled'},
        )):
            self.assertTrue(self.submit(app,change,revision=revision)['last_success'])
        expected={'voltage_thermostat_protection':'disabled','voltage_thermostat_restore':'enabled'}
        self.assertEqual(app.memory['system_settings'],expected)
        restored=self.app()
        restored.memory=deepcopy(app.memory)
        restored.restore_system_settings()
        self.assertEqual({k:restored.cfg[k] for k in expected},expected)
        self.assertEqual(restored.memory['equipment_version'],19)

    def test_invalid_thermostat_voltage_setting_does_not_apply_other_changes(self):
        app=self.app()
        before=deepcopy((app.cfg,app.model,app.memory))
        for invalid in (True,0,'unknown'):
            self.assertFalse(self.submit(app,{'voltage_thermostat_protection':'disabled',
                                              'voltage_thermostat_restore':invalid})['last_success'])
            self.assertEqual((app.cfg,app.model,app.memory),before)
        app.save.assert_not_called()

    def test_kws_confirmation_delay_is_persisted_without_resetting_equipment(self):
        app=self.app()
        app.memory['equipment_version']=19
        self.assertTrue(self.submit(app,{'kws_reset_delay':180})['last_success'])
        self.assertEqual(app.cfg['kws_reset_delay'],180)
        self.assertEqual(app.memory['equipment_version'],19)
        restored=self.app()
        restored.memory=deepcopy(app.memory)
        restored.restore_system_settings()
        self.assertEqual(restored.cfg['kws_reset_delay'],180)
        self.assertFalse(self.submit(self.app(),{'kws_reset_delay':0})['last_success'])

    def test_old_ventilation_overrides_do_not_block_supported_settings(self):
        app=self.app()
        old={"room_max_age":7200,"recuperator_entity":"switch.old","bath_entity":"switch.bath"}
        app.memory["system_settings"]=dict(old)
        app.restore_system_settings()
        self.assertEqual(app.cfg["room_max_age"],7200)
        self.assertNotIn("recuperator_entity",app.cfg)
        self.assertNotIn("bath_entity",app.cfg)
        self.assertEqual(app.memory["system_settings"],old)
        self.assertTrue(self.submit(app,{"room_max_age":3600})["last_success"])
        self.assertEqual(app.cfg["room_max_age"],3600)

    def test_saved_boiler_profile_is_published_immediately_and_old_sessions_invalidated(self):
        app=self.app();app.cfg['boiler_power_mode']='fixed_6'
        app.memory.update(equipment_version=9,planned_heat_segments=[{'start':1,'end':2}],power_recommendation={'mode':'fixed_6'})
        app.publish_equipment();self.assertEqual(app.published['sensor.heating_power_model']['state'],'fixed_6')
        status=self.submit(app,{'boiler_power_mode':'fixed_9'})
        self.assertTrue(status['last_success'])
        self.assertEqual(app.published['sensor.heating_power_model']['state'],'fixed_9')
        self.assertEqual(app.published['sensor.heating_power_model']['equipment_version'],10)
        self.assertEqual(app.memory['planned_heat_segments'],[])
        self.assertNotIn('power_recommendation',app.memory)

    def test_saved_sensor_age_limit_invalidates_the_cached_reporting_policy(self):
        app=self.app();app.room_limits_at=12345.
        self.assertTrue(self.submit(app,{'room_max_age':7200})['last_success'])
        self.assertEqual(app.room_limits_at,0.)

    def test_failed_persistence_does_not_apply_unsaved_runtime_configuration(self):
        app=self.app();before=deepcopy((app.cfg,app.model,app.memory));app.save.side_effect=OSError('disk full')
        status=self.submit(app,{'outage_max_age':7200,'boiler_power_mode':'fixed_6'})
        self.assertFalse(status['last_success'])
        self.assertEqual((app.cfg,app.model,app.memory),before)
        self.assertEqual(app.next_compute,123456)

    def app(self):
        app=HeatingClimate();app.cfg={'allow_actuation':False};app.model=dict(DEFAULT_MODEL)
        app.memory={};app.next_compute=123456;app.save=Mock();app.journal=Mock();app.log=Mock()
        app.now=lambda:datetime(2026,10,21,12,tzinfo=ZoneInfo('Europe/Kiev'))
        app.update_in_progress=lambda:False
        app.published={};app.publish=lambda entity,state,**attrs:app.published.update({entity:dict(state=state,**attrs)})
        return app

    def submit(self,app,values,revision=0):
        app.system_settings_changed('heating_system_settings',dict(request_id='request-1',revision=revision,values=values))
        return app.published['sensor.heating_system_settings']

    def test_snapshot_does_not_modify_config_model_or_memory_or_export_secrets(self):
        app=self.app();app.cfg.update(token='PRIVATE',data_dir='/private/data',outage_max_age=7200)
        before=deepcopy((app.cfg,app.model,app.memory))
        app.publish_system_settings()
        self.assertEqual((app.cfg,app.model,app.memory),before);app.save.assert_not_called()
        text=str(app.published)
        self.assertNotIn('PRIVATE',text);self.assertNotIn('/private/data',text)
        fields=heating_ui.system_fields(app.cfg,app.model)
        self.assertTrue(all(f['label'] and f['help'] and f['group'] for f in fields))
        self.assertEqual(app.published['sensor.heating_system_settings']['values']['outage_max_age'],7200)

    def test_explicit_config_change_persists_only_requested_override(self):
        app=self.app();status=self.submit(app,{'outage_max_age':7200,'fire_cooldown_seconds':420})
        self.assertTrue(status['last_success']);self.assertEqual(app.cfg['outage_max_age'],7200)
        self.assertEqual(app.memory['system_settings'],dict(outage_max_age=7200,fire_cooldown_seconds=420))
        self.assertEqual(app.model,DEFAULT_MODEL);self.assertEqual(app.next_compute,0)
        app.save.assert_called_once()

    def test_invalid_unknown_nonfinite_or_crossed_thresholds_are_rejected_atomically(self):
        for values in ({'allow_actuation':True},{'data_dir':'/tmp'}, {'outage_max_age':float('nan')},
                       {'outage_max_age':False},{'fire_start_delta':2},{'fire_intense_delta':4},
                       {'fan_night_start':'07:00','fan_night_end':'07:00'},
                       {'outage_max_age':7200,'fire_stop_delta':10}):
            with self.subTest(values=values):
                app=self.app();before=deepcopy((app.cfg,app.model,app.memory))
                status=self.submit(app,values)
                self.assertFalse(status['last_success']);self.assertTrue(status['last_error'])
                self.assertEqual((app.cfg,app.model,app.memory),before);app.save.assert_not_called()

    def test_stale_revision_and_update_in_progress_reject_edits(self):
        for guard in ('revision','update'):
            app=self.app()
            if guard=='revision':app.memory['system_settings_revision']=2
            else:app.update_in_progress=lambda:True
            status=self.submit(app,{'outage_max_age':7200})
            self.assertFalse(status['last_success']);self.assertNotIn('outage_max_age',app.cfg)

    def test_model_edit_uses_existing_validation_and_does_not_apply_config_on_rejection(self):
        app=self.app();before=deepcopy((app.cfg,app.model))
        with patch('heating_climate.validate_candidate',return_value=(False,'Недостатньо даних',None)):
            app.samples=[]
            status=self.submit(app,{'floor_air':.04,'outage_max_age':7200})
        self.assertFalse(status['last_success']);self.assertEqual((app.cfg,app.model),before)
        self.assertNotIn('system_settings',app.memory)

    def test_acknowledgement_is_persisted_and_republished_after_restart(self):
        app=self.app();status=self.submit(app,{'outage_max_age':7200})
        saved=deepcopy(app.memory)
        self.assertEqual(saved['system_settings_receipt']['last_request_id'],'request-1')
        restarted=self.app();restarted.memory=saved;restarted.restore_system_settings();restarted.publish_system_settings()
        result=restarted.published['sensor.heating_system_settings']
        self.assertTrue(result['last_success']);self.assertEqual(result['last_request_id'],'request-1')
        self.assertEqual(result['persisted_revision'],status['revision'])

    def test_disk_error_is_an_explicit_failed_ack_not_success(self):
        app=self.app();app.save.side_effect=OSError('disk unavailable')
        status=self.submit(app,{'outage_max_age':7200})
        self.assertFalse(status['last_success']);self.assertIn('disk unavailable',status['last_error'])
        self.assertEqual(status['persisted_revision'],0)
        self.assertNotIn('system_settings_receipt',app.memory)

    def test_saved_overrides_restore_without_replacing_local_config(self):
        app=self.app();app.memory['system_settings']={'outage_max_age':7200,'fire_cooldown_seconds':420}
        app.restore_system_settings()
        self.assertEqual(app.cfg['outage_max_age'],7200)
        self.assertFalse(app.cfg['allow_actuation']);self.assertEqual(app.model,DEFAULT_MODEL)
        app.memory['system_settings']={'fire_start_delta':1}
        app.cfg={};app.restore_system_settings()
        self.assertNotIn('fire_start_delta',app.cfg)

    def test_accepted_model_edit_keeps_existing_rollback_and_validation_semantics(self):
        app=self.app();app.samples=[];previous=dict(app.model)
        with patch('heating_climate.validate_candidate',return_value=(True,'Перевірено',.1)) as validate:
            status=self.submit(app,{'floor_air':.04})
        validate.assert_called_once()
        self.assertTrue(status['last_success']);self.assertEqual(app.model['floor_air'],.04)
        self.assertEqual(app.model['version'],previous['version']+1)
        self.assertFalse(app.model['validated']);self.assertEqual(app.memory['previous_model'],previous)

