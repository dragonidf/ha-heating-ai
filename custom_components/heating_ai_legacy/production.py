"""Complete V1 runtime: original algorithms, native HA I/O and voltage stop."""
from __future__ import annotations

import asyncio
from collections import deque
from copy import deepcopy
import json
import logging
import os
from tempfile import NamedTemporaryFile
from datetime import datetime, timedelta
from functools import partial
import fcntl
from math import floor, isfinite
from hashlib import sha256
from pathlib import Path
import time
import re
import threading
from uuid import uuid4

from homeassistant.components import frontend, panel_custom
from homeassistant.components.http.server import StaticPathConfig
from homeassistant.components.weather.const import DATA_COMPONENT as WEATHER_ENTITIES
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .native_controller.heating_climate import HeatingClimate
from .native_controller.heating_environment import reliability, solar_context
from .native_controller import heating_learning_windows as learning
from .native_controller.heating_model import comfort_at, held_action, in_window, number, prefer_night_daytime, retain_kws_profile
from .native_controller.heating_ui import system_fields
from .native_controller.heating_recovery import wire_values
from .native_voltage import VoltageGuard, select_phase_voltages
from .production_migration import load_installation
from .source_mapping import with_source_metadata
from .const import DOMAIN, SOURCE_HINTS
from .backup import backup_state
from .critical_ledger import CriticalLedger, LedgerConflict, FILENAME
from .kws_readiness import KWSReadiness, KWSRestorePolicy, is_voltage_fault
from . import manual_energy
from .native_controller.heating_outages import blocked


def source_writer_active(hass, now=None):
    """Native publications are tagged; an old V1 heartbeat is a second writer."""
    state = hass.states.get("sensor.heating_heartbeat")
    if state is None or state.attributes.get("runtime") == "native_v1":
        return False
    try:
        stamp = float(state.state) if state.state.replace(".", "", 1).isdigit() else None
        if stamp is None:
            from datetime import datetime
            stamp = datetime.fromisoformat(state.state.replace("Z", "+00:00")).timestamp()
        return (now or time.time())-stamp < 45
    except (ValueError, AttributeError):
        return True


MANUAL_UPPER_MODE = "Ручний нагрів"


