"""Home Assistant AppDaemon adapter. Deployment defaults to strict observation."""
from appdaemon.plugins.hass.hassapi import Hass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from threading import RLock,local
from uuid import uuid4
import json
import os
import statistics
import time
import calendar
import shutil
import hashlib
from copy import deepcopy
from heating_fallback import (fallback_power,repair_samples,estimated_power,aligned_power,phase_residual,combine_power,integrate_observation,partial_balance_bounds,reserve_control_prior,inlet_power,inlet_entities,reconcile_energy)
from heating_outages import blocked, signature as outage_signature
from heating_model import (DEFAULT_MODEL, BOUNDS, number, in_window, plan, coast,
                           nominal_mode, decide, learn, validate_candidate, transitions, HeatingPowerEstimator,advisory_outlook_48,
                           learn_modulation, modulation_power,comfort_at,coast_exceeds_profile,coast_trajectory,learn_power_modes,power_profile,retain_kws_profile,outdoor_at,SEARCH_FIELDS,night_priority_settings)
from heating_recovery import HeatingRecovery,DecisionJournal,confirmed_morning,cycle_energy_allowance,wire_values
from heating_stability import (stable_plan,replay,stress_scenarios,recommend_power,
                               policy as planning_policy,expected as expected_thermal,
                               reference as plan_reference,approved_extensions,
                               apply_search_diagnostics,day_insurance_window,
                               adaptive_auto_safe,attach_auto_opportunity,
                               background_plan_worker as shared_background_plan_worker)
from heating_environment import (observe_floor,observe_gain,reliability,daylight,anchor_weather,room_reporting_limits,gain_at,
                                 solar_context,room_source_check,observe_residual,residual_at,ENVIRONMENT_POLICY_VERSION)
from heating_ui import (install_panel, project_fireplace, verify_installation,
                        system_fields, system_values, validate_system_settings,forecast_for_panel,forecast_outlook_for_panel)

_RETIRED_VENTILATION_SETTINGS = {'ventilation','recuperator_entity','bath_entity','grid_only_ventilation_entities'}


def background_plan_worker(now,room,floor,outside,fire,model,weather,settings,*,power_kw=3.,previous=None):
    """Use the same pure plan protocol as the native spawn worker."""
    return shared_background_plan_worker(now,room,floor,outside,fire,model,weather,settings,
        power_kw=power_kw,previous=previous,plan_fn=stable_plan,replay_fn=replay,
        reference_fn=plan_reference)


class HeatingClimate(HeatingRecovery,Hass):
    TELEMETRY_MAX_BYTES = 32 * 1024 * 1024
    TELEMETRY_RETAIN_BYTES = 24 * 1024 * 1024

    @staticmethod
    def telemetry_tail(path, limit):
        """Read the most recent JSONL records without scanning the archive."""
        with path.open("rb") as stream:
            offset=stream.seek(0,os.SEEK_END)
            lower=max(0,offset-8*1024*1024)
            chunks=[]
            lines=0
            while offset>lower and lines<=limit:
                size=min(offset-lower,65536)
                offset-=size
                stream.seek(offset)
                chunk=stream.read(size)
                chunks.append(chunk)
                lines+=chunk.count(b"\n")
            rows=b"".join(reversed(chunks)).splitlines()
            if offset:
                stream.seek(offset-1)
                if stream.read(1)!=b"\n":
                    rows=rows[1:]
        return rows[-limit:]

    def load_telemetry_samples(self, since):
        try:
            lines=self.telemetry_tail(self.telemetry,4032)
        except FileNotFoundError:
            return []
        except OSError as exc:
            self.log("Telemetry archive unavailable: %s",type(exc).__name__,level="WARNING")
            return []
        rows=[]
        for line in lines:
            try:
                row=json.loads(line)
                stamp=row["ts"]
                if type(stamp) not in (int,float) or number(stamp) is None or stamp<since:
                    continue
                if "room" not in row or any(
                    value is not None and (type(value) not in (int,float) or number(value) is None)
                    for value in (row.get(key) for key in
                                  ("room","return","outside","power","fire","energy","thermostat","heat_command_at"))
                ):
                    continue
            except (KeyError,ValueError,TypeError,OverflowError):
                continue
            if row.get("measurement_version")!=3:
                row["quality"]=False
            rows.append(row)
        return rows

    def append_telemetry(self, row, *, maximum=TELEMETRY_MAX_BYTES, retain=TELEMETRY_RETAIN_BYTES):
        """Keep the newest whole records. The controller owns the only writer."""
        payload=(json.dumps(row,ensure_ascii=False,allow_nan=False)+"\n").encode("utf-8")
        if len(payload)+1>retain:
            raise ValueError("Telemetry row exceeds retention budget")
        with self.telemetry.open("ab+") as archive:
            size=archive.seek(0,os.SEEK_END)
            if size:
                archive.seek(-1,os.SEEK_END)
            separator=b"\n" if size and archive.read(1)!=b"\n" else b""
            if size+len(separator)+len(payload)<=maximum:
                archive.write(separator+payload)
                return

            # Keep a fixed staging name so repeated interruptions cannot
            # accumulate files. The archive is authoritative until replace.
            temporary=self.telemetry.with_suffix(".retention.tmp")
            staging=Path(getattr(self,"cfg",{}).get("atomic_staging_dir") or temporary.parent)
            if staging.is_dir():
                temporary=staging/temporary.name
            temporary.unlink(missing_ok=True)
            try:
                with open(temporary,"xb",opener=lambda name,flags:os.open(name,flags,0o600)) as target:
                    start=max(0,size-retain+len(separator)+len(payload))
                    archive.seek(max(0,start-1))
                    if start and archive.read(1)!=b"\n":
                        while not archive.readline(65536).endswith(b"\n"):
                            if archive.tell()>=size:
                                break
                    if archive.tell()<size:
                        shutil.copyfileobj(archive,target,65536)
                        target.write(separator)
                    target.write(payload)
                    target.flush()
                    os.fsync(target.fileno())
                os.replace(temporary,self.telemetry)
            finally:
                temporary.unlink(missing_ok=True)

    def initialize(self):
        self.cfg={key:value for key,value in self.args.items() if key not in _RETIRED_VENTILATION_SETTINGS}
        if self.update_in_progress():
            self.run_in(self.initialize_after_update,5)
            return
        verify_installation()
        self.climate_tz=ZoneInfo(self.cfg.get("timezone","Europe/Kiev"))
        self.directory=Path(self.cfg.get("data_dir","/config/heating_data"))
        self.directory.mkdir(parents=True,exist_ok=True)
        self.statefile=self.directory/"state.json"
        self.telemetry=self.directory/"telemetry.jsonl"
        self.memory=self.load_state()
        self.migrate_equipment_state()
        self.model=self.memory.get("model",dict(DEFAULT_MODEL))
        cohort = self.cfg.get('observation_cohort')
        if self.memory.get('observation_cohort') != cohort:
            self.memory['observation_cohort'] = cohort
            # A pending comparison or cached plan cannot span a source change.
            for key in ('plan_reference', 'planned_heat_segments', 'temperature_checks',
                        'temperature_validation_observation', 'temperature_validation_issued_at',
                        'thermostat_bias_at', 'room_source_check', 'weather_residual', 'floor_observer'):
                self.memory.pop(key, None)
        self.decision_journal=DecisionJournal(self.directory,
            backup_pause=getattr(self,'_backup_pause',None),
            staging_directory=self.cfg.get('atomic_staging_dir'))
        self.run_every(self.verify_decision_history,self.datetime()+timedelta(seconds=420),600)
        self.memory.pop('morning_observation',None)  # no integration across restart gaps
        # Unobserved downtime invalidates prospective error validation.
        pending_count=len(self.memory.get('reserve_predictions',[]))
        if pending_count:
            rejections=self.memory.setdefault('forecast_validation_rejections',{})
            rejections['restart_gap']=rejections.get('restart_gap',0)+pending_count
        self.memory['reserve_predictions']=[]
        self.memory.pop('peak_watch',None)
        self.memory.pop('peak_observation',None)
        self.memory.pop('cycle_energy_observation',None)
        self.memory['predictions']=[]  # never validate across an unobserved restart gap
        if isinstance(self.memory.get('weather_residual'),dict):
            self.memory['weather_residual'].pop('last',None)
        self.release_version=json.loads((Path(__file__).resolve().parent/'release.json').read_text())['version']
        self.restore_system_settings()
        previous=self.memory.get('plan_reference') or {}
        if (not previous or (previous.get('policy') or {}).get('equipment_version')!=self.memory.get('equipment_version',0)):
            self.memory['planned_heat_segments']=[]
        self.memory.setdefault("energy_bins",list(self.cfg.get("energy_history",[])))
        self.memory.setdefault("energy_last",self.cfg.get("energy_seed"))
        self.samples=self.load_telemetry_samples(time.time()-14*86400)
        self.power_estimator=HeatingPowerEstimator(window=10. if self.cfg.get('power_measurement_policy')=='audited' else 20.,confirm=10.,threshold=500. if self.cfg.get('power_measurement_policy')=='audited' else 2000.)
        if self.cfg.get('power_accounting_method')!='kws':
            self.memory['modulation_profile']=learn_modulation(self.samples)
        self.run_diagnostic('power_calibration',self.refresh_equipment_models)
        if self.memory.get('modulation_controller_version')!=1:
            self.memory['predictions']=[]
            self.memory['modulation_controller_version']=1
        self.measurement_valid_since=time.time()
        self.weather=self.memory.get("weather",[])
        if not self.memory.get('environment_version'):
            # Reconstruct only the observer; never replace historical telemetry
            # or energy. The return probe was installed on 07.10.2026.
            thermal={}
            solar={}
            for row in self.samples:
                if row['ts']<datetime(2026,10,7,tzinfo=self.climate_tz).timestamp():
                    continue
                if row.get('quality') and all(number(row.get(k)) is not None for k in ('room','return','power','outside')):
                    thermal,estimated=observe_floor(thermal,row['ts'],row['room'],row['return'],
                        row['power'],row.get('grid','unknown'),self.model)
                    solar=observe_gain(solar,row['ts'],row['room'],estimated,row['outside'],
                        row.get('fire',0),row['power']>=1.5,self.model,self.climate_tz)
            self.memory['floor_observer']=thermal
            self.memory['solar_observer']=solar
            self.memory['environment_version']=1
            self.memory['predictions']=[]
        if not self.memory.get('state_load_error'):
            self.apply_energy_recovery()
        self.power_source="unavailable"
        self.fallback_interval=False
        self.stage="off"
        self.candidate=None
        self.candidate_at=0
        self.next_compute=0
        self.last_sample=0
        self.fan_command_at=0
        self.command_pending_until=0
        # Serialize the two summary publishers without locking thermal planning.
        self.ai_summary_lock=RLock()
        self.ai_summary_attributes=None
        self.calculation_lock=RLock();self.calculation_jobs={}
        self.listen_event(self.weather_event,"heating_weather_forecast")
        self.listen_event(self.night_event,"heating_fan_night_request")
        self.listen_event(self.system_settings_changed,'heating_system_settings')
        self.listen_event(self.energy_recovery_requested,'heating_energy_recovery')
        self.history_request_lock=RLock()
        self.history_read_snapshot=deepcopy({**self.memory.get('temperature_history',{}),'__energy_cycles':self.memory.get('cycle_energy',{})})
        self.listen_event(self.plan_history_event,'heating_plan_history')
        self.listen_state(self.proposal_changed,self.cfg["ai_proposal"])
        self.listen_state(self.ai_report_changed,self.cfg["ai_report"])
        self.listen_state(self.rollback,self.cfg["rollback"])
        self.listen_state(self.arm_changed,self.cfg["restore_once"])
        self.listen_state(self.climate_changed,self.cfg["thermostat"],attribute="all")
        for key in ("target","lower","upper","start","end","strategy","mode","armed"):
            self.listen_state(self.settings_changed,self.cfg[key])
        for key in ('night_target','night_lower','night_upper','sleep_start','sleep_end'):
            if self.cfg.get(key):
                self.listen_state(self.settings_changed,self.cfg[key])
        self.listen_state(self.balance_changed,self.cfg["power_balance"])
        if self.cfg.get("power_fault"):
            self.listen_state(self.balance_changed,self.cfg["power_fault"])
        for key in ("outage_calendar", "outage_source", "outage_emergency"):
            if self.cfg.get(key):
                self.listen_state(self.outages_changed,self.cfg[key],attribute="all")
        self.run_every(self.tick,self.datetime()+timedelta(seconds=2),15)
        self.runtime_ready=True
        self.publish_system_settings()
        self.run_diagnostic('equipment_publish',self.publish_equipment)
        self.log("Climate controller loaded; allow_actuation=%s",self.cfg.get("allow_actuation",False))
        try:
            panel = install_panel(self.cfg)
            if panel:
                self.publish("sensor.heating_ui", panel.pop("version"),
                             friendly_name="Клімат — вебінтерфейс", icon="mdi:home-thermometer",
                             **panel)
        except (OSError, ValueError) as exc:
            self.log("Heating panel unavailable: %s", str(exc), level="WARNING")
    def initialize_after_update(self,kwargs=None,**extra):
        self.initialize()
    def update_in_progress(self):
        entity=self.cfg.get('hacs_update_entity','update.heating_ai_appdaemon_update')
        state=self.get_state(entity,attribute='all') or {}
        progress=state.get('attributes',{}).get('in_progress',False)
        return progress is True or (number(progress) or 0)>0
    def terminate(self):
        # Helpers and thermostat modes are not changed by an app reload.
        if getattr(self,'runtime_ready',False):
            self.save()
    def apply_energy_recovery(self):
        path=self.directory/"recovery-20261009.json"
        if not path.exists():
            return
        recovery=json.loads(path.read_text())
        recovery["intervals"]=[dict(start=a,end=b,power_w=p) for a,b,p in recovery["intervals"]]
        key=recovery["id"]
        if key in self.memory.get("applied_recoveries",{}):
            return
        current=self.val("energy")
        expected=recovery["baseline_energy"]+recovery["kwh"]
        if current is None or current < expected-.001:
            self.log("Recovery awaits calibrated energy counter",level="WARNING")
            return
        backup=self.directory/"deployment_backups"/key
        backup.mkdir(parents=True,exist_ok=True)
        for file in (self.statefile,self.telemetry):
            target=backup/file.name
            if file.exists() and not target.exists():
                shutil.copy2(file,target)
        rows=[json.loads(line) for line in self.telemetry.read_text().splitlines() if line.strip()]
        changed=repair_samples(rows,recovery)
        temp=self.telemetry.with_suffix(".recovery.tmp")
        staging=Path(getattr(self,"cfg",{}).get("atomic_staging_dir") or temp.parent)
        if staging.is_dir():
            temp=staging/temp.name
        temp.write_text("".join(json.dumps(row,ensure_ascii=False,allow_nan=False)+"\n" for row in rows))
        os.replace(temp,self.telemetry)
        self.samples=rows[-4032:]
        for row in self.samples:
            if row.get("measurement_version")!=3:
                row["quality"]=False
        bins=self.memory.setdefault("energy_bins",[])
        bins[:]=[b for b in bins if b.get("recovery_id")!=key]
        for row in recovery["energy_bins"]:
            bins.append(dict(row,recovery_id=key,estimated=True,historical=False,quality=True))
        bins.sort(key=lambda r:r["start"])
        self.memory["energy_last"]={"ts":time.time(),"total":current}
        self.memory["predictions"]=[]
        self.memory.setdefault("applied_recoveries",{})[key]={"kwh":recovery["kwh"],"samples":changed,"backup":str(backup)}
        self.save()
        self.publish("sensor.heating_energy_recovery",round(recovery["kwh"],5),
                     friendly_name="Котел — відновлена енергія 09.10",unit_of_measurement="kWh",
                     device_class="energy",estimated=True,recovery_id=key,recovered_samples=changed,
                     method="Резерв за потужністю вхідних фаз; 30 с підтвердження",backup=str(backup))
        self.log("Recovered %.5f kWh and %s samples",recovery["kwh"],changed)
    def now(self):
        return datetime.now(self.climate_tz)
    def energy_recovery_requested(self,event,data,kwargs=None,**extra):
        """Audited energy correction only; AppDaemon pins callbacks serially."""
        before=self.memory;success=False;error=None;amount=None
        try:
            if not isinstance(data,dict) or self.cfg.get('power_accounting_method')!='inlet':raise ValueError('Потрібен активний облік вводу')
            if self.update_in_progress() or self.memory.get('state_load_error'):raise ValueError('Відновлення зараз недоступне')
            candidate=reconcile_energy(self.memory,data,time.time(),self.now().tzinfo)
            backup=self.directory/'deployment_backups'/data['id'];backup.mkdir(parents=True,exist_ok=True)
            if self.statefile.exists() and not (backup/'state.json').exists():shutil.copy2(self.statefile,backup/'state.json')
            self.memory=candidate
            self.save()
            amount=candidate['applied_recoveries'][data['id']]['kwh'];success=True
        except (ValueError,TypeError,OSError) as exc:
            self.memory=before;error=str(exc)
        self.publish('sensor.heating_energy_recovery',amount if success else 'Помилка',
            friendly_name='Котел — відновлення обліку',unit_of_measurement='kWh',estimated=True,
            success=success,error=error,recovery_id=data.get('id') if isinstance(data,dict) else None)
        if success:
            self.publish('sensor.heating_energy_total',self.val('energy'),unit_of_measurement='kWh',device_class='energy',
                state_class='total_increasing',estimated=True,recovered_kwh=self.memory['inlet_energy'].get('recovered_kwh',0.))
            self.energy_tick()
    def load_state(self):
        try:
            data=json.loads(self.statefile.read_text())
            if not isinstance(data,dict):
                raise ValueError('State must be an object')
            model=data.get('model',DEFAULT_MODEL)
            if (not isinstance(model,dict) or any(isinstance(model.get(k),bool) or
                    not isinstance(model.get(k),(int,float)) or number(model[k]) is None or
                    not lo<=model[k]<=hi for k,(lo,hi) in BOUNDS.items()) or
                    not isinstance(model.get('version'),int) or not isinstance(model.get('validated'),bool)):
                raise ValueError('Invalid saved model')
            if any(key in data and not isinstance(data[key],list) for key in ('weather','energy_bins','journal')):
                raise ValueError('Invalid saved state collections')
            return data
        except FileNotFoundError:
            return {}
        except (OSError,ValueError,TypeError) as exc:
            # Preserve the damaged file for recovery; never replace lost model /
            # energy state with a seemingly successful empty bootstrap.
            self.cfg['allow_actuation']=False
            self.log('State could not be loaded; commands disabled: %s',exc,level='ERROR')
            return dict(state_load_error=str(exc),learning_storage_error='Не прочитано стан: '+str(exc))
    def raw(self,key,attribute=None):
        return self.get_state(self.cfg[key],attribute=attribute)
    def get_state(self,entity_id=None,attribute=None,default=None,namespace=None,copy=True,**kwargs):
        snapshot=getattr(getattr(self,'_tick_read_local',None),'states',None)
        if snapshot is not None and namespace is None and not kwargs and ((entity_id is None and attribute is None) or (entity_id is not None and '.' in entity_id)):
            self._tick_read_local.hits=getattr(self._tick_read_local,'hits',0)+1
            if (entity_id is not None and entity_id not in snapshot and
                    getattr(self,'partial_tick_snapshot',False)):
                snapshot[entity_id]=super().get_state(entity_id,attribute='all',copy=False)
            row=snapshot if entity_id is None else snapshot.get(entity_id)
            result=(row if entity_id is None or attribute=='all' else row.get('state') if attribute is None else
                    (row.get('attributes') or {}).get(attribute,row.get(attribute,default))) if row is not None else default
            return deepcopy(result) if copy and isinstance(result,(dict,list)) else result
        return super().get_state(entity_id,attribute=attribute,default=default,namespace=namespace,copy=copy,**kwargs)

    def refresh_tick_snapshot(self):
        started=time.monotonic()
        snapshot=super().get_state()
        if not isinstance(snapshot,dict):raise ValueError('Invalid Home Assistant state snapshot')
        if not hasattr(self,'_tick_read_local'):self._tick_read_local=local()
        self._tick_read_local.states=snapshot
        self.state_snapshot_seconds=getattr(self,'state_snapshot_seconds',0.)+time.monotonic()-started
        self.state_snapshot_entities=len(snapshot)

    def cache_published_state(self,entity,state,attributes):
        snapshot=getattr(getattr(self,'_tick_read_local',None),'states',None)
        if snapshot is not None:snapshot[entity]={**(snapshot.get(entity) or {}),'state':state,'attributes':deepcopy(attributes)}
    def val(self,key,default=None,attribute=None):
        if key=="energy" and self.cfg.get("power_accounting_method")=="kws":
            counter=self.memory.get("kws_energy") or {}
            return counter["origin_kwh"]+counter["measured_kwh"] if counter else default
        if key=="energy" and self.cfg.get("power_accounting_method")=="inlet":
            counter=self.memory.get("inlet_energy") or {}
            return sum(counter.get(k,0.) for k in ('origin_kwh','measured_kwh','estimated_kwh','recovered_kwh')) if counter else default
        v=number(self.raw(key,attribute))
        return default if v is None else v
    def fresh(self,entity,seconds):
        state=self.get_state(entity,attribute="all")
        if not state or state.get("state") in ("unavailable","unknown",None):
            return False
        stamp=state.get("last_reported") or state.get("last_updated")
        try:
            return -5<=time.time()-datetime.fromisoformat(stamp.replace("Z","+00:00")).timestamp() <= seconds
        except (AttributeError,ValueError,TypeError):
            return False
    def learning_input_reasons(self,room,source,probe_ok,outside,outside_source,outside_fresh):
        # Outdoor temperature is slow-moving, unlike the electrical inputs.
        # The 90-minute allowance is confined to adaptive thermal evidence.
        # Weather fallback, control, energy and operational forecast gates are unchanged.
        reasons=[]
        if room is None or source!='Вітальня' or getattr(self,'temperature_quality',{}).get('primary_status','normal')!='normal':
            reasons.append('room_unqualified')
        if not probe_ok:reasons.append('return_unqualified')
        if outside is None:reasons.append('outside_unavailable')
        elif not outside_fresh and not (outside_source=='outside' and self.cfg.get('outside')
                and self.fresh(self.cfg['outside'],5400)):
            reasons.append('outside_stale')
        return tuple(reasons)

    def learning_environment(self,now,primary,thermostat):
        # Use existing cached HA states; never poll from a forecast worker.
        def reported(key):
            record=self.raw(key,attribute='all') or {}
            if not isinstance(record,dict):return None
            try:return datetime.fromisoformat((record.get('last_reported') or record.get('last_updated')).replace('Z','+00:00')).timestamp()
            except (AttributeError,ValueError,TypeError):return None
        temperatures=getattr(self,'temperature_quality',{})
        # The configured aggregate is the room temperature authority. Its
        # constituent sensors must not serve as independent corroboration.
        if self.cfg.get('original_room'):
            checked={'status':'unconfirmed'}
        else:
            checked=room_source_check(self.memory.get('room_source_check'),now.timestamp(),[
                (primary,temperatures.get('primary_reported_at',reported('room'))),
                (self.val('fireplace'),reported('fireplace')),
                (thermostat,temperatures.get('thermostat_reported_at',reported('thermostat')))])
        self.memory['room_source_check']=checked
        config=getattr(getattr(self,'hass',None),'config',None)
        latitude,longitude=getattr(config,'latitude',None),getattr(config,'longitude',None)
        key=(now.date(),latitude,longitude)
        if getattr(self,'solar_geometry_key',None)!=key:
            self.solar_geometry=solar_context(latitude,longitude,now)
            self.solar_geometry_key=key
        return getattr(self,'solar_geometry',{}),checked
    def heartbeat_fresh(self,entities,seconds):
        return any(self.fresh(entity,seconds) for entity in entities)
    def save(self):
        if self.memory.get('state_load_error') or getattr(self,'settings_transaction',False):
            return
        self.memory["model"]=self.model
        self.memory["weather"]=self.weather
        temp=self.statefile.with_suffix(".tmp")
        staging=Path(getattr(self,"cfg",{}).get("atomic_staging_dir") or temp.parent)
        if staging.is_dir():
            temp=staging/temp.name
        temp.write_text(json.dumps(self.memory,ensure_ascii=False,allow_nan=False))
        os.replace(temp,self.statefile)
        self.last_saved_at=time.time()
    def publish(self,entity,state,**attributes):
        state=str(state) if state is not None else 'unavailable'
        # Text-only report sync must preserve its existing attribute snapshot.
        if entity=='sensor.heating_ai_summary':
            self.set_state(entity,state=state,attributes=attributes,replace=True)
            self.cache_published_state(entity,state,attributes);return
        try:
            digest=hashlib.sha256(json.dumps([state,attributes],sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()[:20]
            existing=self.get_state(entity,attribute='all',copy=False) or {}
            if not isinstance(existing,dict):existing={}
            if existing.get('state')==state and (existing.get('attributes') or {}).get('data_digest')==digest:return
            attributes['data_digest']=digest
        except (TypeError,ValueError):pass
        self.set_state(entity,state=state,attributes=attributes,replace=True)
        self.cache_published_state(entity,state,attributes)
    def publish_power_measurement(self,state,**attributes):
        """Publish power telemetry at most once per minute unless its meaning changes."""
        now=time.time()
        stable_keys=('confirmation_pending','power_source','primary_failed','requested_heating',
                     'inferred_demand','power_quality','stale_sources','power_fault',
                     'measurement_basis','power_without_request')
        stable_state=state
        if isinstance(state,(int,float)) and not isinstance(state,bool):
            stable_state=round(float(state)/100)*100
        signature=[stable_state,{key:deepcopy(attributes.get(key)) for key in stable_keys}]
        previous=getattr(self,'_power_publication',None)
        if previous and previous.get('signature')==signature and now-previous.get('at',0)<60:
            return False
        attributes['timestamp']=self.now().isoformat()
        self.publish('sensor.heating_power_confirmed',state,**attributes)
        self._power_publication=dict(signature=signature,at=now)
        return True
    def journal(self,reason,kind="decision"):
        records=self.memory.setdefault("journal",[])
        if records and records[-1]["reason"]==reason and records[-1]["kind"]==kind:
            return
        records.append({"time":self.now().isoformat(),"kind":kind,"reason":reason})
        del records[:-30]
        self.save()
    def notify_once(self,reason):
        if self.memory.get("notification")!=reason:
            self.call_service("persistent_notification/create",title="Клімат — перевірка",
                              message=reason,notification_id="heating_control_fault")
            self.memory["notification"]=reason
            self.save()
    def settings_changed(self,entity,attribute,old,new,kwargs=None,**extra):
        self.next_compute=0
        if old!=new:
            self.decision_event('settings_change',reason='Змінено параметр '+entity,force=True)
    def outages_changed(self,entity,attribute,old,new,kwargs=None,**extra):
        if outage_signature(self.read_outage_schedule())!=getattr(self,'outage_signature',None):
            self.next_compute=0
    def restore_system_settings(self):
        equipment=self.memory.get('equipment_settings') or {}
        if isinstance(equipment,dict):
            for key,value in sorted(equipment.items(),key=lambda pair:pair[0]=='power_accounting_method'):
                if key not in ('boiler_power_mode','power_measurement_policy','power_phase_topology','power_accounting_method','power_inlet_config','outage_missing_policy'):continue
                try:
                    clean,_=validate_system_settings({key:value},self.cfg,self.model);self.cfg.update(clean)
                except (ValueError,TypeError):self.log('Invalid saved equipment field: %s',key,level='WARNING')
        overrides=self.memory.get('system_settings') or {}
        if overrides:
            try:
                if isinstance(overrides,dict):
                    overrides={k:v for k,v in overrides.items() if k not in _RETIRED_VENTILATION_SETTINGS}
                config,_=validate_system_settings(overrides,self.cfg,self.model)
                self.cfg.update(config)
            except (ValueError,TypeError):
                self.log('Saved system settings are invalid; local configuration retained',level='WARNING')
    def publish_system_settings(self):
        self.publish('sensor.heating_system_settings','Налаштування системи',
                     friendly_name='Клімат — системні налаштування',schema_version=1,
                     values={f['key']:(wire_values(f.get('value')) if f['key']=='power_inlet_config' else '0' if f.get('value')==0 else f.get('value')) for f in system_fields(self.cfg,self.model)},
                     revision=self.memory.get('system_settings_revision',0),
                     persisted_revision=self.memory.get('system_settings_persisted_revision',self.memory.get('system_settings_revision',0)),
                     **getattr(self,'system_settings_result',self.memory.get('system_settings_receipt',{})))
    def system_settings_changed(self,event,data,kwargs=None,**extra):
        request=data.get('request_id') if isinstance(data,dict) else None
        success=False;error=None;before=None
        try:
            if not isinstance(request,str) or not 1<=len(request)<=128:
                raise ValueError('Некоректний ідентифікатор запиту')
            if self.update_in_progress():
                raise ValueError('Триває оновлення HACS; повторіть після завершення')
            if self.memory.get('state_load_error'):
                raise ValueError('Файл стану не прочитано; збереження заблоковане до відновлення')
            if data.get('revision')!=self.memory.get('system_settings_revision',0):
                raise ValueError('Налаштування вже змінилися; оновіть панель')
            config,model=validate_system_settings(data.get('values'),self.cfg,self.model)
            if getattr(self,'runtime_ready',False):
                entities=[]
                for phase in (config.get('power_phase_topology') or {}).get('phases',[]):
                    entities.append(phase['input']);entities.extend(load['entity'] for load in phase['loads'])
                entities.extend(inlet_entities(config.get('power_inlet_config') or {}))
                if any(self.get_state(entity,attribute='all') is None for entity in entities):raise ValueError('Сутність не існує в Home Assistant')
            before=deepcopy((self.cfg,self.model,self.memory,self.next_compute))
            volatile=('stage_totals','inlet_accounting_started','inlet_stage_candidate','inlet_power_window')
            previous_runtime={k:deepcopy(getattr(self,k)) for k in volatile if hasattr(self,k)}
            estimator=deepcopy(self.power_estimator.__dict__) if hasattr(self,'power_estimator') else None
            self.settings_transaction=True
            if model and not self.consider({**self.model,**model},'Налаштування користувача',apply=True):
                raise ValueError(self.memory.get('last_result','Модель не пройшла перевірку'))
            equipment={k:v for k,v in config.items() if k in ('boiler_power_mode','power_measurement_policy','power_phase_topology','power_accounting_method','power_inlet_config','outage_missing_policy')}
            for k in equipment:config.pop(k,None)
            changed={k:v for k,v in equipment.items() if self.cfg.get(k)!=v}
            if changed:
                self.decision_event('equipment_change',reason='Змінено опис фізичного обладнання',force=True,
                    snapshot=dict(previous={k:self.cfg.get(k) for k in changed},values=changed,pending_hourly=self.memory.get('predictions',[])))
                self.memory['predictions']=[]
                self.stage_totals={}
                history=self.memory.setdefault('equipment_history',[])
                history.append(dict(at=self.now().isoformat(),previous={k:self.cfg.get(k,'unconfirmed') for k in changed},values=changed))
                del history[:-32]
                self.memory['equipment_version']=self.memory.get('equipment_version',0)+1
                self.memory['equipment_settings']={**(self.memory.get('equipment_settings') or {}),**equipment}
                for k in equipment:config.pop(k,None)
                self.cfg.update(equipment)
                if 'boiler_power_mode' in changed:
                    self.memory['planned_heat_segments']=[];self.memory['demand']=False
                    self.memory.pop('power_recommendation',None)
                if any(k in changed for k in ('boiler_power_mode','power_accounting_method','power_inlet_config')):
                    self.inlet_accounting_started=False
                    self.inlet_stage_candidate=None;self.inlet_power_window=[]
                if hasattr(self,'power_estimator'):
                    self.power_estimator.window=10. if self.cfg.get('power_measurement_policy')=='audited' else 20.
                    self.power_estimator.threshold=500. if self.cfg.get('power_measurement_policy')=='audited' else 2000.
                    self.power_estimator.update(time.time(),None)
                self.memory.pop('plan_reference',None)
                self.run_diagnostic('equipment_calibration',self.refresh_equipment_models)
            self.cfg.update(config)
            self.memory['system_settings']={**self.memory.get('system_settings',{}),**config}
            self.memory['system_settings_revision']=self.memory.get('system_settings_revision',0)+1
            previous_persisted=self.memory.get('system_settings_persisted_revision',data['revision'])
            previous_receipt=self.memory.get('system_settings_receipt')
            self.memory['system_settings_persisted_revision']=self.memory['system_settings_revision']
            self.memory['system_settings_receipt']=dict(last_request_id=request,last_success=True,
                model_pending=bool(self.memory.get('pending_model')))
            self.settings_transaction=False
            try:self.save()
            except OSError:
                self.memory['system_settings_persisted_revision']=previous_persisted
                if previous_receipt is None:self.memory.pop('system_settings_receipt',None)
                else:self.memory['system_settings_receipt']=previous_receipt
                raise
            self.next_compute=0;self.room_limits_at=0;success=True
        except Exception as exc:
            if before is not None:
                self.cfg,self.model,self.memory,self.next_compute=before
                for key in volatile:
                    if key in previous_runtime:setattr(self,key,previous_runtime[key])
                    elif hasattr(self,key):delattr(self,key)
                if estimator is not None:self.power_estimator.__dict__.update(estimator)
            if not isinstance(exc,(ValueError,TypeError,OSError)):raise
            error=str(exc)
        finally:self.settings_transaction=False
        self.system_settings_result=dict(last_request_id=request if isinstance(request,str) else None,
                                         last_success=success,last_error=error,model_pending=bool(self.memory.get('pending_model')))
        self.publish_system_settings()
        if success:self.run_diagnostic('equipment_publish',self.publish_equipment)
    def migrate_equipment_state(self):
        if self.memory.get('equipment_schema') or self.memory.get('state_load_error'):return
        import hashlib
        backup=self.directory/'deployment_backups'/'equipment-v1'
        backup.mkdir(parents=True,exist_ok=True)
        manifest=backup/'manifest.json'
        if manifest.exists():
            try:prior=json.loads(manifest.read_text())
            except (ValueError,OSError) as exc:raise OSError('Equipment backup manifest unreadable') from exc
            for name,digest in prior.items():
                if name not in ('state.json','telemetry.jsonl','configuration.json') or hashlib.sha256((backup/name).read_bytes()).hexdigest()!=digest:
                    raise OSError('Equipment migration backup mismatch')
        hashes={}
        for source in (self.statefile,self.telemetry):
            if source.exists():
                target=backup/source.name
                if not target.exists():
                    shutil.copy2(source,target)
                    if hashlib.sha256(source.read_bytes()).digest()!=hashlib.sha256(target.read_bytes()).digest():raise OSError('Equipment migration backup mismatch')
                hashes[source.name]=hashlib.sha256(target.read_bytes()).hexdigest()
        configuration=backup/'configuration.json'
        if not configuration.exists():
            configuration.write_text(json.dumps(dict(settings=system_values(self.cfg),
                sources={k:self.cfg.get(k) for k in ('power_balance','power_balance_sources','power_fault','power_phase_topology')}),sort_keys=True))
        hashes[configuration.name]=hashlib.sha256(configuration.read_bytes()).hexdigest()
        manifest.write_text(json.dumps(hashes,sort_keys=True))
        self.memory['equipment_schema']=1

    def refresh_equipment_models(self):
        equipment=self.memory.get('equipment_version',0)
        kws=self.cfg.get('power_accounting_method')=='kws'
        now=self.now()
        calibrations=learn_power_modes(self.samples,self.model,auto_equipment=equipment if kws else None,tz=now.tzinfo)
        candidate=calibrations['candidates'].get('auto')
        if kws and self.cfg.get('boiler_power_mode')=='auto' and candidate:
            frozen=self.memory.get('kws_auto_candidate') or {}
            if (frozen.get('equipment_version')==equipment and frozen.get('electrical_validated')
                    and now.timestamp()-frozen['training_until']<14*86400):
                # Keep the fit and its cutoff while future thermal evidence arrives.
                calibrations['candidates']['auto']={**frozen,**{
                    k:candidate[k] for k in ('observed_minutes','observed_intervals','rejection_counts')}}
            elif (candidate.get('electrical_validated') and candidate['last_sample_at']>
                  (self.memory.get('kws_auto_candidate_after') or {}).get(str(equipment),0.)):
                self.memory['kws_auto_candidate']=candidate
        self.memory['power_calibrations']=retain_kws_profile(calibrations,
            self.memory.get('kws_forecast_profile'),self.model,equipment)

    def read_power_snapshot(self,entities):
        template="""{% set ns=namespace(rows={}) %}{% for id in entities %}{% set s=states[id] %}{% if s is not none %}{% set ns.rows=dict(ns.rows,**{id:dict(value=s.state,at=as_timestamp(s.last_reported if s.last_reported is defined else s.last_updated,none),unit=s.attributes.get('unit_of_measurement'),temperature=s.attributes.get('current_temperature'),target=s.attributes.get('temperature'),kind='active')}) %}{% endif %}{% endfor %}{{ ns.rows|tojson }}"""
        result=self.render_template(template,variables=dict(entities=entities))
        if isinstance(result,str):result=json.loads(result)
        if not isinstance(result,dict) or any(not isinstance(row,dict) for row in result.values()):
            raise ValueError('Invalid live power snapshot')
        return result

    def live_source_snapshot(self,stamp):
        entities=list(self.cfg.get('power_balance_sources') or [])
        if self.cfg.get('power_accounting_method')=='inlet':entities=inlet_entities(self.cfg.get('power_inlet_config') or {})
        topology={} if self.cfg.get('power_accounting_method')=='inlet' else self.cfg.get('power_phase_topology') or {}
        phases=topology.get('phases') if isinstance(topology,dict) else None
        for phase in phases if isinstance(phases,list) else []:
            if not isinstance(phase,dict):continue
            entities.append(phase.get('input'))
            loads=phase.get('loads')
            if isinstance(loads,list):entities.extend(x.get('entity') for x in loads if isinstance(x,dict))
        wanted=sorted(set(entities+[self.cfg.get(k) for k in (('room','thermostat') if self.cfg.get('power_accounting_method')=='inlet' else ('power_balance','room','thermostat'))])-{None})
        # One HA batch also covers unchanged temperature reports missed by AD.
        if stamp-getattr(self,'power_snapshot_at',0)>=10 or wanted!=getattr(self,'power_snapshot_entities',None):
            self.power_snapshot=self.run_diagnostic('power_snapshot',self.read_power_snapshot,wanted,default={})
            self.power_snapshot_at=time.time();self.power_snapshot_entities=wanted
        return self.power_snapshot

    def assess_power_sources(self,stamp,primary,grid_off):
        live_snapshot=getattr(self,'runtime_ready',False) and callable(getattr(self,'render_template',None))
        if live_snapshot:
            readings=self.live_source_snapshot(stamp)
            stamp=max(stamp,self.power_snapshot_at)
            balance=readings.get(self.cfg.get('power_balance')) or {}
            primary=number(balance.get('value'))
            if balance.get('unit')=='kW' and primary is not None:primary*=1000
            if balance.get('unit') not in ('W','kW'):primary=None
        else:
            readings={}
            entities=list(self.cfg.get('power_balance_sources') or [])
            topology=self.cfg.get('power_phase_topology') or {}
            phases=topology.get('phases') if isinstance(topology,dict) else None
            for phase in phases if isinstance(phases,list) else []:
                if not isinstance(phase,dict):continue
                entities.append(phase.get('input'))
                loads=phase.get('loads')
                if isinstance(loads,list):entities.extend(x.get('entity') for x in loads if isinstance(x,dict))
            for entity in set(entities)-{None}:
                record=self.get_state(entity,attribute='all')
                record=record if isinstance(record,dict) else {}
                attrs=record.get('attributes') or {}
                when=record.get('last_reported') or record.get('last_updated')
                try:at=datetime.fromisoformat(when.replace('Z','+00:00')).timestamp()
                except (AttributeError,ValueError,TypeError):at=None
                readings[entity]=dict(value=record.get('state'),at=at,unit=attrs.get('unit_of_measurement'),kind='active')
        dependencies=list(self.cfg.get('power_balance_sources') or [])
        if live_snapshot:dependencies.append(self.cfg.get('power_balance'))
        aligned=aligned_power(readings,dependencies,stamp)
        a=dict(aligned,watts=primary if aligned['valid'] else None,quality='measured' if aligned['valid'] else 'unknown')
        a['raw_watts']=primary
        if primary is None or primary < -500 or primary>10500:a.update(valid=False,watts=None,reason='invalid_balance_range')
        if self.cfg.get('power_fault') and self.get_state(self.cfg['power_fault'])!='off':a.update(valid=False,watts=None,reason='meter_fault')
        if not a['valid']:a['quality']='unknown'
        if grid_off:a=dict(a,valid=True,watts=0.,quality='estimated',meter_valid=a['valid'],reason='confirmed_grid_only_supply_off')
        b=phase_residual(self.cfg.get('power_phase_topology') or {},readings,stamp);final=combine_power(a,b)
        if (final['quality']=='unknown' and not grid_off and self.cfg.get('power_partial_reserve')=='enabled'):
            final['control_reserve']=partial_balance_bounds(list(self.cfg.get('power_balance_sources') or []),readings,stamp)
        return dict(a={k:v for k,v in a.items() if k!='values'},b=b,**final,at=stamp)

    def observe_power_quality(self,stamp,primary,power,grid_off):
        assessment=self.assess_power_sources(stamp,primary,grid_off)
        final=assessment
        ledger=self.memory.setdefault('power_observation_ledger',dict(started_at=stamp))
        integrate_observation(ledger,stamp,final['watts'],final['quality'],restart=not getattr(self,'power_observation_started',False))
        self.power_observation_started=True
        old=getattr(self,'stage_observation',None)
        raw=final['watts'];band='unknown'
        if final['quality']=='measured' and raw is not None:
            if abs(raw)<500:band='off'
            else:
                nearest=min((3,6,9),key=lambda k:abs(raw-k*1000))
                if abs(raw-nearest*1000)<=max(500,nearest*200):band=str(nearest)
        since=old['since'] if old and old['band']==band else stamp
        if old and 0<stamp-old['at']<=45:
            key=old['band'] if old['at']-old['since']>=10 else 'unknown'
            totals=getattr(self,'stage_totals',{});totals[key]=totals.get(key,0.)+stamp-old['at'];self.stage_totals=totals
        self.stage_observation=dict(at=stamp,band=band,since=since)
        mode=self.cfg.get('boiler_power_mode','unconfirmed')
        contradiction=(mode.startswith('fixed_') and final['quality']=='measured' and raw is not None and raw>float(mode[-1])*1250)
        if contradiction:self.memory.setdefault('mode_contradiction_since',stamp)
        else:self.memory.pop('mode_contradiction_since',None)
        self.memory['mode_contradiction']=contradiction and stamp-self.memory.get('mode_contradiction_since',stamp)>=600
        journal=getattr(self,'decision_journal',None)
        if journal and stamp-getattr(self,'power_minute_at',stamp-60)>=60:
            journal.append(dict(event='power_minute',action=self.memory.get('last_command'),reason='power_quality_observation',
                physical_mode=mode,equipment_version=self.memory.get('equipment_version',0),
                power=assessment,energy=dict(ledger),instantaneous_stage_seconds=getattr(self,'stage_totals',{})),stamp=stamp)
            self.power_minute_at=stamp
        self.power_observation=dict(assessment,controller_power_w=power,controller_source=getattr(self,'power_source','unknown'),
            policy=self.cfg.get('power_measurement_policy','legacy'))

    def update_power_recommendation(self,now,room,floor,outside,fire,weather,settings,signature):
        if self.cfg.get('boiler_power_mode','unconfirmed')=='unconfirmed':
            self.memory['power_recommendation']=dict(status='insufficient_data',reason='Підтвердьте фізичний режим котла',mode=None)
            return
        old=self.memory.get('power_recommendation') or {}
        stamp=now.timestamp()
        # Cache unchanged advice for fifteen minutes; relevant forecast inputs
        # invalidate it, but a refresh timestamp alone does not.
        schedule_key=signature[:2]+signature[3:] if isinstance(signature,(tuple,list)) and len(signature)==5 else signature
        comfort={k:settings.get(k) for k in ('target','lower','upper','night_target','night_lower','night_upper','start','end','sleep_start','sleep_end','strategy','morning_min_minutes','budget_multiplier')}
        weather_key=(getattr(self,'weather',None) or weather) if weather else []
        context=(schedule_key,comfort,weather_key,self.model.get('version'))
        key=[hashlib.sha256(repr(context).encode()).hexdigest(),settings.get('equipment_version'),round(room*2),round(floor),round(outside),round(fire/5)]
        if stamp-old.get('computed_at',0)<900 and old.get('input_key')==key:return
        args=(now,room,floor,outside,fire,self.model,weather,settings,self.memory.get('power_calibrations'))
        if getattr(self,'runtime_ready',False):
            job=self.poll_calculation('power_advice',key,recommend_power,*args)
            if job is None:return
            result=job['result']
        else:result=recommend_power(*args)
        if old.get('mode') and result.get('mode') and result['mode']<old['mode'] and stamp-old.get('changed_at',0)<900:return
        result.update(computed_at=stamp,input_key=key,changed_at=stamp if result.get('mode')!=old.get('mode') else old.get('changed_at',stamp))
        self.memory['power_recommendation']=result

    def plan_input_key(self,settings,signature):
        schedule_key=signature[:2]+signature[3:] if isinstance(signature,(tuple,list)) and len(signature)==5 else signature
        budget=settings.get('cycle_energy_budget') or {}
        budget_policy=tuple(budget.get(k) for k in ('start','end','initial_kwh'))
        policy=planning_policy(settings)
        # Meter progress affects the next cost calculation. It does not revoke
        # a safe session or invalidate every in-flight job while heat is active.
        policy.pop('budget_multiplier')
        return (dict(self.model),policy,schedule_key,self.raw('mode'),self.raw('armed'),
                bool(self.cfg.get('allow_actuation')),self.planning_grid_state,
                getattr(self,'_supply_recovered_at',None),budget_policy,settings.get('monthly_budget'),
                self.cfg.get('return_limit'))

    def invalidate_plan_execution(self):
        self.memory['planned_heat_segments']=[]
        self.memory.pop('planned_adaptive_night',None)
        self.memory.pop('planned_day_insurance',None)
        if getattr(self,'decision_context',None):
            self.decision_context.update(forecast=None,planned_demand=False,
                                         adaptive_night_opportunity=False,adaptive_night_offer=None)

    def background_plan(self,now,room,floor,outside,fire,weather,settings,signature):
        key=(getattr(self,'_plan_revision',0),self.plan_input_key(settings,signature))
        args=(now,room,floor,outside,fire,self.model,weather,settings)
        previous=self.memory.get('plan_reference')
        rejection=getattr(self,'calculation_rejections',{}).get('plan')
        if getattr(self,'_planning_result',None)=='no_feasible_plan' or (rejection or {}).get('reason')=='replay_rejected':
            previous=None
        try:
            job=self.poll_calculation('plan',key,background_plan_worker,*args,power_kw=3.,previous=previous)
        except Exception as exc:
            current=getattr(self,'calculation_rejections',{}).get('plan')
            if current is rejection or (current or {}).get('reason')!='worker_error':
                self.calculation_rejection('plan','worker_error',error_type=type(exc).__name__)
            failure=self.calculation_rejections['plan']
            self._planning_error=failure
            self.log('Heating plan calculation failed: %s',failure,level='WARNING')
            self.invalidate_plan_execution()
            self.next_compute=time.time()+300
            return None
        if job is None:return None
        worker=job['result'];issued=job['args'];stamp=now.timestamp()
        status=worker.get('status') if isinstance(worker,dict) else None
        if (status not in ('ready','replay_rejected','no_feasible_plan') or
                not isinstance(worker.get('forecast'),dict) or
                not isinstance(worker['forecast'].get('curve'),list) or
                status=='ready' and not isinstance(worker.get('reference'),dict)):
            self.calculation_rejection('plan','invalid_inputs' if status=='invalid_inputs' else 'worker_error',job_id=job['id'],stage='result_contract')
            self._planning_error=self.calculation_rejections['plan']
            self.invalidate_plan_execution()
            self.next_compute=time.time()+300
            return None
        fresh=worker['forecast']
        # The replay starts at the submitted measurements even when the
        # optimisation reference still belongs to an earlier calculation.
        validation=dict(at=issued[0].timestamp(),room=issued[1],floor=issued[2],
                        curve=fresh.get('_calculation_curve',fresh['curve']))
        small=(abs(room-expected_thermal(validation,stamp,'temperature','room'))<.25 and
               abs(floor-expected_thermal(validation,stamp,'return','floor'))<1. and
               abs(outside-issued[3])<1. and abs(fire-issued[4])<1. and
               abs(settings.get('fire_upper_delta',fire)-issued[7].get('fire_upper_delta',issued[4]))<1.)
        changed_weather=(bool(weather)!=bool(issued[6]) or any(abs(row['temperature']-
            outdoor_at(issued[6],datetime.fromtimestamp(row['ts'],now.tzinfo),issued[3]))>=1.
            for row in weather if row['ts']>=stamp))
        changed_gain=any(abs(gain_at(now+timedelta(hours=h),weather,settings)-
            gain_at(now+timedelta(hours=h),issued[6],issued[7]))>=.1 for h in (0,3,12,18))
        if not small or changed_weather or changed_gain:
            self.calculation_rejection('plan','changed_inputs',job_id=job['id'])
            self.poll_calculation('plan',key,background_plan_worker,*args,power_kw=3.,previous=previous)
            return None
        if status=='replay_rejected':
            self.calculation_rejection('plan','replay_rejected',job_id=job['id'])
            self._planning_error=self.calculation_rejections['plan']
            self.invalidate_plan_execution()
            self.next_compute=time.time()+300
            return None
        fresh.update(calculation_started_at=job['at'],calculation_seconds=job['seconds'])
        if status=='ready':
            fresh['stability_reason']='План розраховано у фоні та перевірено за поточними вимірами'
        self.calculation_rejection('plan')
        self._planning_error=None
        return fresh,worker['reference']

    def publish_equipment(self):
        # AppDaemon's nested attribute transport drops numeric zero/false.
        # Keep canonical counters numeric; stringify only these wire values.
        def wire(value):
            if isinstance(value,dict):return {k:wire(v) for k,v in value.items()}
            if isinstance(value,list):return [wire(v) for v in value]
            if value is False:return 'false'
            return '0' if isinstance(value,(int,float)) and value==0 else value
        mode=self.cfg.get('boiler_power_mode','unconfirmed')
        calibrations=self.memory.get('power_calibrations') or {}
        profile=power_profile(mode,calibrations,self.memory.get('modulation_profile'),self.memory.get('equipment_version',0),
            kws=self.cfg.get('power_accounting_method')=='kws')
        observed=(calibrations.get('candidates') or {}).get(mode) or {}
        self.publish('sensor.heating_power_model',self.cfg.get('boiler_power_mode','unconfirmed'),
            **wire(dict(friendly_name='Котел — фізичний режим і прогноз',equipment_version=self.memory.get('equipment_version',0),
            history=[dict(at=h['at'],changed=list(h['values'])) for h in (self.memory.get('equipment_history') or [])[-3:]],
            profile={k:v for k,v in profile.items() if k not in ('bands','stage_minutes')},
            bands=[{k:b.get(k) for k in ('return_min','return_max','power_kw','minutes')} for b in profile.get('bands',[])[:16]],
            measured_calibration=dict(intervals=observed.get('intervals'),minutes=observed.get('minutes'),
                electrical_validated=observed.get('electrical_validated'),
                thermal_validation_status=('passed' if profile.get('power_source')=='kws_phases' and profile.get('validated')
                    else observed.get('thermal_validation_status')),
                forecast_calibration=(self.memory.get('online_learning') or {}).get('power_learning'),
                holdout_mae_kw=observed.get('holdout_mae_kw'),baseline_mae_kw=observed.get('baseline_mae_kw'),
                holdout_energy_mae_kwh=observed.get('holdout_energy_mae_kwh'),
                last_sample_at=observed.get('last_sample_at'),status=observed.get('status'),
                observed_minutes=observed.get('observed_minutes'),observed_intervals=observed.get('observed_intervals'),
                rejection_counts=observed.get('rejection_counts'),holdout_minutes=observed.get('holdout_minutes'),
                bands=[{k:b.get(k) for k in ('return_min','return_max','measured_kw','minutes','stage_minutes')}
                       for b in observed.get('bands',[])[:16]])
                if observed.get('power_source')=='kws_phases' else None,
            mode_contradiction=self.memory.get('mode_contradiction',False),
            recommendation=self.memory.get('power_recommendation'),power_observation=getattr(self,'power_observation',{}),
            energy=self.memory.get('kws_energy') if self.cfg.get('power_accounting_method')=='kws' else self.memory.get('inlet_energy') if self.cfg.get('power_accounting_method')=='inlet' else self.memory.get('power_observation_ledger'),
            accuracy='Перевіряється' if profile.get('assumed',True) else 'Перевірено на відкладених сеансах')))

    def ai_report_changed(self,entity,attribute,old,new,kwargs=None,**extra):
        if old!=new:
            self.publish_ai_summary()
    def publish_ai_summary(self,refresh=False):
        with self.ai_summary_lock:
            attributes=self.ai_summary_attributes
            if attributes is None and not refresh:
                state=self.get_state("sensor.heating_ai_summary",attribute="all") or {}
                attributes=dict(state.get("attributes",{}))
            if refresh or not attributes or not {"model","usable_samples","last_24h","last_result"}<=attributes.keys():
                current=dict(friendly_name="Клімат — добовий аналіз",model=dict(self.model),
                             usable_samples=len(transitions(self.samples)),last_24h=self.summary(),
                             last_result=self.memory.get("last_result"))
                attributes=current if refresh else {**current,**(attributes or {})}
            self.ai_summary_attributes=attributes
            # Read the current helper inside the same lock: a delayed callback must
            # not overwrite a newer report or cycle attributes with an old event.
            report=self.raw("ai_report")
            cycles=(self.memory.get("cycle_energy") or {}).values()
            completed=max((e for e in cycles if e.get("quality_report")),key=lambda e:e["end"],default=None)
            if completed:
                at=datetime.fromtimestamp(completed["end"],self.now().tzinfo)
                source=self.raw("ai_report",attribute="all") or {}
                if attributes.get("summary_source")=="local_cycle":
                    attributes={k:v for k,v in attributes.items() if k not in ("cycle_end","summary_source")}
                try:
                    changed=datetime.fromisoformat(source["last_changed"]).timestamp()
                except (TypeError,ValueError,KeyError):
                    changed=0
                # HA restores input_text with a fresh timestamp after restart.
                # A dated report from an earlier day must not mask a newer cycle.
                try:
                    dated=datetime.strptime((report or "")[:5]+".2000","%d.%m.%Y")
                    old_date=(dated.day,dated.month)!=(at.day,at.month) and (dated.day,dated.month)!=(self.now().day,self.now().month)
                except ValueError:
                    old_date=False
                if not report or old_date or changed<completed["end"]:
                    q=completed["quality_report"]
                    energy=number(q.get("known_energy_kwh"))
                    minutes=number(q.get("comfort_violation_minutes"))
                    coverage=number(q.get("sensor_coverage"))
                    parts=[at.strftime("%d.%m %H:%M · Нічний цикл")]
                    if energy is not None:
                        parts.append(f"{energy:.2f} кВт·год"+("" if q.get("energy_complete") else " (частково)"))
                    if minutes is not None and coverage is not None and coverage>=.99:
                        parts.append(f"Поза комфортом {minutes:.0f} хв")
                    report=" · ".join(parts) if self.now().timestamp()-completed["end"]<=36*3600 else None
                    attributes=dict(attributes,cycle_end=at.isoformat(),summary_source="local_cycle")
            self.publish("sensor.heating_ai_summary",report or "Перший аналіз очікується",**attributes)
    def grid_state(self):
        alive=self.raw("connection")=="on" and self.heartbeat_fresh(self.cfg["inverter_heartbeat"],90)
        if not alive:
            return "unknown"
        grid=self.raw("grid")
        voltage=self.val("grid_voltage")
        if grid=="off" and voltage is not None and voltage<50:
            return "off"
        if grid!="on" or voltage is None or voltage<150:
            return "unknown"
        if not self.heartbeat_fresh(self.cfg["input_heartbeat"],300):
            return "unknown"
        if self.cfg.get('power_measurement_policy')=='audited' or self.cfg.get('power_accounting_method') in ('inlet','kws'):
            # Local load meters describe the power balance, not input phase presence.
            voltages=self.cfg.get('input_voltages') or []
            if len(voltages)!=3:return 'unknown'
            for entity in voltages:
                voltage=number(self.get_state(entity))
                if voltage is None or voltage<150 or not self.fresh(entity,300):return 'unknown'
            return 'on'
        for voltage_id,heartbeats in zip(self.cfg["input_voltages"],self.cfg["phase_heartbeats"]):
            v=number(self.get_state(voltage_id))
            if v is None or v<150 or not self.heartbeat_fresh(heartbeats,300):
                return "unknown"
        return "on"
    def source_temperature(self):
        stamp=time.time()
        live=((self.cfg.get('power_measurement_policy')=='audited' or self.cfg.get('power_accounting_method') in ('inlet','kws')) and getattr(self,'runtime_ready',False) and
              callable(getattr(self,'render_template',None)))
        readings=self.live_source_snapshot(stamp) if live else {}
        if stamp-getattr(self,'room_limits_at',0)>3600 or not hasattr(self,'room_limits'):
            cohort=self.cfg.get('observation_cohort')
            room_samples=getattr(self,'samples',[])
            if self.cfg.get('original_room'):
                room_samples=[r for r in room_samples if r.get('observation_cohort')==cohort]
            self.room_limits=room_reporting_limits(room_samples,self.cfg.get('room_max_age',14400));self.room_limits_at=stamp
        def age(entity):
            if live:
                reported=number((readings.get(entity) or {}).get('at'))
                value=stamp-reported if reported is not None else None
                return max(0.,value) if value is not None and value>=-5 else None
            record=self.get_state(entity,attribute='all') or {}
            try:
                value=stamp-datetime.fromisoformat((record.get('last_reported') or record.get('last_updated')).replace('Z','+00:00')).timestamp()
                return max(0.,value) if value>=-5 else None
            except (AttributeError,ValueError,TypeError):return None
        primary=number((readings.get(self.cfg['room']) or {}).get('value')) if live else self.val("room")
        primary_age=age(self.cfg['room']);thermostat_age=age(self.cfg['thermostat'])
        plausible=primary is not None and 5<primary<40
        primary_ok=plausible and primary_age is not None and primary_age<=self.room_limits['critical_seconds']
        thermostat=number((readings.get(self.cfg['thermostat']) or {}).get('temperature')) if live else self.val("thermostat",attribute="current_temperature")
        bias=number(self.memory.get("thermostat_bias"));bias_at=number(self.memory.get('thermostat_bias_at'))
        if self.memory.get('thermostat_bias_cohort') != self.cfg.get('observation_cohort'):
            bias = bias_at = None
            self.memory.pop('thermostat_bias_at', None)
        thermostat_state=(readings.get(self.cfg['thermostat']) or {}).get('value') if live else self.raw('thermostat')
        thermostat_ok=(thermostat is not None and 5<thermostat<40 and thermostat_state not in ('unavailable','unknown',None) and
            thermostat_age is not None and thermostat_age<=self.cfg.get('thermostat_temperature_max_age',5400))
        if (primary_ok and primary_age is not None and primary_age<=self.room_limits['warning_seconds'] and
                thermostat_ok and bias is not None):
            if abs(thermostat-primary-bias)<=.3:
                self.memory['thermostat_bias_at']=stamp;bias_at=stamp
            else:
                # A fresh disagreement invalidates the old backup calibration.
                self.memory.pop('thermostat_bias_at',None);bias_at=None
        backup_ok=thermostat_ok and bias is not None and bias_at is not None and 0<=stamp-bias_at<=86400
        status=('unknown' if primary_age is None or not plausible else 'critical' if not primary_ok else
                'stale' if primary_age>self.room_limits['warning_seconds'] else 'normal')
        self.temperature_quality=dict(primary_age_seconds=primary_age,primary_status=status,primary_plausible=plausible,
            primary_reported_at=stamp-primary_age if primary_age is not None else None,
            thermostat_reported_at=stamp-thermostat_age if thermostat_age is not None else None,
            primary_usable=primary_ok,thermostat_age_seconds=thermostat_age,bias_age_seconds=stamp-bias_at if bias_at is not None else None,
            backup_usable=backup_ok,observed_at=stamp,**self.room_limits)
        if primary_ok:
            result=(primary,"Вітальня",primary,thermostat)
        elif backup_ok:result=(thermostat-bias,"Термостат · резерв",primary,thermostat)
        else:result=(None,"Немає перевіреного датчика",primary,thermostat)
        if getattr(self,'temperature_source',result[1])!=result[1]:self.next_compute=0
        self.temperature_source=result[1]
        return result
    def temperature_source_label(self, source):
        if source == "Вітальня":
            if self.cfg.get("room") == "sensor.serednia_temperatura_budinku":
                return "Середня температура будинку"
            if self.cfg.get("original_room"):
                return self.raw("room", attribute="friendly_name") or self.cfg["room"]
        return source

    def measured_sample_power(self,start,end):
        return None

    def sample(self,room,probe,outside,power,fire,source,primary,thermostat,quality,settings=None):
        stamp=time.time()
        if stamp-self.last_sample<290:
            return
        self.last_sample=stamp
        row={"ts":stamp,"room":room,"return":probe,"outside":outside,"power":power,
             "fire":fire,"quality":quality and source=="Вітальня","source":source,
             "energy":self.val("energy"),"thermostat":thermostat}
        row["measurement_version"]=3
        row['environment_version']=ENVIRONMENT_POLICY_VERSION
        row['boiler_power_mode']=self.cfg.get('boiler_power_mode','unconfirmed')
        row['boiler_mode_confirmed']=row['boiler_power_mode']!='unconfirmed'
        row['equipment_version']=self.memory.get('equipment_version',0)
        row['thermal_model_version']=self.model.get('version')
        row['thermal_model']=dict(self.model)
        row['power_observation']=getattr(self,'power_observation',{})
        row['instantaneous_stage_seconds']=getattr(self,'stage_totals',{})
        row['previous_power_band']=(getattr(self,'stage_observation',None) or {}).get('band')
        row['seconds_since_command']=max(0.,stamp-self.memory.get('command_at',stamp))
        row['voltages_v']={entity:number(self.get_state(entity)) if self.fresh(entity,300) else None for entity in self.cfg.get('input_voltages',[])}
        prior=self.samples[-1] if self.samples else None
        row['return_slope_c_per_hour']=((probe-prior['return'])*3600/(stamp-prior['ts']) if prior and probe is not None and number(prior.get('return')) is not None and stamp>prior['ts'] else None)
        self.stage_totals={}
        row['observation_cohort']=self.cfg.get('observation_cohort')
        row['floor_estimate']=(self.memory.get('floor_observer') or {}).get('estimate')
        row['daylight_weight']=daylight(self.now(),getattr(self,'solar_geometry',{}))
        row['astronomy_valid']=bool(getattr(self,'solar_geometry',{}))
        row['room_source_disagreement']=(self.memory.get('room_source_check') or {}).get('status')=='room_source_disagreement'
        row['room_sources_suspect']=(self.memory.get('room_source_check') or {}).get('status')=='pending'
        row['external_gain']=gain_at(self.now(),getattr(self,'weather',[]),{'environment':{
            'solar':self.memory.get('solar_observer') or {},'astronomy':getattr(self,'solar_geometry',{})}},upper=True)
        row['residual_gain']=residual_at(self.now(),self.memory.get('weather_residual') or {})
        row["power_source"]=getattr(self,"power_source","balance")
        row['power_quality']=getattr(self,'power_quality','unknown')
        if row['power_quality'] in ('unknown','contradictory') or getattr(self,'power_confirmation_pending',False) or estimated_power(getattr(self,'power_source','')):row['quality']=False
        if getattr(self,'temperature_quality',{}).get('primary_status','normal')!='normal':row['quality']=False
        row['room_valid']=bool(source=='Вітальня' and primary is not None and
            getattr(self,'temperature_quality',{}).get('primary_status','normal')=='normal')
        manual_session=self.memory.get('manual_energy') or {}
        manual_live=(manual_session.get('status')=='active' or
            (manual_session.get('ended_at') and
             0<=stamp-manual_session['ended_at']<=120 and
             self.memory.get('last_command')=='heat'))
        manual_planned=any(s['start']<=stamp<s['end'] for s in self.memory.get('planned_heat_segments',[]))
        row['manual_extra_active']=manual_live
        row['execution']='automatic' if not (self.cfg.get('mode') and self.raw('mode')=='Ручний нагрів') and self.memory.get('owned') and self.memory.get('last_command')=='heat' and (not manual_live or manual_planned) else 'manual_or_native' if power is not None and power>=1.5 else 'idle'
        row["power_estimated"]=getattr(self,"fallback_interval",False)
        row['heating_requested']=self.memory.get('last_command')=='heat'
        row['heat_command_at']=self.memory.get('command_at') if row['heating_requested'] else None
        row['grid']=self.grid_state()
        row['fire_valid']=self.memory.get('fire_phase')!='Датчик недоступний'
        row['fire_phase']=self.memory.get('fire_phase','Неактивний')
        row['fire_active']=bool((self.memory.get('fire_circulation') or {}).get('active',False))
        record=self.raw('room',attribute='all') if self.cfg.get('room') else None
        if isinstance(record,dict):
            reported=record.get('last_reported') or record.get('last_updated')
            row['room_timestamp_kind']='last_reported' if record.get('last_reported') else 'last_updated'
            try:row['room_reported_at']=datetime.fromisoformat(reported.replace('Z','+00:00')).timestamp()
            except (AttributeError,ValueError,TypeError):row['room_reported_at']=None
        thermostat_record=self.raw('thermostat',attribute='all') if self.cfg.get('thermostat') else None
        if isinstance(thermostat_record,dict):
            reported=thermostat_record.get('last_reported') or thermostat_record.get('last_updated')
            try:row['thermostat_reported_at']=datetime.fromisoformat(reported.replace('Z','+00:00')).timestamp()
            except (AttributeError,ValueError,TypeError):row['thermostat_reported_at']=None
        if (self.cfg.get('power_measurement_policy')=='audited' and
                0<=stamp-getattr(self,'power_snapshot_at',0)<=10):
            for key,field in (('room','room_reported_at'),('thermostat','thermostat_reported_at')):
                reading=(getattr(self,'power_snapshot',{}) or {}).get(self.cfg.get(key)) or {}
                row[field]=number(reading.get('at'))
            row['room_timestamp_kind']='ha_last_reported'
        temperature_source=getattr(self,'temperature_quality',{})
        for key,field in (('primary_reported_at','room_reported_at'),('thermostat_reported_at','thermostat_reported_at')):
            if key in temperature_source:row[field]=temperature_source[key]
        if settings:
            row['comfort_policy']={k:settings[k] for k in ('target','lower','upper','night_target','night_lower',
                'night_upper','sleep_start','sleep_end') if k in settings}
        self.fallback_interval=False
        previous=self.samples[-1] if self.samples else None
        if previous and previous.get("measurement_version")==3:
            seconds=stamp-previous["ts"]
            before=number(previous.get("energy"))
            after=number(row.get("energy"))
            if (seconds>0 and before is not None and after is not None and after>=before
                    and previous["ts"]>=self.measurement_valid_since):
                row["interval_power"]=(after-before)*3600/seconds
        if row['power_source']=='kws_phases' and previous:
            row['measured_interval_kw']=self.measured_sample_power(previous['ts'],stamp)
        auto_interval=getattr(self,'_auto_interval',None)
        if getattr(self,'_auto_external_mode',False) is True:
            # Preserve controller command provenance; this is a separate physical
            # demand identity solely for the AUTO electrical learner.
            row['auto_request_source']='external'
            row['auto_request_at']=number(getattr(self,'_auto_external_request_at',None))
        if auto_interval and row['boiler_power_mode']=='auto':
            row['auto_interval']=auto_interval
        self.samples.append(row)
        self.samples=self.samples[-4032:]
        if self.cfg.get('power_accounting_method')!='kws':
            self.memory['modulation_profile']=learn_modulation(self.samples)
        self.run_diagnostic('power_calibration',self.refresh_equipment_models)
        try:
            self.append_telemetry(row)
            self._telemetry_write_failed=False
        except (OSError,ValueError) as exc:
            if not getattr(self,"_telemetry_write_failed",False):
                self.log("Telemetry archive write failed: %s",type(exc).__name__,level="WARNING")
            self._telemetry_write_failed=True
        pairs=[r for r in self.samples[-288:] if r.get("source")=="Вітальня" and
               r.get('observation_cohort')==self.cfg.get('observation_cohort') and
               r.get('room_valid',r.get('quality')) and number(r.get("thermostat")) is not None and number(r.get("room")) is not None and
               number(r.get('thermostat_reported_at')) is not None and
               0<=r['ts']-r['thermostat_reported_at']<=self.cfg.get('thermostat_temperature_max_age',5400)]
        if len(pairs)>=12 and pairs[-1]["ts"]-pairs[0]["ts"]>=4*3600 and max(r["room"] for r in pairs)-min(r["room"] for r in pairs)>=.5:
            self.memory["thermostat_bias"]=round(statistics.median(r["thermostat"]-r["room"] for r in pairs),2)
            self.memory["thermostat_bias_cohort"] = self.cfg.get("observation_cohort")
            thermo_at=number(row.get('thermostat_reported_at'))
            if (getattr(self,'temperature_quality',{}).get('primary_status')=='normal' and
                    thermo_at is not None and 0<=stamp-thermo_at<=self.cfg.get('thermostat_temperature_max_age',5400)):
                if abs(row['thermostat']-row['room']-self.memory['thermostat_bias'])<=.3:
                    self.memory['thermostat_bias_at']=stamp
                else:self.memory.pop('thermostat_bias_at',None)
        pending=self.memory.setdefault("predictions",[])
        matured=[p for p in pending if p["ts"]<=stamp]
        if room is not None and source=="Вітальня" and quality and row['grid']=='on' and not row['power_estimated']:
            errors=self.memory.setdefault("hour_errors",[])
            for p in matured:
                energy=self.val("energy")
                matched=(energy is not None and p.get("start_energy") is not None and
                         abs(energy-p["start_energy"]-p.get("expected_energy",0))<=.5)
                if (not p.get("manual_invalid") and stamp-p["ts"]<=420
                        and p["version"]==self.model["version"] and matched):
                    errors.append(abs(p["temperature"]-room))
                    candidate=self.memory.get('pending_model')
                    if candidate and p.get('learning_attempt_id')==candidate['attempt_id']:
                        candidate.setdefault('errors',[]).append(dict(old=abs(p['temperature']-room),
                            new=abs(p['candidate_temperature']-room)))
            del errors[:-48]
        self.memory["predictions"]=[p for p in pending if p["ts"]>stamp]
        self.confirm_learning_candidate()
        if (not self.model.get('validated') and len(self.memory.get("hour_errors",[]))>=12 and self.hour_mae()<=.3
                and self.memory.get("previous_model") and len(transitions(self.samples))>=96):
            self.model["validated"]=True
            self.memory['learning_success']=dict(time=self.now().isoformat(),model_version=self.model['version'],
                hour_mae=self.hour_mae(),source='Початкова годинна перевірка')
            self.next_compute=0
        self.save()
    def fireplace(self,room):
        p=system_values(self.cfg)
        stamp=time.time()
        temperature=self.val("fireplace")
        valid=temperature is not None and room is not None and self.heartbeat_fresh(self.cfg["fireplace_heartbeat"],p['fireplace_max_age'])
        delta=max(0.,temperature-room) if valid else 0.
        recent=[r for r in self.samples if 0<stamp-r["ts"]<=p['fire_trend_seconds'] and number(r.get("fire")) is not None]
        slope=(delta-recent[0]["fire"])*3600/max(300,stamp-recent[0]["ts"]) if recent else 0.
        # Remove binary floating-point noise at boundaries; keep raw delta for the model.
        signal=round(delta,6);trend=round(slope,6)
        previous=self.memory.get("fire_phase","Неактивний")
        tracker=self.memory.get('fire_circulation',{})
        was_active=tracker.get('active',previous in ('Горить','Згасає','Інтенсивно горить'))
        last_valid=number(tracker.get('last_valid'))
        continuous=last_valid is not None and 0<=stamp-last_valid<=p['fire_continuity_seconds']
        below=number(tracker.get('below_since')) if continuous else None
        # A sensor next to the fireplace stays hot long after useful airflow fades.
        # Track the local peak and require sustained cooling before stopping.
        peak=number(tracker.get('peak_temperature')) if continuous else None
        cooling_since=number(tracker.get('cooling_since')) if continuous else None
        cooling_latched=bool(tracker.get('cooling_latched',False))
        cooling_low=number(tracker.get('cooling_low'))
        active=False
        if valid:
            if cooling_latched:
                cooling_low=min(temperature,cooling_low if cooling_low is not None else temperature)
                # Only renewed heating can re-arm a stopped, cooling fireplace.
                if signal<p['fire_stop_delta']:
                    cooling_latched=False;cooling_low=None
                elif (signal>=p['fire_start_delta'] and
                      temperature-cooling_low>=p['fire_ignite_delta'] and
                      trend>p['fire_ignite_slope']):
                    cooling_latched=False;cooling_low=None
                    peak=temperature;cooling_since=None
            if not cooling_latched:
                if not was_active and signal>=p['fire_start_delta']:
                    peak=temperature
                elif was_active:
                    peak=max(temperature,peak if peak is not None else temperature)
                sustained_cooling=(was_active and peak is not None and
                                   peak-temperature>=p['fire_start_delta'] and
                                   trend<=p['fire_fast_stop_slope'])
                if sustained_cooling:
                    cooling_since=stamp if cooling_since is None else cooling_since
                    if stamp-cooling_since>=max(900,3*p['fire_cooldown_seconds']):
                        cooling_latched=True;cooling_low=temperature
                else:
                    cooling_since=None
            if not cooling_latched:
                if signal>=p['fire_start_delta']:
                    active=True;below=None
                elif was_active and not (signal<p['fire_fast_stop_delta'] and trend<=p['fire_fast_stop_slope']):
                    if signal<p['fire_stop_delta']:
                        below=stamp if below is None else below
                        active=stamp-below<p['fire_cooldown_seconds']
                    else:
                        active=True;below=None
        if not active:
            below=None
        self.memory['fire_circulation']=dict(active=active,below_since=below,
            last_valid=stamp if valid else None,peak_temperature=peak if valid else None,
            cooling_since=cooling_since if valid else None,cooling_latched=cooling_latched if valid else False,
            cooling_low=cooling_low if valid else None)
        if not valid:
            phase="Датчик недоступний"
        elif trend<p['fire_fade_slope'] and signal>=p['fire_ignite_delta']:
            phase="Згасає"
        elif signal>=p['fire_intense_delta']:
            phase="Інтенсивно горить"
        elif signal>=p['fire_start_delta']:
            phase="Горить"
        elif signal>=p['fire_ignite_delta'] and trend>p['fire_ignite_slope']:
            phase="Розпалювання"
        elif active:
            phase="Згасає"
        else:
            phase="Неактивний"
        self.memory["fire_phase"]=phase
        remaining=max(0,int(p['fire_cooldown_seconds']-(stamp-below))) if below is not None else 0
        self.publish("sensor.heating_fireplace",phase,friendly_name="Камін — стан",
                     temperature=temperature,delta=round(delta,2),trend=round(slope,2),
                     circulation_requested=active,cooldown_remaining_seconds=remaining,
                     calibrated=False,icon="mdi:fireplace")
        self.publish("binary_sensor.heating_fireplace_active",None if not valid else "on" if active else "off",
                     friendly_name="Камін — корисне тепло",icon="mdi:fire")
        return delta,active
    def arm_changed(self,entity,attribute,old,new,kwargs=None,**extra):
        if new=="on" and old!="on":
            self.memory["once"]={"armed_at":time.time(),"saw_off":self.grid_state()=="off",
                                 "restore_at":None,"active_at":None}
        elif new=="off":
            self.memory.pop("once",None)
        self.save()
        self.next_compute=0
    def once_state(self,grid,room,target,permitted):
        once=self.memory.get("once")
        if self.raw("restore_once")!="on":
            self.memory.pop("once",None)
            return False,"Не замовлено"
        if once is None:
            once={"armed_at":time.time(),"saw_off":grid=="off","restore_at":None,"active_at":None}
            self.memory["once"]=once
        if grid=="off":
            once["saw_off"]=True
        if grid=="on" and once["saw_off"] and once["restore_at"] is None:
            once["restore_at"]=time.time()
        if grid!="on":
            self.memory.pop("grid_stable_since",None)
        else:
            self.memory.setdefault("grid_stable_since",time.time())
        stable=grid=="on" and time.time()-self.memory.get("grid_stable_since",time.time())>=60
        if once["restore_at"] is None:
            return False,"Очікуємо наступне повернення мережі"
        if not permitted:
            return False,"Мережа поверталася · запуск очікує дозволу керування"
        if not stable or room is None:
            return False,"Очікуємо стабільну мережу та справні датчики"
        if room>=target:
            self.call_service("input_boolean/turn_off",entity_id=self.cfg["restore_once"])
            self.journal("Одноразовий запит завершено: температура вже досягнута","restore")
            return False,"Ціль досягнута"
        active=once.get("active_at")
        if active and time.time()-active>self.val("session_limit",180)*60:
            self.call_service("input_boolean/turn_off",entity_id=self.cfg["restore_once"])
            self.notify_once("Одноразовий сеанс завершено за лімітом часу")
            return False,"Завершено за лімітом"
        return True,"Одноразовий нагрів після повернення мережі"
    def balance_changed(self,entity,attribute,old,new,kwargs=None,**extra):
        if self.cfg.get('power_accounting_method') in ('inlet','kws'):return
        if time.time()-getattr(self,'power_update_at',0)<5:return
        self.update_heating_power()
    def update_inlet_power(self):
        stamp=time.time();self.power_update_at=stamp
        self.control_power_prior=None;self.control_power_bounds={}
        config=self.cfg.get('power_inlet_config') or {}
        readings=self.live_source_snapshot(stamp)
        stamp=max(stamp,self.power_snapshot_at)
        therm=readings.get(self.cfg.get('thermostat')) or {}
        at=number(therm.get('at'))
        thermostat=therm.get('value') if at is not None and 0<=stamp-at<=self.cfg.get('thermostat_temperature_max_age',5400) else None
        requested=(self.memory.get('last_command')=='heat' and self.memory.get('owned',False) and
            not self.memory.get('temporary_fallback') and self.raw('mode')=='Автоматичне керування' and self.raw('armed')=='on')
        profile=power_profile(self.cfg.get('boiler_power_mode','unconfirmed'),self.memory.get('power_calibrations'),
            self.memory.get('modulation_profile'),self.memory.get('equipment_version',0))
        probe=self.val('return')
        expected=modulation_power(probe,profile) if probe is not None else None
        window=getattr(self,'inlet_power_window',[])
        continuous=(len(window)>=20 and window[-1]['at']-window[0]['at']>=285 and
            stamp-window[-1]['at']<=45 and all(0<b['at']-a['at']<=45 for a,b in zip(window,window[1:])))
        stable_probe=probe is not None and all(number(row.get('probe')) is not None and abs(row['probe']-probe)<=2 for row in window)
        average=sum(row['watts'] for row in window)/len(window)/1000 if continuous and stable_probe else None
        assessment=inlet_power(config,readings,stamp,self.cfg.get('boiler_power_mode','unconfirmed'),
            thermostat,therm.get('target'),therm.get('temperature'),controller_request=requested,
            model_kw=expected,model_valid=profile.get('validated') is True and not profile.get('assumed',True),window_kw=average)
        grid=self.grid_state();raw=assessment['watts']
        if grid=='off':assessment=dict(assessment,valid=True,watts=0.,quality='estimated',reason='confirmed_grid_off');raw=0.
        elif grid!='on':assessment=dict(assessment,valid=False,watts=None,quality='unknown',reason='grid_unknown');raw=None
        window=[row for row in window if 0<stamp-row['at']<=300]
        target=number(therm.get('target'));current=number(therm.get('temperature'))
        model_request=requested or thermostat in ('heat','auto') and target is not None and current is not None and target-current>=.5
        if raw is not None and model_request:window.append(dict(at=stamp,watts=raw,probe=probe))
        else:window=[]
        self.inlet_power_window=window
        candidate=getattr(self,'inlet_stage_candidate',None)
        stage=assessment.get('stage_kw') if raw is not None else None
        if raw is None or not candidate or candidate.get('stage')!=stage or stamp-candidate['at']>45 and not candidate.get('confirmed'):
            candidate=dict(watts=raw,stage=stage,since=stamp,at=stamp)
        stable=raw is not None and (raw==0. or stamp-candidate['since']>=15)
        candidate.update(at=stamp,confirmed=stable);self.inlet_stage_candidate=candidate
        power=raw if stable else None
        if getattr(self,'power_confirmation_pending',False) and stable:self.next_compute=0
        self.power_confirmation_pending=raw is not None and not stable
        self.current_power_w=power
        self.power_source=('fallback_grid_off' if grid=='off' else 'balance' if power is not None and assessment['quality']=='measured' else 'fallback_group_balance' if power is not None and assessment.get('method')=='group_balance' else 'fallback_inlet_stage' if power is not None else 'unavailable')
        self.power_quality=assessment['quality'] if stable else 'contradictory' if assessment['quality']=='contradictory' else 'unknown'
        self.fallback_interval=getattr(self,'fallback_interval',False) or estimated_power(self.power_source)
        if power is None:self.measurement_valid_since=stamp
        bounds=assessment.get('control_reserve') or {}
        self.control_power_bounds=bounds
        if grid=='on' and bounds.get('valid'):
            self.control_power_prior=reserve_control_prior(bounds,thermostat,therm.get('target'),therm.get('temperature'),self.cfg.get('boiler_power_mode'))
            if self.cfg.get('boiler_power_mode')=='auto' and thermostat in ('heat','auto') and number(therm.get('target')) is not None and number(therm.get('temperature')) is not None and number(therm['target'])-number(therm['temperature'])>=.5:
                self.control_power_prior=min(bounds['upper_w'],(expected if expected is not None else 3.)*1000)
        if not self.memory.get('inlet_energy'):
            self.memory['inlet_energy']=dict(origin_kwh=max(0.,number(self.raw('energy')) or 0.),started_at=stamp)
        counter=self.memory['inlet_energy']
        before=sum(counter.get(k,0.) for k in ('estimated_kwh','measured_kwh'));previous=deepcopy(counter.get('last'))
        integrate_observation(counter,stamp,power,self.power_quality if power is not None else 'unknown',restart=not getattr(self,'inlet_accounting_started',False))
        self.inlet_accounting_started=True
        month=self.now().strftime('%Y-%m');months=counter.setdefault('months',{})
        if month not in months:
            first_month=datetime.fromtimestamp(counter['started_at'],self.now().tzinfo).strftime('%Y-%m')==month
            months[month]=dict(origin_kwh=max(0.,number(self.get_state(self.cfg['monthly_energy'])) or 0.) if first_month and self.cfg.get('monthly_energy') else 0.,calculated_kwh=0.)
        delta=sum(counter.get(k,0.) for k in ('estimated_kwh','measured_kwh'))-before
        if delta>0 and previous:
            seconds=min(45.,stamp-previous['at']);left=previous['at'];end=left+seconds
            while left<end:
                at=datetime.fromtimestamp(left,self.now().tzinfo);key=at.strftime('%Y-%m')
                boundary=at.replace(year=at.year+(at.month==12),month=at.month%12+1,day=1,hour=0,minute=0,second=0,microsecond=0).timestamp()
                right=min(end,boundary);entry=months.setdefault(key,dict(origin_kwh=0.,calculated_kwh=0.))
                entry['calculated_kwh']+=delta*(right-left)/seconds;left=right
        counter['months']={k:v for k,v in sorted(months.items())[-3:]}
        monthly=counter['months'][month]
        self.publish('sensor.heating_accounted_monthly',monthly['origin_kwh']+monthly['calculated_kwh'],
            friendly_name='Котел — облік за місяць',unit_of_measurement='kWh',device_class='energy',
            state_class='total_increasing',estimated=True,period=month,legacy_entity=self.cfg.get('monthly_energy'))
        self.power_observation=dict(assessment,at=stamp,policy='inlet',controller_power_w=power,
            controller_source=self.power_source,a=dict(watts=assessment.get('residual_w')),b=dict(reason='one_ten_per_phase'))
        self.publish('sensor.heating_energy_total',self.val('energy'),friendly_name='Котел — розрахункова енергія',
            unit_of_measurement='kWh',device_class='energy',state_class='total_increasing',estimated=True,
            basis=assessment.get('method','nominal_inlet_stage'),origin_kwh=counter['origin_kwh'],measured_since_switch_kwh=counter.get('measured_kwh',0.),calculated_since_switch_kwh=counter.get('estimated_kwh',0.),
            recovered_kwh=counter.get('recovered_kwh',0.),unknown_seconds=counter.get('unknown_seconds',0.),started_at=counter['started_at'],legacy_entity=self.cfg.get('energy'))
        self.publish('sensor.heating_power_confirmed',power,friendly_name='Котел — розрахункова потужність ТЕНів',
            unit_of_measurement='W',device_class='power',state_class='measurement',power_source=self.power_source,
            power_quality=self.power_quality,estimated=estimated_power(self.power_source),independent=False,measurement_version=3,
            measurement_basis=assessment.get('method','nominal_inlet_stage'),confirmation_pending=self.power_confirmation_pending,
            requested_heating=requested,primary_failed=bool(config.get('groups') and assessment.get('method')!='group_balance'),
            active_method=assessment.get('method'),power_fault=assessment['reason'] if power is None else None,stale_sources=[],
            raw_balance_w=assessment.get('residual_w'),assessment=assessment,
            control_reserve=bounds,assumed_control_w=self.control_power_prior if power is None else None,timestamp=self.now().isoformat())
        journal=getattr(self,'decision_journal',None)
        if journal and stamp-getattr(self,'power_minute_at',stamp-60)>=60:
            journal.append(dict(event='power_minute',reason='inlet_stage',power=self.power_observation,energy=dict(counter)),stamp=stamp)
            self.power_minute_at=stamp
        return power

    def kws_reading(self,suffix,unit,max_age):
        entity='sensor.energy_meter_kotel_'+suffix
        row=self.get_state(entity,attribute='all') or {}
        value=number(row.get('state'));attrs=row.get('attributes') or {}
        reported=row.get('last_reported') or row.get('last_updated')
        try:
            report_at=datetime.fromisoformat(reported.replace('Z','+00:00')).timestamp()
            age=time.time()-report_at
        except (AttributeError,ValueError,TypeError):
            report_at=None;age=None
        fresh=age is not None and -5<=age<=max_age
        reason=(None if value is not None and value>=0 and attrs.get('unit_of_measurement')==unit and fresh else
                'invalid_value' if value is None or value<0 else
                'unit_mismatch' if attrs.get('unit_of_measurement')!=unit else 'stale_or_missing_timestamp')
        quality=getattr(self,'kws_source_quality',{})
        quality[entity]=dict(value=value,value_reported_at=report_at,
            observed_at=time.time(),age_seconds=age,unit=attrs.get('unit_of_measurement'),expected_unit=unit,
            online=row.get('state') not in (None,'unknown','unavailable'),finite=value is not None,
            quality='measured' if reason is None else 'unknown',reason=reason,
            provenance='ha_last_reported' if row.get('last_reported') else 'ha_last_updated' if reported else 'unknown',
            raw_ack=False)
        self.kws_source_quality=quality
        if reason is not None:return None
        return value

    def update_kws_power(self):
        stamp=time.time();phases=[];supported_zero=False
        for phase in 'abc':
            suffix='potuzhnist_'+phase
            value=self.kws_reading(suffix,'kW',180)
            if value is None:
                row=self.get_state('sensor.energy_meter_kotel_'+suffix,attribute='all') or {}
                attrs=row.get('attributes') or {}
                if number(row.get('state'))==0 and attrs.get('unit_of_measurement')=='kW' and self.kws_reading('napruga_'+phase,'V',180) is not None:
                    value=0.;supported_zero=True
            phases.append(value)
        power=None if any(v is None or v>4 for v in phases) else 1000*sum(phases)
        self.current_power_w=power;self.control_power_prior=None;self.control_power_bounds={}
        self.power_quality='unknown' if power is None else 'estimated' if supported_zero else 'measured'
        self.power_source='unavailable' if power is None else 'fallback_kws_zero' if supported_zero else 'kws_phases'
        self.power_confirmation_pending=False
        sources={key:value for key,value in getattr(self,'kws_source_quality',{}).items()
                 if 'potuzhnist_' in key or 'napruga_' in key}
        self.power_observation=dict(at=stamp,watts=power,quality=self.power_quality,policy='kws',
            phases_kw=phases,source_quality=sources,provenance='three_local_kws_phase_channels')
        self.publish('sensor.heating_power_confirmed',power,unit_of_measurement='W',device_class='power',state_class='measurement',
            power_source=self.power_source,power_quality=self.power_quality,measurement_basis='kws_phases',
            independent=True,zero_voltage_supported=supported_zero,source_quality=sources,
            provenance='three_local_kws_phase_channels',timestamp=self.now().isoformat())
        self.update_kws_energy(stamp)
        return power

    def update_kws_energy(self,stamp):
        value=self.kws_reading('energiia','kWh',1800)
        if value is None:return
        row=self.get_state('sensor.energy_meter_kotel_energiia',attribute='all') or {}
        reported=row.get('last_reported') or row.get('last_updated')
        try:at=datetime.fromisoformat(reported.replace('Z','+00:00')).timestamp()
        except (AttributeError,ValueError,TypeError):return
        counter=self.memory.get('kws_energy')
        if not counter:
            previous=self.memory.get('inlet_energy') or {}
            origin=sum(previous.get(k,0.) for k in ('origin_kwh','measured_kwh','estimated_kwh','recovered_kwh')) if previous else number(self.raw('energy'))
            if origin is None:return
            counter=dict(origin_kwh=origin,measured_kwh=0.,meter=value,at=at,started_at=stamp)
            self.memory['kws_energy']=counter
            self.memory['energy_last']=dict(total=origin,ts=stamp)
            self.save()  # Persist the migration anchor before accepting any delta.
        elif at>counter['at']:
            previous=counter['meter']
            if value<previous:
                reset=counter.get('reset_candidate')
                if reset and at>reset['at'] and reset['value']<=value<previous and value-reset['value']<=12*(at-reset['at'])/3600+.05:
                    counter['measured_kwh']+=value-reset['value']
                    counter.update(meter=value,at=at,reset_count=counter.get('reset_count',0)+1)
                    counter.pop('reset_candidate',None)
                elif not reset:counter['reset_candidate']=dict(value=value,at=at)
            elif value==previous:
                counter.pop('reset_candidate',None)
            elif value-previous<=12*(at-counter['at'])/3600+.05:
                counter['measured_kwh']+=value-previous
                counter.update(meter=value,at=at);counter.pop('reset_candidate',None)
        total=counter['origin_kwh']+counter['measured_kwh']
        self.publish('sensor.heating_energy_total',total,unit_of_measurement='kWh',device_class='energy',state_class='total_increasing',
            basis='kws_counter_delta',origin_kwh=counter['origin_kwh'],measured_since_switch_kwh=counter['measured_kwh'],
            started_at=counter['started_at'],reset_count=counter.get('reset_count',0),origin_quality='legacy_mixed',
            value_reported_at=at,observed_at=stamp,provenance='single_local_kws_hardware_total',
            source_quality=(getattr(self,'kws_source_quality',{}).get('sensor.energy_meter_kotel_energiia')))
        self.publish('sensor.kotel_spozhita_energiia',total,unit_of_measurement='kWh',device_class='energy',state_class='total_increasing')

    def kws_stage_update(self,power):
        stamp=time.time();watts=None if power is None else power*1000
        stage=nominal_mode(watts,self.stage)
        if watts is not None and watts>=500 and stage=='off':stage='Нагрів'
        if stage not in ('off','unavailable','Нагрів') and abs(watts-int(stage.split()[0])*1000)>1000:stage='Нагрів'
        candidate=getattr(self,'kws_stage_candidate',None)
        if stage=='unavailable':self.stage=stage;self.kws_stage_candidate=None
        elif stage==self.stage:self.kws_stage_candidate=None
        elif not candidate or candidate['stage']!=stage:self.kws_stage_candidate=dict(stage=stage,at=stamp)
        elif stamp-candidate['at']>=20:self.stage=stage;self.kws_stage_candidate=None
        pending=self.kws_stage_candidate is not None
        self.publish('sensor.heating_boiler_stage',self.stage,physical_stage_confirmed=self.stage in ('3 кВт','6 кВт','9 кВт') and not pending,
            confirmation_pending=pending,measurement_basis='kws_phases')
        self.publish('binary_sensor.heating_boiler_active',None if watts is None else 'on' if watts>=500 else 'off')
        self.publish('sensor.kotel_potochna_potuzhnist',watts,unit_of_measurement='W',device_class='power',state_class='measurement')
        self.publish('sensor.kotel_rezhim',self.stage)

    def update_heating_power(self):
        if self.cfg.get("power_accounting_method")=="kws":return self.update_kws_power()
        if self.cfg.get('power_accounting_method')=='inlet':return self.update_inlet_power()
        stamp=time.time()
        self.control_power_prior=None;self.control_power_bounds={}
        self.power_update_at=stamp
        primary=self.val("power_balance")
        dependencies=self.cfg.get('power_balance_sources',[])
        stale=[entity for entity in dependencies if not self.fresh(entity,300)]
        fault=self.get_state(self.cfg['power_fault']) if self.cfg.get('power_fault') else 'off'
        failed=primary is None or bool(stale) or fault!='off'
        phases=[number(self.get_state(e)) for e in self.cfg.get("fallback_phase_power",[])]
        phase_entities=self.cfg.get('fallback_phase_power',[])
        fresh=len(phase_entities)==3 and all(self.fresh(entity,300) for entity in phase_entities)
        alive=self.raw("connection")=="on" and self.heartbeat_fresh(self.cfg["inverter_heartbeat"],90)
        grid_off=alive and self.raw("grid")=="off" and self.val("grid_voltage",999)<50
        raw,source,active=fallback_power(primary,failed,self.raw("thermostat"),
            self.val("thermostat",attribute="temperature"),self.val("thermostat",attribute="current_temperature"),
            phases,fresh,self.memory.get("last_measured_stage_kw"),grid_off)
        if self.cfg.get('power_measurement_policy')=='audited':
            assessment=self.assess_power_sources(stamp,primary,grid_off)
            raw=assessment['watts']
            failed=not assessment['a'].get('meter_valid',assessment['a']['valid'])
            stale=([assessment['a']['entity']] if assessment['a'].get('reason')=='stale_power' and assessment['a'].get('entity') else [])
            source=('fallback_grid_off' if grid_off and assessment['quality']=='estimated' else
                'balance' if assessment['quality']=='measured' else 'fallback_audited_residual' if assessment['quality']=='estimated' else 'unavailable')
            active=None
            self.control_power_bounds=assessment.get('control_reserve') or {}
            if self.control_power_bounds.get('valid') and self.grid_state()=='on':
                self.control_power_prior=reserve_control_prior(self.control_power_bounds,self.raw('thermostat'),
                    self.val('thermostat',attribute='temperature'),self.val('thermostat',attribute='current_temperature'),
                    self.cfg.get('boiler_power_mode'))
        if source!=getattr(self,"power_source",None):
            self.power_estimator.update(stamp,None)
        self.power_source=source
        self.fallback_interval=getattr(self,"fallback_interval",False) or estimated_power(source)
        if raw is None:
            self.measurement_valid_since=stamp
        power=self.power_estimator.update(stamp,raw)
        pending=raw is not None and raw>=self.power_estimator.threshold and power==0.
        if getattr(self,'power_confirmation_pending',False) and not pending:self.next_compute=0
        self.power_confirmation_pending=pending
        self.current_power_w=None if pending else power
        if source=="balance" and power is not None and power>=2000:
            stage=nominal_mode(power,self.stage)
            if stage in ("3 кВт","6 кВт","9 кВт"):
                self.memory["last_measured_stage_kw"]=int(stage.split()[0])
        requested=(self.raw('mode')=='Автоматичне керування' and self.raw('armed')=='on' and
                   self.memory.get('owned',False) and self.memory.get('last_command')=='heat' and
                   not self.memory.get('temporary_fallback'))
        self.power_quality=('unknown' if self.current_power_w is None else 'estimated' if estimated_power(source) else
                            'contradictory' if grid_off and power>=1500 else 'measured')
        if self.cfg.get('power_measurement_policy')=='audited' and assessment['quality']=='contradictory':self.power_quality='contradictory'
        if grid_off and power==0:self.power_quality='estimated'
        self.publish_power_measurement(self.current_power_w,confirmation_pending=pending,
                     friendly_name="Котел — підтверджена потужність ТЕНів",
                     unit_of_measurement="W",device_class="power",state_class="measurement",
                     measurement_version=3,threshold_w=self.power_estimator.threshold,confirmation_seconds=10,
                     averaging_seconds=self.power_estimator.window,raw_balance_w=(assessment['a'].get('raw_watts') if self.cfg.get('power_measurement_policy')=='audited' else primary),
                     averaged_balance_w=self.power_estimator.average,
                     power_source=source,estimated=estimated_power(source),primary_failed=bool(failed),
                     requested_heating=bool(requested),inferred_demand=active,
                     power_quality=self.power_quality,stale_sources=stale,power_fault=fault,
                     measurement_basis='confirmed_grid_off' if grid_off else 'meter_balance',independent=False,
                     power_without_request=power is not None and power>=1500 and not requested,
                     uncertainty='Несвіжі складові балансу' if stale else 'Помилка або невідомий стан вимірювачів' if fault!='off' else None,
                     control_reserve=self.control_power_bounds,assumed_control_w=self.control_power_prior,
                     fallback_raw_w=raw if source.startswith("fallback") else None)
        self.run_diagnostic('power_observation',self.observe_power_quality,stamp,primary,power,grid_off)
        return power
    def stage_update(self,power):
        if self.cfg.get("power_accounting_method")=="kws":return self.kws_stage_update(power)
        self.stage=nominal_mode(None if power is None else power*1000,self.stage)
        self.candidate=None
        self.publish("sensor.heating_boiler_stage",self.stage,friendly_name="Котел — діапазон потужності",physical_stage_confirmed=False,
                     icon="mdi:water-boiler",measurement_version=3,timestamp=self.now().isoformat())
        self.publish('binary_sensor.heating_boiler_active',None if power is None or getattr(self,'power_confirmation_pending',False) else 'on' if power>=(.5 if self.cfg.get('power_measurement_policy')=='audited' else 1.5) else 'off',
                     friendly_name='Котел — фактичний нагрів',icon='mdi:water-boiler')
    def tick(self,kwargs=None,**extra):
        if self.update_in_progress():
            return
        started=time.monotonic()
        try:
            if getattr(self,'runtime_ready',False) and callable(getattr(super(),'get_state',None)):
                if not hasattr(self,'_tick_read_local'):self._tick_read_local=local()
                self._tick_read_local.hits=0;self.state_snapshot_seconds=0.
                self.refresh_tick_snapshot()
            self.tick_inner()
            self.expire_history_results()
            self.control_tick_seconds=time.monotonic()-started
            self.memory['last_successful_tick']=self.now().isoformat()
            incident=self.memory.get('control_incident')
            if incident and not self.memory.get('temporary_fallback') and not self.memory.get('recovering_from_fallback'):
                incident.update(active=False,recovered_at=self.now().timestamp())
            self.run_diagnostic('health_publish',self.publish_diagnostic_health)
        except Exception as exc:
            if hasattr(self,'_tick_read_local'):self._tick_read_local.states=None
            incident=self.record_failure('control_tick',exc,critical=True)
            self.run_diagnostic("control_status",self.publish,"sensor.heating_controller","Помилка контролера",friendly_name="Клімат — контролер",
                         error=str(exc),reason='Помилка циклу: '+str(exc),incident_id=incident['incident_id'],
                         control_state='error',execution_state='unconfirmed')
            try:
                if (self.cfg.get('allow_actuation',False) and self.raw('armed')=='on' and
                        self.raw('mode')=='Автоматичне керування' and self.grid_state()=='on'):
                    self.enter_temporary_fallback('Помилка циклу: '+str(exc))
            except Exception as recovery_error:
                self.record_failure('fallback_command',recovery_error)
            self.run_diagnostic('health_publish',self.publish_diagnostic_health)
        finally:
            if hasattr(self,'_tick_read_local'):self._tick_read_local.states=None
    def schedule_learning(self,now):
        if now.hour==10 and self.memory.get("learn_morning_date")!=now.date().isoformat():
            self.memory["learn_morning_date"]=now.date().isoformat()
            self.run_diagnostic('learning',self.daily_learn)
        if now.hour==20 and now.minute>=45 and self.memory.get("learn_date")!=now.date().isoformat():
            self.memory["learn_date"]=now.date().isoformat()
            self.run_diagnostic('learning',self.daily_learn)

    def allow_insurance_now(self,now,settings,window):
        if not window or not window[0]<=now.timestamp()<window[1]:
            return True
        if not day_insurance_window(now,settings,window):
            return False
        today=now.date().isoformat()
        used=self.memory.get('day_insurance_used') or {}
        if today in used:
            return tuple(used[today])==tuple(window)
        if today not in used:
            self.memory['day_insurance_used']={today:list(window)}
            if self.memory.get('state_load_error'):
                self.memory['day_insurance_used']=used
                return False
            try:
                self.save()
            except (OSError,ValueError,TypeError):
                self.memory['day_insurance_used']=used
                return False
        return True

    def confirm_adaptive_night(self,context):
        """Dispatch-time recheck after the existing fresh HA state snapshot."""
        if (not getattr(self,'runtime_ready',False) or self.grid_state()!='on'
                or self.raw('armed')!='on' or self.raw('mode')!='Автоматичне керування'
                or not self.cfg.get('allow_actuation',False)
                or (self.memory.get('manual_energy') or {}).get('status')=='active'):
            return False
        settings=context.get('settings') or {}
        if (self.cfg.get('boiler_power_mode')!='auto' or self.cfg.get('power_accounting_method')!='kws'
                or self.memory.get('equipment_version')!=settings.get('equipment_version')):
            return False
        measurement=context.get('measurements') or {}
        room=self.source_temperature()[0]
        probe=self.val('return')
        if (not self.heartbeat_fresh(self.cfg['return_heartbeat'],self.cfg.get('return_max_age',1200))
                or getattr(self,'power_source',None)!='kws_phases'
                or getattr(self,'power_quality',None)!='measured'):
            return False
        return adaptive_auto_safe(self.now(),room,measurement.get('estimated_floor'),probe,
            measurement.get('outside'),measurement.get('fire'),self.model,
            settings.get('environment_weather',[]),settings,context.get('adaptive_night_offer'),
            self.cfg.get('return_limit',50.))

    def supply_recovered(self, stamp):
        self._supply_recovered_at = stamp
        self.memory.pop('plan_reference', None)
        self.memory.pop('planned_adaptive_night',None)
        self.next_compute = 0

    def tick_inner(self):
        now=self.now()
        self.schedule_learning(now)
        room,source,primary,thermostat=self.source_temperature()
        probe=self.val("return")
        probe_ok=probe is not None and 0<probe<65 and self.heartbeat_fresh(self.cfg["return_heartbeat"],self.cfg.get('return_max_age',1200))
        outside=self.val("outside");outside_source='outside'
        if outside is None:
            outside_source='weather'
            outside=self.val("weather",attribute="temperature")
        outside_fresh=bool(self.cfg.get(outside_source) and self.fresh(self.cfg[outside_source],1800))
        grid=self.grid_state()
        if grid=='off':
            self._heat_recovery_notice_at=None
            self._heat_recovery_grid_was_off=True
        if grid!=getattr(self,'planning_grid_state',grid):
            if grid=='on':
                self.supply_recovered(now.timestamp())
                if getattr(self,'_heat_recovery_grid_was_off',False):
                    self._heat_recovery_notice_at=now.timestamp()
                    self._heat_recovery_grid_was_off=False
            else:
                self.next_compute=0
        self.planning_grid_state=grid
        power=self.update_heating_power()
        self.stage_update(power/1000 if power is not None else None)
        measured_power=power
        reserve_active=grid=='on' and power is None and getattr(self,'control_power_prior',None) is not None
        if reserve_active:power=self.control_power_prior
        previous_fire_phase=self.memory.get('fire_phase')
        fire,fire_active=self.fireplace(room)
        fire_phase=self.memory.get('fire_phase')
        if previous_fire_phase in ('Горить','Інтенсивно горить','Розпалювання') and fire_phase in (
                'Згасає','Неактивний','Датчик недоступний'):
            self.next_compute=0
            self.memory.pop('plan_reference',None)
        permitted=bool(self.cfg.get("allow_actuation",False)) and self.raw("armed")=="on"
        self.publish("binary_sensor.heating_actuation_permitted","on" if permitted else "off",
                     friendly_name="Клімат — дозвіл команд обладнанню")
        self.publish("sensor.heating_grid",{"on":"Мережа є","off":"Мережі немає","unknown":"Стан не підтверджено"}[grid],
                     friendly_name="Клімат — електромережа",raw=grid,icon="mdi:transmission-tower")
        target=self.val("target",22)
        lower=self.val("lower",21.5)
        upper=self.val("upper",22.5)
        settings={"target":target,"lower":lower,"upper":upper,"start":self.raw("start") or "23:00:00",
                  "end":self.raw("end") or "07:00:00","strategy":self.raw("strategy"),
                  "day_price":None,"night_price":None}
        settings = night_priority_settings(settings)
        if self.cfg.get('night_target'):
            settings.update(night_target=self.val('night_target',target-.5),
                night_lower=self.val('night_lower',lower-.5),night_upper=self.val('night_upper',upper-.5),
                sleep_start=self.raw('sleep_start'),sleep_end=self.raw('sleep_end'))
        target,lower,upper,comfort_zone=comfort_at(now,settings)
        outage_data = self.read_outage_schedule(now)
        signature=outage_signature(outage_data)
        if signature != getattr(self,"outage_signature",None):
            self.next_compute=0
            self.outage_signature=signature
            self.schedule_received_at=now.timestamp()
        settings["split_comfort"] = True
        settings["morning_min_minutes"] = self.cfg.get("morning_min_minutes",30)
        command_at=number(self.memory.get("command_at"))
        manual_session=self.memory.get('manual_energy') or {}
        manual_live=(manual_session.get('status')=='active' or
            (manual_session.get('ended_at') and
             0<=time.time()-manual_session['ended_at']<=120 and
             self.memory.get('last_command')=='heat'))
        planned_now=any(s['start']<=now.timestamp()<s['end']
                        for s in self.memory.get('planned_heat_segments',[]))
        automatic=(self.raw('mode')=='Автоматичне керування' and permitted and
                   self.memory.get('owned',False) and self.memory.get('last_command')=='heat'
                   and (not manual_live or planned_now))
        settings.update(confirmed_morning(self.memory,now,settings,measured_power,self.val('energy'),grid,
                                         automatic,getattr(self,'power_source','unknown'),
                                         control_reserve=(reserve_active or getattr(self,'power_source','') in ('fallback_inlet_stage','fallback_group_balance')) and power>=500 and
                                         (self.memory.get('command_diagnostic') or {}).get('status')=='confirmed'))
        # The source calendar stays untouched. Runtime supply can temporarily
        # free the *current* published OFF period after its 15-minute post-start
        # guard if physical grid is on; future outages and their margins remain binding.
        operational=self.outage_execution_schedule(outage_data,grid,now.timestamp())
        runtime_override=operational.get('runtime_supply_override')
        runtime_key=(runtime_override['published_start'],runtime_override['start']) if runtime_override else None
        if runtime_key!=getattr(self,'operational_outage_key',None):
            self.next_compute=0
            self.operational_outage_key=runtime_key
        settings["outage_schedule"] = operational
        settings["outage_advance_limit"] = self.cfg.get("outage_advance_limit",180)
        for key in ('day_insurance','day_insurance_kwh','day_insurance_start','day_insurance_end','day_insurance_deficit'):
            if key in self.cfg:
                settings[key]=self.cfg[key]
        if settings.get('day_insurance')=='enabled':
            settings['day_insurance_used']=self.memory.get('day_insurance_used',{})
        settings.update({k:system_values(self.cfg)[k] for k in ('risk_cold_delta','risk_blackout_short_minutes','risk_blackout_long_minutes')})
        emergency = outage_data['emergency']
        published_outage_now=bool(outage_data.get("valid") and blocked(now.timestamp(),now.timestamp()+15,outage_data["outages"]))
        outage_now=bool(operational.get("valid") and blocked(now.timestamp(),now.timestamp()+15,operational["outages"]))
        upcoming = [o for o in outage_data.get("outages",[]) if o["end"] > now.timestamp()]
        self.publish("sensor.heating_outage_schedule",outage_data.get("reason","Графік не підключений"),
                     friendly_name="Клімат — графік відключень 3.1",valid=bool(outage_data.get("valid")),
                     updated=outage_data.get("updated"),emergency=emergency,mode=outage_data['mode'],
                     source_available=outage_data['source_available'],source_fresh=outage_data['source_fresh'],
                     assumed_available=bool(outage_data.get('assumed')),source_mode=outage_data.get('source_mode',outage_data['mode']),
                     reason=outage_data['reason'],
                     scheduled_outage_now=published_outage_now,heating_blocked_now=outage_now,
                     runtime_supply_override=runtime_override,
                     next_outage=upcoming[0] if upcoming else None,
                     outages=upcoming,known_until=outage_data.get("known_until"),
                     warning=outage_data['warning'])
        budget=self.val("monthly_budget",0)
        settings['monthly_budget']=budget
        month_used=number(self.get_state(self.cfg["monthly_energy"]))
        if self.cfg.get('power_accounting_method')=='inlet':
            month=(self.memory.get('inlet_energy',{}).get('months') or {}).get(now.strftime('%Y-%m')) or {}
            month_used=month.get('origin_kwh',0.)+month.get('calculated_kwh',0.)
        expected=budget*now.day/calendar.monthrange(now.year,now.month)[1]
        settings["budget_multiplier"]=max(1.,min(3.,(month_used/max(1.,expected))**2)) if budget>0 and month_used is not None else 1.
        tariff=self.val("tariff")
        if tariff and tariff>0:
            night=in_window(now,"23:00","07:00")
            settings["day_price"]=tariff*2 if night else tariff
            settings["night_price"]=tariff if night else tariff*.5
        valid=(settings['lower']<settings['target']<=settings['upper'] and lower<target<=upper and
               settings["start"]!=settings["end"] and
               ('night_target' not in settings or settings['night_lower']<settings['night_target']<=settings['night_upper']
                and settings['sleep_start']!=settings['sleep_end']))
        once,once_text=self.once_state(grid,room,target,permitted and probe_ok and power is not None and valid)
        self.publish("sensor.heating_restore_status",once_text,friendly_name="Клімат — одноразовий запуск")
        quality=room is not None and probe_ok and outside is not None and power is not None
        # Electrical availability gates execution, not a future thermal scenario.
        # A stored heat estimate may replace an unavailable return probe only
        # during a grid interruption; it is never a fresh sensor measurement.
        inventory=self.memory.get('floor_observer') or {}
        stored_floor=number(inventory.get('estimate'));inventory_at=number(inventory.get('at'))
        stored_floor_ok=(stored_floor is not None and 0<stored_floor<65 and inventory_at is not None
                         and 0<=now.timestamp()-inventory_at<=86400)
        forecast_probe=probe if probe_ok else stored_floor if grid!='on' and stored_floor_ok else None
        forecast_quality=room is not None and outside is not None and forecast_probe is not None
        self.track_control_inputs([key for key,failed in {
            'room':room is None,'return':not probe_ok,'outside':outside is None,
            'power':power is None or getattr(self,'power_confirmation_pending',False),
            'thermostat':thermostat is None or not 5<=thermostat<=40 or self.raw('thermostat') in ('unknown','unavailable',None),
            'settings':not valid,'model':not self.model.get('validated'),'grid':grid!='on'}.items() if failed])
        astronomy,room_check=self.learning_environment(now,primary,thermostat)
        # Thermal observations are independent of actuator permission.
        self._learning_input_reasons=self.learning_input_reasons(
            room,source,probe_ok,outside,outside_source,outside_fresh)
        self._learning_thermal_inputs_ok=not self._learning_input_reasons
        self._sample_return_qualified=probe_ok
        if grid=='on' and room is not None and room<lower:
            recovered=getattr(self,'_supply_recovered_at',0.)
            if 0<=now.timestamp()-recovered<=2700:
                settings['recovery_deficit']=True
        self.sample(room,probe,outside,None if measured_power is None else measured_power/1000,fire,source,primary,thermostat,quality and outside_fresh and not reserve_active,settings)
        self.energy_tick()
        self.run_diagnostic('cycle_energy',self.observe_cycle_energy,now,settings,measured_power,self.val('energy'),grid,automatic,
            allocation_mode=('fallback' if self.memory.get('temporary_fallback') else 'automatic' if automatic
                             else 'manual' if manual_live else 'other'),
            scheduled_off=outage_now,
            temperature=room,temperature_valid=source=='Вітальня' and room is not None and
            getattr(self,'temperature_quality',{}).get('primary_status','normal')=='normal')
        self.run_diagnostic('controller_quality',self.publish_controller_quality,now)
        from heating_model import heating_cycle
        current_cycle=heating_cycle(now,settings) or {}
        cycle=next((e for e in self.memory.get('cycle_energy',{}).values()
                    if e['start']==current_cycle.get('cycle_start') and e['end']==current_cycle.get('cycle_end')),None)
        allowance=cycle_energy_allowance(cycle)
        if allowance:settings['cycle_energy_budget']=allowance
        self.run_diagnostic('temperature_history',self.observe_temperature_history,now,settings,room,measured_power,
                            source=='Вітальня' and room is not None)
        measured_fire=None if self.memory.get('fire_phase')=='Датчик недоступний' else fire
        self.run_diagnostic('forecast_validation',self.validate_reserve_predictions,now,room,measured_power,
            quality=source=='Вітальня' and room is not None and measured_power is not None and outside is not None,
            measurements=dict(floor=(self.memory.get('floor_observer') or {}).get('estimate',probe),outside=outside,fire=measured_fire))
        primary_report=number((getattr(self,'temperature_quality',{}) or {}).get('primary_reported_at'))
        self.run_diagnostic('peak_validation',self.observe_stop_peak,now,room,measured_power,
            source=='Вітальня' and room is not None and primary_report is not None and 0<=now.timestamp()-primary_report<=300)
        settings['reserve_errors']=self.memory.get('reserve_errors',[])
        profile=power_profile(self.cfg.get('boiler_power_mode','unconfirmed'),self.memory.get('power_calibrations'),
            self.memory.get('modulation_profile',dict(bands=[],intervals=0,minutes=0)),self.memory.get('equipment_version',0),
            kws=self.cfg.get('power_accounting_method')=='kws')
        settings['modulation_profile']=profile
        if reserve_active:
            settings['control_power_basis']='inlet_stage_reserve' if self.cfg.get('power_accounting_method')=='inlet' else 'partial_meter_reserve'
            settings['unknown_power_components']=list(self.control_power_bounds.get('unknown_components',[]))
        settings['equipment_version']=self.memory.get('equipment_version',0)
        settings['thermal_model_version']=self.model.get('version')
        floor=forecast_probe
        environment_quality=reliability(self.memory.get('hour_errors',[]))
        accuracy_confirmed=self.model.get('validated',False) and environment_quality['reliable']
        if not accuracy_confirmed:
            migration_margin=(self.memory.get('house_loss_migration') or {}).get('upper_margin',0.)
            environment_quality['upper_margin']=max(migration_margin,environment_quality['upper_margin'])
        equipment=getattr(self,'equipment_status',{}) or {}
        if reserve_active:environment_quality=dict(environment_quality,degraded=True,input_reason=settings['control_power_basis'])
        elif getattr(self,'power_source','')=='fallback_inlet_stage':environment_quality=dict(environment_quality,degraded=True,input_reason='nominal_inlet_stage')
        if forecast_quality:
            inventory=self.memory.get('floor_observer')
            if reserve_active and number((inventory or {}).get('estimate')) is None:
                inventory=dict(at=now.timestamp(),estimate=min(room,probe),power_kw=0.,energy_kwh=None)
            thermal,floor=observe_floor(inventory,now.timestamp(),
                                       room,forecast_probe,None if power is None else 0. if reserve_active else power/1000,grid,self.model,
                                       energy_kwh=None if reserve_active or measured_power is None else self.val('energy'))
            self.memory['floor_observer']=thermal
            weather_state=self.raw('weather',attribute='all') if self.cfg.get('weather') else None
            weather_fresh=bool(self.cfg.get('weather') and self.fresh(self.cfg['weather'],self.cfg.get('weather_max_age',10800)))
            condition=weather_state.get('state') if isinstance(weather_state,dict) and weather_fresh else None
            room_state=self.raw('room',attribute='all') or {}
            reported=room_state.get('last_reported') or room_state.get('last_updated') if isinstance(room_state,dict) else None
            try:reported=datetime.fromisoformat(reported.replace('Z','+00:00')).timestamp()
            except (AttributeError,ValueError,TypeError):reported=None
            solar=observe_gain(self.memory.get('solar_observer'),now.timestamp(),room,floor,
                               outside,fire,reserve_active or power is None or power>=1500,self.model,self.climate_tz,condition,
                               secondary=thermostat,reported_at=reported,astronomy=astronomy,
                               cloud_coverage=(weather_state.get('attributes') or {}).get('cloud_coverage') if isinstance(weather_state,dict) and weather_fresh else None,
                               settings=settings,fit_coefficients=getattr(self,'_native_solar_fit',True),
                               quality=outside_fresh and source=='Вітальня' and reported is not None and 0<=now.timestamp()-reported<=300 and
                                   room_check['status'] not in ('pending','room_source_disagreement') and quality and not reserve_active and
                                   grid=='on' and equipment.get('ready') is True and
                                   self.memory.get('fire_phase')=='Неактивний')
            self.memory['solar_observer']=solar
            # Bind the read-only candidate to the current thermal/equipment
            # identity on every existing tick; stale certificates are inert.
            certificate=self.active_solar_risk_certificate() if hasattr(self,'active_solar_risk_certificate') else {}
            forecast_solar=dict(solar)
            if certificate:
                forecast_solar['risk_coefficient']=certificate['coefficient']
                if certificate.get('comfort_credit') is True:
                    forecast_solar.update(validated=True,coefficient=certificate['coefficient'],
                                          control_no_sun=True)
            settings['environment']={'solar':forecast_solar,'astronomy':astronomy,'timezone':str(self.climate_tz),
                                     'last_heated_at':thermal.get('last_heated_at')}
            # Quantise the safety reserve so tiny MAE changes do not replan.
            settings['upper_margin']=round(environment_quality['upper_margin'],1)
            self.publish('sensor.heating_environment',round(floor,2),
                friendly_name='Клімат — оцінка запасу тепла підлоги',unit_of_measurement='°C',
                estimated=True,raw_return=probe if probe_ok else None,return_estimated=not probe_ok,floor_source=thermal['source'],
                external_gain_c_per_hour=round(solar.get('observed_gain',0.),3),
                solar_learning_days=certificate.get('days',solar['days']),solar_validated=forecast_solar['validated'],
                solar_coefficient=round(forecast_solar['coefficient'],3),weather_condition=condition,
                solar_observation_quality=solar.get('observation_quality'),
                solar_risk_coefficient=forecast_solar.get('risk_coefficient'),
                solar_risk_holdout_days=certificate.get('holdout_days',0),
                solar_risk_holdout_windows=certificate.get('holdout_windows',0),
                solar_risk_only=bool(certificate and not certificate.get('comfort_credit')),
                solar_nominal_validated=bool(certificate.get('comfort_credit')),
                astronomy_available=bool(astronomy),room_source_check=room_check['status'],
                recent_mae=environment_quality['recent_mae'],upper_margin=settings['upper_margin'],
                note='Еквівалент запасу тепла, не температура поверхні; зовнішній прогрів не доводить сонце')
        anchor=None
        if (grid=='on' and probe_ok and self.power_source=='balance' and
                self.memory.get('last_command')=='heat' and command_at is not None and
                now.timestamp()-command_at>=90 and power is not None):
            last=self.samples[-1] if self.samples else {}
            prior=self.samples[-2] if len(self.samples)>1 else {}
            complete=(last.get('heating_requested') and prior.get('heating_requested') and
                      last.get('heat_command_at')==prior.get('heat_command_at')==command_at and
                      prior.get('ts',0)-command_at>=90 and
                      all(r.get('quality') and r.get('power_source')=='balance' and
                          not r.get('power_estimated') and r.get('grid')=='on' for r in (prior,last)) and
                      now.timestamp()-last.get('ts',0)<360)
            avg=number(last.get('interval_power')) if complete else None
            if avg is not None and not 0<=avg<=10.5:
                avg=None
            if avg is not None or power>=2000:
                anchor=dict(return_c=probe,power_kw=min(9.,avg if avg is not None else power/1000))
        settings['modulation_anchor']=anchor
        if (profile.get('physical_mode')=='auto' and self.cfg.get('power_accounting_method')=='kws'
                and probe_ok and floor is not None):
            settings['modulation_return_offset']=probe-floor
        current_power_input=floor if 'modulation_return_offset' in settings else forecast_probe
        effective=modulation_power(current_power_input,profile,anchor=anchor,
                    return_offset=settings.get('modulation_return_offset',0.)) if current_power_input is not None else None
        prior_effective=number(self.memory.get('planned_effective_kw'))
        if (effective is not None and prior_effective is not None and
                abs(effective-prior_effective)>=1.5 and
                time.time()-self.memory.get('last_plan_at',0)>=60):
            self.next_compute=0
        usable_weather=self.weather if time.time()-self.memory.get("weather_at",0)<self.cfg.get('weather_max_age',10800) else []
        usable_weather,weather_bias=anchor_weather(usable_weather,now.timestamp(),outside) if outside is not None else ([],0.)
        settings['environment_weather']=usable_weather
        # Only independently corroborated, quiet, measured-OFF intervals may
        # identify a short bias. Unknown fireplace heat is not weather error.
        residual=observe_residual(self.memory.get('weather_residual'),now.timestamp(),room,floor,outside,self.model,
            (getattr(self,'temperature_quality',{}) or {}).get('primary_reported_at'),
            outside_fresh and forecast_quality and quality and not reserve_active and source=='Вітальня' and
            room_check['status']=='agree' and grid=='on' and equipment.get('ready') is True and
            measured_power is not None and measured_power<500 and
            self.memory.get('fire_phase')=='Неактивний' and bool(usable_weather),
            usable_weather,settings)
        self.memory['weather_residual']=residual
        settings.setdefault('environment',{})['residual']={k:residual[k] for k in ('at','rate') if k in residual}
        # An observed fireplace delta is a heat-risk scenario. Without a
        # calibrated contribution it cannot promise future comfort.
        fireplace_delta=fire
        if fire>0.:
            settings['fire_upper_delta']=fire
            fire=0.
        peak=upper_peak=None;coast_overheat=False
        if forecast_quality and valid:
            guard_floor=max(floor,probe) if reserve_active else floor
            peak=max(r['temperature'] for r in coast_trajectory(now,room,guard_floor,outside,fire,self.model,settings))
            upper_rows=coast_trajectory(now,room,guard_floor,outside,fire,self.model,settings,upper=True)
            upper_peak=max(r['temperature'] for r in upper_rows)
            coast_overheat=coast_exceeds_profile(now,room,guard_floor,outside,fire,self.model,settings,
                                                upper_rows=upper_rows)
        manual_requested=bool(getattr(self,'manual_extra_demand',lambda *_:False)(
            now.timestamp(),grid,outage_now,room,upper,coast_overheat,permitted))
        # An accepted explicit energy session bypasses the schedule, not the
        # other vetoes. Keep outage_now for the ordinary automatic plan.
        outage_blocks_demand=outage_now and not manual_requested
        manual_ending=bool(getattr(self,'_manual_energy_ending',False)
                           and self.memory.get('manual_energy',{}).get('origin_was_idle'))
        safety_stop=(grid!='on' or not permitted or self.raw('mode')!='Автоматичне керування' or
                    room is not None and room>=upper or coast_overheat and not once)
        safety_stop_reason=('temporary_supply' if grid!='on' else
            'manual_hold' if not permitted or self.raw('mode')!='Автоматичне керування' else
            'temperature_upper' if room is not None and room>=upper else
            'inertia_upper' if coast_overheat and not once else None)
        settings['actuator']=dict(action=self.memory.get('last_command'),changed_at=command_at or 0.,
            safety_stop=safety_stop,safety_stop_reason=safety_stop_reason)
        committed_heat=self.minimum_heat_commit(now.timestamp(),grid,outage_now,room,coast_overheat and not once)
        prior_insurance=self.memory.get('planned_day_insurance')
        if (prior_insurance and 0<=now.timestamp()-prior_insurance[1]<600 and command_at
                and prior_insurance[0]<=command_at<prior_insurance[1]):
            committed_heat=False
        if manual_ending and not planned_now:committed_heat=False
        background=getattr(self,'runtime_ready',False) and callable(getattr(self,'submit_to_executor',None))
        ready=None
        input_key=self.plan_input_key(settings,signature) if forecast_quality and valid else None
        if not hasattr(self,'_plan_input_key') or input_key!=self._plan_input_key:
            self._plan_input_key=input_key
            self._plan_revision=getattr(self,'_plan_revision',0)+1
            self.invalidate_plan_execution()
            self.next_compute=0
        if background and forecast_quality and valid:
            self.run_diagnostic('power_recommendation',self.update_power_recommendation,now,room,floor,outside,fire,usable_weather,settings,signature)
            if time.time()>=self.next_compute:
                ready=self.background_plan(now,room,floor,outside,fire,usable_weather,settings,signature)
        control_attrs=dict(comfort_zone=comfort_zone,target_temperature=target,lower_temperature=lower,upper_temperature=upper,
            source=self.temperature_source_label(source),quality=quality,mode=self.raw('mode'),grid=grid,return_valid=probe_ok,
            control_power_basis=settings['control_power_basis'] if reserve_active else getattr(self,'power_source','unknown'),
            model_ready=self.model.get('validated',False),model_version=self.model['version'],
            calculation_pending=bool((getattr(self,'calculation_jobs',{}).get('plan') or {}).get('id')))
        def adaptive_request(offer):
            return (bool(getattr(self,'runtime_ready',False)) and permitted and valid and quality
                and forecast_quality and grid=='on' and equipment.get('ready') is True
                and not outage_now and not coast_overheat and not once and not manual_ending
                and manual_session.get('status')!='active' and measured_power is not None
                and self.power_source=='kws_phases' and getattr(self,'power_quality',None)=='measured'
                and self.raw('mode')=='Автоматичне керування'
                and adaptive_auto_safe(now,room,floor,probe,outside,fire,self.model,usable_weather,
                                      settings,offer,self.cfg.get('return_limit',50.)))
        if time.time()<self.next_compute or background and forecast_quality and valid and ready is None:
            segments=self.memory.get("planned_heat_segments",[])
            planned_now=any(s["start"] <= now.timestamp() < s["end"] for s in segments)
            demand=planned_now or manual_requested
            if planned_now and not manual_requested and not self.allow_insurance_now(
                    now,settings,self.memory.get('planned_day_insurance')):
                planned_now=demand=committed_heat=False
            if manual_ending and not planned_now:committed_heat=False
            offer=self.memory.get('planned_adaptive_night')
            adaptive=bool(not demand and getattr(self,'decision_context',None) and adaptive_request(offer))
            if (offer and self.memory.get('adaptive_night_active') and not adaptive
                    and not planned_now and grid=='on' and equipment.get('ready') is True):
                self.next_compute=0
            if adaptive or once or committed_heat:
                demand=True
            if outage_blocks_demand or (room is not None and room>=upper) or coast_overheat and not once:
                demand=False
            action=decide(self.raw("mode"),self.raw("armed")=="on",bool(self.cfg.get("allow_actuation",False)),
                          room,probe_ok,grid,self.raw("thermostat") not in ("unknown","unavailable",None),
                          power is not None,self.model.get("validated",False),demand,valid)
            if getattr(self,'decision_context',None):
                self.decision_context.update(planned_demand=bool(any(s['start']<=now.timestamp()<s['end'] for s in segments)),
                    coast_peak=peak,coast_upper_peak=upper_peak,coast_overheat=coast_overheat and not once,
                    demand=demand,action=action,settings=settings,
                    adaptive_night_opportunity=adaptive,adaptive_night_offer=offer if adaptive else None,
                    reason='Немає мережі' if grid=='off' else 'Стан мережі не підтверджено' if grid=='unknown' else
                        'Досягнуто верхню межу' if room is not None and room>=upper else
                        'Планове відключення' if outage_blocks_demand else
                        'Додатковий нагрів' if manual_requested and demand and action=='heat' else
                        'Адаптивний нагрів AUTO у нічному вікні' if adaptive else self.decision_context.get('reason'),
                    measurements=dict(room=room,raw_return=probe,estimated_floor=floor,outside=outside,fire=fire),
                    inhibitions=[key for key,value in dict(grid=grid!='on',upper=room is not None and room>=upper,
                        outage=outage_blocks_demand,manual=not permitted or self.raw('mode')!='Автоматичне керування').items() if value])
            self.decision_event('tick_change',action=action)
            reason=('Немає мережі' if grid=='off' else 'Стан мережі не підтверджено' if grid=='unknown' else
                    'Спостереження · автоматичні команди вимкнені' if action=='observe' else
                    'Досягнуто верхню межу' if room is not None and room>=upper else
                    'Планове відключення' if outage_blocks_demand else
                    'Недостатньо актуальних вимірювань' if not quality else
                    'Додатковий нагрів' if manual_requested and demand and action=='heat' else
                    'Адаптивний нагрів AUTO у нічному вікні' if adaptive and demand else
                    'Мінімальний сеанс — утримуємо 10 хв' if committed_heat and demand else
                    'Заплановано нагрів' if demand else
                    'Розрахунок безпечного нагріву після відновлення живлення'
                    if settings.get('recovery_deficit') else 'Очікування за поточним планом')
            failure=(getattr(self,'calculation_rejections',{}).get('plan') or {}).get('reason')
            self._planning_status=('invalid_inputs' if input_key is None else failure or
                ('pending' if control_attrs['calculation_pending'] else getattr(self,'_planning_result','unavailable')))
            self.publish_control_decision(action,reason,demand,thermostat,**control_attrs,
                minimum_heat_commit=committed_heat,adaptive_night_opportunity=adaptive and demand)
            self.apply_action(action,False)
            self.fan_tick(grid,fire_active)
            self.publish("sensor.heating_heartbeat",now.isoformat(),friendly_name="Клімат — останній цикл",device_class="timestamp")
            if getattr(self,'runtime_ready',False) and now.timestamp()-getattr(self,'last_saved_at',0)>=60:self.save()
            return
        self.next_compute=time.time()+300
        self.resume_temporary_fallback()
        self.memory['last_plan_at']=time.time()
        self.memory['planned_effective_kw']=effective
        self.publish_system_settings()
        previous_reference=self.memory.get('plan_reference')
        forecast=None
        snapshot=None
        plan_execution_state=('advisory' if not permitted or self.raw('mode') in ('Спостереження','Вимкнено','Ручний нагрів')
                              else 'fallback' if self.raw('mode')=='Штатний auto' else 'calculated')
        if forecast_quality and valid:
            forecast,reference=ready if background else stable_plan(now,room,floor,outside,fire,self.model,usable_weather,settings,
                          power_kw=3.0,previous=self.memory.get('plan_reference'))
            self._planning_result=forecast.get('planning_status','ready')
            self._planning_status=self._planning_result
            executable=self._planning_result=='ready'
            if not executable:
                plan_execution_state='no_feasible_plan'
            forecast['issued_at']=time.time()
            self.run_diagnostic('temperature_history',self.observe_temperature_history,now,settings,room,power,
                                source=='Вітальня' and room is not None,forecast if executable else None)
            if not background:self.run_diagnostic('power_recommendation',self.update_power_recommendation,now,room,floor,outside,fire,usable_weather,settings,signature)
            forecast['cycle_energy']=self.run_diagnostic('cycle_projection',self.cycle_budget,now,forecast,dict(weather=usable_weather,
                grid={k:outage_data.get(k) for k in ('mode','valid','outages')},
                thermal_state=dict(room=room,floor=floor,fire=fire,coast_peak=peak,
                    gain={k:((settings.get('environment') or {}).get('solar') or {}).get(k) for k in ('coefficient','validated','observed_gain')}),
                power=dict(physical_mode=profile.get('physical_mode'),equipment_version=settings.get('equipment_version'),bands=[{k:b.get(k) for k in ('return_min','return_max','measured_kw')} for b in profile.get('bands',[])],anchor=anchor),
                manual=dict(mode=self.raw('mode'),armed=self.raw('armed')),
                fallback=bool(self.memory.get('temporary_fallback')),model=self.model),default={}) if executable else {}
            forecast['stress_scenarios']=self.run_diagnostic('stress_scenarios',stress_scenarios,
                now,room,floor,outside,fire,self.model,usable_weather,settings,forecast,
                default=[dict(name='unavailable',available=False,hypothetical=True)]) if executable else []
            snapshot=self.remember_plan_inputs(now,room,floor,outside,fire,usable_weather,settings,forecast,previous_reference)
            if executable:
                self._last_plan_success=now.timestamp()
                self.memory['plan_reference']=reference
            self.memory['plan_execution']=dict(plan_id=forecast.get('plan_id'),calculated_at=now.timestamp(),status=plan_execution_state)
            panel_forecast=forecast_for_panel(forecast)
            advisory_settings=settings
            long_outlook=self.run_diagnostic('advisory_48h',advisory_outlook_48,
                now,room,floor,outside,fire,self.model,usable_weather,advisory_settings,forecast,
                default=dict(status='unavailable',reason='projection_failed',curve=[]))
            if executable and source=='Вітальня' and room_check['status'] not in ('pending','room_source_disagreement') and hasattr(self,'remember_advisory_outlook'):
                self.run_diagnostic('advisory_validation_issue',self.remember_advisory_outlook,now,long_outlook)
            self.publish('sensor.heating_forecast_outlook','Прогноз температури',
                advisory_48h=long_outlook,**forecast_outlook_for_panel(forecast,now,settings))
            self.publish("sensor.heating_forecast",panel_forecast["minimum"],friendly_name="Клімат — мінімум прогнозу",
                         unit_of_measurement="°C",device_class="temperature",curve=panel_forecast["curve"],
                         actual_curve=[{"ts":r["room_reported_at"],"temperature":r["room"]}
                                       for r in self.samples[-13:] if r.get("room_valid") and
                                       number(r.get("room_reported_at")) is not None and number(r.get("room")) is not None
                                       and 0<=now.timestamp()-r["room_reported_at"]<=3600],
                         solar_nominal_curve=forecast.get('solar_nominal_curve',[]),
                         solar_nominal_assumption=forecast.get('solar_nominal_assumption'),
                         solar_preview=forecast.get('solar_preview'),
                         public_projection_version=2,history_entity='sensor.heating_history_page',
                         cycle_energy=forecast['cycle_energy'],
                         stress_scenarios=forecast['stress_scenarios'],
                         planned_kwh=panel_forecast["energy"],horizon_hours=forecast["horizon_hours"],
                         intended_night_heat=panel_forecast["intended_night_heat"],
                         day_insurance_window=forecast.get('day_insurance_window'),
                         control_power_basis=settings['control_power_basis'] if reserve_active else getattr(self,'power_source','unknown'),
                         electrical_inputs_unavailable=measured_power is None,grid_state=grid,return_estimated=not probe_ok,
                         estimated_morning_request_minutes=settings.get('estimated_morning_request_minutes',0.),
                         validated=not panel_forecast['intended_night_heat'] and accuracy_confirmed and not environment_quality['degraded'] and not profile.get('assumed',True) and measured_power is not None,
                         power_assumption=profile.get('assumption'),
                         equipment_version=settings.get('equipment_version'),
                         structural_model_validated=self.model.get('validated',False),
                         reliability=environment_quality,estimated_floor=floor,
                         local_weather_bias=round(weather_bias,2),
                         residual_bias_c_per_hour=round(residual_at(now,residual),3),room_source_check=room_check['status'],
                         external_heat=((settings.get('environment') or {}).get('solar') or {}).get('observed_gain',0.),
                         uncertainty='Точність знижена; обережне планування' if environment_quality['degraded'] else 'Оцінка; калібрування триває',
                         created_at=now.isoformat(),execution_state=plan_execution_state,outage_shifted=forecast["outage_shifted"],
                         strategy=settings['strategy'],policy_revision=self._plan_revision,planning_status=self._planning_status,
                         plan_stable=forecast['plan_stable'],stability_reason=forecast['stability_reason'],
                         outage_preheat=forecast["outage_preheat"],outside_minutes=forecast["outside_minutes"],
                         comfort_shortfall=forecast["comfort_shortfall"],outage_status=forecast["outage_status"],
                         heat_segments=panel_forecast["heat_segments"],schedule_updated=forecast["schedule_updated"],
                         fireplace_segments=project_fireplace(now.timestamp(),fireplace_delta,fire_active),
                         schedule_known_until=forecast["schedule_known_until"],
                         weather_known_until=forecast["weather_known_until"],
                         conditional_heat_minutes=round(sum((s["end"]-s["start"])/60 for s in panel_forecast["heat_segments"]
                             if s.get("conditional")),1) if panel_forecast["intended_night_heat"] else forecast["conditional_heat_minutes"],
                         schedule_complete=forecast["schedule_complete"],
                         outage_mode=forecast.get('outage_mode',outage_data['mode']),
                         weather_complete=forecast["weather_complete"],
                         weather_missing_minutes=forecast.get("weather_missing_minutes"),
                         split_comfort_applied=forecast["split_comfort_applied"],
                         session_kwh=forecast["session_kwh"],
                         night_air_target=forecast["night_air_target"],
                         split_reason=forecast["split_reason"],
                         morning_min_minutes=forecast["morning_min_minutes"],
                         morning_runs_minutes=forecast["morning_runs_minutes"],
                         planning_policy_version=4,morning_policy_version=1,
                         search_policy_version=forecast.get('search_policy_version'),search_status=forecast.get('search_status'),
                         morning_reserve=panel_forecast.get('morning_reserve'),plan_id=forecast.get('plan_id'),
                         power_model='return_modulation_v1',effective_power_kw=round(effective,3),
                         power_learning_intervals=profile['intervals'],
                         power_learning_minutes=profile['minutes'],
                         power_prior_kw=3.,power_estimate_provisional=True,
                         actual_session_kwh=self.actual_session_energy(),session_energy_estimated=self.cfg.get('power_accounting_method')=='inlet')
            one_hour=next((r for r in forecast["curve"] if r["ts"]>=time.time()+3500),None)
            if executable and one_hour and not manual_requested and self.raw('mode')!='Ручний нагрів':
                expected_energy=sum(r["kwh"] for r in forecast["curve"][:2])
                self.memory.setdefault("predictions",[]).append({**one_hour,"version":self.model["version"],
                    "start_energy":self.val("energy"),"expected_energy":expected_energy})
                candidate=self.memory.get('pending_model')
                if candidate and candidate['base_version']==self.model['version']:
                    shadow=replay(now,room,floor,outside,fire,candidate['candidate'],usable_weather,settings,
                        forecast['heat_segments'],forecast['split_comfort_applied'],3.,reserve_checked=True)
                    point=next((r for r in (shadow or {}).get('curve',[]) if r['ts']==one_hour['ts']),None)
                    if point:
                        self.memory['predictions'][-1].update(learning_attempt_id=candidate['attempt_id'],
                                                            candidate_temperature=point['temperature'])
        else:
            self._planning_status="invalid_inputs"
            self.publish("sensor.heating_forecast","unavailable",friendly_name="Клімат — мінімум прогнозу",curve=[],
                         reason="Недостатньо актуальних даних або некоректні межі",planning_policy_version=4,created_at=now.isoformat())
        planned_heat=bool(forecast and any(s['start']<=now.timestamp()<s['end'] for s in forecast['heat_segments']))
        if planned_heat and not manual_requested and not self.allow_insurance_now(
                now,settings,forecast.get('day_insurance_window')):
            planned_heat=committed_heat=False
        offer=((forecast or {}).get('morning_reserve') or {}).get('adaptive_auto_opportunity')
        adaptive=bool(not planned_heat and not manual_requested and adaptive_request(offer))
        demand=planned_heat or manual_requested or adaptive
        # The optimiser already balances comfort, stored heat and tariff.
        # Reaching the soft air target must not cancel its scheduled session.
        # Actual upper limits, coast overheating and outages still veto heat.
        if once:
            demand=True
        if room is not None and room>=upper:
            demand=False
        preheat=bool(forecast and forecast["outage_preheat"])
        morning_comfort=bool(demand and forecast and forecast['split_comfort_applied'] and
                             in_window(now,'05:00','07:00'))
        if (peak is not None and room is not None and room>=lower and
                (coast_overheat or peak>=target and not (planned_heat or adaptive) and not preheat and not morning_comfort and not manual_requested)):
            demand=False
        if outage_blocks_demand:
            demand=False
        if manual_ending and not planned_heat:committed_heat=False
        if committed_heat and not outage_now:
            demand=True
        action=decide(self.raw("mode"),self.raw("armed")=="on",bool(self.cfg.get("allow_actuation",False)),
                      room,probe_ok,grid,self.raw("thermostat") not in ("unknown","unavailable",None),
                      power is not None,self.model.get("validated",False),demand,valid)
        reserve=(forecast or {}).get('morning_reserve') or {}
        reason=("Немає мережі" if grid=="off" else "Стан мережі не підтверджено" if grid=="unknown" else
                "Некоректні межі температури або часу" if not valid else
                "Недостатньо актуальних вимірювань" if not quality else
                "Планове відключення 3.1 — нагрів не планується" if outage_blocks_demand else
                "Додатковий нагрів" if manual_requested and demand and action=="heat" else
                "Адаптивний нагрів AUTO у нічному вікні" if adaptive and demand else
                "Мінімальний сеанс — утримуємо 10 хв" if committed_heat and demand and not planned_heat else
                "Завчасний нагрів перед відключенням 3.1" if demand and preheat else
                "Ранковий підігрів підлоги" if demand and morning_comfort else
                'Пошук не знайшов допустимого плану' if not demand and self._planning_status=='no_feasible_plan' else
                reserve['impossibility_reason'] if not demand and reserve.get('impossibility_reason') else
                'Запас до наступного вікна умовний: недостатньо перевірених даних' if not demand and reserve.get('reserve_sufficient') is None and reserve else
                "Нагрів не потрібен / запас тепла" if peak is not None and peak>=target and room>=lower and not demand else
                "Одноразовий нагрів після повернення мережі" if once else
                "Заплановано нагрів" if demand else "Накопиченого тепла достатньо / очікування вікна")
        self.publish("sensor.heating_temperature",room if room is not None else "unavailable",
                     friendly_name="Клімат — температура керування",unit_of_measurement="°C",
                     device_class="temperature",state_class="measurement",source=self.temperature_source_label(source),
                     thermostat_bias=self.memory.get("thermostat_bias"),source_quality=getattr(self,'temperature_quality',{}))
        self.publish("sensor.heating_coast_peak",round(peak,2) if peak is not None else "unavailable",
                     friendly_name="Клімат — оцінка інерційного піку",unit_of_measurement="°C",
                     device_class="temperature",validated=accuracy_confirmed and not environment_quality['degraded'],
                     upper_risk_peak=round(upper_peak,2) if upper_peak is not None else None,
                     room_source_check=room_check['status'],primary_entity=self.cfg.get('room'))
        if forecast:self.memory['plan_execution'].update(
            status='no_feasible_plan' if self._planning_status=='no_feasible_plan' else 'advisory' if action in ('observe','release') else 'fallback' if action=='fallback' else 'intended',
            intended_action=action)
        self.publish_control_decision(action,reason,demand,thermostat,**control_attrs,
                     outage_preheat=preheat,outage_shifted=bool(forecast and forecast["outage_shifted"]),
                     outside_minutes=forecast["outside_minutes"] if forecast else 0,
                     comfort_shortfall=bool(forecast and forecast["comfort_shortfall"]),
                     minimum_heat_commit=committed_heat,adaptive_night_opportunity=adaptive and demand)
        self.publish("sensor.heating_model","Точність знижена" if environment_quality['degraded'] else "Є короткострокові перевірки" if accuracy_confirmed else "Збір даних",
                     reliability=environment_quality,environment_version=1,
                     friendly_name="Клімат — модель",parameters=self.model,samples=len(self.samples),
                     usable_pairs=len(transitions(self.samples)),hour_mae=self.hour_mae(),
                     thermostat_bias=self.memory.get("thermostat_bias"),last_analysis=self.memory.get("last_analysis"),
                     last_result=self.memory.get("last_result","Навчання ще не виконувалось"),
                     learning_attempt=self.memory.get('learning_attempt'),learning_success=self.memory.get('learning_success'),
                     learning_storage_error=self.memory.get('learning_storage_error'),
                     forecast_validation=self.run_diagnostic('validation_summary',self.validation_summary,default={}),
                     journal=self.memory.get("journal",[])[-12:],
                     power_learning=profile,
                     effective_power_kw=round(effective,3) if effective is not None else None,
                     power_learning_status='Навчання модуляції' if profile['intervals'] else 'Очікуємо підтверджений нагрів')
        self.run_diagnostic('equipment_publish',self.publish_equipment)
        self.run_diagnostic('plan_history_publish',self.publish_plan_history)
        self.run_diagnostic('ai_summary',self.publish_ai_summary,refresh=True)
        self.memory["planned_heat_segments"]=forecast["heat_segments"] if forecast else []
        self.memory["planned_adaptive_night"]=offer
        self.memory["planned_day_insurance"]=(forecast or {}).get('day_insurance_window')
        self.memory["demand"]=demand
        self.decision_context=dict(settings=settings,forecast=forecast,action=action,reason=reason,
            coast_overheat=coast_overheat and not once,
            planned_demand=planned_heat,demand=demand,coast_peak=peak,coast_upper_peak=upper_peak,
            adaptive_night_opportunity=adaptive and demand,adaptive_night_offer=offer if adaptive else None,
            measurements=dict(room=room,raw_return=probe,estimated_floor=floor,outside=outside,fire=fire,
                              external_gain=((settings.get('environment') or {}).get('solar') or {}).get('observed_gain')),
            previous_reserve=(previous_reference or {}).get('morning_reserve'),
            inhibitions=[key for key,value in dict(grid=grid!='on',upper=room is not None and room>=upper,
                inertia=coast_overheat,outage=outage_blocks_demand,quality=not quality,settings=not valid,
                manual=not permitted or self.raw('mode')!='Автоматичне керування').items() if value])
        if snapshot is None:
            snapshot=self.remember_plan_inputs(now,room,floor,outside,fire,usable_weather,settings,forecast,previous_reference)
        self.decision_event('full_recompute',force=True,snapshot=snapshot)
        if forecast and executable:
            self.run_diagnostic('forecast_validation',self.validate_reserve_predictions,now,room,power,quality and source=='Вітальня',forecast,
                                             measurements=dict(floor=floor,outside=outside,fire=measured_fire))
        self.apply_action(action,once)
        self.fan_tick(grid,fire_active)
        self.memory['last_full_recompute']=now.isoformat()
        self.journal(reason)
        self.publish("sensor.heating_heartbeat",now.isoformat(),friendly_name="Клімат — останній цикл",device_class="timestamp")
        self.save()
    def publish_control_decision(self,action,reason,demand,thermostat,**attributes):
        self.publish('sensor.heating_controller','Спостереження' if action=='observe' else reason,
            friendly_name='Клімат — контролер',reason=reason,
            proposed_action='Спостереження · автоматичні команди вимкнені' if action=='observe' else
                'Нагрів · зсув уставки +2 °C' if demand else 'Очікування · зсув уставки −2 °C',
            control_method='heat_offset_v2',thermostat_temperature=thermostat,
            proposed_setpoint=thermostat+(2 if demand else -2) if thermostat is not None else None,**attributes)
    def hour_mae(self):
        values=self.memory.get("hour_errors",[])
        return round(statistics.mean(values),3) if values else None
    def actual_session_energy(self):
        if self.memory.get('last_command')!='heat':
            return None
        before=number(self.memory.get('heat_session_start_energy'))
        after=self.val('energy')
        return round(after-before,4) if before is not None and after is not None and after>=before else None
    def summary(self):
        end=time.time();start=end-86400
        rows=[r for r in self.samples if start<r['ts']<=end]
        good=[r for r in rows if r.get("quality")]
        temperatures=[r["room"] for r in good]
        energy=[r for r in rows if number(r.get("energy")) is not None]
        covered=estimated=known_power=comfort_seconds=below=above=0.
        for a,b in zip(self.samples,self.samples[1:]):
            seconds=b['ts']-a['ts']
            overlap=max(0.,min(end,b['ts'])-max(start,a['ts']))
            if not 0<seconds<=420 or not overlap:
                continue
            if a.get('quality') and b.get('quality'):
                covered+=overlap
                policy=a.get('comfort_policy')
                if policy and policy==b.get('comfort_policy') and number(a.get('room')) is not None and number(b.get('room')) is not None:
                    left=max(start,a['ts']);right=min(end,b['ts'])
                    t=left
                    while t<right:
                        stop=min(right,t+30);mid=(t+stop)/2
                        temperature=a['room']+(b['room']-a['room'])*(mid-a['ts'])/seconds
                        _,lo,hi,_=comfort_at(datetime.fromtimestamp(mid,self.climate_tz),policy)
                        duration=stop-t
                        below+=max(0.,lo-temperature)*duration/3600
                        above+=max(0.,temperature-hi)*duration/3600;comfort_seconds+=duration
                        t=stop
            if number(a.get('power')) is not None and number(b.get('power')) is not None:
                known_power+=overlap
                if any(r.get('power_estimated') and not (r.get('power_source')=='fallback_grid_off' and
                       r.get('grid')=='off' and r.get('power')==0) for r in (a,b)):
                    estimated+=overlap
        stamps=[start,*[r['ts'] for r in rows],end]
        return {"samples":len(rows),"valid_samples":len(good),
                "coverage":round(min(1.,covered/86400),3),
                "row_quality_fraction":round(len(good)/max(1,len(rows)),3),
                "expected_samples":288,"covered_minutes":round(covered/60,1),
                "max_gap_seconds":round(max(b-a for a,b in zip(stamps,stamps[1:])),1),
                "age_seconds":round(end-rows[-1]['ts'],1) if rows else None,
                "room_measurement_age_seconds":round(max(0.,end-good[-1]['room_reported_at']),1)
                    if good and number(good[-1].get('room_reported_at')) is not None else None,
                "estimated_power_fraction":round(estimated/known_power,3) if known_power else None,
                "comfort_covered_minutes":round(comfort_seconds/60,1),
                "below_degree_hours":round(below,3) if comfort_seconds else None,
                "above_degree_hours":round(above,3) if comfort_seconds else None,
                "temperature_min":min(temperatures) if temperatures else None,
                "temperature_max":max(temperatures) if temperatures else None,
                "measured_kwh":round(energy[-1]["energy"]-energy[0]["energy"],4) if len(energy)>1 else None,
                "hours_collected":round((rows[-1]["ts"]-rows[0]["ts"])/3600,2) if len(rows)>1 else 0.,
                "hour_forecast_mae":self.hour_mae(),"forecast_validation":self.validation_summary()}
    def energy_tick(self):
        total=self.val("energy")
        previous=self.memory.get("energy_last")
        bins=self.memory.setdefault("energy_bins",[])
        stamp=time.time()
        if total is not None and previous and total>=previous["total"]:
            delta=total-previous["total"]
            if delta>0:
                night=in_window(self.now(),"23:00","07:00")
                rate=self.val("tariff")
                bins.append({"start":previous["ts"],"end":stamp,"kwh":round(delta,6),
                             "night":night,"cost":round(delta*rate,5) if rate is not None else None,
                             "quality":getattr(self,"current_power_w",None) is not None,"historical":False,
                             "estimated":estimated_power(getattr(self,"power_source",""))})
        if self.cfg.get('power_accounting_method')=='kws' and total is not None and previous and total>previous['total']:
            original=bins.pop();left=original['start'];duration=original['end']-left
            while left<original['end']:
                right=min(original['end'],(int(left)//3600+1)*3600)
                at=datetime.fromtimestamp((left+right)/2,self.now().tzinfo)
                night=in_window(at,'23:00','07:00');rate=self.val('tariff')
                if rate is not None and night!=in_window(self.now(),'23:00','07:00'):rate*=.5 if night else 2
                share=original['kwh']*(right-left)/duration
                bins.append(dict(start=left,end=right,kwh=share,night=night,cost=share*rate if rate is not None else None,
                    quality=True,historical=False,estimated=False,basis='kws_counter_delta',interval_allocation_estimated=True))
                left=right
        if total is not None and (self.cfg.get("power_accounting_method")!="kws" or not previous or total!=previous["total"]):
            self.memory["energy_last"]={"ts":stamp,"total":total}
        bins[:]=[b for b in bins if b["end"]>stamp-32*86400]
        rolling=0.
        approximate=False
        for b in bins:
            if b["end"]<=stamp-86400:
                continue
            weight=min(1.,max(0.,(b["end"]-max(b["start"],stamp-86400))/max(1,b["end"]-b["start"])))
            rolling+=b["kwh"]*weight
            approximate |= bool(b.get("historical") or b.get("estimated"))
        self.publish("sensor.heating_energy_24h",round(rolling,3),friendly_name="Котел — останні 24 години",
                     unit_of_measurement="kWh",device_class="energy",estimated_hourly_history=approximate)
        month_start=self.now().replace(day=1,hour=0,minute=0,second=0,microsecond=0).timestamp()
        live=[b for b in bins if b["end"]>=month_start and not b.get("historical")]
        for suffix,filtered in (("night",[b for b in live if b["night"]]),("day",[b for b in live if not b["night"]])):
            self.publish("sensor.heating_energy_"+suffix,round(sum(b["kwh"] for b in filtered),3),
                         friendly_name="Котел — "+("нічна" if suffix=="night" else "денна")+" енергія від запуску",
                         unit_of_measurement="kWh",device_class="energy",coverage="Від запуску кліматичного контролера")
        costs=[b["cost"] for b in live if b.get("cost") is not None]
        self.publish("sensor.heating_cost",round(sum(costs),2) if costs else 0,
                     friendly_name="Котел — вартість від запуску",unit_of_measurement="UAH",device_class="monetary",
                     coverage="Від запуску контролера; поточний тариф з HA",tariff_available=self.val("tariff") is not None)
    def weather_event(self,event,data,kwargs=None,**extra):
        rows=[]
        for r in data.get("forecast",[]):
            temp=number(r.get("temperature"))
            try:
                ts=datetime.fromisoformat(r["datetime"].replace("Z","+00:00")).timestamp()
            except (KeyError,TypeError,ValueError):
                continue
            if temp is not None:
                clouds=number(r.get('cloud_coverage'))
                rows.append({"ts":ts,"temperature":temp,"condition":r.get("condition"),
                             **({'cloud_coverage':clouds} if clouds is not None and 0<=clouds<=100 else {})})
        if rows:
            self.weather=sorted(rows,key=lambda r:r["ts"])
            self.memory["weather_at"]=time.time()
            self.save()
            self.next_compute=0
    def night_event(self,event,data,kwargs=None,**extra):
        self.memory["night_fan_until"]=time.time()+900
        self.save()
    def fan_tick(self,grid,fire_active):
        enabled=bool(self.cfg.get("allow_actuation",False)) and self.raw("fan_control")=="on"
        mode=self.raw("fan_mode")
        auto_mode=mode in ('Авто','Автоматично')
        request=(fire_active or self.memory.get("night_fan_until",0)>time.time() or mode=="Ручний запуск") and mode!="Зупинити"
        backup_entity=self.cfg.get('fan_backup','input_boolean.heating_fan_backup_verified')
        backup_state=self.get_state(backup_entity)
        backup_verified=backup_state=='on' if backup_state is not None else self.cfg.get('fan_backup_verified',False) is True
        inverter_ok=self.raw('connection')=='on' and self.heartbeat_fresh(self.cfg.get('inverter_heartbeat',[]),90)
        power_ok=grid=='on' or grid=='off' and backup_verified and inverter_ok
        reason="Камін" if fire_active else "Нічна циркуляція" if self.memory.get("night_fan_until",0)>time.time() else "Ручний запуск" if request else "Не потрібна"
        if mode=='Зупинити':
            reason='Зупинено вручну'
        if not power_ok and request:
            reason='Запит є; інвертор недоступний або дані застаріли' if backup_verified else 'Запит є; резервне живлення вентилятора не підтверджено'
        if not enabled:
            reason='Автоматичну циркуляцію вимкнено'
        standard=max(1,min(100,int(self.val("fan_speed",38))))
        intense=number(self.get_state(self.cfg.get('fan_intense_speed','input_number.heating_fan_intense_speed')))
        intense=max(standard,min(100,int(intense if intense is not None else 60)))
        night=min(standard,max(1,min(100,int(self.val("fan_night_limit",38)))))
        p=system_values(self.cfg)
        level=1 if in_window(self.now(),p['fan_night_start'],p['fan_night_end']) else 3 if fire_active and self.memory.get('fire_phase')=='Інтенсивно горить' else 2
        percentage={1:night,2:standard,3:intense}[level]
        state=self.raw('fan')
        if state not in ('on','off'):
            reason='Вентилятор недоступний'
        elif enabled and not auto_mode and mode!='Зупинити' and not request and state=='on' and not self.memory.get('fan_owned'):
            reason='Ручне увімкнення; автоматичний запит відсутній'
        source='fireplace' if fire_active and request else 'night' if request and self.memory.get('night_fan_until',0)>time.time() else 'manual' if request else 'none'
        status=dict(friendly_name="Клімат — циркуляція",reason=reason,requested=request,
                    proposed_percentage=percentage,control_enabled=enabled,backup_verified=backup_verified,
                    power_available=power_ok,actual_state=state,selected_level=level,
                    controller_owned=bool(self.memory.get('fan_owned')),request_source=source,
                    manual_running=state=='on' and mode=='Ручний запуск',
                    level_percentages=dict(night=night,standard=standard,intense=intense))
        self.publish("sensor.heating_fan","Спостереження" if not enabled else reason,**status)
        if not enabled or state not in ('on','off') or self.update_in_progress():
            return
        def send(service):
            key=(service,percentage if service=='fan/turn_on' else None)
            if key==getattr(self,'fan_command_key',None) and time.time()-getattr(self,'fan_command_at',0)<30:
                return False
            self.fan_command_key=key
            self.fan_command_at=time.time()
            try:
                self.call_service(service,entity_id=self.cfg['fan'],**({'percentage':percentage} if service=='fan/turn_on' else {}))
                return True
            except Exception as exc:
                # A fan error must not put an otherwise healthy boiler into native-auto recovery.
                self.log('Circulation command %s failed: %s',service,type(exc).__name__,level='WARNING')
                status['reason']='Вентилятор не прийняв команду; повторимо запит'
                self.publish('sensor.heating_fan',status['reason'],**status)
                return False
        if request and power_ok:
            if state!="on" or self.val("fan",attribute="percentage")!=percentage:
                if send('fan/turn_on') and state=='off':
                    self.memory["fan_owned"]=True
                    self.save()
        # Auto owns the desired state, even when a reload lost fan_owned.
        elif auto_mode or self.memory.get("fan_owned") or mode=="Зупинити":
            last=getattr(self,'fan_command_key',(None,None))[0]
            if state=='on' or last=='fan/turn_on':
                send('fan/turn_off')
            elif self.memory.get('fan_owned'):
                self.memory["fan_owned"]=False
                self.save()
    def daily_learn(self,kwargs=None,**extra):
        if self.memory.get('state_load_error'):
            return
        try:
            baseline=self.learning_baseline()
            candidate=learn(self.model,self.samples,baseline)
            self.consider(candidate,"Локальне навчання",apply=True)
            self.memory["last_analysis"]=self.now().isoformat()
            temp=self.telemetry.with_suffix('.learning.tmp')
            staging=Path(getattr(self,"cfg",{}).get("atomic_staging_dir") or temp.parent)
            if staging.is_dir():
                temp=staging/temp.name
            temp.write_text("".join(json.dumps(r,ensure_ascii=False,allow_nan=False)+"\n" for r in self.samples))
            os.replace(temp,self.telemetry)
            self.memory.pop('learning_storage_error',None)
            self.save()
        except (OSError,ValueError,TypeError) as exc:
            self.memory['learning_storage_error']=str(exc)
            self.log('Learning failed; current model retained: %s',exc,level='WARNING')
        self.next_compute=0
    def learning_baseline(self):
        date=self.now().date().isoformat()
        day=self.memory.get('learning_day')
        if not day or day.get('date')!=date:
            day=dict(date=date,baseline={key:self.model[key] for key in BOUNDS})
            self.memory['learning_day']=day
        return day['baseline']
    def consider(self,candidate,source,apply=False,rejection=None):
        baseline=self.learning_baseline()
        details={}
        accepted,reason,error=validate_candidate(self.model,candidate or {},self.samples,baseline=baseline,diagnostics=details)
        if rejection:
            accepted=False;reason=rejection
        if self.memory.get('state_load_error'):
            accepted=False;reason='Навчання призупинено: пошкоджений збережений стан'
        old=dict(self.model)
        values={k:(number((candidate or {}).get(k)) if not isinstance((candidate or {}).get(k),bool) else (candidate or {})[k]) for k in BOUNDS}
        pending=self.memory.get('pending_model')
        if accepted and apply and pending and pending['base_version']==old['version'] and all(
                pending['candidate'][k]==values[k] for k in BOUNDS):
            return True  # repeated events do not restart prospective validation
        attempt=dict(attempt_id=uuid4().hex,time=self.now().isoformat(),source=source,model_version=old['version'],
            old={k:old[k] for k in BOUNDS},candidate=values,
            delta={k:values[k]-old[k] if isinstance(values[k],(int,float)) and not isinstance(values[k],bool) else None for k in BOUNDS},
            relative_delta={k:(values[k]-old[k])/abs(old[k]) if old[k] and isinstance(values[k],(int,float)) and not isinstance(values[k],bool) else None for k in BOUNDS},
            baseline=dict(baseline),baseline_date=self.memory['learning_day']['date'],
            status='proposed' if accepted else 'rejected',reason=reason,**details)
        self.memory['learning_attempt']=attempt
        if accepted and apply:
            candidate={**old,**values,'version':old['version']+1,'validated':False}
            if old.get('validated'):
                self.memory['pending_model']=dict(attempt_id=attempt['attempt_id'],base_version=old['version'],
                    candidate=candidate,errors=[])
                reason='Кандидат очікує перевірки годинного прогнозу; чинна модель працює'
                attempt.update(status='pending',reason=reason)
                self.memory['pending_model']['attempt']=dict(attempt)
            else:
                self.memory['previous_model']=old
                self.model=candidate
                self.memory['hour_errors']=[];self.memory['predictions']=[]
                reason='Кандидат для початкового навчання; перевіряємо годинний прогноз'
                attempt.update(status='initial_validation',reason=reason)
        self.memory["last_result"]=source+": "+reason
        try:
            self.memory.pop('learning_storage_error',None)
            self.journal(self.memory["last_result"],"model")
            self.save()
        except OSError as exc:
            self.model=old;self.memory['model']=old
            self.memory.pop('pending_model',None)
            self.memory['learning_storage_error']=str(exc)
            attempt.update(status='storage_error',reason='Не вдалося зберегти спробу; чинна модель працює')
            reason=attempt['reason']
            self.memory['last_result']=source+': '+reason
            accepted=False
        self.decision_event('learning_attempt',reason=reason,force=True)
        return accepted
    def confirm_learning_candidate(self):
        pending=self.memory.get('pending_model')
        if not pending or len(pending.get('errors',[]))<12:
            return
        candidate=pending['candidate'];old=dict(self.model)
        baseline=self.learning_baseline();details={}
        accepted,reason,_=validate_candidate(old,candidate,self.samples,baseline=baseline,diagnostics=details)
        errors=pending['errors'][-12:]
        old_mae=statistics.mean(r['old'] for r in errors);new_mae=statistics.mean(r['new'] for r in errors)
        if accepted and pending['base_version']!=old['version']:
            accepted=False;reason='Чинна модель змінилася під час перевірки кандидата'
        if accepted and not (new_mae<=.3 and new_mae<old_mae*.98):
            accepted=False;reason='Кандидат не поліпшує підтверджений годинний прогноз'
        attempt=dict(pending.get('attempt',self.memory.get('learning_attempt',{})))
        attempt.update(**details,old_hour_mae=old_mae,new_hour_mae=new_mae,confirmation_time=self.now().isoformat(),
            status='applied' if accepted else 'rejected',reason='Підтверджено годинним прогнозом' if accepted else reason)
        self.memory['learning_attempt']=attempt
        self.memory.pop('pending_model',None)
        changed_keys=('previous_model','hour_errors','predictions','reserve_errors','reserve_predictions','learning_success')
        prior={key:self.memory.get(key) for key in changed_keys}
        if accepted:
            self.memory['previous_model']=old
            self.model=dict(candidate,version=old['version']+1,validated=True)
            self.memory['hour_errors']=[r['new'] for r in errors];self.memory['predictions']=[]
            self.memory['reserve_errors']=[];self.memory['reserve_predictions']=[]
            self.memory['learning_success']=dict(attempt_id=pending['attempt_id'],time=self.now().isoformat(),
                model_version=self.model['version'],old_holdout_error=details.get('old_holdout_error'),
                new_holdout_error=details.get('new_holdout_error'),hour_mae=new_mae)
            self.next_compute=0
        try:
            self.memory.pop('learning_storage_error',None)
            self.save()
        except OSError as exc:
            self.model=old;self.memory['model']=old
            for key,value in prior.items():
                if value is None:self.memory.pop(key,None)
                else:self.memory[key]=value
            self.memory['learning_storage_error']=str(exc)
            attempt.update(status='storage_error',reason='Не вдалося зберегти кандидата; чинна модель працює')
        self.decision_event('learning_confirmation',reason=attempt['reason'],force=True)
    def proposal_changed(self,entity,attribute,old,new,kwargs=None,**extra):
        if not new or new==self.memory.get("last_proposal"):
            return
        try:
            proposed=json.loads(new)
            if not isinstance(proposed,dict) or any(k not in BOUNDS for k in proposed):
                raise ValueError("Дозволені лише коефіцієнти моделі")
            candidate={**self.model,**proposed}
            self.consider(candidate,"ШІ",apply=self.raw("ai_auto_apply")=="on")
        except (TypeError,ValueError) as exc:
            self.consider({},'ШІ',rejection='Некоректна пропозиція: '+str(exc))
        self.memory["last_proposal"]=new
        self.save()
        self.next_compute=0
    def rollback(self,entity,attribute,old,new,kwargs=None,**extra):
        self.learning_baseline()  # explicit rollback never rebases the automatic daily allowance
        self.memory.pop('pending_model',None)
        previous=self.memory.get("previous_model")
        if previous:
            self.memory["previous_model"]=dict(self.model)
            self.model=previous
            self.memory["hour_errors"]=[]
            self.memory["predictions"]=[]
            self.journal("Відновлено попередню версію моделі","model")
            self.next_compute=0
        else:
            self.memory["last_result"]="Попередньої версії моделі ще немає"
            self.save()