class NativeController(HeatingClimate):
    def __init__(self, hass, args):
        super().__init__(hass, args)
        self.voltage_guard = VoltageGuard()
        self.voltage_status = None
        self.command_ledger = None
        self.command_ledger_status = None
        self.kws_readiness = KWSReadiness()
        self.kws_restore = KWSRestorePolicy()
        self._kws_delay_observed = None
        self._kws_delay_epoch = None
        self._kws_delay_pending_write = None
        self._kws_overvoltage_event = None
        self._command_sequence = 0
        self._pending_command_evidence = {}
        self._echo_lock = threading.Lock()
        self._echoed_command_ids = set()
        self._recovery_attempts = 0
        self._recovery_next_at = 0
        self._fence_recovery_attempted = False
        # Boot-local authorization: an earlier process cannot prove that a manual
        # thermostat choice was not made while its listeners were offline.
        self._voltage_restore_ticket = None
        self._voltage_restore_dispatch = None
        self._voltage_restore_epoch = 0
        self._blackout_stop_attempted = None
        self._blackout_manual_change_at = 0.
        self._manual_energy_ending = False
        self._manual_upper_run = None
        self._manual_upper_selection = None
        self._manual_upper_dispatch = None
        self.manual_energy_demand = False
        self._kws_idle_since = None
        self._archive_job = None
        self._archive_next_at = 0.
        self._archive_stop = threading.Event()
        self._backup_pause = threading.Event()
        # This lock guards only the worker/lease handoff, never disk I/O.
        self._archive_lease_lock = threading.Lock()
        self._archive_worker_active = False
        self._archive_deferred_lease = None

        self._learning_epoch = uuid4().hex
        self._learning_rows = deque(maxlen=340)
        self._learning_forecasts = deque(maxlen=6)
        self._learning_breaks = set()
        self._learning_last_tick = None
        self._learning_previous_kw = None
        self._learning_zero_now = False
        self._learning_zero_seconds = 0.
        self._learning_zero_interval = False
        self._learning_kw_seconds = 0.
        self._learning_kw_integral = 0.
        self._learning_control_mode = None
        self._learning_last_report = 0.
        self._learning_last_value = None
        self._learning_room_entity = None
        self._learning_room_report = None
        self._learning_last_issue = 0.
        self._learning_generation = 0
        self._learning_current_ok = False
        self._learning_current_reasons = ()
        self._learning_job = None
        self._auto_previous = None
        self._auto_interval = None
        self._auto_external_mode = False
        self._auto_external_request_at = None
        self._auto_external_signature = None
        self._learning_status = dict(status="collecting",reason="qualified_inputs_required")

    def sample(self, room, probe, outside, power, fire, source, primary, thermostat, quality, settings=None):
        before = self.last_sample
        gap = self._capture_sample_power(power)
        self._capture_auto_power(power,probe)
        result = super().sample(room, probe, outside, power, fire, source, primary, thermostat, quality, settings)
        if self.last_sample!=before:
            self._auto_interval=None
        try:
            self._learning_tick(power, fire, source, quality, before, gap)
        except Exception as exc:
            self._learning_breaks.add("capture_error")
            self._learning_current_reasons=('capture_error',)
            self._learning_current_ok = False
            self._learning_generation += 1
            self.log("Adaptive sample skipped: %s", type(exc).__name__, level="WARNING")
        return result

    def _external_auto_request(self, now):
        """Demand evidence from the real thermostat, not inferred from KWS watts.
        
        No demand means no AUTO duty sample: OFF/idle is not zero modulation.
        Devices without hvac_action need a fresh, unambiguous temperature gap.
        """
        record=self.raw("thermostat",attribute="all")
        if not isinstance(record,dict) or record.get("state") not in ("heat","auto"):
            return None
        attrs=record.get("attributes") or {}
        try:
            stamp=datetime.fromisoformat(record["last_reported"].replace("Z","+00:00")).timestamp()
        except (AttributeError,KeyError,TypeError,ValueError):
            return None
        if not -5<=now-stamp<=300:
            return None
        action=attrs.get("hvac_action")
        target=number(attrs.get("temperature"))
        current=number(attrs.get("current_temperature"))
        if action=="heating":
            return (record["state"],target,"heating")
        if (action not in (None,"unknown","unavailable") or target is None or current is None
                or not 5<=current<=40 or not 5<=target<=35 or target-current<1.):
            return None
        return (record["state"],target,"temperature_demand")

    def _capture_auto_power(self,power,probe):
        """Integrate only adjacent, qualified KWS ticks within one AUTO request."""
        command=number(self.memory.get("command_at"))
        now=time.time()
        previous=self._auto_previous
        self._auto_previous=None
        self._auto_external_mode=False
        if self.cfg.get("boiler_power_mode")!="auto" or self.cfg.get("power_accounting_method")!="kws":
            self._auto_external_request_at=self._auto_external_signature=None
            return
        mode=self.raw("mode")
        owned=(self.memory.get("owned") and self.memory.get("last_command")=="heat"
               and mode not in ("Спостереження","Штатний auto","Вимкнено","unknown","unavailable")
               and not self.memory.get("temporary_fallback"))
        if not owned:
            self._auto_external_mode=True
            signature=(self._external_auto_request(now)
                       if getattr(self,"planning_grid_state",None)=="on"
                       and (self.voltage_status or {}).get("voltage_qualified") is True
                       and (getattr(self,"equipment_status",None) or {}).get("ready") is True else None)
            if signature is None:
                self._auto_external_request_at=self._auto_external_signature=None
                return
            if signature!=getattr(self,"_auto_external_signature",None):
                self._auto_external_signature=signature
                self._auto_external_request_at=now
            command=number(getattr(self,"_auto_external_request_at",None))
        else:
            self._auto_external_request_at=self._auto_external_signature=None
        if command is None or now-command<90:
            return
        identity=(command,self.memory.get("equipment_version",0))
        if self._auto_interval is None or self._auto_interval["identity"]!=identity:
            self._auto_interval=dict(identity=identity,seconds=0.,max_kw=0.,bands={},rejections={})
            if self._auto_external_mode:
                self._auto_interval["request_source"]="external"
        result=self._auto_interval
        kw=number(power)
        if (getattr(self,"planning_grid_state",None)!="on"
                or (self.voltage_status or {}).get("voltage_qualified") is not True):
            reason="grid_or_voltage_unqualified"
        elif not (getattr(self,"equipment_status",None) or {}).get("ready"):
            reason="equipment_not_ready"
        elif ((getattr(self,"power_source",None),getattr(self,"power_quality",None))!=("kws_phases","measured")
                or kw is None or not 0<=kw<=10.5):
            reason="kws_measurement_unqualified"
        elif not getattr(self,"_sample_return_qualified",False) or number(probe) is None or not 0<probe<65:
            reason="return_temperature_unqualified"
        else:
            self._auto_previous=(now,identity,kw,probe)
            if previous is None:
                return
            at,old_identity,old_kw,old_probe=previous
            seconds=now-at
            # Source reports may be held between regular 15 s evaluations.
            # A missed controller tick is a gap, even if both endpoints look valid.
            if old_identity!=identity or not 0<seconds<=22.5:
                reason="tick_or_command_gap"
            elif abs(probe-old_probe)>3:
                reason="return_temperature_jump"
            else:
                lo=str(int((probe+old_probe)//4)*2)
                band=result["bands"].setdefault(lo,dict(seconds=0.,kw_seconds=0.,stages={}))
                band["seconds"]+=seconds
                band["kw_seconds"]+=(kw+old_kw)*seconds/2
                result["seconds"]+=seconds
                result["max_kw"]=max(result["max_kw"],kw,old_kw)
                for stage in (0,3,6,9):
                    tolerance=.1 if stage==0 else 1.
                    if max(abs(kw-stage),abs(old_kw-stage))<=tolerance:
                        key=str(stage)
                        band["stages"][key]=band["stages"].get(key,0.)+seconds
                        break
                return
        rejected=result["rejections"]
        rejected[reason]=rejected.get(reason,0)+1

    def _learning_proven_zero_heat(self, power):
        """Read-only thermal proof; exact opt-in isolation, two OFF indicators.
        
        The configured breaker must be confirmed physically incapable of
        supplying the boiler on backup or partial mains under this condition.
        """
        relay=self.cfg.get("boiler_outage_isolation_relay")
        if (not isinstance(relay,str) or not relay.startswith("switch.")
                or relay!=self.cfg.get("kws_relay","switch.energy_meter_kotel")
                or self.cfg.get("power_accounting_method")!="kws"
                or getattr(self,"planning_grid_state",None)!="off"):
            return False
        presence, inverted = self._kws_grid_presence_binding()
        value = self.get_state(presence) if presence else None
        if self._physical_presence(value, inverted) != "off":
            return False
        phases=(self.voltage_status or {}).get("phases_v") or []
        if len(phases) != 3 or any((v:=number(value)) is None or not 0<=v<50 for value in phases):
            return False
        if getattr(self,"power_quality",None)=="contradictory":
            return False
        kw=number(power)
        return power is None or kw is not None and 0<=kw<=.05

    def _capture_sample_power(self,power):
        stamp = time.time()
        previous = self._learning_last_tick
        self._learning_last_tick = stamp
        measured = (getattr(self,"power_source",None),getattr(self,"power_quality",None)) == ("kws_phases","measured")
        kw = number(power) if measured else None
        if kw is not None and not 0<=kw<=10.5:
            kw = None
        previous_kw = self._learning_previous_kw
        self._learning_previous_kw = kw
        gap = previous is None or not 0 < stamp-previous<=45
        zero=self._learning_proven_zero_heat(power)
        if not gap and zero and self._learning_zero_now:
            self._learning_zero_seconds += stamp-previous
        self._learning_zero_now=zero
        if not gap and kw is not None and previous_kw is not None:
            duration = stamp-previous
            self._learning_kw_seconds += duration
            self._learning_kw_integral += (kw+previous_kw)*duration/2
        return gap

    def measured_sample_power(self,start,end):
        if self._learning_kw_seconds>0 and self._learning_kw_seconds>=.95*(end-start):
            return self._learning_kw_integral/self._learning_kw_seconds
        return None

    def _learning_tick(self, power, fire, source, quality, before, gap):
        reasons = {"tick_gap_or_restart"} if gap else set()
        # Track thermal validity separately across every tick, not just at the
        # five-minute endpoint. No change to runtime qualification or safety.
        if (not getattr(self,"_learning_thermal_inputs_ok",False) or source!="Вітальня"
                or getattr(self,"power_quality",None)=="contradictory"
                or (power is not None and (number(power) is None or not 0<=number(power)<=10.5))):
            self._learning_fit_invalid=True
        if getattr(self, "planning_grid_state", None) != "on":
            reasons.add("unqualified_outage")
        voltage = (self.voltage_status or {}).get("voltage_qualified") is True
        if not voltage:
            reasons.add("unknown_or_unqualified_voltage")
        if (getattr(self, "power_source", None), getattr(self, "power_quality", None)) != ("kws_phases", "measured"):
            reasons.add("unqualified_kws")
        equipment = getattr(self, "equipment_status", None) or {}
        if not equipment.get("ready"):
            reasons.add("equipment_not_ready")
        thermal_reasons=getattr(self,'_learning_input_reasons',None)
        if thermal_reasons is None:
            # Compatibility for direct callers/fixtures without tick_inner.
            if not quality or source != 'Вітальня':reasons.add('unavailable_physical_input')
        else:
            reasons.update(thermal_reasons)
            if power is None or number(power) is None or not 0<=number(power)<=10.5:
                reasons.add('unavailable_physical_input')
        if self._learning_zero_now and not getattr(self,"_learning_thermal_inputs_ok",False):
            reasons.add("unavailable_thermal_input")
        if (self.memory.get("room_source_check") or {}).get("status") in ("pending","room_source_disagreement"):
            reasons.add("room_conflict")
        try:
            control_mode = self.raw("mode")
        except KeyError:
            control_mode = None
        if control_mode != self._learning_control_mode:
            reasons.add("control_mode_changed")
            self._learning_control_mode = control_mode
        if control_mode in ("Спостереження","Штатний auto","Вимкнено") or self.memory.get("temporary_fallback"):
            reasons.add("external_control")
        if (power is not None and power>=1.5 and
                (control_mode != "Автоматичне керування" or not self.memory.get("owned")
                 or self.memory.get("last_command")!="heat")):
            reasons.add("unplanned_heat")
        manual = self.memory.get("manual_energy") or {}
        if manual.get("status")=="active" or (manual.get("ended_at") or 0)>before:
            reasons.add("manual_extra_request")
        if self.memory.get("temporary_fallback"):
            reasons.add("temporary_fallback")
        if (number(fire) or 0.)>.2 or self.memory.get("fire_phase")=="Датчик недоступний":
            reasons.add("fireplace")
        self._learning_current_reasons=tuple(sorted(reasons))
        self._learning_current_ok = not reasons
        if reasons:
            self._learning_generation += 1
            self._learning_breaks.update(reasons)
        if before == self.last_sample:
            return
        try:
            interval_kw = self.measured_sample_power(before,self.last_sample)
            duration=self.last_sample-before
            self._learning_zero_interval=bool(duration>=240 and self._learning_zero_now
                and self._learning_zero_seconds>=duration-1.
                and "tick_gap_or_restart" not in self._learning_breaks)
            self._learning_append(self.samples[-1], voltage, self._learning_breaks, interval_kw)
        finally:
            self._learning_zero_seconds=0.
            self._learning_zero_interval=False
            self._learning_kw_integral = self._learning_kw_seconds = 0.
            self._learning_breaks.clear()
            self._learning_fit_invalid=False

    @callback
    def _async_listen_room_reports(self):
        entity = self.cfg.get("room")
        if not entity:
            return
        try:
            entry = entity_registry.async_get(self.hass).async_get(entity)
        except AttributeError:
            # The optional report source must not prevent the writer from
            # starting before the entity registry has finished loading.
            return
        if not entry or entry.platform != "tuya" or entry.original_device_class != "temperature":
            return
        prefix = "tuya."
        if not entry.unique_id.startswith(prefix):
            return
        # Home Assistant Tuya uses tuya.<device id><description key>.
        # Only a temperature datapoint with its own timestamp is accepted.
        datapoint = next((key for key in ("va_temperature","temp_current")
                          if entry.unique_id.endswith(key)),None)
        if not datapoint:
            return
        device = entry.unique_id[len(prefix):-len(datapoint)]
        if not device:
            return

        @callback
        def room_report(properties=None, timestamps=None):
            if entity != self.cfg.get("room") or datapoint not in (properties or ()):
                return
            observed = number((timestamps or {}).get(datapoint))
            if observed is None:
                return
            if observed > 100_000_000_000:
                observed /= 1000
            received = time.time()
            previous = self._learning_room_report
            if 0<=received-observed<=300 and (previous is None or observed>previous[1]):
                self._learning_room_report = entity,observed,received

        self._handles[uuid4().hex] = async_dispatcher_connect(
            self.hass,f"tuya_entry_update_{device}",room_report)

    def source_temperature(self):
        # Re-check the small set of template definitions before using a derived
        # source. An edit after approval takes effect only after revalidation.
        for entry_id, expected in self.cfg.get("observation_templates", {}).items():
            entry = self.hass.config_entries.async_get_entry(entry_id)
            if entry is not None:
                options = entry.options
                if (options.get("state", entry.data.get("state")),
                        (options.get("additional_options", entry.data.get("additional_options")) or {}).get("availability")) == expected:
                    continue
            self.temperature_quality = dict(primary_status="unknown", primary_usable=False,
                                            backup_usable=False)
            return None, "Джерело потребує повторної перевірки", None, None
        return super().source_temperature()

    def independent_temperature_at(self, stamp, reported, room):
        """Accept the configured sensor output, not its internal dependencies."""
        entity = self.cfg.get("room")
        record = self.raw("room", attribute="all") or {}
        if reported is None or number(record.get("state")) != room or room is None:
            return None

        def changed_at(state):
            try:
                return datetime.fromisoformat(state["last_changed"]).timestamp()
            except (KeyError, TypeError, ValueError):
                return None

        observed = changed_at(record)
        direct = self._learning_room_report
        if direct and direct[0] == entity and abs(reported-direct[2]) <= 5 and 0 <= stamp-direct[1] <= 300:
            return direct[1]
        if observed is None or not 0 <= stamp-observed <= 300 or observed > reported:
            return None
        return observed

    def _learning_append(self, row, voltage, reasons, interval_kw):
        fields = ("ts","room","return","outside","power","fire","source","room_valid",
            "room_reported_at","power_source","power_quality","power_estimated","voltage_qualified",
            "grid","execution","manual_extra_active","thermal_model_version","equipment_version",
            "boiler_power_mode","fire_valid","fire_active","external_gain","residual_gain",
            "room_source_disagreement","room_sources_suspect","energy")
        compact = {key:row.get(key) for key in fields}
        requested=row.get("heating_requested")
        command_at=number(self.memory.get("command_at"))
        command=self.memory.get("command_diagnostic") or {}
        confirmed_at=number(command.get("confirmed_at"))
        mode="heat" if requested is True else "off"
        compact.update(heating_requested=requested,command_at=command_at,
            command_confirmed=bool(isinstance(requested,bool) and self.memory.get("owned")
                and self.memory.get("last_command")==mode and self.memory.get("expected_mode")==mode
                and command.get("status")=="confirmed" and command.get("accepted_mode")==mode
                and command_at is not None and confirmed_at is not None and command_at<=confirmed_at<=row["ts"]
                and not self._pending_command_evidence
                and not (self.command_ledger_status or {}).get("fenced",True)
                and self.raw("thermostat")==mode))
        stamp = row["ts"]
        manual = self.memory.get("manual_energy") or {}
        if (row.get("manual_extra_active") is True and manual.get("status")=="active"
                and len(self.samples)>=2 and (started:=number(manual.get("started_at"))) is not None
                and started<=self.samples[-2]["ts"] and interval_kw is not None
                and "control_mode_changed" not in reasons and "unplanned_heat" not in reasons):
            compact["manual_measurement_id"] = manual["started_at"]
        record = self.raw("room", attribute="all") or {}
        entity = self.cfg.get("room")
        reported = number(row.get("room_reported_at"))
        temperature = number(record.get("state"))
        observed = self.independent_temperature_at(stamp, reported, temperature)
        source_changed = entity != self._learning_room_entity
        if source_changed:
            self._learning_room_entity = entity
            self._learning_epoch = uuid4().hex
            self._learning_last_report = observed or 0.
            self._learning_last_value = temperature
        direct = bool(self._learning_room_report and observed == self._learning_room_report[1])
        verified = (observed is not None and observed > self._learning_last_report
                    and (direct or temperature != self._learning_last_value)
                    and temperature == number(row.get("room"))
                    and row.get("room_valid") is True)
        if verified:
            self._learning_last_report = observed
            self._learning_last_value = temperature
            compact["room_reported_at"] = observed
        issue = number(self.memory.get("weather_at"))
        weather_state=self.raw("weather",attribute="all") if self.cfg.get("weather") else None
        solar_weather=learning.solar_weather_evidence(stamp,self.climate_tz,self.weather,issue,
                                getattr(self,"solar_geometry",{}),weather_state)
        solar=solar_weather["forecast_factor"]
        compact.update(zero_heat_provenance="verified_mains_isolation" if self._learning_zero_now else None,
            zero_heat_interval_verified=self._learning_zero_interval,
            thermal_inputs_ok=(getattr(self,"_learning_thermal_inputs_ok",False) is True
                               and not getattr(self,"_learning_fit_invalid",False)),
            astronomical_night=solar_weather["forecast_basis"]=="astronomical_night",
            report_verified=verified, primary_fresh=reported is not None and 0<=stamp-reported<=300,
            voltage_qualified=voltage,
            epoch=self._learning_epoch, weather_issue_at=issue,
            solar_factor=solar, solar_weather=solar_weather, shadow_reasons=tuple(sorted(reasons)), interval_kw=interval_kw,
            room_source_status=(self.memory.get("room_source_check") or {}).get("status"))
        fit_reasons=learning.FIT_SOFT_REASONS
        if compact.get("manual_extra_active") is False:
            fit_reasons=fit_reasons | learning.PHYSICAL_CONTROL_REASONS
        if (not getattr(self,"_learning_fit_invalid",True)
                and not set(reasons).difference(fit_reasons)
                and compact.get("thermal_inputs_ok") is True
                and compact.get("grid")=="on" and not compact.get("power_estimated")):
            # last_sample is the row timestamp; previous sample remains in
            # self.samples. Do not qualify a restart or a missing boundary.
            if len(self.samples)>=2:
                duration=stamp-self.samples[-2]["ts"]
                evidence=learning.fit_interval_evidence(duration,self._learning_kw_seconds,
                                                       self._learning_kw_integral)
                if evidence and (interval_kw is None or reasons or evidence["missing_seconds"]>0):
                    compact["fit_interval"]=evidence
        self._learning_rows.append(compact)
        if verified:
            if "advisory_validation" in self.memory:
                self.memory["advisory_validation"]=learning.advisory_validation_update(
                    self.memory.get("advisory_validation"),stamp,self._advisory_identity(),report=compact)
            self._monitor_learning(observed)

    def _advisory_identity(self):
        identity = [self.model.get("version"),self.memory.get("equipment_version",0),
                    self.cfg.get("boiler_power_mode","unconfirmed")]
        cohort = self.cfg.get("observation_cohort")
        return [*identity, cohort] if cohort else identity

    def advisory_validation_view(self):
        # The ledger is replaced, never mutated, by advisory_validation_update.
        # Recompute on identity change or exact 30-day expiry, not on every tick.
        state=self.memory.get("advisory_validation")
        identity=self._advisory_identity()
        now=self.now();stamp=now.timestamp()
        cached=getattr(self,"_advisory_view_cache",None)
        if (cached is not None and cached[0] is state and cached[1]==identity
                and cached[2]==now.tzinfo and cached[3]<=stamp<=cached[4]
                and datetime.fromtimestamp(cached[3],now.tzinfo).date()==now.date()):
            return cached[5]
        result=learning.advisory_validation_summary(state,identity,now.tzinfo,stamp)
        next_expiry=min((p["reported"]+30*86400 for p in (state or {}).get("completed",[])
                         if p.get("identity")==identity and p["reported"]+30*86400>=stamp),default=float("inf"))
        self._advisory_view_cache=(state,identity,now.tzinfo,stamp,next_expiry,result)
        return result

    def remember_advisory_outlook(self, now, outlook):
        stamp=now.timestamp()
        quality=getattr(self,"temperature_quality",{})
        room=self.val("room")
        observed=self.independent_temperature_at(stamp,quality.get("primary_reported_at"),room)
        self.memory["advisory_validation"]=learning.advisory_validation_update(
            self.memory.get("advisory_validation"),stamp,self._advisory_identity(),outlook=outlook,
            persistence_temperature=room if observed is not None else None)

    def _monitor_learning(self, reported):
        checkpoint=self.memory.get("online_learning") or {}
        monitoring=checkpoint.get("monitoring")
        if (not monitoring or monitoring.get("observation_cohort")!=self.cfg.get("observation_cohort")
                or monitoring["version"]!=self.model.get("version")
                or not (self._power_learning_eligible() if monitoring.get("auto_power_only")
                        else self._learning_eligible())):
            return
        candidates=[record for record in self._learning_forecasts
                    if record["model"]==self.model and record["start"]>=monitoring["at"]
                    and any(abs(reported-point[0])<=min(learning.REPORT_ALIGNMENT_SECONDS,
                            record.get("report_alignment_seconds",60)) for key,point in record["points"].items()
                            if key in ("1","3"))]
        if not candidates:
            return
        measurements=list(self._learning_rows)
        checked={(r["start"],r["horizon"]):r for r in monitoring.get("checks",())}
        for snapshot in candidates:
            for row in learning.compare_frozen(
                    learning.monitored_snapshot(snapshot,checkpoint),measurements,self.climate_tz):
                if row["horizon"] in (1,3) and row["valid"]:
                    checked.setdefault((row["start"],row["horizon"]),{
                        key:row[key] for key in ("start","end","day","horizon","old_error",
                                                 "shadow_error","valid","stratum","violation")})
        monitoring["checks"]=list(checked.values())[-64:]
        reason=learning.monitored_rollback(monitoring["checks"],monitoring)
        if reason:
            self._rollback_learning(reason)


    def remember_plan_inputs(self, now, room, floor, outside, fire, weather, settings, forecast, previous):
        result = super().remember_plan_inputs(now,room,floor,outside,fire,weather,settings,forecast,previous)
        issue=number(self.memory.get("weather_at"))
        if isinstance(forecast,dict) and learning.solar_nominal_settings(settings) is not None:
            try:
                nominal=learning.project_solar_nominal(now,room,floor,outside,fire,weather,settings,forecast,self.model)
                if nominal is not None:
                    forecast["_solar_nominal_fine"]=nominal["fine"]
                    forecast["solar_nominal_curve"]=nominal["curve"]
                    forecast["solar_nominal_assumption"]="conditional_solar_same_plan_no_control_credit"
                else:
                    forecast["solar_nominal_assumption"]="unavailable_exact_trace_required"
            except (ValueError,TypeError,KeyError,ArithmeticError,MemoryError) as exc:
                forecast["solar_nominal_assumption"]="unavailable_projection_failed"
                self.log("Conditional solar outlook skipped: %s",type(exc).__name__,level="WARNING")
        elif isinstance(forecast,dict):
            try:
                preview=learning.solar_preview(now,room,floor,outside,fire,weather,issue,settings,forecast,self.model)
                if preview is not None:
                    forecast["solar_nominal_assumption"]="provisional_weather_only_no_control_credit"
                    forecast["solar_preview"]=preview
            except (ValueError,TypeError,KeyError,ArithmeticError,MemoryError) as exc:
                self.log("Provisional solar outlook skipped: %s",type(exc).__name__,level="WARNING")
        stamp = now.timestamp()
        if self._learning_current_ok and stamp-self._learning_last_issue>=10920:
            try:
                snapshot = learning.freeze_forecast(now,room,floor,outside,fire,weather,
                    issue,settings,forecast,self.model,None,self._learning_epoch)
                if snapshot:
                    self._learning_forecasts.append(snapshot)
                    self._learning_last_issue = stamp
            except Exception as exc:
                self.log("Learning evidence skipped: %s",type(exc).__name__,level="WARNING")
        return result

    def consider(self, candidate, source, apply=False, rejection=None):
        # Preserve proposal diagnostics. All parameter changes now pass one gate.
        return super().consider(candidate,source,apply=False,rejection=rejection)

    def _learning_control_eligible(self):
        manual = self.memory.get("manual_energy") or {}
        stamp=time.time()
        weather_issue=number(self.memory.get("weather_at"))
        return bool(self._writer and not self._closing and self.cfg.get("allow_actuation")
                    and not self.memory.get("state_load_error") and not self.memory.get("temporary_fallback")
                    and not getattr(self,"settings_transaction",False) and manual.get("status")!="active"
                    and self.raw("armed")=="on" and self.raw("mode")=="Автоматичне керування"
                    and not (self.command_ledger_status or {}).get("fenced",True)
                    and (self.voltage_status or {}).get("voltage_qualified") is True
                    and (getattr(self,"equipment_status",None) or {}).get("ready")
                    and self.weather and weather_issue is not None
                    and 0<=stamp-weather_issue<=learning.MAX_WEATHER_AGE
                    and self._learning_last_tick is not None and 0<=stamp-self._learning_last_tick<=45)

    def _learning_eligible(self):
        return bool(self._writer and not self._closing
                    and not self.memory.get("state_load_error")
                    and not self.memory.get("learning_storage_error")
                    and not getattr(self,"settings_transaction",False))

    def _power_learning_eligible(self):
        return (self.cfg.get("boiler_power_mode")=="auto"
                and self.cfg.get("power_accounting_method")=="kws"
                and self._learning_eligible())

    def schedule_learning(self, now):
        if self._learning_job is not None:
            if time.monotonic()-self._learning_job["started"]>120:
                self._learning_status.update(status="frozen",reason="learning_job_timeout")
            return
        previous = self.memory.get("adaptive_schedule") or {}
        auto_evidence = (self.memory.get("kws_auto_candidate") or {}).get("last_sample_at", 0.)
        if (self._learning_eligible()
                and now.timestamp() >= previous.get("at", 0.) + 7200
                and (not previous.get("at") or self._learning_last_report > previous.get("room_report", 0.)
                     or auto_evidence > previous.get("auto_evidence", 0.))):
            self.run_diagnostic("learning", self.daily_learn, slot="adaptive")

    @staticmethod
    def _historical_room_windows(hass, sources, now, latitude, longitude):
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.history import get_significant_states

        async def read_history(start, end):
            return await get_instance(hass).async_add_executor_job(partial(
                get_significant_states, hass, start, end, entity_ids=list(sources),
                include_start_time_state=False, no_attributes=True))

        windows=[]
        for offset in range(10,0,-1):
            start=(now-timedelta(days=offset)).replace(hour=22,minute=0,second=0,microsecond=0)
            end=(start+timedelta(days=1)).replace(hour=7)
            if end>now:
                continue
            geometry=solar_context(latitude,longitude,start).get("days",{})
            def night(at):
                day=geometry.get(datetime.fromtimestamp(at,now.tzinfo).date().isoformat())
                return bool(day and (at<=day["sunrise"] or at>=day["sunset"]))
            if not geometry:
                continue
            # This loader is called from the learning worker, not the HA loop.
            # Route SQLite work to Recorder's executor, never the general pool.
            pending=asyncio.run_coroutine_threadsafe(
                read_history(start-timedelta(hours=2),end),hass.loop)
            try:
                records=pending.result(timeout=10)
            except Exception:
                pending.cancel()
                raise
            series=[[(row.last_updated.timestamp(),number(row.state)) for row in records.get(entity,())]
                    for entity in sources]
            windows.extend(learning.historical_room_windows(series,start.timestamp(),end.timestamp(),night,now.tzinfo))
        return windows

    def daily_learn(self, kwargs=None, *, slot=None, **extra):
        if self._learning_job is not None or self.memory.get("state_load_error") or (not self._learning_rows and
                not (self.memory.get("power_calibrations") or {}).get("candidates")):
            return
        now=self.now()
        self.memory["last_analysis"]=now.isoformat()
        eligible=self._learning_eligible()
        auto=self.cfg.get("boiler_power_mode")=="auto"
        power_eligible=self._power_learning_eligible() if auto else eligible
        issued=dict(id=uuid4().hex,model=dict(self.model),started=time.monotonic(),
                    generation=self._learning_generation,
                    mode=self.cfg.get("boiler_power_mode","unconfirmed"),
                    active_power=deepcopy(self.memory.get("kws_forecast_profile")),
                    equipment=self.memory.get("equipment_version",0),
                    cohort=self.cfg.get("observation_cohort"),
                    settings_revision=self.memory.get("system_settings_revision",0),
                    prior_model=deepcopy((self.memory.get("online_learning") or {}).get("prior_model")),
                    fingerprint=(self.memory.get("online_learning") or {}).get("fingerprint"),
                    solar_risk=deepcopy(self.active_solar_risk_certificate()),
                    schedule=dict(at=now.timestamp(), slot=slot,
                                  room_report=self._learning_last_report,
                                  auto_evidence=(self.memory.get("kws_auto_candidate") or {}).get("last_sample_at", 0.)))
        self._learning_job=issued
        if slot:
            # Back off even when submission fails. A learner failure must not
            # turn the regular control tick into a retry loop.
            previous = self.memory.get("adaptive_schedule") or {}
            self.memory["adaptive_schedule"]={**previous, **issued["schedule"]}
        self._learning_status.update(status="evaluating",reason="scheduled_evaluation")
        try:
            cohort = self.cfg.get("observation_cohort")
            evidence_name = f"online_learning_house_loss-{cohort}.json" if cohort else "online_learning_house_loss.json"
            history_loader=None
            if self.cfg.get("room") and all(self.cfg.get(key) for key in ("return","outside","fireplace")):
                config=self.hass.config
                history_loader=partial(self._historical_room_windows,self.hass,
                    (self.cfg["room"],self.cfg["return"],self.cfg["outside"],self.cfg["fireplace"]),
                    now,config.latitude,config.longitude)
            self.submit_to_executor(learning.run_learning,self.directory/evidence_name,
                tuple(self._learning_rows),tuple(self._learning_forecasts),issued["model"],
                deepcopy(self.memory.get("online_learning") or {}),now,eligible,
                dict(mode=self.cfg.get("boiler_power_mode","unconfirmed"),equipment=issued["equipment"],
                     eligible=power_eligible,calibrations=deepcopy(self.memory.get("power_calibrations") or {}),
                     active=deepcopy(self.memory.get("kws_forecast_profile")),
                     solar_risk=issued["solar_risk"]),history_loader,
                callback=self._learning_finished,job_id=issued["id"])
        except Exception as exc:
            self._learning_job=None
            self._learning_status.update(status="frozen",reason="learning_submit_failed")
            self.log("Scheduled learning unavailable: %s",type(exc).__name__,level="WARNING")

    def _learning_finished(self, data):
        issued=self._learning_job
        if not issued or data.get("job_id")!=issued["id"]:
            return
        self._learning_job=None
        result=data["result"]
        checkpoint=self.memory.setdefault("online_learning",{})
        monitoring=checkpoint.get("monitoring")
        if (monitoring and monitoring.get("incremental") and result.get("_monitoring_checks")
                and issued["model"]==self.model and monitoring["version"]==self.model.get("version")
                and issued["cohort"]==self.cfg.get("observation_cohort")
                and issued["fingerprint"]==checkpoint.get("fingerprint")
                and monitoring.get("observation_cohort")==self.cfg.get("observation_cohort")):
            joined={(r["start"],r["horizon"]):r for r in
                    [*monitoring.get("checks",()),*result["_monitoring_checks"]]}
            monitoring["checks"]=sorted(joined.values(),key=lambda r:r["end"])[-64:]
        schedule=issued.get("schedule") or {}
        if schedule.get("slot"):
            self.memory["adaptive_schedule"]=dict(schedule,completed_at=self.now().isoformat())
        self._learning_status={k:v for k,v in result.items()
                               if k in ("status","reason","metrics","independent_windows","qualified_minutes",
                                        "verified_reports","rejection_counts","current_reasons","eligibility_counts",
                                        "analysis_status","analysis_blockers","parameter_support","solar","solar_prospective","solar_weather","history_seed","measured_replay","replay_version",
                                        "solar_rejections")}
        self._learning_status["base_version"]=issued["model"].get("version")
        if result.get("power_learning") is not None:
            self.memory.setdefault("online_learning",{})["power_learning"]=result["power_learning"]
        self._apply_learning_result(issued,result)
        self._finish_auto_candidate_review(issued,result)
        self._update_solar_credit(issued,result)
        self._store_solar_risk_candidate(issued,result)
        if self._learning_status.get("status") not in ("accepted","rolled_back"):
            checkpoint=self.memory.setdefault("online_learning",{})
            checkpoint["changes_history"]=self._learning_history(
                checkpoint,self._learning_status["status"],self._learning_status.get("reason"))

    def _finish_auto_candidate_review(self, issued, result):
        candidate=self.memory.get("kws_auto_candidate") or {}
        if (not candidate or candidate.get("equipment_version")!=issued["equipment"]
                or self.cfg.get("boiler_power_mode")!="auto"):
            return
        evaluation=result.get("power_learning") or {}
        applied=self.memory.get("kws_forecast_profile") or {}
        reviewed=(evaluation.get("status")=="rejected" or evaluation.get("reason")=="kws_profile_unchanged"
                  or (result.get("proposed_power") and applied.get("physical_mode")=="auto"
                      and applied.get("training_until")==candidate.get("training_until")))
        if reviewed:
            self.memory["kws_auto_candidate_after"]={str(issued["equipment"]):candidate["last_sample_at"]}
            self.memory.pop("kws_auto_candidate",None)

    def active_solar_risk_certificate(self):
        checkpoint=self.memory.get("online_learning") or {}
        certificate=checkpoint.get("solar_risk_candidate") or {}
        identity=self._advisory_identity()[:3]
        coefficient=number(certificate.get("coefficient"))
        if (certificate.get("observation_cohort")==self.cfg.get("observation_cohort")
                and certificate.get("identity")==identity and certificate.get("status")=="holdout_passed"
                and type(certificate.get("comfort_credit")) is bool
                and number(certificate.get("stored_at")) is not None
                and certificate["stored_at"]>=checkpoint.get("evidence_after",0)
                and coefficient is not None and 0<coefficient<=.8):
            if certificate["comfort_credit"] and (number(certificate.get("nominal_at")) is None
                    or certificate.get("nominal_revoked_at") is not None
                    or (certificate.get("nominal_validation") or {}).get("status")!="passed"):
                return {}
            return certificate
        return {}

    def _store_solar_risk_candidate(self, issued, result):
        """Persist evaluated solar evidence, not an authorization to heat less."""
        solar=result.get("solar") or {}
        if (result.get("proposed") or result.get("proposed_power") or result.get("rollback")
                or solar.get("risk_eligible") is not True or solar.get("status")!="holdout_passed"
                or issued["model"]!=self.model or issued["generation"]!=self._learning_generation
                or issued["equipment"]!=self.memory.get("equipment_version",0)
                or time.monotonic()-issued["started"]>120 or not self._learning_control_eligible()):
            return
        identity=[self.model.get("version"),issued["equipment"],self.cfg.get("boiler_power_mode","unconfirmed")]
        coefficient=number(solar.get("coefficient"))
        if solar.get("identity")!=identity or coefficient is None or not 0<coefficient<=.8:
            return
        checkpoint=self.memory.setdefault("online_learning",{})
        old=checkpoint.get("solar_risk_candidate")
        if old and old.get("observation_cohort")==self.cfg.get("observation_cohort") and (old.get("holdout_end",0)>=solar.get("holdout_end",0)
                    or self.now().timestamp()<old.get("nominal_frozen_until",0)
                    or old.get("nominal_revoked_at",0)>=solar.get("holdout_end",0)):
            return
        checkpoint["solar_risk_candidate"]={**solar,"comfort_credit":False,
            "observation_cohort":self.cfg.get("observation_cohort"),"stored_at":self.now().timestamp()}
        try:
            self.save()
        except (OSError,TypeError,ValueError,MemoryError):
            if old is None:checkpoint.pop("solar_risk_candidate",None)
            else:checkpoint["solar_risk_candidate"]=old
            self._learning_status["solar"]={**solar,"status":"storage_failed"}
            return
        self.next_compute=0

    def _update_solar_credit(self, issued, result):
        """One fixed coefficient; guarded promotion or safety rollback."""
        report=result.get("solar_prospective") or {}
        active=self.active_solar_risk_certificate()
        if (not active or active!=issued.get("solar_risk")
                or issued["model"]!=self.model or issued["generation"]!=self._learning_generation
                or issued["equipment"]!=self.memory.get("equipment_version",0)
                or time.monotonic()-issued["started"]>120
                or self.memory.get("state_load_error") or getattr(self,"settings_transaction",False)
                or report.get("identity")!=active["identity"]
                or report.get("coefficient")!=active["coefficient"]):
            return
        stamp=self.now().timestamp()
        checkpoint=self.memory["online_learning"]
        next_certificate=dict(active)
        if (report.get("status")=="passed" and not active["comfort_credit"]
                and active.get("nominal_revoked_at") is None
                and report.get("issued_after")==active["stored_at"]
                and not result.get("proposed") and not result.get("proposed_power") and not result.get("rollback")
                and stamp>=checkpoint.get("frozen_until",0)
                and self._learning_control_eligible()):
            next_certificate.update(comfort_credit=True,nominal_at=stamp,
                                    nominal_validation=deepcopy(report))
        elif (report.get("status")=="rollback_required" and active["comfort_credit"]
                and report.get("issued_after")==active.get("nominal_at")):
            # A conservative removal of credit needs no actuator permission,
            # but the exact issued identity and successful durable write do.
            next_certificate.update(comfort_credit=False,nominal_revoked_at=stamp,
                nominal_frozen_until=stamp+7*86400,
                nominal_rollback_reason=report.get("rollback_reason"))
        else:
            return
        checkpoint["solar_risk_candidate"]=next_certificate
        try:
            self.save()
        except (OSError,TypeError,ValueError,MemoryError):
            checkpoint["solar_risk_candidate"]=active
            self._learning_status["solar_prospective"]={**report,"status":"storage_failed"}
            return
        self.next_compute=0

    def _apply_learning_result(self, issued, result):
        if not (result.get("proposed") or result.get("proposed_power") or result.get("rollback")):
            return
        checkpoint=self.memory.get("online_learning") or {}
        now=self.now()
        proposed_power=result.get("proposed_power") or {}
        auto_power_only=(proposed_power.get("physical_mode")=="auto" or
                         result.get("rollback") and (checkpoint.get("monitoring") or {}).get("auto_power_only"))
        if (time.monotonic()-issued["started"]>120 or issued["model"]!=self.model
                or issued["equipment"]!=self.memory.get("equipment_version",0)
                or issued["mode"]!=self.cfg.get("boiler_power_mode","unconfirmed")
                or issued["cohort"]!=self.cfg.get("observation_cohort")
                or issued["settings_revision"]!=self.memory.get("system_settings_revision",0)
                or issued["prior_model"]!=checkpoint.get("prior_model")
                or issued["fingerprint"]!=checkpoint.get("fingerprint")
                or issued["active_power"]!=self.memory.get("kws_forecast_profile")
                or not self._learning_eligible()
                or bool(proposed_power) and auto_power_only and not self._power_learning_eligible()):
            self._learning_status.update(status="frozen",reason="learning_inputs_changed")
            return
        if result.get("rollback"):
            self._rollback_learning(result["reason"])
        elif (result.get("evidence_fingerprint")!=checkpoint.get("last_rejected_evidence")
              and (learning.power_promotion_allowed(self.model,result["proposed_power"],result["evidence"],
                        checkpoint,now,self.cfg.get("boiler_power_mode","unconfirmed"),issued["equipment"])
                   if result.get("proposed_power") else
                   learning.promotion_allowed(self.model,issued["model"],result["proposed"],
                        result["evidence"],checkpoint,now,legacy_day=self.memory.get("learning_day")))):
            old=dict(self.model)
            version=max(old["version"],checkpoint.get("generation",0))+1
            new={**old,**(result.get("proposed") or {}),"version":version}
            next_checkpoint={**checkpoint,"generation":version,"promotion_day":now.date().isoformat(),
                "daily_baseline":old,"prior_model":old,"fingerprint":result["evidence_fingerprint"],
                "restored_learning_success":deepcopy(self.memory.get("learning_success")),
                "monitoring":dict(version=version,at=now.timestamp(),strata=result["evidence"]["strata"],
                                  observation_cohort=self.cfg.get("observation_cohort"),
                                  auto_power_only=bool(auto_power_only),
                                  cooling_update=result["evidence"].get("cooling_update",False),
                                  incremental=result["evidence"].get("incremental",False)),
                "metrics":result["metrics"],"last_successful_learning":now.isoformat(),
                "previous_plan_id":(self.memory.get("plan_reference") or {}).get("plan_id"),
                "rollback_reason":None}
            if result.get("proposed_power"):
                next_checkpoint["pending_kws_profile"]=result["proposed_power"]
            if result["evidence"].get("incremental"):
                next_checkpoint["adaptive_watermarks"]={**(checkpoint.get("adaptive_watermarks") or {}),
                                                         **result["evidence"]["watermarks"]}
                next_checkpoint["last_incremental_at"]=now.timestamp()
                # A regular update isn't the daily full-model certification.
                next_checkpoint["promotion_day"]=checkpoint.get("promotion_day")
            self._commit_learning_model(new,next_checkpoint,"accepted",
                "incremental_temperature_update" if result["evidence"].get("incremental") else
                "kws_independent_thermal_holdout" if result.get("proposed_power") else "independent_holdout_passed")
        else:
            self._learning_status.update(status="rejected",reason="promotion_limits_or_prior_evidence")

    def _learning_history(self, checkpoint, status, reason, model=None):
        stamp=self.now().timestamp()
        model=self.model if model is None else model
        metrics=self._learning_status.get("metrics",{})
        row=dict(at=stamp,status=status,reason=reason,version=model.get("version"),
                 windows=self._learning_status.get("independent_windows"),
                 minutes=self._learning_status.get("qualified_minutes"),
                 changes={k:[self.model[k],model[k]] for k in learning.FIT_FIELDS
                          if k in self.model and k in model and self.model[k]!=model[k]},
                 mae={h:[metrics[h].get(side,{}).get("mae") for side in ("old","new")]
                      for h in ("1","3") if h in metrics})
        history=[event for event in checkpoint.get("changes_history",())
                 if stamp-30*86400<=event["at"]<=stamp]
        return (history+[row])[-96:]

    def _commit_learning_model(self, model, checkpoint, status, reason):
        """Commit the model and its rollback evidence at one filesystem boundary."""
        history=self._learning_history(checkpoint,status,reason,model)
        checkpoint={**checkpoint,"changes_history":history,
                    "drift_ledger":learning.drift_checkpoint(checkpoint,model,history[-1]["at"],history[-1])}
        if status=="accepted":
            row=history[-1]
            incremental=(checkpoint.get("monitoring") or {}).get("incremental")
            fit={key:dict(windows=v["windows"],minutes=v["minutes"],
                          mae_before=v["old"]["mae"],mae_after=v["new"]["mae"])
                 for key,v in checkpoint.get("metrics",{}).get("incremental",{}).items()} if incremental else {}
            checkpoint["last_applied"]=dict(at=row["at"],version=row["version"],
                kind="incremental" if incremental else "auto" if reason=="kws_independent_thermal_holdout" else "independent",
                changes=[dict(parameter=k,before=v[0],after=v[1]) for k,v in row["changes"].items()],fit=fit)
            checkpoint["prior_kws_profile"]=deepcopy(self.memory.get("kws_forecast_profile"))
        values={**self.memory,"model":model,"weather":self.weather,"online_learning":checkpoint,
                "previous_model":dict(self.model),"predictions":[],"hour_errors":[]}
        if status=="accepted" and (checkpoint.get("monitoring") or {}).get("incremental"):
            values["hour_errors"]=list(self.memory.get("hour_errors",()))[-48:]
        profile=self.memory.get("kws_forecast_profile")
        if status=="accepted":
            profile=checkpoint.pop("pending_kws_profile",profile)
            if profile and profile.get("thermal_model_version")==self.model.get("version"):
                profile={**profile,"thermal_model_version":model["version"]}
        elif status=="rolled_back":
            profile=checkpoint.pop("prior_kws_profile",None)
        if profile and profile.get("equipment_version")!=self.memory.get("equipment_version",0):
            profile=None
        if profile or "kws_forecast_profile" in self.memory:
            values["kws_forecast_profile"]=profile
            values["power_calibrations"]=retain_kws_profile(values.get("power_calibrations"),profile,model,
                                                           self.memory.get("equipment_version",0))
        values.pop("pending_model",None)
        if status=="accepted":
            values["learning_success"]=dict(time=checkpoint["last_successful_learning"],
                model_version=model["version"],source="timestamp_aligned")
        else:
            values["learning_success"]=checkpoint.get("restored_learning_success")
            values.pop("previous_model",None)
        # Pending physical command and energy ledgers remain untouched.
        temporary=None
        try:
            staging=Path(getattr(self,"cfg",{}).get("atomic_staging_dir") or self.statefile.parent)
            with NamedTemporaryFile(mode="w",dir=staging if staging.is_dir() else self.statefile.parent,prefix=".learning-state-",delete=False) as stream:
                temporary=Path(stream.name)
                json.dump(values,stream,ensure_ascii=False,allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary,self.statefile)
        except (OSError,TypeError,ValueError,MemoryError) as exc:
            self._learning_status.update(status="frozen",reason="model_commit_failed")
            self.log("Learning state could not be committed: %s",type(exc).__name__,level="WARNING")
            return False
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        self.model=model
        self.last_saved_at=time.time()
        self.memory.update(values)
        self.memory.pop("pending_model",None)
        if status=="rolled_back":
            self.memory.pop("previous_model",None)
        self._learning_status.update(status=status,reason=reason)
        self.next_compute=0
        return True

    def _rollback_learning(self, reason):
        checkpoint=self.memory.get("online_learning") or {}
        previous=checkpoint.get("prior_model") or self.memory.get("previous_model")
        if not previous or previous.get("validated") is not True or not self._learning_eligible():
            self._learning_status.update(status="frozen",reason="rollback_baseline_unavailable")
            return
        updated={**checkpoint,"prior_model":None,"monitoring":None,
                 "rollback_reason":reason,"frozen_until":self.now().timestamp()+7*86400,
                 "generation":max(self.model["version"],checkpoint.get("generation",0)),
                 "last_rejected_evidence":checkpoint.get("fingerprint"),
                 "evidence_after":self.now().timestamp(),
                 "last_successful_learning":(checkpoint.get("restored_learning_success") or {}).get("time")}
        if self._commit_learning_model(dict(previous),updated,"rolled_back",reason):
            self._learning_generation+=1

    def rollback(self, entity, attribute, old, new, kwargs=None, **extra):
        self._rollback_learning("manual_rollback")

    def attach_command_ledger(self, ledger, status):
        self.command_ledger = ledger
        self.command_ledger_status = status

    def update_in_progress(self):
        # Marketplace unload/reload revokes this bridge before replacing code.
        return False

    ARCHIVE_MAINTENANCE_INTERVAL = 900
    ARCHIVE_CLOSE_TIMEOUT = 4.

    def schedule_archive_maintenance(self, stamp):
        """Use the existing tick only to dispatch a bounded cold archive job."""
        if (self._closing or not self._running or not self._writer
                or self._backup_pause.is_set() or self._archive_worker_active
                or stamp < self._archive_next_at or self._archive_job is not None
                or self._kws_idle_since is None or stamp-self._kws_idle_since < 60
                or self._learning_job is not None or any(not job.get("completed")
                    for job in getattr(self,"calculation_jobs",{}).values())):
            return
        journal=getattr(self,"decision_journal",None)
        if journal is None:
            return

        def launch():
            if (self._closing or not self._running or not self._writer or self._archive_job is not None
                    or self._backup_pause.is_set() or self._archive_worker_active):
                return
            self._archive_next_at=stamp+self.ARCHIVE_MAINTENANCE_INTERVAL
            self._archive_stop.clear()
            self._archive_job=self.hass.async_create_task(
                self._maintain_archive(journal,stamp),"Heating AI cold archive maintenance")
        self._on_loop(launch)

    def _archive_worker(self,journal,stamp):
        # Ownership is tied to the actual executor thread, not a cancellable
        # asyncio future. A worker queued behind shutdown cannot enter.
        with self._archive_lease_lock:
            if self._archive_stop.is_set() or self._backup_pause.is_set() or self._closing or self._archive_worker_active:
                return dict(status="stopped",snapshots=0)
            self._archive_worker_active=True
        try:
            return journal.compact_cold_snapshot_batch(stamp,allow_remove=True,stop=self._archive_stop)
        finally:
            with self._archive_lease_lock:
                self._archive_worker_active=False
                lease,self._archive_deferred_lease=self._archive_deferred_lease,None
            if lease is not None:
                lease.close()

    def close_archive_lease(self,lease):
        # Even repeated cancellation cannot unlock a live archive writer.
        # Transfer the open file to the worker on timeout; a new writer will
        # fail the existing nonblocking flock until the old worker exits.
        self._archive_stop.set()
        with self._archive_lease_lock:
            if self._archive_worker_active:
                self._archive_deferred_lease=lease
                return
        lease.close()

    async def _maintain_archive(self,journal,stamp):
        try:
            result=await self.hass.async_add_executor_job(self._archive_worker,journal,stamp)
            journal.cold_pack_maintenance=dict(at=stamp,**result)
        except asyncio.CancelledError:
            self._archive_stop.set()
            raise
        except Exception as exc:
            journal.cold_pack_maintenance=dict(at=stamp,status="deferred",reason=type(exc).__name__)
            self.log("Cold archive maintenance deferred: %s",type(exc).__name__,level="WARNING")
        finally:
            self._archive_job=None

    async def async_close(self):
        self._closing=True
        self._writer=False
        self._archive_stop.set()
        job=self._archive_job
        if job is not None:
            done,_=await asyncio.wait({job},timeout=self.ARCHIVE_CLOSE_TIMEOUT)
            if not done:
                self.log("Cold archive shutdown budget reached; writer lease retained until executor exits",level="WARNING")
        await super().async_close()

    def tick(self, kwargs=None, **extra):
        """Recover on the existing tick; never create another polling task."""
        try:
            equipment = self._on_loop(self.async_kws_status)
            signature = (equipment["reason"], equipment.get("kws_fault"),
                         (self.voltage_status or {}).get("status"))
            if signature != getattr(self, "_equipment_signature", None):
                journal = getattr(self, "decision_journal", None)
                if journal:
                    journal.append(dict(event="equipment_transition", before=getattr(self, "_equipment_signature", None),
                        after=signature, voltage=self.voltage_status, equipment=equipment), stamp=time.time())
                self._equipment_signature = signature
            self._reconcile_writer_fence()
            if self.cfg.get("kws_auto_restore") == "enabled" and self.kws_restore.outage_at is not None:
                self._try_kws_restore()
            if self._voltage_restore_ticket is not None:
                self._try_voltage_restore()
        except Exception as exc:
            self.record_failure("ledger_recovery", exc)
        try:
            self._manual_upper_tick_seen = False
            result = super().tick(kwargs, **extra)
            if (not self._manual_upper_tick_seen and self.raw("mode") == MANUAL_UPPER_MODE
                    and not self.update_in_progress()):
                self._apply_manual_upper()
            # Only continuous observed idle, spanning the meter report,
            # authorizes a previously reported KWS baseline.
            observed_idle = (getattr(self, "power_source", "") == "kws_phases"
                and getattr(self, "power_quality", "") == "measured"
                and getattr(self, "current_power_w", None) is not None
                and self.current_power_w < 500
                and self.memory.get("last_command") != "heat"
                and self.grid_state() == "on"
                and time.time() - (getattr(self, "power_observation", {}) or {}).get("at", 0) <= 30)
            if observed_idle:
                if self._kws_idle_since is None:
                    self._kws_idle_since = time.time()
            else:
                self._kws_idle_since = None
                if self._archive_job is not None:
                    self._archive_stop.set()
            self.schedule_archive_maintenance(time.time())
            return result
        finally:
            # An unconfirmed manual-only STOP must be retried on subsequent
            # ticks, not accidentally held by the normal minimum-on timer.
            now = time.time()
            scheduled = any(s["start"] <= now < s["end"] for s in
                            self.memory.get("planned_heat_segments", []))
            if self.memory.get("last_command") != "heat" or scheduled:
                self._manual_energy_ending = False

    def _manual_kws_snapshot(self):
        """Read raw KWS without touching energy counters."""
        def read():
            row = self.hass.states.get("sensor.energy_meter_kotel_energiia")
            power = self.hass.states.get("sensor.heating_power_confirmed")
            if row is None or row.attributes.get("unit_of_measurement") != "kWh":
                return None, None, None
            try:
                value = float(row.state)
            except (ValueError, TypeError):
                value = None
            idle_since = None
            if (power is not None and power.attributes.get("measurement_basis") == "kws_phases"
                    and power.attributes.get("power_quality") == "measured"
                    and number(power.state) is not None and number(power.state) < 500
                    and self.memory.get("last_command") != "heat"):
                idle_since = self._kws_idle_since
            return value, row.last_reported.timestamp(), idle_since
        return self._on_loop(read)

    def _manual_verified_power(self, stamp):
        """Qualified independent KWS A/B/C power; never nominal/fallback watts."""
        observation = getattr(self, "power_observation", {}) or {}
        sources = observation.get("source_quality") or {}
        fresh = all(
            sources.get("sensor.energy_meter_kotel_potuzhnist_"+phase, {}).get("quality") == "measured"
            and type(sources.get("sensor.energy_meter_kotel_potuzhnist_"+phase, {}).get("value_reported_at")) in (int, float)
            and -5 <= stamp-sources["sensor.energy_meter_kotel_potuzhnist_"+phase]["value_reported_at"] <= manual_energy.MAX_POWER_AGE
            for phase in "abc")
        if not (fresh and observation.get("policy") == "kws" and
                observation.get("quality") == "measured"):
            return None, None
        return observation.get("watts"), observation.get("at")

    def manual_energy_snapshot(self):
        return dict(self.memory.get("manual_energy") or {"status": "idle"})

    def publish_manual_energy(self):
        session = self.manual_energy_snapshot()
        self.publish("sensor.heating_manual_energy", session.get("status", "idle"),
                     friendly_name="Клімат — додатковий нагрів",
                     **{k: v for k, v in session.items() if k != "status"})

    def start_manual_energy(self, target):
        if self.memory.get("manual_energy", {}).get("status") == "active":
            raise ValueError("already_active")
        def refuse(reason):
            raise ValueError("safety_blocked: "+reason)
        if not self._writer or self._closing:
            refuse("Контролер не має права команд або завершує роботу")
        if self.cfg.get("power_accounting_method") != "kws":
            refuse("Не обрано прямий облік KWS")
        if not self.cfg.get("allow_actuation") or self.raw("armed") != "on":
            refuse("Керування обладнанням не дозволено")
        if self.raw("mode") != "Автоматичне керування":
            refuse("Обрано режим без автоматичного керування Heating AI")
        if self.memory.get("temporary_fallback"):
            refuse("Тимчасове штатне AUTO: очікуємо відновлення контролера")
        if self.grid_state() != "on":
            refuse("Електромережа відсутня або не підтверджена")
        if (self.command_ledger_status or {}).get("fenced", True):
            refuse("Журнал команд: очікуємо підтверджене безпечне вимкнення")
        voltage = self._on_loop(self.async_voltage_status)
        if not voltage["voltage_qualified"]:
            refuse(voltage.get("reason") or "Напруга не підтверджена")
        equipment = self._on_loop(self.async_kws_status)
        if not equipment.get("ready"):
            refuse(equipment.get("reason_text") or equipment.get("reason") or "KWS не готовий")
        if not self.model.get("validated"):
            refuse("Теплова модель ще не підтверджена")
        room = self.source_temperature()[0]
        if room is None:
            raise ValueError("temperature_guard: Немає підтвердженої температури будинку")
        upper = self.active_upper()
        if room >= upper:
            raise ValueError(f"temperature_guard: Температура будинку {room:.2f} °C; верхня межа {upper:g} °C")
        # An explicit measured-energy request overrides the schedule only.
        # All real supply, voltage, KWS, temperature and authority checks above remain.
        value, reported_at, idle_since = self._manual_kws_snapshot()
        now = time.time()
        limit = manual_energy.watchdog_minutes(target, self.val("session_limit", 180))
        try:
            session = manual_energy.start(target, value, reported_at, now, limit, idle_since)
        except ValueError as exc:
            if str(exc) not in ("counter_invalid", "counter_baseline_stale"):
                raise
            # Same independently measured phase power already used for live KWS
            # progress; never accept unknown, stale, or estimated phase data.
            watts, measured_at = self._manual_verified_power(now)
            if watts is None:
                raise
            session = manual_energy.start_power_only(target, watts, measured_at, now, limit)
        session["origin_was_idle"] = self.memory.get("last_command") != "heat"
        self.memory["manual_energy"] = session
        self._kws_idle_since = None
        # Preserve historical queues and predictions, but do not score a
        # pre-existing automatic forecast against a user-requested session.
        for pending in self.memory.get("predictions", []):
            if isinstance(pending, dict):
                pending["manual_invalid"] = True
        for pending in self.memory.get("reserve_predictions", []):
            if isinstance(pending, dict):
                pending["valid"] = False
                reasons = pending.setdefault("reasons", [])
                if "manual_extra_request" not in reasons:
                    reasons.append("manual_extra_request")
        self._manual_energy_ending = False
        self.save()
        self.publish_manual_energy()
        return self.manual_energy_snapshot()

    def stop_manual_energy(self):
        session = self.memory.get("manual_energy")
        if session and session.get("status") == "active":
            manual_energy.finish(session, "user_stop", time.time())
            self._manual_energy_ending = True
            self.save()
        self.publish_manual_energy()
        return self.manual_energy_snapshot()

    def manual_extra_demand(self, stamp, grid, outage, room, upper, coast, permitted):
        session = self.memory.get("manual_energy")
        if not session or session.get("status") != "active":
            self.manual_energy_demand = False
            return False
        if (grid != "on" or not permitted or self.raw("mode") != "Автоматичне керування"
                or room is None or room >= upper or coast or self.memory.get("temporary_fallback")
                or (self.command_ledger_status or {}).get("fenced", True)
                or not self._on_loop(self.async_voltage_status)["voltage_qualified"]
                or not self._on_loop(self.async_kws_status).get("ready")):
            manual_energy.finish(session, "safety_stop", stamp)
        else:
            watts, measured_at = self._manual_verified_power(stamp)
            if session.get("power_only"):
                # Session started without a valid counter: only fresh three-phase
                # watts may advance it; lost measurements fail closed in 60 s.
                manual_energy.advance_power_only(session, watts, measured_at, stamp)
            else:
                value, at, _ = self._manual_kws_snapshot()
                manual_energy.advance(session, value, at, stamp)
                manual_energy.observe_power(session, watts, measured_at, stamp)
        self.manual_energy_demand = session.get("status") == "active"
        if not self.manual_energy_demand:
            self._manual_energy_ending = True
            self.save()
        self.publish_manual_energy()
        return self.manual_energy_demand

    def manual_energy_command(self, action, target=None):
        if action in ("start","stop"):
            self._revoke_voltage_restore()
        if action == "start":
            self.start_manual_energy(target)
        elif action == "stop":
            self.stop_manual_energy()
        else:
            raise ValueError("invalid_action")
        self.tick()
        return self.manual_energy_snapshot()

    def manual_kws_changed(self, *args):
        if self.memory.get("manual_energy", {}).get("status") == "active":
            self.tick()

    def listen_event(self, function, event_name, **kwargs):
        # Production settings are accepted only through the authenticated
        # administrator WebSocket command, never an unauthenticated HA event.
        if event_name == "heating_system_settings":
            return None
        return super().listen_event(function, event_name, **kwargs)

    def native_settings_snapshot(self):
        receipt = getattr(self, "system_settings_result",
                          self.memory.get("system_settings_receipt", {}))
        return dict(version=[1, 0],
            values={field["key"]:(wire_values(field.get("value"))
                    if field["key"] == "power_inlet_config" else
                    "0" if field.get("value") == 0 else field.get("value"))
                    for field in system_fields(self.cfg, self.model)},
            revision=self.memory.get("system_settings_revision", 0),
            persisted_revision=self.memory.get("system_settings_persisted_revision",
                                               self.memory.get("system_settings_revision", 0)),
            **receipt)

    def apply_native_settings(self, data):
        self.system_settings_changed("authenticated_native_api", data, {})
        return self.native_settings_snapshot()

    def load_state(self):
        state = super().load_state()
        if state.get("state_load_error") or "model" not in state or "house_loss_migration" in state:
            return state
        model = state["model"]
        checkpoint = state.get("online_learning") or {}
        # The structural parameters are retained. A new numerical revision
        # separates forecasts and validation made under the previous equation.
        previous = {"model": model}
        for key in ("previous_model", "online_learning", "adaptive_schedule", "learning_success",
                    "hour_errors", "reserve_errors", "weather_residual", "solar_observer",
                    "kws_forecast_profile"):
            if key in state:
                previous[key] = state.pop(key)
        state["model"] = {**model, "version": model["version"] + 1}
        state["online_learning"] = {key:checkpoint[key] for key in (
            "changes_history", "drift_ledger", "last_applied", "frozen_until", "rollback_reason", "promotion_day",
        ) if key in checkpoint}
        # Keep the last operational reserve while the new forecast builds
        # its own evidence. Old errors stay outside current accuracy metrics.
        state["house_loss_migration"] = {
            "previous": previous,
            "upper_margin": reliability(previous.get("hour_errors", []))["upper_margin"],
        }
        # The existing atomic state save commits both the marker and all fields.
        return state

    def initialize(self):
        super().initialize()
        self.memory.pop("pending_model",None)
        self._native_solar_fit=False
        checkpoint=self.memory.get("online_learning") or {}
        self.memory["online_learning"]={**checkpoint,"drift_ledger":learning.drift_checkpoint(checkpoint,self.model,time.time(),reconcile_legacy=True)}
        if checkpoint.get("rollback_reason"):
            self._learning_status=dict(status="rolled_back",reason=checkpoint["rollback_reason"])
        # Preserve all learned data and counters; old in-flight commands cannot
        # confer ownership after a process and platform migration.
        if not self.memory.get("native_runtime_initialized"):
            self.memory["owned"] = False
            for key in ("temporary_fallback", "recovering_from_fallback",
                        "expected_mode", "expected_setpoint", "once"):
                self.memory.pop(key, None)
            self.memory["native_runtime_initialized"] = True
        session = self.memory.get("manual_energy")
        if session and session.get("status") == "active":
            manual_energy.finish(session, "controller_restart", time.time())
            self.save()
        self._remember_manual_snapshot()
        self.listen_state(self.manual_kws_changed, "sensor.energy_meter_kotel_energiia", attribute="all")
        self.publish_manual_energy()
        # A fence is durable safety state, but the one-shot recovery guard is
        # runtime state. Reset only the guard on each fresh native runtime so
        # a fence created by an older process can be reconciled once after
        # restart. The ledger itself remains authoritative and the recovery
        # still requires automatic mode before issuing the safe STOP.
        self.memory.pop("fence_recovery_tick_seen", None)
        self.memory.pop("fence_recovery_attempted", None)
        self._fence_recovery_attempted = False
        self.memory["command_generation"] = self.memory.get("command_generation", 0)+1
        self.save()
        for entity in (self.args["armed"], self.args["mode"]):
            self.listen_state(self.manual_intent_changed, entity, attribute="all")
        for entity in (self.args.get("fan_control"), self.args.get("fan_mode")):
            if entity:
                self.listen_state(self.fan_permission_changed, entity, attribute="all")
        self.listen_state(self.command_echo_changed, self.args["thermostat"], attribute="all")
        if self.args.get("fan"):
            self._remember_fan_snapshot(baseline=True)
            self.listen_state(self.fan_state_changed, self.args["fan"], attribute="all")
        for entity in self.args["voltage_entities"]:
            self.listen_state(self.voltage_changed, entity, attribute="all")
        self.listen_state(self.voltage_changed, self.args["grid_presence_helper"])
        direct, inverted = self._kws_grid_presence_binding()
        if inverted and direct != self.args["grid_presence_helper"]:
            self.listen_state(self.voltage_changed, direct)
        # Recovery is attempted from the existing periodic control tick only.
        self._on_loop(self._async_listen_kws_manual_intent)
        self._on_loop(self._async_listen_room_reports)

    @callback
    def _async_listen_kws_manual_intent(self):
        @callback
        def manual_intent(event):
            if event.context.id == self._context.id:
                return
            data = event.data
            domain, service = data.get("domain"), data.get("service") or ""
            if ((domain == "climate" and (service.startswith("set_") or service in ("turn_on", "turn_off", "toggle")))
                    or (domain == "homeassistant" and service in ("turn_on", "turn_off", "toggle"))):
                target_data = {**(data.get("service_data") or {}), **(data.get("target") or {})}
                if self._event_targets_thermostat(target_data):
                    self._blackout_manual_change_at = time.time()
                    self._cancel_manual_upper(external=True)
                    self._revoke_day_heat_ownership()
            if domain == "number" and service == "set_value":
                target = {**(data.get("service_data") or {}), **(data.get("target") or {})}
                delay_entity = self.cfg.get("kws_reset_delay_entity", "number.energy_meter_kotel_reset_delay")
                # An indirect or unresolved target may include the hardware
                # delay: never reuse a pre-write value in the current outage.
                if self._event_targets_entity(target, delay_entity):
                    self._kws_delay_observed = self._kws_delay_epoch = None
                    # A service intent can precede the device echo. Never
                    # recapture the pre-write value while that write is pending.
                    try:
                        expected = float(target.get("value"))
                        if not isfinite(expected) or not 0 <= expected <= 500:
                            expected = None
                    except (TypeError, ValueError):
                        expected = None
                    self._kws_delay_pending_write = (delay_entity,time.time(),expected)
            if data.get("domain") not in ("switch", "homeassistant") or data.get("service") not in ("turn_on", "turn_off", "toggle"):
                return
            target_data = {**(data.get("service_data") or {}), **(data.get("target") or {})}
            relay = self.cfg.get("kws_relay", "switch.energy_meter_kotel")
            if self._event_targets_entity(target_data, relay):
                # Manual ON restores supply without erasing thermostat intent.
                # Deliberate OFF/toggle cancels both protective and manual runs.
                if service != "turn_on":
                    self._cancel_manual_upper(external=True)
                    self._revoke_voltage_restore()
                self.kws_restore.manual_intent(service)
            elif service != "turn_on" and not any(key in target_data for key in
                    ("entity_id","device_id","area_id","floor_id","label_id","exclude")):
                # A targetless broad OFF/toggle cannot prove it excluded us.
                self._cancel_manual_upper(external=True)
                self._revoke_voltage_restore()
                if self.kws_restore.outage_at is not None:
                    self.kws_restore.cancel("ambiguous_manual_command")
        self._handles[uuid4().hex] = self.hass.bus.async_listen("call_service", manual_intent)

    @callback
    def _event_targets_thermostat(self, target):
        return self._event_targets_entity(target, self.args["thermostat"])

    @callback
    def _event_targets_entity(self, target, entity):
        indirect = any(k in target for k in ("device_id", "area_id", "floor_id", "label_id", "exclude"))
        direct = target.get("entity_id")
        if not indirect and direct == entity:
            return True
        # EVENT_CALL_SERVICE carries the original data, not Core's validated
        # ServiceCall data. Apply the same target normalization before matching.
        try:
            from homeassistant.helpers import config_validation as cv
        except ImportError:
            return bool(indirect or "entity_id" in target)
        normalized = dict(target)
        try:
            if "entity_id" in normalized:
                normalized["entity_id"] = cv.comp_entity_ids(direct)
            if "exclude" in normalized:
                normalized["exclude"] = cv.TARGET_EXCLUDE_SCHEMA(normalized["exclude"])
        except cv.probatio.Invalid:
            # The real Core rejects invalid targets before firing the event.
            return False
        except Exception:
            return bool(indirect or "entity_id" in target)
        direct = normalized.get("entity_id")
        ids = [direct] if isinstance(direct, str) else direct or ()
        if "all" in ids and not normalized.get("exclude"):
            return True
        if not (indirect or any(value.startswith("group.") for value in ids)):
            return entity in ids
        try:
            from homeassistant.helpers.target import TargetSelection, async_extract_referenced_entity_ids
            selection = TargetSelection(normalized)
            if "all" in ids:
                from homeassistant.helpers.target import async_extract_excluded_entity_ids
                return entity not in async_extract_excluded_entity_ids(self.hass, selection, True)
            selected = async_extract_referenced_entity_ids(self.hass, selection, True)
            return entity in (selected.referenced | selected.indirectly_referenced)
        except Exception:
            # An unresolved indirect selector cannot establish that this
            # command excluded the thermostat. Revocation never writes to it.
            return True

    def _revoke_voltage_restore(self):
        self._voltage_restore_epoch += 1
        self._voltage_restore_ticket = None

    @callback
    def _revoke_day_heat_ownership(self, *, manual_intent=True):
        self._day_heat_intent_epoch = getattr(self, "_day_heat_intent_epoch", 0) + 1
        self._revoke_voltage_restore()
        if manual_intent:
            self._day_heat_manual_hold = self.async_manual_snapshot()["signature"]

    @callback
    def _async_day_thermostat_changed(self, event):
        if event.data.get("entity_id") != self.args["thermostat"]:
            return
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if new is None or new.state in ("unknown", "unavailable"):
            self._revoke_day_heat_ownership(manual_intent=False)
            return
        context = new.context
        if context.id == self._context.id:
            return
        if (old is not None and old.attributes.get("preset_mode") != new.attributes.get("preset_mode")):
            self._blackout_manual_change_at = time.time()
            self._revoke_voltage_restore()
        if getattr(context, "user_id", None) and (old is None or old.context.id != context.id):
            self._blackout_manual_change_at = time.time()
            self._cancel_manual_upper(external=True)
            self._revoke_day_heat_ownership()
        elif (old is not None and old.state not in ("unknown", "unavailable")
                and (old.state, number(old.attributes.get("temperature")))
                    != (new.state, number(new.attributes.get("temperature")))):
            self._blackout_manual_change_at = time.time()
            if (self._manual_upper_run and self.async_voltage_status().get("voltage_qualified")
                    and self.async_kws_status().get("ready")):
                self._cancel_manual_upper(external=True)
            self._revoke_day_heat_ownership()

    @callback
    def async_manual_snapshot(self):
        """Return a live, memory-only token for the two manual permission inputs."""
        rows = []
        values = {}
        for name in ("armed", "mode"):
            entity = self.args[name]
            state = self.hass.states.get(entity)
            if state is None:
                values[name] = None
                rows.append([entity, None, None, None])
                continue
            values[name] = state.state
            rows.append([entity, state.state, getattr(state.context, "id", None),
                         state.last_updated.timestamp()])
        return {"signature": rows, **values}

    def _remember_manual_snapshot(self):
        snapshot = self._on_loop(self.async_manual_snapshot)
        previous = self.memory.get("native_manual_signature")
        if previous != snapshot["signature"]:
            self.memory["native_manual_epoch"] = self.memory.get("native_manual_epoch", 0)+1
            self.memory["native_manual_signature"] = snapshot["signature"]
        return snapshot

    @callback
    def async_fan_snapshot(self):
        def token(entity):
            state = self.hass.states.get(entity) if entity else None
            if state is None:
                return [entity, None, None, None]
            return [entity, state.state, getattr(state.context, "id", None),
                    state.last_updated.timestamp()]
        fan_entity = self.args.get("fan")
        fan = self.hass.states.get(fan_entity) if fan_entity else None
        control_entity, mode_entity = self.args.get("fan_control"), self.args.get("fan_mode")
        control = self.hass.states.get(control_entity) if control_entity else None
        mode = self.hass.states.get(mode_entity) if mode_entity else None
        return dict(
            permissions=[token(self.args.get("fan_control")), token(self.args.get("fan_mode"))],
            device=token(self.args.get("fan")), state=fan.state if fan else None,
            percentage=(fan.attributes.get("percentage") if fan else None),
            control=control.state if control else None,
            mode=mode.state if mode else None,
        )

    def _remember_fan_snapshot(self, *, baseline=False):
        snapshot = self._on_loop(self.async_fan_snapshot)
        previous = self.memory.get("native_fan_device_signature")
        external = (previous is not None and previous != snapshot["device"]
                    and snapshot["device"][2] != self._context.id)
        self.memory["native_fan_device_signature"] = snapshot["device"]
        if snapshot["control"] == "on":
            # Explicit fan controls own the device. Tuya telemetry/context
            # changes must not create an indefinite manual hold in AUTO.
            self.memory.pop("native_fan_manual_hold", None)
        elif external and not baseline:
            self.memory["native_fan_manual_epoch"] = self.memory.get("native_fan_manual_epoch", 0)+1
            self.memory["native_fan_manual_hold"] = dict(
                state=snapshot["state"], percentage=snapshot["percentage"], at=time.time())
            self.memory["fan_owned"] = False
        return snapshot

    def fan_state_changed(self, *args):
        self._remember_fan_snapshot()
        self.save()

    def fan_permission_changed(self, *args):
        self.memory["native_fan_manual_epoch"] = self.memory.get("native_fan_manual_epoch", 0)+1
        self.memory.pop("native_fan_manual_hold", None)
        self._remember_fan_snapshot(baseline=True)
        self.save()

    def manual_intent_changed(self, *args):
        self._revoke_voltage_restore()
        manual = self._remember_manual_snapshot()
        # The mode event carries explicit user selection; a restored HA
        # helper, an attribute-only update, or an old queued event cannot start.
        if len(args) >= 4:
            entity, _, old, new = args[:4]
            old_mode = old.get("state") if isinstance(old, dict) else old
            new_mode = new.get("state") if isinstance(new, dict) else new
            selection = manual["signature"][1]
            event_at = new.get("last_updated") if isinstance(new, dict) else None
            try:
                event_current = event_at is None or abs(datetime.fromisoformat(event_at.replace("Z","+00:00")).timestamp()-selection[3]) < 1e-5
            except (ValueError, TypeError, AttributeError):
                event_current = False
            if (entity == self.cfg["mode"] and new_mode == MANUAL_UPPER_MODE
                    and event_current and self._manual_upper_selection != selection
                    and old_mode in ("Автоматичне керування", "Штатний auto", "Спостереження", "Вимкнено")
                    and manual["mode"] == MANUAL_UPPER_MODE and manual["armed"] == "on"
                    and self.cfg.get("allow_actuation")):
                self._manual_upper_selection = selection
                self._manual_upper_run = dict(status="active", signature=manual["signature"],
                                              started_at=time.time(), stop_pending=False)
                self._boiler_response_token = None
                self.memory.pop("temporary_fallback", None)
                self.memory.pop("recovering_from_fallback", None)
                self.memory.pop("adaptive_night_active", None)
                # Physics can use actual measured data; pre-existing automatic
                # plan/energy forecasts must not be attributed to this request.
                for row in self.memory.get("predictions", []):
                    if isinstance(row, dict):
                        row["manual_invalid"] = True
                for row in self.memory.get("reserve_predictions", []):
                    if isinstance(row, dict):
                        row["valid"] = False
                        reasons = row.setdefault("reasons", [])
                        if "manual_extra_request" not in reasons:
                            reasons.append("manual_extra_request")
            elif manual["mode"] != MANUAL_UPPER_MODE:
                self._cancel_manual_upper()
                if self._manual_upper_run and not self._manual_upper_run.get("stop_pending"):
                    self._manual_upper_run = None
            elif self._manual_upper_run and manual["armed"] != "on":
                self._cancel_manual_upper()

        if self.memory.get("manual_energy", {}).get("status") == "active":
            self.stop_manual_energy()
        self._remember_manual_snapshot()
        self.next_compute = 0
        self.save()
        self._reconcile_writer_fence()

    def climate_changed(self, entity, attribute, old, new, kwargs=None, **extra):
        # Only the user's mode helper may switch controller modes. A Tuya
        # echo or transient thermostat drift must never select Observation.
        if (not self.memory.get("owned") or time.time() < getattr(self, "command_pending_until", 0)
                or self.memory.get("temporary_fallback")):
            return
        expected = self.memory.get("expected_mode")
        if isinstance(new, dict):
            try:
                stamp = datetime.fromisoformat(
                    (new.get("last_updated") or new.get("last_changed")).replace("Z", "+00:00")).timestamp()
            except (TypeError, ValueError, AttributeError):
                stamp = None
            target = number(self.memory.get("expected_setpoint"))
            actual = self.val("thermostat", attribute="temperature")
            if (stamp is not None and stamp <= self.memory.get("command_at", 0)
                    and self.raw("thermostat") == expected
                    and target is not None and actual is not None
                    and abs(actual-target) <= .1):
                return
        state = new.get("state") if isinstance(new, dict) else new
        target = number((new.get("attributes") or {}).get("temperature")) if isinstance(new, dict) else None
        changed = (state not in (expected, "unknown", "unavailable", None)
                   or (target is not None and target != self.memory.get("expected_setpoint")))
        if not changed:
            return
        if self.raw("mode") == "Автоматичне керування" and self.raw("armed") == "on":
            # Cancel stale confirmation and replan under unchanged KWS,
            # voltage and command-ledger guards.
            self.memory["command_generation"] = self.memory.get("command_generation", 0)+1
            self.next_compute = 0
            self.decision_event("thermostat_external_change",
                                reason="Термостат змінився; автоматичне керування збережено",
                                force=True)
        else:
            # Explicit manual choices are authoritative and never overwritten.
            self.memory["owned"] = False
            self.decision_event("manual_thermostat_change",
                                reason="Ручний режим збережено після зміни термостата",
                                force=True)
        self.save()

    def _ledger_identity(self):
        status = self.command_ledger_status
        return dict(expected_revision=status["revision"], owner_id=status["owner_id"],
                    boot_id=status["boot_id"], owner_epoch=status["owner_epoch"])

    def _equipment_action(self, domain, service, data):
        if domain == "fan":
            return "STOP" if service == "turn_off" else "HEAT"
        dispatch = getattr(self, "_dispatch_action", None)
        if dispatch in ("off", "observe", "release"):
            return "STOP"
        if service == "set_hvac_mode":
            return "STOP" if data.get("hvac_mode") == "off" else "HEAT"
        thermostat = self.hass.states.get(self.args["thermostat"])
        try:
            current = float(thermostat.attributes["current_temperature"])
            target = float(data["temperature"])
            return "HEAT" if target > current else "STOP"
        except (ValueError, TypeError, AttributeError, KeyError):
            return "HEAT"

    def equipment_command_pending(self, domain, service, data):
        if domain != "climate" or not self._pending_command_evidence:
            return False
        # Only a real OFF may supersede unresolved equipment evidence. Normal
        # setpoint/mode stages wait for echo; a repeated OFF waits too.
        if service == "set_hvac_mode" and data.get("hvac_mode") == "off":
            return any(e["service"] == "set_hvac_mode" and
                       e["data"].get("hvac_mode") == "off"
                       for e in tuple(self._pending_command_evidence.values()))
        return True

    def prepare_equipment_command(self, domain, service, data):
        if self.command_ledger is None:
            raise PermissionError("Durable command journal is unavailable")
        self._command_sequence += 1
        command_id = f"{self.command_ledger_status['boot_id'][:16]}-{self._command_sequence}"
        action = self._equipment_action(domain, service, data)
        request = dict(sequence=self._command_sequence, domain=domain, service=service,
                       entity_id=data.get("entity_id"),
                       dispatch_action=getattr(self, "_dispatch_action", None),
                       manual_epoch=self.memory.get("native_manual_epoch"),
                       values={key:value for key,value in data.items() if key != "entity_id"})
        # Snapshot the exact thermostat immediately before our voltage OFF.
        # Only the matching HA_ECHO may subsequently create a restore ticket.
        restore = None
        safety = getattr(self, "_safety_dispatch", None)
        blackout_stop = (domain == "climate" and service == "set_hvac_mode"
                         and data.get("hvac_mode") == "off" and safety
                         and safety[0] == "blackout_prepare")
        if domain == "climate" and not self._voltage_restore_dispatch and not blackout_stop:
            self._revoke_voltage_restore()
        if blackout_stop:
            # The original manual identity was captured while supply was
            # safely isolated. Keep it through the second writer check.
            restore = safety[1]
        elif (domain == "climate" and service == "set_hvac_mode"
                and data.get("hvac_mode") == "off" and safety
                and (safety[0] == "voltage" or (safety[0] == "kws"
                     and self._on_loop(self._async_known_kws_voltage_trip)))):
            restore = self._on_loop(self._async_voltage_restore_candidate)
        result = self.command_ledger.prepare(command_id, action, request,
                                             **self._ledger_identity())
        self.command_ledger_status["revision"] = result["revision"]
        if action == "STOP":
            self.command_ledger_status["fenced"] = result.get("fenced", True)
            self._pending_command_evidence.clear()
        evidence = dict(command_id=command_id, action=action, domain=domain, prepared_at=time.time(),
                        service=service, data=dict(data))
        if restore is not None:
            evidence["voltage_restore_candidate"] = restore
        if self._voltage_restore_dispatch is not None:
            evidence["voltage_restore_stop_id"] = self._voltage_restore_dispatch["stop_id"]
        if (service == "set_hvac_mode" and data.get("hvac_mode") == "auto"
                and getattr(self, "_fallback_stage", False)):
            evidence["fallback_manual_epoch"] = self.memory.get("native_manual_epoch")
        if (service == "set_hvac_mode" and data.get("hvac_mode") == "heat"
                and action == "HEAT" and getattr(self, "_dispatch_action", None) == "heat"):
            evidence["heat_manual_epoch"] = self.memory.get("native_manual_epoch")
        if "heat_manual_epoch" in evidence or "fallback_manual_epoch" in evidence:
            evidence["day_ownership"] = self._on_loop(self._day_ownership_key)
        self._pending_command_evidence[command_id] = evidence
        self.memory["native_command_evidence"] = dict(
            command_id=command_id, action=action, stage="PREPARED",
            sequence=self._command_sequence)
        return evidence

    def mark_equipment_command_sent(self, evidence):
        evidence["sent_at"] = time.time()
        revision = self.command_ledger.record_sent(
            evidence["command_id"], at=evidence["sent_at"], **self._ledger_identity())
        self.command_ledger_status["revision"] = revision
        self.memory["native_command_evidence"].update(stage="SENT", sent_at=evidence["sent_at"])

    @callback
    def async_independent_stop_seen(self, sent_at):
        """Prove a requested safe STOP from live KWS, never cached OFF alone."""
        if self.cfg.get("power_accounting_method") != "kws":
            return False
        thermostat = self.hass.states.get(self.args["thermostat"])
        if thermostat is None or thermostat.state != "off":
            return False
        if not self.async_kws_status().get("ready"):
            return False
        now = time.time()
        power_kw = 0.0
        for phase in "abc":
            volts = self.hass.states.get("sensor.energy_meter_kotel_napruga_" + phase)
            watts = self.hass.states.get("sensor.energy_meter_kotel_potuzhnist_" + phase)
            if volts is None or watts is None:
                return False
            try:
                voltage = float(volts.state)
                power = float(watts.state)
                reported = volts.last_reported.timestamp()
            except (ValueError, TypeError, AttributeError):
                return False
            if (not isfinite(voltage) or not isfinite(power)
                    or not sent_at <= reported <= now + 5
                    or now - reported > 45
                    or not 190 <= voltage <= 260
                    or not 0 <= power < 0.15):
                return False
            power_kw += power
        return power_kw < 0.15

    @callback
    def async_equipment_command_echo(self, domain, service, data, evidence=None):
        # Notifications have notification_id, not an equipment entity. They
        # cannot supply physical command evidence or enter HA StateMachine.get.
        if domain not in ("climate", "fan") or not isinstance(data.get("entity_id"), str):
            if (domain == "persistent_notification" and service == "dismiss"
                    and data.get("notification_id") == "heating_control_fault"):
                error = ((getattr(self, "memory", {}) or {}).get("diagnostic_errors") or {}).get("fallback_command")
                if error and error.get("signature") == "AttributeError: 'NoneType' object has no attribute 'lower'":
                    # This hook runs only after the blocking dismiss succeeded.
                    # Retain the incident/count; resolve its obsolete active flag.
                    error.update(active=False, recovered_at=time.time())
            return {"matched": False, "observed_at": time.time()}
        state = self.hass.states.get(data.get("entity_id"))
        matched = False
        # A completed blocking service may confirm an idempotent command even
        # when HA does not emit a new state. Later listener reconciliation must
        # be tied to this controller's context and cannot borrow a manual change.
        if state is not None and evidence is not None \
                and evidence.get("service_completed_at") is None:
            context = getattr(getattr(state, "context", None), "id", None)
            updated = getattr(state, "last_updated", None)
            if (context != self._context.id or updated is None
                    or updated.timestamp() < evidence.get("sent_at", 0)):
                return {"matched": False, "observed_at": time.time()}
        if state is not None and domain == "climate" and service == "set_hvac_mode":
            matched = state.state == data.get("hvac_mode")
            if matched and data.get("hvac_mode") == "off" and evidence is not None:
                # Service return alone cannot reconcile a pre-existing OFF display.
                sent_at = evidence.get("sent_at", float("inf"))
                matched = (state.last_reported.timestamp() >= sent_at or
                           evidence.get("service_completed_at") is not None and
                           evidence.get("independent_off_verified_at", -1) >= sent_at)
            if matched and data.get("hvac_mode") == "heat" \
                    and ((evidence or {}).get("action") == "STOP"):
                try:
                    current = float(state.attributes.get("current_temperature"))
                    target = float(state.attributes.get("temperature"))
                    matched = target <= current
                except (ValueError, TypeError):
                    matched = False
        elif state is not None and domain == "climate" and service == "set_temperature":
            try:
                matched = abs(float(state.attributes.get("temperature"))
                              - float(data["temperature"])) <= .05
            except (ValueError, TypeError, KeyError):
                pass
        elif state is not None and domain == "fan" and service == "turn_off":
            matched = state.state == "off"
        elif state is not None and domain == "fan" and service == "turn_on":
            matched = state.state == "on"
            if matched and "percentage" in data:
                try:
                    matched = int(state.attributes.get("percentage")) == int(data["percentage"])
                except (ValueError, TypeError):
                    matched = False
        observed = {"matched": matched, "observed_at": time.time()}
        candidate = (evidence or {}).get("voltage_restore_candidate")
        if (matched and candidate is not None and state.state == "off"
                and state.context.id == self._context.id
                and state.last_updated.timestamp() >= evidence.get("sent_at", float("inf"))
                and self._voltage_restore_target(state) == candidate["target"]):
            observed["voltage_restore_confirmed"] = True
        if (matched and evidence is not None
                and ("fallback_manual_epoch" in evidence or "heat_manual_epoch" in evidence)
                and getattr(state.context, "id", None) == self._context.id
                and state.last_updated.timestamp() >= evidence.get("sent_at", float("inf"))
                and evidence.get("day_ownership") == self._day_ownership_key()):
            observed["owned_setpoint"] = number(state.attributes.get("temperature"))
        return observed

    def discard_pending_equipment_command(self, evidence):
        # Durable SENT stays unresolved for restart reconciliation; it must not
        # later be mistaken for a manual state change that happens to match.
        self._pending_command_evidence.pop(evidence["command_id"], None)
        self.command_ledger.fence(**self._ledger_identity())
        self.command_ledger_status = self.command_ledger.status()

    def record_equipment_command_echo(self, evidence, observed):
        if not observed or not observed.get("matched"):
            return False
        command_id = evidence["command_id"]
        # The blocking service path and the HA state listener can confirm the
        # same command concurrently.  A second HA_ECHO is a ledger conflict,
        # not a new equipment transition.
        with self._echo_lock:
            if command_id in self._echoed_command_ids:
                return True
            if command_id not in self._pending_command_evidence:
                return False  # Superseded/failed evidence cannot borrow a later echo.
            try:
                revision = self.command_ledger.record_ha_echo(
                    command_id,
                    at=max(observed["observed_at"], evidence["sent_at"] + 1e-6),
                    **self._ledger_identity())
            except LedgerConflict as exc:
                self._pending_command_evidence.pop(command_id, None)
                self.record_failure("ledger_echo", exc)
                return False
            if len(self._echoed_command_ids) >= 256:
                self._echoed_command_ids.clear()
            self._echoed_command_ids.add(command_id)
            self.command_ledger_status["revision"] = revision
            self.memory["native_command_evidence"].update(
                stage="HA_ECHO", ha_echo_at=observed["observed_at"])
            if evidence["service"] == "set_hvac_mode":
                target = observed.get("owned_setpoint")
                key = evidence.get("day_ownership")
                self._owned_fallback_receipt = ((key, target)
                    if key is not None and target is not None and "fallback_manual_epoch" in evidence else None)
                self._owned_heat_receipt = ((key, target)
                    if key is not None and target is not None and "heat_manual_epoch" in evidence else None)
            if (evidence["action"] == "STOP" and evidence["domain"] == "climate"
                    and evidence["service"] == "set_hvac_mode"
                    and evidence["data"].get("hvac_mode") == "off"):
                revision = self.command_ledger.complete_safe_stop(
                    command_id, **self._ledger_identity())
                self.command_ledger_status.update(revision=revision, fenced=False)
                if (observed.get("voltage_restore_confirmed")
                        and evidence["voltage_restore_candidate"]["intent"] == self._voltage_restore_epoch):
                    self._voltage_restore_ticket = evidence["voltage_restore_candidate"]
                    self._voltage_restore_ticket["stop_id"] = command_id
                    self._voltage_restore_ticket["stop_at"] = evidence["sent_at"]
                self.memory["ledger_recovery"] = dict(state="reconciliation_verified", at=time.time())
                self.next_compute = 0
                for stage in ("ledger_recovery", "ledger_echo", "equipment_stop", "fallback_command"):
                    error = (self.memory.get("diagnostic_errors") or {}).get(stage)
                    if error and (stage != "fallback_command" or error.get("signature", "").startswith("LedgerConflict:")):
                        error.update(active=False, recovered_at=time.time())
            self._pending_command_evidence.pop(command_id, None)
        return True

    def command_echo_changed(self, *args):
        for evidence in tuple(self._pending_command_evidence.values()):
            observed = self._on_loop(self.async_equipment_command_echo,
                                     evidence["domain"], evidence["service"], evidence["data"], evidence)
            if observed["matched"]:
                self.record_equipment_command_echo(evidence, observed)

    def _reconcile_writer_fence(self):
        if self.command_ledger_status is None:
            return
        if self._pending_command_evidence:
            expired = [e for e in self._pending_command_evidence.values()
                       if time.time() - e.get("sent_at", e.get("prepared_at", time.time())) >= 30]
            if expired:
                self.command_ledger.fence(**self._ledger_identity())
                self.command_ledger_status = self.command_ledger.status()
                self._pending_command_evidence.clear()
        if not self.command_ledger_status.get("fenced"):
            self._recovery_attempts = 0
            self._recovery_next_at = 0
            return
        now = time.time()
        active = self._equipment_service_task
        if active is not None and not active.done():
            self.memory["ledger_recovery"] = dict(state="reconciliation_waiting", reason="service_in_flight")
            return
        online = self.raw("thermostat") not in (None, "unknown", "unavailable")
        if not online:
            self._recovery_was_offline = True
            self.memory["ledger_recovery"] = dict(state="reconciliation_waiting", reason="thermostat_unavailable")
            return
        if getattr(self, "_recovery_was_offline", False):
            self._recovery_attempts = 0
            self._recovery_next_at = 0
            self._recovery_was_offline = False
        if self._recovery_attempts >= 8:
            self.memory["ledger_recovery"] = dict(state="heat_fenced", reason="manual_reconciliation_required", attempts=8)
            return
        if now < self._recovery_next_at:
            return
        mode = self.raw("mode")
        manual_upper = mode == MANUAL_UPPER_MODE and self._manual_upper_authorized(self._remember_manual_snapshot())
        if ((mode != "Автоматичне керування" and not manual_upper)
                or self.raw("armed") != "on" or not self.cfg.get("allow_actuation")):
            self.memory["ledger_recovery"] = dict(state="heat_fenced", reason="manual_authority")
            return
        manual = self._remember_manual_snapshot()
        self._dispatch_manual_signature = manual["signature"]
        self._dispatch_manual_epoch = self.memory["native_manual_epoch"]
        self._dispatch_action = "off"
        self._recovery_inflight = True
        # The legacy manual-change listener must expect our reconciliation OFF.
        self.command_pending_until = now+20
        self.memory.update(expected_mode="off", expected_setpoint=self.val("thermostat", attribute="temperature"),
                           last_command="off", command_at=now,
                           command_generation=self.memory.get("command_generation", 0)+1)
        self._recovery_attempts += 1
        self._recovery_next_at = now + min(300, 30 * 2 ** min(self._recovery_attempts-1, 4))
        self.memory["ledger_recovery"] = dict(state="safe_stop_required",
            last_attempt=now, attempts=self._recovery_attempts, next_attempt=self._recovery_next_at)
        try:
            # call_service owns PREPARED/SENT/echo. A second reservation here
            # used to supersede that very STOP and invalidate its callback.
            self.call_service("climate/set_hvac_mode",
                              entity_id=self.cfg["thermostat"], hvac_mode="off")
            if self.command_ledger_status.get("fenced"):
                self.memory["ledger_recovery"]["state"] = "reconciliation_waiting"
        finally:
            self._recovery_inflight = False
            self._dispatch_action = None
            self._dispatch_manual_signature = None
            self._dispatch_manual_epoch = None

    def _kws_grid_presence_binding(self):
        # The installed house's display helper can be set ON by Deye.
        # Its existing physical Z2M detector is independent and inverted:
        # contact OFF = mains present, ON = mains absent.
        helper = self.args.get("grid_presence_helper")
        if helper == SOURCE_HINTS["grid"]:
            return SOURCE_HINTS["grid_direct_contact"], True
        return helper, False

    @staticmethod
    def _physical_presence(value, inverted=False):
        if inverted:
            return "on" if value == "off" else "off" if value == "on" else "unknown"
        return ("on" if value in ("on", "Наявна мережа") else
                "off" if value in ("off", "Відсутня мережа") else "unknown")

    @callback
    def _async_grid_voltage_snapshot(self):
        """One independent mains observation, shared by planner and guards."""
        now = time.time()
        kws = self.cfg.get("power_accounting_method") == "kws"
        entity, inverted = (self._kws_grid_presence_binding() if kws
                            else (self.args.get("grid_presence_helper"), False))
        presence = self.hass.states.get(entity) if entity else None
        physical = self._physical_presence(presence.state if presence else None, inverted)
        def current(entity):
            state = self.hass.states.get(entity)
            try:
                voltage = float(state.state)
                age = now-state.last_reported.timestamp()
                return voltage if isfinite(voltage) and 0 <= voltage <= 350 and -5 <= age <= 90 else None
            except (ValueError, TypeError, AttributeError):
                return None
        primary = [current(entity) for entity in self.args.get("voltage_entities", [])]
        backup = []
        if physical == "on" and kws and any(v is None for v in primary):
            backup = [current("sensor.energy_meter_kotel_napruga_"+p) for p in "abc"]
        phases, source = select_phase_voltages(
            primary, backup, self.args.get("min_voltage_v", 190), self.args.get("max_voltage_v", 260))
        # Missing/unsafe phase evidence cannot prove mains availability.
        # Keep the contact's explicit OFF independent of any stale voltages.
        grid = physical
        if physical == "on" and (len(phases) != 3 or not all(v is not None and 150 <= v <= 350 for v in phases)):
            grid = "unknown"
        changed = getattr(presence, "last_changed", None)
        epoch = changed.timestamp() if physical == "on" and changed is not None else None
        return now, physical, grid, phases, source, epoch

    def grid_state(self):
        if self.cfg.get("power_accounting_method") != "kws":
            return super().grid_state()
        return self._on_loop(self._async_grid_voltage_snapshot)[2]

    @callback
    def async_voltage_status(self):
        now, physical, grid, phases, voltage_source, epoch = self._async_grid_voltage_snapshot()
        confirmed = physical == "on"
        self.voltage_status = self.voltage_guard.evaluate(
            now, confirmed, phases,
            minimum_v=self.args.get("min_voltage_v", 190),
            maximum_v=self.args.get("max_voltage_v", 260),
            recovery_seconds=self.args.get("voltage_recovery_seconds", 30),
        )
        self.voltage_status.update(physical_commands_enabled=self._writer,
                                   physical_authority=self._writer, voltage_source=voltage_source,
                                   physical_grid=grid, physical_grid_epoch=epoch, contact_on=confirmed,
                                   thermostat_protection_enabled=self.cfg.get("voltage_thermostat_protection","enabled")=="enabled",
                                   thermostat_restore_enabled=self.cfg.get("voltage_thermostat_restore")=="enabled",
                                   thermostat_restore_pending=self._voltage_restore_ticket is not None)
        self._async_record_kws_overvoltage(now, self.voltage_status)
        return self.voltage_status

    @callback
    def _async_record_kws_overvoltage(self, now, report):
        # No-code fallback is deliberately narrower than the documented alarm
        # path: a real witnessed blackout, exact thermostat OFF receipt, and
        # an independent input measurement beyond the HARD overvoltage limit.
        p = self.kws_restore
        ticket = self._voltage_restore_ticket
        epoch = report.get("physical_grid_epoch")
        if (self.cfg.get("kws_auto_restore") != "enabled" or p.outage_at is None
                or p.voltage_only or p.manual_hold or p.attempted
                or ticket is None or report.get("physical_grid") != "on"
                or report.get("voltage_source") != "input"
                or report.get("status") != "HIGH_VOLTAGE"
                or type(epoch) not in (int,float) or epoch <= p.outage_at):
            return
        identity = (p.outage_at, ticket["stop_id"], epoch)
        if self._kws_overvoltage_event is not None and self._kws_overvoltage_event[0] == identity:
            return  # retain first witnessed sample, not the later relay OFF.
        maximum = report.get("maximum_v")
        phases = report.get("phases_v")
        if (type(maximum) not in (int,float) or not isinstance(phases,list) or len(phases)!=3):
            return
        for entity,value in zip(self.args.get("voltage_entities", []),phases):
            if type(value) not in (int,float) or not value > maximum:
                continue
            state = self.hass.states.get(entity)
            try:
                at = state.last_reported.timestamp()
                if max(epoch,ticket["stop_at"]) <= at <= now+5 and now-at <= 90:
                    self._kws_overvoltage_event = (identity,at)
                    return
            except (AttributeError,TypeError,ValueError):
                continue

    @callback
    def _async_confirm_kws_overvoltage(self, now, report):
        p = self.kws_restore
        ticket = self._voltage_restore_ticket
        event = self._kws_overvoltage_event
        if (event is None or ticket is None or p.outage_at is None or p.voltage_only
                or p.manual_hold or p.attempted or p.outage_fault_seen
                or report.get("grid_state") != "on" or report.get("kws_relay_state") != "off"
                or report.get("kws_fault_state") != "off"
                or report.get("kws_fault") not in (0,"0","off","none")
                or event[0] != (p.outage_at,ticket["stop_id"],self.voltage_status.get("physical_grid_epoch"))):
            return
        # Require an actual relay transition after the independent hard
        # excursion; a repeated/stale OFF report from a blackout is not proof.
        state = self.hass.states.get(self.cfg.get("kws_relay", "switch.energy_meter_kotel"))
        try:
            changed = state.last_changed.timestamp()
            observed = state.last_reported.timestamp()
            if (state.state == "off" and event[1] < changed <= observed <= now+5
                    and changed-event[1] <= 90 and now-observed <= 180):
                p.corroborated_stop_id = ticket["stop_id"]
        except (AttributeError,TypeError,ValueError):
            return

    @callback
    def async_kws_status(self):
        if self.cfg.get("power_accounting_method") != "kws":
            return dict(ready=True, reason="not_configured")
        now = time.time()
        def row(entity):
            state = self.hass.states.get(entity)
            if state is None:
                return {}
            value = state.state
            try:
                value = float(value)
            except (ValueError, TypeError):
                pass
            return dict(value=value, at=state.last_reported.timestamp(),
                        **({"fault_code": state.attributes["fault_code"]}
                           if "fault_code" in state.attributes else {}))
        rows = {"status": row(self.cfg.get("kws_status", "sensor.energy_meter_kotel_status")),
                "relay": row(self.cfg.get("kws_relay", "switch.energy_meter_kotel")),
                "fault": row(self.cfg.get("kws_fault", "binary_sensor.energy_meter_kotel_problema"))}
        rows.update({p: row("sensor.energy_meter_kotel_napruga_"+p) for p in "abc"})
        voltage_report = self.async_voltage_status()
        physical = voltage_report["physical_grid"]
        grid_epoch = voltage_report["physical_grid_epoch"]
        # Controller confirmation is independent of hardware relay reclosure.
        # A longer configured hardware reset time must not be shortened.
        delay = self.cfg.get("kws_reset_delay", 120)
        hardware_delay = self._async_kws_hardware_delay(now)
        if hardware_delay is not None:
            delay = max(delay, hardware_delay)
        self.equipment_status = self.kws_readiness.evaluate(now, physical,
            voltage_report["voltage_qualified"], rows,
            reset_delay=delay, grid_epoch=grid_epoch, contact_on=voltage_report.get("contact_on", False),
            minimum_v=self.args.get("min_voltage_v", 190),
            maximum_v=self.args.get("max_voltage_v", 260))
        self.equipment_status["kws_relay_entity"] = self.cfg.get("kws_relay", "switch.energy_meter_kotel")
        restore = getattr(self, "kws_restore", None)
        if restore is not None:
            enabled = self.cfg.get("kws_auto_restore") == "enabled"
            previous_epoch = restore.outage_at
            restore.observe(now, self.equipment_status, enabled)
            if restore.outage_at != previous_epoch:
                observed = self._kws_delay_observed
                self._kws_delay_epoch = None
                if (restore.outage_at is not None and observed is not None
                        and 0 <= restore.outage_at-observed[0] <= 180
                        and -5 <= restore.outage_at-observed[3] <= 3600
                        and observed[2] == self._kws_delay_identity()):
                    self._kws_delay_epoch = (restore.outage_at, observed[1], observed[2])
                self._kws_delay_observed = None
            if enabled and self.equipment_status["ready"]:
                live_delay = self._async_kws_hardware_delay(now, cached=False)
                if live_delay is not None:
                    identity = self._kws_delay_identity()
                    reported = self.hass.states.get(identity[0]).last_reported.timestamp()
                    self._kws_delay_observed = (now, live_delay, identity, reported)
            if restore.outage_at is None:
                self._kws_overvoltage_event = None
            if not enabled:
                self._kws_delay_observed = self._kws_delay_epoch = None
            if enabled:
                self._async_confirm_kws_overvoltage(now, self.equipment_status)
            self.equipment_status["kws_restore_evidence"] = ("hardware_voltage_alarm" if restore.outage_fault_seen
                    else "witnessed_blackout" if restore.witnessed_blackout
                    else "independent_overvoltage_and_relay_transition" if restore.corroborated_stop_id else None)
            self.equipment_status["kws_auto_restore"] = enabled
            self.equipment_status["kws_restore_status"] = restore.status
            self.equipment_status["kws_restore_manual_hold"] = restore.manual_hold
            if restore.status == "manual_confirmation_required":
                self.equipment_status["reason_text"] = (
                    "KWS: реле вимкнене після відновлення мережі; причина вимкнення "
                    "не підтверджена. Перевірте захист і стан реле вручну.")
        return self.equipment_status

    def _kws_delay_identity(self):
        return (self.cfg.get("kws_reset_delay_entity", "number.energy_meter_kotel_reset_delay"),
                self.memory.get("system_settings_revision", 0))

    @callback
    def _async_kws_hardware_delay(self, now, *, cached=True):
        identity = self._kws_delay_identity()
        state = self.hass.states.get(identity[0])
        if state is not None and state.state not in ("unavailable", "unknown"):
            try:
                value = float(state.state)
                if not isfinite(value) or not 0 <= value <= 500:
                    raise ValueError("invalid hardware delay")
                # An explicit different value or invalid setting supersedes
                # the old observation, even if the new sample is stale.
                if self._kws_delay_epoch is not None and self._kws_delay_epoch[1:] != (value, identity):
                    self._kws_delay_epoch = None
                if self._kws_delay_observed is not None and self._kws_delay_observed[1:3] != (value, identity):
                    self._kws_delay_observed = None
                reported = state.last_reported.timestamp()
                pending = self._kws_delay_pending_write
                if pending is not None and pending[0] == identity[0]:
                    if reported < pending[1] or value != pending[2]:
                        return None
                    self._kws_delay_pending_write = None
                if -5 <= now-reported <= 3600:
                    return value
            except (AttributeError, TypeError, ValueError):
                self._kws_delay_observed = self._kws_delay_epoch = None
                return None
        epoch = self._kws_delay_epoch
        if cached and epoch is not None and epoch[0] == self.kws_restore.outage_at and epoch[2] == identity:
            return epoch[1]
        return None

    @callback
    def _async_known_kws_voltage_trip(self):
        report = self.async_kws_status()
        at = report.get("kws_fault_at")
        return (report.get("hard_stop") and report.get("kws_fault_state") == "on"
                and is_voltage_fault(report.get("kws_fault"))
                and type(at) in (int, float) and -5 <= time.time()-at <= 180)

    @callback
    def _async_kws_restore_gate(self, report, *, claimed=False, pre_stop=None):
        """Re-read physical inputs before supply reclosure or its safe STOP."""
        pending = self._pending_command_evidence
        own_stop = (pre_stop is not None and len(pending) == 1
                    and all(e.get("action") == "STOP"
                            and e.get("voltage_restore_candidate") is pre_stop
                            and e.get("data",{}).get("hvac_mode") == "off"
                            for e in pending.values()))
        if (not self._running or not self._writer or self._closing
                or not self.cfg.get("allow_actuation")
                or self.cfg.get("power_accounting_method") != "kws"
                or self.cfg.get("kws_auto_restore") != "enabled"
                or self.memory.get("state_load_error") or getattr(self, "settings_transaction", False)
                or ((self.command_ledger_status or {}).get("fenced", True) and not own_stop)
                or (pending and not own_stop)
                or (self._equipment_service_task is not None and not self._equipment_service_task.done())
                or self.update_in_progress()
                or (self.memory.get("manual_energy") or {}).get("status") == "active"):
            return False
        now = time.time()
        thermostat = self.hass.states.get(self.args["thermostat"])
        try:
            # Closing a supply relay must never be an unobserved heat start.
            if (thermostat is None
                    or not max(report.get("grid_since") or now,
                               self.kws_restore.outage_at or now) <= thermostat.last_reported.timestamp() <= now+5
                    or now-thermostat.last_reported.timestamp() > 180):
                return False
            if pre_stop is None:
                if thermostat.state != "off":
                    return False
            else:
                manual = self.async_manual_snapshot()
                p = self.kws_restore
                if (claimed or not p.witnessed_blackout or p.outage_at is None
                        or pre_stop["episode"] != p.outage_at or p.manual_hold
                        or self._blackout_manual_change_at >= p.outage_at
                        or self.cfg.get("voltage_thermostat_restore") != "enabled"
                        or self.cfg.get("voltage_thermostat_protection", "enabled") != "enabled"
                        or not self._voltage_restore_manual_authority(manual)
                        or self.memory.get("owned") or self._voltage_restore_ticket is not None
                        or pre_stop["manual"] != manual["signature"]
                        or pre_stop["intent"] != self._voltage_restore_epoch
                        or pre_stop["settings_revision"] != self.memory.get("system_settings_revision",0)
                        or thermostat.state != pre_stop["mode"]
                        or self._voltage_restore_target(thermostat) != pre_stop["target"]):
                    return False
            if not (self.kws_restore.outage_fault_seen or self.kws_restore.witnessed_blackout):
                ticket = self._voltage_restore_ticket
                if (ticket is None or ticket["stop_id"] != self.kws_restore.corroborated_stop_id
                        or self.cfg.get("voltage_thermostat_restore") != "enabled"
                        or self.cfg.get("voltage_thermostat_protection", "enabled") != "enabled"
                        or ticket["intent"] != self._voltage_restore_epoch
                        or ticket["settings_revision"] != self.memory.get("system_settings_revision",0)
                        or ticket["manual"] != self.async_manual_snapshot()["signature"]
                        or self._voltage_restore_target(thermostat) != ticket["target"]):
                    return False
            hardware_delay = self._async_kws_hardware_delay(now)
            if hardware_delay is None:
                return False
            reset_delay = max(self.cfg.get("kws_reset_delay", 120), hardware_delay)
        except (AttributeError, TypeError, ValueError):
            return False
        # Relay reclosure needs both independent input and KWS voltage readings.
        if (self.voltage_status or {}).get("voltage_source") != "input":
            return False
        return self.kws_restore.eligible(now, report, self.voltage_status or {}, reset_delay, claimed=claimed)

    @callback
    def _async_claim_kws_restore(self):
        report = self.async_kws_status()
        return self._async_kws_restore_gate(report) and self.kws_restore.claim()

    @callback
    def _async_claim_blackout_stop(self):
        report = self.async_kws_status()
        p = self.kws_restore
        if (not p.witnessed_blackout or p.outage_at is None
                or self._blackout_stop_attempted == p.outage_at
                or self._voltage_restore_ticket is not None):
            return None
        candidate = self._async_voltage_restore_candidate()
        if candidate is None:
            return None
        candidate["episode"] = p.outage_at
        if not self._async_kws_restore_gate(report, pre_stop=candidate):
            return None
        self._blackout_stop_attempted = p.outage_at
        return candidate

    def _try_blackout_stop(self):
        # A manual thermostat can survive the blackout still requesting HEAT
        # or AUTO. Isolate that request via the existing STOP journal before
        # restoring supply; replay only the resulting exact confirmed ticket.
        candidate = self._on_loop(self._async_claim_blackout_stop)
        if candidate is None:
            return
        self._safety_dispatch = ("blackout_prepare", candidate)
        try:
            self.call_service("climate/set_hvac_mode",
                              entity_id=self.cfg["thermostat"], hvac_mode="off")
        except Exception as exc:
            self.record_failure("blackout_stop", exc)
        finally:
            self._safety_dispatch = None

    def _try_kws_restore(self):
        # One attempt per observed outage; no retry after a trip, command error,
        # HA restart or manual override. The normal plan still controls heat.
        now = time.time()
        # Reclose an opt-in protective supply relay only with verified OFF
        # thermostat and safe electrical evidence. The planner schedule
        # decides automatic heating, not the protective relay.
        if not self._on_loop(self._async_claim_kws_restore):
            self._try_blackout_stop()
            return
        success = False
        try:
            relay = self.cfg.get("kws_relay", "switch.energy_meter_kotel")
            self.memory["kws_restore_attempt"] = dict(at=now, entity_id=relay, status="prepared")
            self.save()
            # NativeBridge checks the same live interlock twice around dispatch.
            self.call_service("switch/turn_on", entity_id=relay)
            self.memory["kws_restore_attempt"]["status"] = "service_returned"
            success = True
        except Exception as exc:
            self.memory["kws_restore_attempt"]["status"] = "failed_no_retry"
            self.record_failure("kws_restore", exc)
        finally:
            self._on_loop(self.kws_restore.finish, success)
            self.save()

    @callback
    def _async_safety_stop_token(self, *, accepted_owner=False):
        manual = self.async_manual_snapshot()
        thermostat = self.hass.states.get(self.args["thermostat"])
        hold = getattr(self, "_pending_command_evidence", {})
        owns_heat = accepted_owner or self.memory.get("owned") or any(
            e.get("action") == "HEAT" for e in tuple(hold.values()))
        if (not owns_heat or manual["armed"] != "on"
                or manual["mode"] not in ("Автоматичне керування", "Штатний auto", MANUAL_UPPER_MODE)
                or thermostat is None or thermostat.state not in ("heat", "auto")):
            return None
        target = number(thermostat.attributes.get("temperature"))
        expected = number(self.memory.get("expected_setpoint"))
        if (thermostat.state != self.memory.get("expected_mode")
                or target is None or expected is None or abs(target-expected) > .1):
            return None
        return (manual["signature"], thermostat.state,
                getattr(thermostat.context, "id", None), thermostat.last_updated.timestamp())

    @staticmethod
    def _hard_voltage_stop(report):
        return report.get("status") in ("LOW_VOLTAGE", "HIGH_VOLTAGE") or (
            report.get("physical_grid") in ("on", "unknown")
            and report.get("contact_on")
            and report.get("voltage_source") == "input_unsafe_or_incomplete")

    @callback
    def _thermostat_voltage_stop_required(self, report):
        """Optional early intervention only; never suppress physical hazards."""
        if not self._hard_voltage_stop(report):
            return False
        if (self.cfg.get("voltage_thermostat_protection", "enabled") != "disabled"
                or self.cfg.get("power_accounting_method") != "kws"):
            return True
        manual = self.async_manual_snapshot()
        if not self._voltage_restore_manual_authority(manual):
            return True
        limits = report.get("minimum_v"), report.get("maximum_v")
        phases = report.get("phases_v")
        # Only complete fresh measurements strictly inside the hardware limits
        # are an optional early trip. Known faults/incomplete data stay hard.
        return not (report.get("status") in ("LOW_VOLTAGE", "HIGH_VOLTAGE")
                    and report.get("contact_on") and report.get("physical_grid") == "on"
                    and isinstance(phases, list) and len(phases) == 3
                    and all(type(v) in (float, int) and isfinite(v) for v in limits)
                    and all(type(v) in (float, int) and isfinite(v)
                            and limits[0] < v < limits[1] for v in phases))

    @staticmethod
    def _voltage_restore_target(thermostat):
        attrs = thermostat.attributes
        return (number(attrs.get("temperature")), attrs.get("preset_mode"))

    def _voltage_restore_manual_authority(self, manual):
        # The automatic controller and explicitly selected native AUTO retain
        # their own re-planning, comfort, outage and ownership semantics.
        return (manual["mode"] in ("Автоматичне керування","Штатний auto","Спостереження","Вимкнено")
                and manual["armed"] in ("on", "off")
                and not (manual["armed"] == "on" and manual["mode"] in
                         ("Автоматичне керування", "Штатний auto")))

    @callback
    def _async_voltage_restore_candidate(self):
        manual = self.async_manual_snapshot()
        thermostat = self.hass.states.get(self.args["thermostat"])
        if (self.cfg.get("voltage_thermostat_restore") != "enabled"
                or self.cfg.get("voltage_thermostat_protection", "enabled") != "enabled"
                or self.cfg.get("power_accounting_method") != "kws"
                or not self._voltage_restore_manual_authority(manual)
                or self.memory.get("owned") or self._pending_command_evidence
                or (self.command_ledger_status or {}).get("fenced", True)
                or (self.memory.get("manual_energy") or {}).get("status") == "active"
                or getattr(self, "settings_transaction", False)
                or self.memory.get("state_load_error")
                or thermostat is None or thermostat.state not in ("heat", "auto")):
            return None
        try:
            target = self._voltage_restore_target(thermostat)
            fresh = -5 <= time.time()-thermostat.last_reported.timestamp() <= 300
            if not fresh or target[0] is None or not 5 <= target[0] <= 35:
                return None
        except (AttributeError, TypeError, ValueError):
            return None
        return dict(mode=thermostat.state, target=target,
                    manual=manual["signature"], intent=self._voltage_restore_epoch,
                    settings_revision=self.memory.get("system_settings_revision",0))

    @callback
    def _async_voltage_restore_gate(self, ticket):
        if (ticket is None or ticket is not self._voltage_restore_ticket
                or not self._running or not self._writer or self._closing
                or self.update_in_progress()
                or not self.cfg.get("allow_actuation")
                or self.cfg.get("voltage_thermostat_restore") != "enabled"
                or self.cfg.get("voltage_thermostat_protection", "enabled") != "enabled"
                or self.cfg.get("power_accounting_method") != "kws"
                or self.memory.get("state_load_error") or getattr(self,"settings_transaction",False)
                or (self.command_ledger_status or {}).get("fenced",True)
                or (self.memory.get("manual_energy") or {}).get("status") == "active"
                or getattr(self,"_manual_energy_ending",False)):
            return False
        manual = self.async_manual_snapshot()
        thermostat = self.hass.states.get(self.args["thermostat"])
        if (ticket["manual"] != manual["signature"]
                or not self._voltage_restore_manual_authority(manual)
                or ticket["intent"] != self._voltage_restore_epoch
                or ticket["settings_revision"] != self.memory.get("system_settings_revision",0)
                or thermostat is None or thermostat.state != "off"
                or self._voltage_restore_target(thermostat) != ticket["target"]):
            self._revoke_voltage_restore()
            return False
        now = time.time()
        voltage = self.async_voltage_status()
        equipment = self.async_kws_status()
        # Match KWS policy: documented single voltage faults (1 or 2) are
        # recoverable after they clear. A different explicit alarm invalidates
        # the prior thermostat intent even if the alarm later clears.
        code = equipment.get("kws_fault")
        normal = (None,0,"0","off","none","unknown","unavailable")
        explicit_other_fault = (not is_voltage_fault(code) and (
            equipment.get("kws_fault_state") not in normal or code not in normal
            or (equipment.get("hard_stop") and equipment.get("reason")=="kws_protection")))
        if explicit_other_fault and any(
                type(at) in (int,float) and ticket["stop_at"] <= at <= now+5 and now-at <= 180
                for at in (equipment.get("kws_fault_at"),equipment.get("kws_status_at"))):
            self._revoke_voltage_restore()
            return False
        try:
            age = now-thermostat.last_reported.timestamp()
            if (not ticket["stop_at"] <= thermostat.last_reported.timestamp() <= now+5
                    or age > self.cfg.get("thermostat_temperature_max_age",5400)):
                self._revoke_voltage_restore()
                return False
            if age > 300:
                return False
            probe = self.hass.states.get(self.args.get("return"))
            if not 0 < float(probe.state) < self.cfg.get("return_limit",50):
                return False
        except (AttributeError, TypeError, ValueError):
            return False
        # The writer checks twice. Its own second-pass journal reservation is
        # the only pending evidence allowed during restoration.
        if self._pending_command_evidence and not (
                self._voltage_restore_dispatch is ticket
                and len(self._pending_command_evidence) == 1
                and all(e.get("action")=="HEAT" and e.get("voltage_restore_stop_id")==ticket["stop_id"]
                        and e.get("data",{}).get("hvac_mode")==ticket["mode"]
                        for e in self._pending_command_evidence.values())):
            return False
        return (voltage["voltage_qualified"] and equipment["ready"]
                and not equipment.get("hard_stop") and self._async_positive_temperature_ready())

    def _try_voltage_restore(self):
        ticket = self._voltage_restore_ticket
        if ticket is None:
            return
        if (self.cfg.get("voltage_thermostat_restore") != "enabled"
                or self.cfg.get("voltage_thermostat_protection", "enabled") != "enabled"
                or ticket["settings_revision"] != self.memory.get("system_settings_revision",0)
                or (self.command_ledger_status or {}).get("fenced",True)):
            self._voltage_restore_ticket = None
            return
        if not self._on_loop(self._async_voltage_restore_gate, ticket):
            return
        if self._pending_command_evidence:
            self._voltage_restore_ticket = None
            return
        self._voltage_restore_dispatch = ticket
        try:
            sent = self.call_service("climate/set_hvac_mode",
                                    entity_id=self.cfg["thermostat"], hvac_mode=ticket["mode"])
            if sent is not False:
                # This restores the user's thermostat mode, not planner ownership.
                self.memory.update(owned=False, expected_mode=ticket["mode"],
                    expected_setpoint=ticket["target"][0], last_command=None,
                    command_at=time.time(),
                    command_generation=self.memory.get("command_generation",0)+1)
                self.save()
        except Exception as exc:
            self.record_failure("voltage_restore", exc)
        finally:
            # One attempted restore per confirmed safety OFF, even if HA refused.
            self._voltage_restore_ticket = None
            self._voltage_restore_dispatch = None

    @callback
    def async_voltage_abort_allowed(self):
        # Emergency path taken only if voltage changes while a command is
        # being prepared. Missing data must not overwrite a new manual choice.
        report = self.async_voltage_status()
        if not self.cfg.get("allow_actuation") or report["voltage_qualified"]:
            return False
        if self._thermostat_voltage_stop_required(report):
            return True
        return (self._async_safety_stop_token() is not None
                and getattr(self, "_dispatch_manual_signature", None)
                == self.async_manual_snapshot()["signature"])

    def _call_safety_stop(self, kind, hard):
        token = self._on_loop(self._async_safety_stop_token)
        if not self.cfg.get("allow_actuation") or (not hard and token is None):
            return False
        self._safety_dispatch = (kind, token)
        try:
            return self.call_service("climate/set_hvac_mode",
                                     entity_id=self.cfg["thermostat"], hvac_mode="off")
        finally:
            self._safety_dispatch = None

    @callback
    def _async_positive_temperature_ready(self):
        if self.cfg.get("power_accounting_method") == "kws":
            now = time.time()
            for role, attribute, age in (("return", None, self.cfg.get("return_max_age", 1200)), ("thermostat", "current_temperature", 5400)):
                state = self.hass.states.get(self.args.get(role))
                try:
                    value = float(state.state if attribute is None else state.attributes.get(attribute))
                    plausible = 0 < value < 65 if role == "return" else 5 < value < 40
                    if not isfinite(value) or not plausible or not -5 <= now-state.last_reported.timestamp() <= age:
                        return False
                except (ValueError, TypeError, AttributeError):
                    return False
            room = self.hass.states.get(self.args.get("room"))
            try:
                room_ok = (5 < float(room.state) < 40 and
                    -5 <= now-room.last_reported.timestamp() <= self.cfg.get("room_max_age", 14400))
            except (ValueError, TypeError, AttributeError):
                room_ok = False
            quality = getattr(self, "temperature_quality", {})
            bias_at = self.memory.get("thermostat_bias_at", 0)
            if not room_ok and not (quality.get("backup_usable") and 0 <= now-bias_at <= 86400):
                return False
        return True

    @callback
    def async_command_allowed(self, domain, service, data):
        if domain == "switch":
            return (service == "turn_on"
                    and data.get("entity_id") == self.cfg.get("kws_relay", "switch.energy_meter_kotel")
                    and self.kws_restore.inflight
                    and self._async_kws_restore_gate(self.async_kws_status(), claimed=True))
        if domain == "fan":
            fan = self.async_fan_snapshot()
            if (getattr(self, "_fan_dispatch_signature", None) != fan["permissions"]
                    or getattr(self, "_fan_dispatch_device_signature", None) != fan["device"]
                    or getattr(self, "_fan_dispatch_epoch", None) !=
                    self.memory.get("native_fan_manual_epoch", 0)
                    or self.memory.get("native_fan_manual_hold")):
                return False
            if fan["control"] != "on":
                return False
            return service == "turn_off" or fan["mode"] != "Зупинити"
        if domain != "climate":
            return True
        if service == "set_hvac_mode" and data.get("hvac_mode") == "off":
            safety = getattr(self, "_safety_dispatch", None)
            if safety is not None:
                kind, token = safety
                if not self.cfg.get("allow_actuation"):
                    return False
                if kind == "blackout_prepare":
                    return self._async_kws_restore_gate(self.async_kws_status(), pre_stop=token)
                if kind == "voltage":
                    report = self.async_voltage_status()
                    blocked = not report["voltage_qualified"]
                    hard = self._thermostat_voltage_stop_required(report)
                else:
                    report = self.async_kws_status()
                    blocked, hard = not report["ready"], report.get("hard_stop")
                return blocked and (hard or (
                    token is not None and token == self._async_safety_stop_token(accepted_owner=True)))
            upper_stop = getattr(self, "_manual_upper_stop", None)
            if upper_stop is not None:
                manual = self.async_manual_snapshot()
                thermostat = self.hass.states.get(self.args["thermostat"])
                return (self._manual_upper_run is upper_stop[0] and upper_stop[1] == manual["signature"]
                        and self.cfg.get("allow_actuation")
                        and self._thermostat_dispatch_signature(thermostat) == upper_stop[2]
                        and self._manual_upper_run.get("stop_pending"))
            day_stop = getattr(self, "_day_fallback_stop", None)
            if day_stop is not None:
                manual, _, signature, owned = self._async_fallback_snapshot()
                return (owned and signature[0] == "auto" and signature[:2] == day_stop[:2]
                        and self.cfg.get("allow_actuation")
                        and manual["armed"] == "on" and self._automatic_day_fallback(manual)
                        and manual["signature"] == getattr(self, "_dispatch_manual_signature", None))
            if getattr(self, "_recovery_inflight", False):
                manual = self.async_manual_snapshot()
                return (manual["signature"] == self._dispatch_manual_signature
                        and manual["armed"] == "on" and (manual["mode"] == "Автоматичне керування"
                            or self._manual_upper_authorized(manual)))
            return True
        if not self.async_voltage_status()["voltage_qualified"]:
            return False
        restore = self._voltage_restore_dispatch
        if restore is not None:
            if (service != "set_hvac_mode" or data.get("hvac_mode") != restore["mode"]
                    or data.get("entity_id") != self.cfg["thermostat"]
                    or not self._async_voltage_restore_gate(restore)):
                return False
        # Re-read HA immediately before each dispatch, outside the worker's
        # cached tick snapshot. A manual choice between setpoint and mode must
        # invalidate the old positive demand without overwriting that choice.
        thermostat = self.hass.states.get(self.args["thermostat"])
        ordinary_stop = getattr(self, "_day_fallback_normal_stop", None)
        if ordinary_stop is not None:
            manual = self.async_manual_snapshot()
            signature = self._thermostat_dispatch_signature(thermostat)
            current = number(thermostat.attributes.get("current_temperature")) if thermostat is not None else None
            return (service == "set_temperature" and signature is not None
                    and signature[:2] == ordinary_stop[0][:2]
                    and self._owns_day_heat_for_stop(manual, thermostat, signature)
                    and self.memory.get("command_at") == ordinary_stop[2]
                    and held_action("heat", ordinary_stop[2], time.time(), "off") == "off"
                    and current is not None and number(data.get("temperature")) == ordinary_stop[1] < current
                    and self.cfg.get("allow_actuation") and self._automatic_day_fallback(manual)
                    and manual["armed"] == "on"
                    and manual["signature"] == getattr(self, "_dispatch_manual_signature", None)
                    and self.memory.get("native_manual_epoch") == self._dispatch_manual_epoch)
        if getattr(self, "_fallback_stage", False):
            manual = self.async_manual_snapshot()
            proof = getattr(self, "_day_fallback_proof", None)
            if self._automatic_day_fallback(manual) or proof is not None:
                if (not proof or not self._automatic_day_fallback(manual)
                        or manual["signature"] == getattr(self, "_day_heat_manual_hold", None)
                        or self._day_ownership_key() != proof[2]
                        or not self.cfg.get("allow_actuation") or manual["armed"] != "on"
                        or manual["signature"] != getattr(self, "_dispatch_manual_signature", None)
                        or thermostat is None or self._async_day_fallback_target(thermostat) != proof[1]):
                    return False
                signature = self._thermostat_dispatch_signature(thermostat)
                if service == "set_temperature":
                    if signature != proof[0] or number(data.get("temperature")) != proof[1]:
                        return False
                else:
                    # Leave normal slow echoes to the gateway's pending stage
                    # check. This does not permit sending AUTO on the old target.
                    pending_target = signature == proof[0] and any(
                        e.get("service") == "set_temperature" and
                        e.get("data", {}).get("temperature") == proof[1]
                        for e in tuple(self._pending_command_evidence.values()))
                    confirmed_target = (signature[1] == proof[1] and
                        (signature == proof[0] or signature[2] == self._context.id))
                    if (data.get("hvac_mode") != "auto" or signature[0] != proof[0][0]
                            or not (pending_target or confirmed_target)):
                        return False
        live_mode = self.hass.states.get(self.args["mode"])
        if self._manual_upper_dispatch is not None or (live_mode and live_mode.state == MANUAL_UPPER_MODE):
            manual = self.async_manual_snapshot()
            ticket = self._manual_upper_dispatch
            if (not ticket or ticket is not self._manual_upper_run
                    or not self._manual_upper_authorized(manual)
                    or (self.command_ledger_status or {}).get("fenced", True)
                    or not self.async_kws_status().get("ready")
                    or self.grid_state() != "on"
                    or self._manual_verified_power(time.time())[0] is None
                    or not self._async_positive_temperature_ready()):
                return False
            desired = self._async_manual_upper_temperature()
            if desired["reason"] != "ready":
                return False
            if service == "set_temperature":
                return number(data.get("temperature")) == desired["setpoint"]
            return (service == "set_hvac_mode" and data.get("hvac_mode") == "heat"
                    and number(thermostat.attributes.get("temperature")) == desired["setpoint"])
        try:
            current = float(thermostat.attributes["current_temperature"])
            target = float(data.get("temperature", thermostat.attributes.get("temperature")))
            positive = not (isfinite(current) and isfinite(target)) or target > current
        except (ValueError, TypeError, AttributeError, KeyError):
            positive = True
        if (service == "set_hvac_mode" and data.get("hvac_mode") in ("heat", "auto")
                and getattr(self, "_dispatch_action", None) not in ("off", "observe", "release")):
            positive = True
        if restore is not None:
            positive = True
        if not positive:
            return True  # Original V1 release lowers the target in HEAT mode.
        if (self.command_ledger_status or {}).get("fenced", True):
            return False
        if not self.async_kws_status()["ready"]:
            return False
        if not self._async_positive_temperature_ready():
            return False
        if restore is not None:
            return True  # Narrow opt-in only, after all common positive safety gates.
        manual = self.async_manual_snapshot()
        if (getattr(self, "_dispatch_manual_signature", None) != manual["signature"]
                or getattr(self, "_dispatch_manual_epoch", None) !=
                self.memory.get("native_manual_epoch")):
            return False
        if manual["armed"] != "on" or manual["mode"] is None:
            return False
        if manual["mode"] == "Автоматичне керування":
            return True
        # An explicitly selected native AUTO keeps its established fallback
        # target semantics, but an old model HEAT cannot pass this boundary.
        return (manual["mode"] == "Штатний auto" and
                getattr(self, "_dispatch_action", None) == "fallback" and
                (service != "set_hvac_mode" or data.get("hvac_mode") == "auto"))

    def voltage_changed(self, *args):
        if getattr(self, "runtime_ready", False):
            self.apply_voltage_stop()

    def apply_voltage_stop(self):
        report = self._on_loop(self.async_voltage_status)
        now = time.time()
        signature = (report["status"], tuple(report["affected_phases"]))
        publish = (signature != getattr(self, "_voltage_signature", None)
                   or now-getattr(self, "_voltage_published_at", 0) >= 30)
        if publish:
            self.publish("sensor.heating_voltage_guard", report["status"], **report)
            self._voltage_signature, self._voltage_published_at = signature, now
        if report["voltage_qualified"]:
            if self.memory.pop("voltage_hold", None):
                self.supply_recovered(now)
                self.save()
            return False
        active = (self.cfg.get("allow_actuation") and self.raw("armed") == "on"
                  and self.raw("mode") in ("Автоматичне керування", "Штатний auto", MANUAL_UPPER_MODE))
        hard = self._on_loop(self._thermostat_voltage_stop_required,report) and self.cfg.get("allow_actuation")
        if not active and not (hard and self.cfg.get("power_accounting_method") == "kws"):
            return False
        plan = self.memory.get("plan_execution")
        if isinstance(plan, dict):
            plan.update(status="blocked_voltage", blocked_reason=report["reason"])
        changed = False
        if (self.raw("thermostat") not in (None, "unavailable", "unknown", "off")
                and now-getattr(self, "_voltage_stop_at", 0) >= 5):
            self._voltage_stop_at = now
            command = dict(action="voltage_stop", requested_at=now, requested_mode="off", status="requested")
            self.memory["command_diagnostic"] = command
            try:
                sent = self._call_safety_stop("voltage", hard)
            except Exception:
                command["status"] = "service_error"
                raise
            if sent is not False:
                self.command_pending_until = time.time()+20
                self.memory.update(expected_mode="off", expected_setpoint=self.val("thermostat", attribute="temperature"))
                command.update(status="service_returned", service_returned_at=time.time())
                self.memory.update(last_command="off", command_at=time.time())
                generation = self.memory.get("command_generation", 0)+1
                self.memory["command_generation"] = generation
                self.run_in(self.verify_voltage_stop, 12, generation=generation)
                changed = True
            else:
                command["status"] = "not_dispatched"
        first_hold = not self.memory.get("voltage_hold")
        self.memory["voltage_hold"] = report["reason"]
        if publish or changed or first_hold:
            self.publish("sensor.heating_controller", "Захист напруги", reason=report["reason"],
                         control_method="voltage_safety", proposed_action="Нагрів заблоковано",
                         voltage_guard=report)
        if first_hold or changed:
            self.save()
        return True

    def verify_voltage_stop(self, kwargs):
        if kwargs["generation"] != self.memory.get("command_generation"):
            return
        command = self.memory.get("command_diagnostic") or {}
        if command.get("action") != "voltage_stop":
            return
        accepted = self.raw("thermostat") == "off"
        command.update(status="confirmed" if accepted else "not_confirmed",
                       accepted_mode=self.raw("thermostat"), confirmed_at=time.time())
        if not accepted and self.memory.get("voltage_hold"):
            self.notify_once("Захист напруги: термостат не підтвердив вимкнення нагріву")
            self.apply_voltage_stop()
        self.save()

    def _can_hold_kws_link_gap(self, action, once):
        """Keep a previously confirmed ordinary heating demand; never dispatch
        a positive command or extend a manual-energy session on cached KWS.
        """
        if (action not in ("heat", "fallback") or once
                or self.memory.get("adaptive_night_active")
                or not self.memory.get("owned") or self.memory.get("last_command") != "heat"
                or not self.cfg.get("allow_actuation") or self.raw("armed") != "on"
                or self.raw("mode") != "Автоматичне керування"
                or self.raw("thermostat") != "heat"
                or self.memory.get("expected_mode") != "heat"
                or self._pending_command_evidence
                or self.memory.get("temporary_fallback")
                or (self.memory.get("manual_energy") or {}).get("status") == "active"
                or getattr(self, "_manual_energy_ending", False)):
            return False
        # Only missing metering is tolerated. Other sensor, model, permission,
        # outage and comfort checks continue to run normally.
        if set(getattr(self, "control_input_faults", ["unknown"])) - {"power"}:
            return False
        context = getattr(self, "decision_context", None) or {}
        if (context.get("coast_overheat") or context.get("demand") is not True
                or not self.planned_settings_current(context.get("settings") or {})):
            return False
        now = time.time()
        grid = self.grid_state()
        if grid != "on":
            return False
        outage = self.outage_execution_schedule(grid=grid, stamp=now)
        if outage.get("valid") and blocked(now, now+15, outage.get("outages", [])):
            return False
        room = self.source_temperature()[0]
        probe, current, target = self.val("return"), self.val("thermostat", attribute="current_temperature"), self.val("thermostat", attribute="temperature")
        if (room is None or room >= self.active_upper() or probe is None or not 0 < probe < self.cfg.get("return_limit", 50)
                or not self.fresh(self.args["return"], self.cfg.get("return_max_age", 1200))
                or current is None or target is None or not 5 < current < 40
                or not self.fresh(self.args["thermostat"], self.cfg.get("thermostat_temperature_max_age", 5400))
                or target <= current or target != self.memory.get("expected_setpoint")):
            return False
        return (any(seg["start"] <= now < seg["end"] for seg in self.memory.get("planned_heat_segments", []))
                or self.minimum_heat_commit(now, grid, False, room))

    def _cancel_manual_upper(self, *, external=False):
        run = self._manual_upper_run
        if run is not None and (not external or run.get("stop_pending")
                                or self.async_manual_snapshot()["mode"] == MANUAL_UPPER_MODE):
            run["status"] = "cancelled"
            self._boiler_response_token = None
            run["stop_pending"] = bool(not external and self.memory.get("owned"))
            if external:
                # Explicit thermostat changes must never be overwritten.
                self.memory["owned"] = False

    def _manual_upper_authorized(self, manual):
        run = self._manual_upper_run
        return bool(run and run["status"] in ("active", "waiting_safety")
                    and manual["signature"] == run["signature"]
                    and manual["mode"] == MANUAL_UPPER_MODE and manual["armed"] == "on"
                    and self._running and self._writer and not self._closing
                    and self.cfg.get("allow_actuation")
                    and not self.memory.get("state_load_error")
                    and not getattr(self, "settings_transaction", False)
                    and not self.update_in_progress()
                    and self.cfg.get("power_accounting_method") == "kws")

    @callback
    def _async_manual_upper_temperature(self):
        """Fresh physical inputs only; no forecast, model or backup-room inference."""
        now = time.time()
        result = {"room": None, "upper": None, "setpoint": None, "reason": "temperature_unqualified"}
        def current(role, age, attribute=None):
            entity = self.cfg.get(role)
            row = self.hass.states.get(entity) if entity else None
            try:
                value = float(row.state if attribute is None else row.attributes.get(attribute))
                return value if isfinite(value) and -5 <= now-row.last_reported.timestamp() <= age else None
            except (AttributeError, TypeError, ValueError):
                return None
        upper_role = "upper"
        if self.cfg.get("night_upper"):
            start, end = self.raw("sleep_start"), self.raw("sleep_end")
            if not isinstance(start, str) or not isinstance(end, str) or len(start) < 5 or len(end) < 5:
                return result
            if in_window(self.now(), start, end):
                upper_role = "night_upper"
        upper_entity = self.cfg.get(upper_role)
        row = self.hass.states.get(upper_entity) if upper_entity else None
        upper = number(row.state) if row else None
        room = current("room", self.cfg.get("room_max_age", 14400))
        result.update(room=room, upper=upper)
        if (room is None or not 5 < room < 40 or upper is None or not 5 < upper < 40
                or getattr(self, "temperature_quality", {}).get("primary_status") != "normal"
                or (self.memory.get("room_source_check") or {}).get("status") in ("pending", "room_source_disagreement")):
            return result
        if room >= upper:
            result["reason"] = "upper_reached"
            return result
        probe = current("return", self.cfg.get("return_max_age", 1200))
        thermostat = self.hass.states.get(self.cfg.get("thermostat"))
        current_temp = current("thermostat", self.cfg.get("thermostat_temperature_max_age", 5400), "current_temperature")
        if probe is None or not 0 < probe < self.cfg.get("return_limit", 50) or thermostat is None:
            return result
        if current_temp is None or not 5 < current_temp < 40 or thermostat.state not in ("heat", "auto", "off"):
            return result
        attrs = thermostat.attributes
        step = number(attrs.get("target_temp_step")) or .5
        minimum, maximum = number(attrs.get("min_temp")), number(attrs.get("max_temp"))
        setpoint = round((current_temp+2)/step)*step if step > 0 else None
        if (setpoint is None or minimum is None or maximum is None
                or not minimum <= setpoint <= maximum or setpoint <= current_temp):
            return result
        return dict(result, setpoint=setpoint, reason="ready")

    def publish_control_decision(self, action, reason, demand, thermostat, **attributes):
        if self.raw("mode") == MANUAL_UPPER_MODE:
            self._manual_upper_control_attrs = dict(attributes, thermostat_temperature=thermostat)
            return
        return super().publish_control_decision(action, reason, demand, thermostat, **attributes)

    def _publish_manual_upper(self, status, target, reason):
        # Plan calculations remain available, but never imply applied execution.
        plan = self.memory.get("plan_execution")
        if isinstance(plan, dict):
            plan.update(status="advisory", intended_action="manual_upper")
        context = getattr(self, "decision_context", None)
        if isinstance(context, dict):
            context.update(action="manual_upper", reason=reason, planned_demand=False,
                           demand=status=="active")
        attrs = dict(getattr(self, "_manual_upper_control_attrs", {}))
        attrs.update(friendly_name="Клімат — контролер", mode=MANUAL_UPPER_MODE,
                     reason=reason, proposed_action=reason, control_method="manual_upper",
                     manual_upper_status=status, manual_upper_target=target,
                     upper_temperature=target, grid=self.grid_state())
        self.publish("sensor.heating_controller", "Ручний нагрів", **attrs)

    def _manual_upper_stop_owned(self, run, manual):
        signature = self._on_loop(lambda: self._thermostat_dispatch_signature(
            self.hass.states.get(self.args["thermostat"])))
        if not signature or signature[0] not in ("off", "auto", "heat"):
            return False
        if signature[0] == "off" and not (self.command_ledger_status or {}).get("fenced", True):
            if self._pending_command_evidence:
                return False
            run.update(stop_pending=False, stop_attempts=0, stop_attempt_at=0)
            self.memory.update(last_command="off", owned=False)
            return True
        if self._pending_command_evidence and any(e.get("service") == "set_hvac_mode"
                and e.get("data", {}).get("hvac_mode") == "off" for e in self._pending_command_evidence.values()):
            return False
        attempts = run.get("stop_attempts", 0)
        if attempts >= 8 or time.time()-run.get("stop_attempt_at", 0) < min(300, 15*2**attempts):
            return False
        run.update(stop_attempt_at=time.time(), stop_attempts=attempts+1)
        self._manual_upper_stop = (run, manual["signature"], signature)
        self._dispatch_action = "off"
        try:
            self.command_pending_until = time.time()+20
            self._recovery_inflight = bool(signature[0] == "off")
            if self.call_service("climate/set_hvac_mode", entity_id=self.cfg["thermostat"], hvac_mode="off") is False:
                return False
            self.memory.update(expected_mode="off", expected_setpoint=signature[1],
                last_command="off", command_at=time.time(),
                command_generation=self.memory.get("command_generation", 0)+1)
            self._boiler_response_token = None
            confirmed = self._on_loop(lambda: self.hass.states.get(self.args["thermostat"]).state == "off")
            run["stop_pending"] = not confirmed or bool(self._pending_command_evidence)
            if not run["stop_pending"]:
                run.update(stop_attempts=0, stop_attempt_at=0)
                self.memory["owned"] = False
            self.save()
            return not run["stop_pending"]
        finally:
            self._recovery_inflight = False
            self._dispatch_action = None
            self._manual_upper_stop = None

    def _apply_manual_upper(self):
        manual = self._remember_manual_snapshot()
        run = self._manual_upper_run
        if run and not self._manual_upper_authorized(manual) and run["status"] in ("active", "waiting_safety"):
            self._cancel_manual_upper()
        self.source_temperature()
        desired = self._on_loop(self._async_manual_upper_temperature)
        upper = desired["upper"]
        if run:
            run["upper"] = upper
            if run["status"] in ("active", "waiting_safety") and desired["reason"] == "upper_reached":
                run.update(status="complete", stop_pending=True)
        # The installed opt-in voltage safety remains independent of mode.
        if self.apply_voltage_stop():
            if run and run["status"] in ("active", "waiting_safety"):
                run["status"]="waiting_safety"
                self._publish_manual_upper("waiting_safety", run.get("upper"),
                                           "Очікування нормальної напруги")
            elif run and run.get("stop_pending"):
                self._manual_upper_stop_owned(run, manual)
                self._publish_manual_upper("waiting_safety" if run.get("stop_pending") else run["status"],
                                           upper, "Досягнуто верхню межу · захисна зупинка")
            return
        equipment = self._on_loop(self.async_kws_status)
        fault = equipment.get("kws_fault")
        if (run and run["status"] in ("active", "waiting_safety") and not is_voltage_fault(fault)
                and (equipment.get("kws_fault_state") == "on"
                     or fault not in (None, 0, "0", "off", "none", "unknown", "unavailable"))):
            self._cancel_manual_upper()
        if equipment.get("hard_stop") and self.raw("thermostat") in ("heat", "auto"):
            self._call_safety_stop("kws", True)
            if run and run["status"] in ("active", "waiting_safety"):
                run["status"]="waiting_safety"
                self._publish_manual_upper("waiting_safety",run.get("upper"),"Очікування готовності KWS")
            elif run and run.get("stop_pending"):
                self._publish_manual_upper("waiting_safety",upper,"Захисна зупинка · очікуємо підтвердження")
            return
        if run is None:
            reason = "Після запуску контролера ручний запит не відновлено; обери режим заново"
            if self.raw("thermostat") in ("heat", "auto"):
                reason += " · попередній режим термостата не вимкнено; перевір його стан"
            return self._publish_manual_upper("cancelled", None, reason)
        if run["status"] in ("active", "waiting_safety"):
            if desired["reason"] == "upper_reached":
                run.update(status="complete", stop_pending=True)
            elif (self.grid_state() != "on" or not equipment.get("ready")
                    or desired["reason"] != "ready"
                    or self._manual_verified_power(time.time())[0] is None
                    or (self.command_ledger_status or {}).get("fenced", True)):
                run.update(status="waiting_safety", stop_pending=bool(self.memory.get("owned")))
            elif run.get("stop_pending"):
                run["status"] = "waiting_safety"
            else:
                run.update(status="active", stop_pending=False)
                self._manual_upper_dispatch = run
                self._dispatch_manual_signature = manual["signature"]
                self._dispatch_manual_epoch = self.memory["native_manual_epoch"]
                self._dispatch_action = "heat"
                try:
                    target = desired["setpoint"]
                    thermostat = self._on_loop(lambda:self.hass.states.get(self.args["thermostat"]))
                    changed = number(thermostat.attributes.get("temperature")) != target
                    if changed or thermostat.state != "heat" or not self.memory.get("owned"):
                        self.command_pending_until = time.time()+20
                    if changed:
                        if self.call_service("climate/set_temperature", entity_id=self.cfg["thermostat"], temperature=target) is False:
                            return
                    if changed or thermostat.state != "heat" or not self.memory.get("owned"):
                        if self.call_service("climate/set_hvac_mode", entity_id=self.cfg["thermostat"], hvac_mode="heat") is False:
                            return
                        if self.memory.get("last_command") != "heat":
                            self.memory["command_at"]=time.time()
                            self.memory["heat_session_start_energy"]=self.val("energy")
                        self.memory.update(expected_mode="heat", expected_setpoint=target, owned=True,
                            last_command="heat", command_generation=self.memory.get("command_generation",0)+1)
                        self.memory["command_diagnostic"]=dict(action="heat",requested_mode="heat",
                            requested_setpoint=target,status="service_returned",service_returned_at=time.time())
                        self.run_in(self.verify_command,12,expected="heat",target=target,
                                    generation=self.memory["command_generation"])
                        self.save()
                finally:
                    self._dispatch_action = None
                    self._manual_upper_dispatch = None
                    self._dispatch_manual_signature = None
                    self._dispatch_manual_epoch = None
        if run.get("stop_pending") and self.cfg.get("allow_actuation"):
            self._manual_upper_stop_owned(run, manual)
        labels={"active":"Ручний нагрів до верхньої межі",
                "waiting_safety":"Очікування безпечних умов",
                "complete":"Досягнуто верхню межу — нагрів завершено",
                "cancelled":"Ручний нагрів скасовано"}
        reason = labels[run["status"]]
        if run.get("stop_pending"):
            reason += (" · потрібне ручне підтвердження вимкнення" if run.get("stop_attempts",0)>=8
                       else " · очікується підтвердження вимкнення")
        self._publish_manual_upper("waiting_safety" if run.get("stop_pending") else run["status"],upper,reason)

    def apply_action(self, action, once):
        if self.raw("mode") == MANUAL_UPPER_MODE:
            self._manual_upper_tick_seen = True
            return self._apply_manual_upper()
        if self.apply_voltage_stop():
            # A soft voltage hold must not hide a positive KWS trip. A hard
            # voltage stop already dispatched through its own safety path.
            if (self.cfg.get("power_accounting_method") == "kws"
                    and not self._hard_voltage_stop(self.voltage_status or {})):
                equipment = self._on_loop(self.async_kws_status)
                if equipment.get("hard_stop") and self.raw("thermostat") in ("heat", "auto"):
                    try:
                        self._call_safety_stop("kws", True)
                    except Exception as exc:
                        self.record_failure("equipment_stop", exc)
            return
        equipment = self._on_loop(self.async_kws_status)
        run = self._manual_upper_run
        if run is not None and run.get("stop_pending"):
            # Exhausted ordinary/manual STOP retries must never suppress
            # independently established physical KWS or voltage hazards.
            if equipment.get("hard_stop") and self.raw("thermostat") in ("heat", "auto"):
                try:
                    self._call_safety_stop("kws", True)
                except Exception as exc:
                    self.record_failure("equipment_stop", exc)
                return
            manual = self._remember_manual_snapshot()
            self._manual_upper_stop_owned(run, manual)
            if not run.get("stop_pending"):
                self._manual_upper_run = None
            return
        fenced = (self.command_ledger_status or {}).get("fenced", True)
        automatic_fence = (fenced and self.raw("mode") == "Автоматичне керування" and self.raw("armed") == "on")
        if (not fenced and equipment.get("continue_allowed") and
                self._can_hold_kws_link_gap(action, once)):
            self.publish("sensor.heating_controller", "Коротка втрата зв’язку KWS",
                         reason="Утримуємо лише чинний підтверджений запит; нові команди заборонені",
                         control_state="degraded", equipment_readiness=equipment,
                         comfort_available=True, physical_heating_confirmed=False)
            return
        if automatic_fence or not equipment["ready"] or (fenced and action in ("heat", "fallback")):
            reason = "Журнал команд: очікується підтверджене вимкнення" if fenced else equipment.get("reason_text", equipment["reason"])
            self.publish("sensor.heating_controller", "Нагрів заблоковано",
                         reason=reason, control_state="blocked", equipment_readiness=equipment,
                         ledger_recovery=self.memory.get("ledger_recovery"),
                         comfort_available=False)
            notified = getattr(self, "_kws_notified", False)
            confirmation = not fenced and equipment.get("kws_restore_status") == "manual_confirmation_required"
            if equipment.get("diagnosis_overdue") and (not notified or (
                    confirmation and notified != "manual_confirmation_required")):
                # A generic link-loss notice must not suppress the later,
                # actionable diagnosis when the meter returns. Send each at
                # most once before readiness is restored; mark only on success.
                self.notify_once("KWS не готовий до нагріву: "+reason)
                self._kws_notified = "manual_confirmation_required" if confirmation else True
            hard = equipment.get("hard_stop", False)
            if (not equipment["ready"] and (not fenced or hard)
                    and self.raw("thermostat") not in (None, "unknown", "unavailable", "off")):
                try:
                    self._call_safety_stop("kws", hard)
                except Exception as exc:
                    self.record_failure("equipment_stop", exc)
            self._track_comfort_lock(reason)
            return
        self._kws_notified = False
        lock = self.memory.get("comfort_lock")
        if lock and lock.get("active"):
            lock.update(active=False, recovered_at=time.time())
        manual = self._remember_manual_snapshot()
        self._dispatch_manual_signature = manual["signature"]
        self._dispatch_manual_epoch = self.memory["native_manual_epoch"]
        self._dispatch_action = action
        try:
            return super().apply_action(action, once)
        finally:
            self._dispatch_action = None
            self._dispatch_manual_signature = None
            self._dispatch_manual_epoch = None
            self._fallback_stage = False
            self._day_fallback_proof = None
            self._day_fallback_normal_stop = None

    def _track_comfort_lock(self, reason):
        room = self.source_temperature()[0]
        if room is None or room >= self.val("lower", 21.5):
            return
        now = time.time()
        lock = self.memory.get("comfort_lock")
        if not lock or not lock.get("active"):
            lock = dict(active=True, since=now, reason=reason, notified=False)
            self.memory["comfort_lock"] = lock
        if now-lock["since"] >= 900 and not lock["notified"]:
            lock["notified"] = True
            self.notify_once("У кімнаті холодніше допустимого; безпечне резервне опалення недоступне: "+reason)

    def _automatic_day_fallback(self, manual):
        entity = self.cfg.get("strategy")
        strategy = self.hass.states.get(entity) if entity else None
        return bool(manual["mode"] == "Автоматичне керування" and strategy
                    and prefer_night_daytime(self.now(), strategy.state))

    def _async_day_fallback_target(self, thermostat):
        """Use only independently fresh room evidence and the calibrated bias."""
        if self.cfg.get("fallback_bias_enabled") is not True:
            return None
        stamp = time.time()
        quality = getattr(self, "temperature_quality", {})
        room_id, lower_id = self.cfg.get("room"), self.cfg.get("lower")
        room = self.hass.states.get(room_id) if room_id else None
        lower = self.hass.states.get(lower_id) if lower_id else None
        bias = number(self.memory.get("thermostat_bias"))
        bias_at = number(self.memory.get("thermostat_bias_at"))
        if (thermostat is None or thermostat.state not in ("off", "heat", "auto")
                or room is None or lower is None or quality.get("primary_status") != "normal"
                or self.memory.get("thermostat_bias_cohort") != self.cfg.get("observation_cohort")
                or bias is None or abs(bias) > 2 or bias_at is None or not 0 <= stamp-bias_at <= 86400
                or not -5 <= stamp-room.last_reported.timestamp() <= quality.get("warning_seconds", 300)
                or not -5 <= stamp-thermostat.last_reported.timestamp() <= 300):
            return None
        current = number(thermostat.attributes.get("current_temperature"))
        measured, lower = number(room.state), number(lower.state)
        if (None in (current, measured, lower) or not 5 < measured < lower < 40
                or not 5 < current < 40 or abs(current-measured-bias) > .3):
            return None
        attrs = thermostat.attributes
        minimum, maximum, step = (number(attrs.get(k)) for k in ("min_temp", "max_temp", "target_temp_step"))
        if None in (minimum, maximum, step) or step <= 0 or minimum > maximum:
            return None
        ceiling = min(maximum, lower+bias)
        target = round(minimum + floor((ceiling-minimum)/step+1e-9)*step, 8)
        return target if minimum <= target <= ceiling+1e-8 and target > current else None

    @staticmethod
    def _thermostat_dispatch_signature(thermostat):
        if thermostat is None:
            return None
        return (thermostat.state, number(thermostat.attributes.get("temperature")),
                getattr(thermostat.context, "id", None), thermostat.last_updated.timestamp())

    @callback
    def _day_ownership_key(self):
        entity = self.cfg.get("strategy")
        strategy = self.hass.states.get(entity) if entity else None
        status = self.command_ledger_status or {}
        return (status.get("boot_id"), status.get("owner_epoch"), self.memory.get("native_manual_epoch"),
                getattr(self, "_day_heat_intent_epoch", 0), self._thermostat_dispatch_signature(strategy))

    def _owns_day_heat_for_stop(self, manual, thermostat, signature):
        if (signature is None or signature[0] not in ("auto", "heat") or signature[1] is None
                or not self.memory.get("owned") or (self.command_ledger_status or {}).get("fenced", True)
                or manual["signature"] == getattr(self, "_day_heat_manual_hold", None)
                or getattr(thermostat.context, "user_id", None)
                or not -5 <= time.time()-thermostat.last_reported.timestamp() <= 300):
            return False
        receipt = getattr(self, "_owned_heat_receipt" if signature[0] == "heat" else "_owned_fallback_receipt", None)
        return receipt == (self._day_ownership_key(), signature[1])

    @callback
    def _async_fallback_snapshot(self):
        manual = self.async_manual_snapshot()
        thermostat = self.hass.states.get(self.args["thermostat"])
        signature = self._thermostat_dispatch_signature(thermostat)
        owned = (self._owns_day_heat_for_stop(manual, thermostat, signature)
                 and signature[:2] == (self.memory.get("expected_mode"), self.memory.get("expected_setpoint")))
        return manual, thermostat, signature, owned

    def select_fallback_target(self, current, attrs, *, committed):
        # Mark the effective action, even when the legacy core converted an
        # old OFF/HEAT decision into fallback before reaching this boundary.
        self._fallback_stage = True
        manual, thermostat, signature, owned = self._on_loop(self._async_fallback_snapshot)
        if not self._on_loop(lambda: self._automatic_day_fallback(manual)):
            return ("auto", self.fallback_target(current, attrs))
        if manual["signature"] == getattr(self, "_day_heat_manual_hold", None):
            return None
        self.source_temperature()  # Validate primary source and calibration before any reserve heat.
        outage = self.outage_execution_schedule()
        safe_time = (self.grid_state() == "on" and not (outage.get("valid")
            and blocked(time.time(), time.time()+15, outage.get("outages", []))))
        target = self._on_loop(self._async_day_fallback_target, thermostat) if safe_time else None
        if target is not None and owned and signature[0] == "auto" and signature[1] <= target:
            # The acknowledged run already meets the cap; issue no new heat command.
            return None
        if (manual["armed"] == "on" and target is not None and signature
                and (signature[0] == "off" or (owned and signature[0] == "auto"
                                                  and signature[2] == self._context.id))):
            self._day_fallback_proof = (signature, target, self._on_loop(self._day_ownership_key))
            self._dispatch_action = "fallback"
            return ("auto", target)
        if not owned or manual["armed"] != "on" or self._pending_command_evidence:
            return None
        if signature[0] == "heat":
            stamp = time.time()
            started = number(self.memory.get("command_at"))
            if (committed or self.memory.get("last_command") != "heat"
                    or started is None or not 0 <= stamp-started
                    or held_action("heat", started, stamp, "off") != "off"
                    or current is None or signature[1] <= current):
                return None
            step = number(attrs.get("target_temp_step")) or .5
            minimum = number(attrs.get("min_temp"))
            maximum = number(attrs.get("max_temp"))
            if step <= 0 or not 5 <= current <= 40:
                return None
            waiting = round((current-2)/step)*step
            if (waiting >= current or (minimum is not None and waiting < minimum)
                    or (maximum is not None and waiting > maximum)):
                return None
            self._day_fallback_normal_stop = (signature, waiting, started)
            self._dispatch_action = "off"
            return ("heat", waiting)
        # Withdraw only our still-matching earlier command through the same
        # thermostat gateway and durable STOP/echo as the voltage safeguard.
        self._day_fallback_stop = signature
        try:
            if self.call_service("climate/set_hvac_mode", entity_id=self.cfg["thermostat"], hvac_mode="off") is not False:
                self.command_pending_until = time.time()+20
                self.memory.update(expected_mode="off", expected_setpoint=signature[1],
                                   last_command="off", command_at=time.time(),
                                   command_generation=self.memory.get("command_generation", 0)+1)
                self.save()
        finally:
            self._day_fallback_stop = None
        return None

    def fallback_target(self, current, attrs):
        target = super().fallback_target(current, attrs)
        room, _, _, thermostat = self.source_temperature()
        now = time.time()
        bias = self.memory.get("thermostat_bias")
        bias_at = self.memory.get("thermostat_bias_at")
        quality = getattr(self, "temperature_quality", {})
        settings = {key: self.val(key, default) for key, default in
                    (("target", 22), ("lower", 21.5), ("upper", 22.5))}
        if self.cfg.get("night_target"):
            settings.update({key: self.val(key) for key in ("night_target", "night_lower", "night_upper")})
            settings.update(sleep_start=self.raw("sleep_start"), sleep_end=self.raw("sleep_end"))
        comfort, lower, upper, _ = comfort_at(self.now(), settings)
        valid = (self.cfg.get("fallback_bias_enabled") is True
                 and self.raw("mode") == "Автоматичне керування"
                 and quality.get("primary_status") == "normal"
                 and quality.get("thermostat_age_seconds", 1e9) <= 300
                 and all(isinstance(v, (int, float)) and isfinite(v)
                         for v in (room, thermostat, bias, bias_at, lower, upper, comfort))
                 and 0 <= now-bias_at <= 86400 and abs(bias) <= 2
                 and abs(thermostat-room-bias) <= .3
                 and room < lower-.1 and target >= (current or 0)
                 and not (self.command_ledger_status or {}).get("fenced", True))
        if valid:
            step = float(attrs.get("target_temp_step") or .5)
            ceiling = min(float(attrs.get("max_temp") or 35), upper+bias)
            corrected = min(comfort+bias, ceiling)
            target = max(float(attrs.get("min_temp") or 5),
                         min(round(corrected/step)*step, int(ceiling/step)*step))
        unavailable = (isinstance(room, (int, float)) and isinstance(thermostat, (int, float))
                       and isinstance(lower, (int, float)) and room < lower and target <= thermostat)
        self.memory["fallback_comfort"] = dict(available=not unavailable, bias_applied=bool(valid))
        if unavailable:
            self._track_comfort_lock("Резервний auto не запитує нагрів через різницю показів датчиків")
        return target

    def fan_tick(self, grid, fire_active):
        fan = self._remember_fan_snapshot()
        self._fan_dispatch_signature = fan["permissions"]
        self._fan_dispatch_device_signature = fan["device"]
        self._fan_dispatch_epoch = self.memory.get("native_fan_manual_epoch", 0)
        try:
            return super().fan_tick(grid, fire_active)
        finally:
            self._fan_dispatch_signature = None
            self._fan_dispatch_device_signature = None
            self._fan_dispatch_epoch = None

    def publish(self, entity, state, **attributes):
        if entity == "binary_sensor.heating_actuation_permitted" and self.raw("mode") == MANUAL_UPPER_MODE:
            allowed = self._manual_upper_authorized(self._on_loop(self.async_manual_snapshot))
            state = "on" if allowed and not (self.command_ledger_status or {}).get("fenced", True) else "off"
        if entity=="sensor.heating_model":
            report=self._learning_status
            checkpoint=self.memory.get("online_learning") or {}
            now=self.now()
            completed = self.memory.get("adaptive_schedule") or {}
            upcoming = datetime.fromtimestamp(max(now.timestamp(), completed.get("at", 0.)+7200), now.tzinfo)
            metrics=report.get("metrics",{})
            accepted_metrics=checkpoint.get("metrics",{})
            previous=checkpoint.get("prior_model") or {}
            changes=[dict(parameter=key,before=previous[key],after=self.model[key])
                     for key in learning.FIT_FIELDS
                     if key in previous and key in self.model and previous[key]!=self.model[key]]
            certificate=self.active_solar_risk_certificate()
            solar=report.get("solar") or {}
            prospective=report.get("solar_prospective") or {}
            solar_current=solar.get("identity")==self._advisory_identity()[:3]
            monitoring=checkpoint.get("monitoring") or {}
            validation=None
            if monitoring.get("version")==self.model.get("version") and monitoring.get("incremental"):
                checks=monitoring.get("checks",())
                validation=learning.incremental_validation(checks)
                if learning.monitored_rollback(checks,monitoring):
                    validation["status"]="failed"
            elif checkpoint.get("rollback_reason"):
                validation=dict(status="failed",checks={})
            events=checkpoint.get("changes_history",())
            applied=checkpoint.get("last_applied")
            if applied is None:
                last=next((r for r in reversed(events) if r["status"]=="accepted"),None)
                if last:
                    kind={"incremental_temperature_update":"incremental","independent_holdout_passed":"independent",
                          "kws_independent_thermal_holdout":"auto"}.get(last.get("reason"),"legacy")
                    fit={key:dict(windows=v["windows"],minutes=v["minutes"],
                                  mae_before=v["old"]["mae"],mae_after=v["new"]["mae"])
                         for key,v in accepted_metrics.get("incremental",{}).items()
                         if kind=="incremental" and last["version"]==self.model.get("version")}
                    applied=dict(at=last["at"],version=last["version"],kind=kind,
                        changes=[dict(parameter=k,before=v[0],after=v[1]) for k,v in last.get("changes",{}).items()],fit=fit)
            summary=dict(analysis=dict(at=completed.get("completed_at"),base_version=report.get("base_version"),
                         status=report.get("analysis_status","pending"),blockers=report.get("analysis_blockers",[]),
                         gate=report.get("reason")),
                applied=applied,validation=validation,
                solar=dict(stage=(prospective.get("status") if certificate else solar.get("status")) if solar_current else None,
                    eligible_windows=solar.get("eligible_windows") if solar_current else None,
                    eligible_days=solar.get("eligible_days") if solar_current else None,
                    comfort_credit=bool(certificate.get("comfort_credit")),reasons=report.get("solar_rejections",{})),
                events=[dict(at=r["at"],version=r["version"],
                    kind={"accepted":"applied","rolled_back":"rollback"}.get(r["status"],"unchanged"),reason=r["reason"])
                    for r in reversed(events[-12:])])
            detail=summary.pop("events")
            payload=getattr(self,"learning_events_payload",None)
            if payload is None or payload["events"]!=detail:
                serialized=json.dumps(detail,sort_keys=True,separators=(",",":"),allow_nan=False)
                payload=dict(revision=sha256(serialized.encode()).hexdigest()[:20],events=detail)
                self.learning_events_payload=payload
            summary["revision"]=payload["revision"]
            ledger=learning.drift_ledger(checkpoint,now.timestamp())
            attributes.update(learning_summary=summary,last_accepted_changes=changes,
                last_completed_analysis=completed.get("completed_at"),
                last_accepted_mae_1h=accepted_metrics.get("1",{}).get("new",{}).get("mae"),
                last_accepted_mae_3h=accepted_metrics.get("3",{}).get("new",{}).get("mae"),
                learning_status=report["status"],learning_gate=report["reason"],
                last_successful_learning=(checkpoint.get("last_successful_learning") or
                                          (self.memory.get("learning_success") or {}).get("time")),
                last_adaptive_promotion=checkpoint.get("last_successful_learning"),
                independent_windows=report.get("independent_windows",0),
                qualified_minutes=report.get("qualified_minutes",0.),
                verified_reports=report.get("verified_reports",0),
                learning_eligibility=report.get("eligibility_counts",{}),
                learning_history=[r for r in checkpoint.get("changes_history",())
                                  if now.timestamp()-30*86400<=r["at"]<=now.timestamp()],
                model_drift_complete_from=ledger["complete_from"],
                model_drift_history_hold_until=learning.drift_history_hold_until(checkpoint,now.timestamp()),
                model_drift={str(days):learning.drift_totals(ledger["events"],now,days)
                             for days,_ in learning.DRIFT_LIMITS},
                rejection_counts=report.get("rejection_counts",{}),
                current_reasons=list(self._learning_current_reasons),
                last_analysis_reasons=report.get('current_reasons',[]),
                analysis_status=report.get("analysis_status","pending"),
                analysis_blockers=report.get("analysis_blockers",[]),
                parameter_support=report.get("parameter_support",{}),
                measured_replay=report.get("measured_replay",{}),
                replay_version=report.get("replay_version"),
                historical_import=report.get("history_seed"),
                incremental_metrics=metrics.get("incremental",accepted_metrics.get("incremental",{})),
                thermal_holdout=metrics.get("cooling",accepted_metrics.get("cooling",{})),
                thermal_learning_available=self._learning_eligible(),
                thermal_evidence_fingerprint=checkpoint.get("fingerprint"),
                solar_learning=report.get("solar") or {},
                solar_prospective=report.get("solar_prospective") or {},
                solar_weather=report.get("solar_weather") or {},
                solar_risk_active={k:v for k,v in self.active_solar_risk_certificate().items()
                    if k in ("coefficient","stored_at","holdout_days","holdout_windows","comfort_credit",
                             "nominal_at","nominal_revoked_at","nominal_frozen_until","nominal_rollback_reason")},
                candidate_holdout_mae_1h=metrics.get("1",{}).get("new",{}).get("mae"),
                candidate_holdout_mae_3h=metrics.get("3",{}).get("new",{}).get("mae"),
                active_version=self.model.get("version"),rollback_reason=checkpoint.get("rollback_reason"),
                next_learning=upcoming.isoformat())
        if entity == "sensor.heating_controller_quality":
            accuracy=attributes.pop("accuracy_periods")
            revision=f'{accuracy["as_of"]}:{self.model.get("version")}'
            self.quality_accuracy_payload=dict(revision=revision,accuracy_periods=accuracy,
                advisory_validation=self.advisory_validation_view())
            attributes["accuracy_revision"]=revision
        if entity == "sensor.heating_diagnostics":
            now = time.time()
            observation = getattr(self, "power_observation", {})
            last_tick = self.memory.get("last_successful_tick")
            try:
                last_tick = datetime.fromisoformat(last_tick).timestamp() if isinstance(last_tick, str) else float(last_tick or 0)
            except (TypeError, ValueError):
                last_tick = 0
            attributes["reliability"] = dict(
                computation_alive=0 <= now-last_tick < 45,
                equipment=getattr(self, "equipment_status", {"ready": False, "reason": "not_verified"}),
                command_authorized=bool(self._writer and self.memory.get("native_manual_signature")
                    and self.raw("armed") == "on" and (self.raw("mode") == "Автоматичне керування"
                        or self._manual_upper_authorized(self._on_loop(self.async_manual_snapshot)))
                    and not (self.command_ledger_status or {}).get("fenced", True)),
                physical_heating_confirmed=bool(observation.get("quality") == "measured"
                    and 0 <= now-observation.get("at", 0) <= 180 and
                    (observation.get("watts") or 0) >= 500),
                ledger_recovery=self.memory.get("ledger_recovery"))
        if entity in ("sensor.heating_heartbeat", "sensor.heating_ui", "sensor.heating_controller"):
            attributes["runtime"] = "native_v1"
        if entity == "sensor.heating_controller" and attributes.get("control_state") == "fallback":
            comfort = self.memory.get("fallback_comfort", {})
            attributes["comfort_available"] = comfort.get("available", False)
            if comfort.get("available") is False:
                attributes["reason"] = "Резервний auto не запитує нагрів через різницю показів датчиків"
        hold = getattr(self, "memory", {}).get("voltage_hold")
        if entity == "sensor.heating_controller" and hold:
            state = "Захист напруги"
            attributes.update(reason=hold, control_method="voltage_safety",
                              proposed_action="Нагрів заблоковано", voltage_guard=self.voltage_status)
            attributes["execution_state"] = "blocked_voltage"
        return super().publish(entity, state, **attributes)


class ProductionRuntime:
    def __init__(self, controller, lease):
        self.controller = controller
        self.lease = lease
        self.unsubscribers = []
        self._close_lock = asyncio.Lock()
        self._closed = False

    async def close(self):
        async with self._close_lock:
            if self._closed:
                return
            self._closed = True
            for unsubscribe in tuple(self.unsubscribers):
                unsubscribe()
            self.unsubscribers.clear()
            try:
                await self.controller.async_close()
            finally:
                close_archive_lease=getattr(self.controller,"close_archive_lease",None)
                if close_archive_lease is None:
                    self.lease.close()
                else:
                    close_archive_lease(self.lease)


async def async_setup_production(hass, entry):
    if not re.fullmatch(r"[a-f0-9]{32}", str(entry.data.get("installation_id", ""))):
        raise ValueError("Invalid private installation identity")
    root = Path(hass.config.path("heating_ai_v1", entry.data["installation_id"]))
    cfg, report = await hass.async_add_executor_job(load_installation, root)
    try:
        cfg = with_source_metadata(hass, cfg, entry.options)
    except ValueError as exc:
        raise ConfigEntryNotReady("Cannot verify the configured observation sources") from exc
    if source_writer_active(hass):
        raise ConfigEntryNotReady("Previous V1 still publishes its heartbeat; stop its app before handoff")
    def acquire():
        lease = (root / "writer.lock").open("a")
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            lease.close()
            raise
        return lease
    lease = await hass.async_add_executor_job(acquire)
    # Supervisor's core backup excludes .cache/*; use a same-filesystem
    # private staging directory for transient atomic writes, not durable data.
    def prepare_staging():
        directory=Path(hass.config.path('.cache','heating-ai',entry.data['installation_id']))
        directory.mkdir(mode=0o700,parents=True,exist_ok=True)
        expected=Path(hass.config.path()).resolve()/'.cache'/'heating-ai'/entry.data['installation_id']
        if directory.resolve()!=expected or directory.stat().st_dev!=root.stat().st_dev:
            raise OSError('Atomic staging must be private and on the same filesystem')
        return str(directory)
    try:
        cfg['atomic_staging_dir']=await hass.async_add_executor_job(prepare_staging)
    except OSError:
        # Preserve an existing working controller if optional staging is unavailable.
        # The retention barrier still protects durable archive entries.
        cfg.pop('atomic_staging_dir',None)
        logging.getLogger(__name__).warning('Heating AI backup staging unavailable; using original atomic writes',exc_info=True)
    except BaseException:
        lease.close()
        raise
    cfg.update(data_dir=str(root / "data"), ui_www_dir=hass.config.path("www", "heating-ai"),
               ui_url="/heating-ai-v1", ui_enabled=True,
               grid_presence_helper=entry.data.get("grid_presence_helper", SOURCE_HINTS["grid"]),
               voltage_entities=entry.data.get("voltage_entities", [SOURCE_HINTS[f"voltage_l{i}"] for i in (1,2,3)]))
    cfg.update({key: entry.options.get(key, default) for key, default in (
        ("min_voltage_v", 190), ("max_voltage_v", 260), ("voltage_recovery_seconds", 30))})
    cfg["boiler_outage_isolation_relay"] = entry.options.get("boiler_outage_isolation_relay","")
    missing = [cfg[key] for key in ("thermostat", "room", "return", "mode", "armed")
               if hass.states.get(cfg[key]) is None]
    if missing:
        lease.close()
        raise ConfigEntryNotReady("Required original V1 entities are missing")
    def open_command_ledger():
        directory = root / "command-journal"
        directory.mkdir(mode=0o700, exist_ok=True)
        boot_id = uuid4().hex
        if (directory / FILENAME).exists():
            ledger = CriticalLedger(directory)
        else:
            ledger = CriticalLedger(directory, owner_id=entry.data["installation_id"],
                                    boot_id="bootstrap-"+boot_id, owner_epoch=0)
        status = ledger.claim_boot(boot_id, expected_owner_id=entry.data["installation_id"])
        return ledger, status
    try:
        ledger, ledger_status = await hass.async_add_executor_job(open_command_ledger)
    except BaseException:
        lease.close()
        raise
    controller = NativeController(hass, cfg)
    controller.attach_command_ledger(ledger, ledger_status)
    runtime = ProductionRuntime(controller, lease)
    backup=backup_state(hass)
    controller._backup_pause=backup.pause
    backup.controllers[id(controller)]=controller

    async def stop_runtime(_event):
        await runtime.close()

    runtime.unsubscribers.append(
        hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, stop_runtime)
    )
    try:
        assets = Path(__file__).parent / "assets"
        state = hass.data.setdefault(DOMAIN, {})
        if not state.get("_api"):
            from .native_api import register as register_native_api
            register_native_api(hass)
            state["_api"] = True
        if not state.get("production_assets"):
            await hass.http.async_register_static_paths([
                StaticPathConfig("/heating_ai_legacy/full-assets", str(assets), cache_headers=True)])
            state["production_assets"] = True
        bundle = await hass.async_add_executor_job(lambda: sha256((assets / "full-panel.js").read_bytes()).hexdigest()[:16])
        await panel_custom.async_register_panel(hass, frontend_url_path="heating-ai-v1",
            webcomponent_name=f"heating-ai-v1-{bundle}", sidebar_title="Опалення",
            sidebar_icon="mdi:home-thermometer", require_admin=True,
            module_url=f"/heating_ai_legacy/full-assets/full-panel-loader.js?v={bundle}",
            config={"entry_id": entry.entry_id})
        runtime.unsubscribers.append(lambda: frontend.async_remove_panel(hass, "heating-ai-v1", warn_if_unknown=False))
        @callback
        def conflict(event):
            entity = event.data.get("entity_id")
            if entity == controller.args["thermostat"]:
                controller._async_day_thermostat_changed(event)
            if (entity == "sensor.heating_heartbeat"
                    and event.data.get("new_state") is not None
                    and event.data["new_state"].context.id != controller._context.id):
                controller._writer = False
                controller._running = False
                hass.states.async_set("sensor.heating_native_owner", "Конфлікт контролерів", {
                    "reason": "Попередній контролер знову активний; нові команди заблоковано"})
                hass.async_create_task(runtime.close(), "Stop conflicting Heating AI writer")
        runtime.unsubscribers.append(hass.bus.async_listen("state_changed", conflict))
        await controller.async_start(writer=True)
        state[entry.entry_id] = runtime
        weather = hass.data.get(WEATHER_ENTITIES)
        provider = weather.get_entity(cfg.get("weather")) if weather is not None else None
        if provider is not None:
            @callback
            def forecast(data):
                if isinstance(data, dict) and isinstance(data.get("forecast"), list):
                    controller._launch(controller._dispatch(controller.weather_event, "heating_weather_forecast", data, {}))
            runtime.unsubscribers.append(provider.async_subscribe_forecast("hourly", forecast))
            try:
                await asyncio.wait_for(provider.async_update_listeners({"hourly"}), 20)
            except (TimeoutError, ValueError, RuntimeError):
                controller.log("Hourly weather refresh unavailable; preserved V1 cache remains subject to its freshness limits", level="WARNING")
        entry.runtime_data = runtime
        entry.async_on_unload(entry.add_update_listener(_reload))
        return True
    except BaseException:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        await runtime.close()
        raise


async def _reload(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)
