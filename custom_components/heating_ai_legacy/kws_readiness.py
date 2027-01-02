"""Read-only qualification of the boiler breaker; never toggles its relay."""
from math import ceil, isfinite

# KWS-306WF documented voltage alarm enum (bitmap values 1 and 2).
# Combined/other codes are deliberately not eligible for automatic reclosure.
VOLTAGE_FAULT_CODES = (1, "1", 2, "2")


def is_voltage_fault(code):
    return type(code) in (int, str, float) and code in VOLTAGE_FAULT_CODES


class KWSReadiness:
    def __init__(self):
        self.grid_since = None
        self.stable_since = None
        self.reset_since = None
        self.not_ready_since = None
        self.last_grid_loss_at = None
        self.last_qualified_link_at = None
        self.link_grace_seconds = 300

    def evaluate(self, now, grid, voltage_ok, rows, reset_delay=120, grid_epoch=None, *, contact_on=False, minimum_v=190, maximum_v=260):
        # The hardware settings and the independent early-trip guard share the
        # same configured limits. Keep the independent guard and all fault gates.
        valid_limits = (all(type(v) in (int, float) and isfinite(v) for v in (minimum_v, maximum_v))
                        and 140 <= minimum_v <= 235 and 210 <= maximum_v <= 300
                        and minimum_v < maximum_v)
        delay = max(120, reset_delay) if type(reset_delay) in (int, float) and isfinite(reset_delay) else 120
        delay = min(900, delay)
        remaining = None
        detail = None
        def fresh(row, age=180):
            at = row.get('at')
            return at is not None and -5 <= now-at <= age

        linked = False
        continue_allowed = False
        hard_stop = False
        if grid != 'on' and not (grid == 'unknown' and contact_on):
            self.not_ready_since = None
            self.last_grid_loss_at = now
            self.grid_since = self.stable_since = self.reset_since = None
            self.last_qualified_link_at = None
            reason = 'grid_absent' if grid == 'off' else 'grid_unknown'
        else:
            known_epoch = (isinstance(grid_epoch, (int, float)) and not isinstance(grid_epoch, bool)
                           and isfinite(grid_epoch) and 0 < grid_epoch <= now)
            if self.grid_since is None:
                # A real contact transition may precede the first controller
                # sample and still qualify an intervening KWS report. Never
                # reuse an older contact epoch after we witnessed a loss.
                after_loss = self.last_grid_loss_at is None or (known_epoch and grid_epoch > self.last_grid_loss_at)
                self.grid_since = grid_epoch if known_epoch and after_loss else now
            elif known_epoch and grid_epoch > self.grid_since:
                # The contact can transition OFF→ON between serialized ticks.
                self.grid_since = grid_epoch
                self.reset_since = self.stable_since = self.last_qualified_link_at = None
                self.not_ready_since = None
            status, relay, fault = (rows.get(k, {}) for k in ('status', 'relay', 'fault'))
            voltages = [rows.get(p, {}) for p in 'abc']
            unknown = (None, 'unknown', 'unavailable')
            code = fault.get('fault_code', status.get('fault_code'))
            fault_value, status_value, relay_value = (r.get('value') for r in (fault, status, relay))
            active_fault = fault_value not in ('off', *unknown)
            active_code = code not in (None, 0, '0', 'none', 'unknown', 'unavailable')
            explicit_fault = active_fault or active_code

            def new_epoch(row):
                return fresh(row) and row['at'] >= self.grid_since

            def measured_outside(row):
                value = row.get('value')
                return isinstance(value, (int, float)) and isfinite(value) and not minimum_v <= value <= maximum_v

            # Old alarms still inhibit demand but are not evidence for taking
            # control away from a manual thermostat. A fresh trip is safety-
            # critical even while the independent voltage guard is stabilizing.
            hard_stop = (
                (active_fault and new_epoch(fault))
                or (active_code and new_epoch(fault if 'fault_code' in fault else status))
                or (valid_limits and any(new_epoch(r) and measured_outside(r) for r in voltages))
            )
            if grid != 'on' or not voltage_ok or not valid_limits:
                # Missing phase telemetry is not a physical outage. Keep the
                # contact's epoch but invalidate readiness and continuity.
                self.stable_since = self.reset_since = None
                self.last_qualified_link_at = None
                reason = 'kws_protection' if hard_stop and explicit_fault else (
                    'grid_unknown' if grid != 'on' else 'voltage_unqualified')
            else:
                if self.stable_since is None:
                    self.stable_since = now
                # Same-device voltage reports establish current local link
                # liveness; an unchanged post-return ON is not a dead relay.
                linked = (all(fresh(r) for r in voltages) and
                          all(r.get('at') is not None and r['at'] <= now+5 and
                              r.get('value') not in (None, 'unknown', 'unavailable')
                              for r in (status, relay, fault, *voltages)))
                # Losing transport must never erase a known trip or relay OFF.
                explicit_off = relay_value not in ('on', *unknown) or status_value not in ('on', 'standby', *unknown)
                bad_voltage = any(fresh(r) and isinstance(r.get('value'), (int, float)) and
                                  (not isfinite(r['value']) or measured_outside(r))
                                  for r in voltages)
                if explicit_fault:
                    reason = 'kws_protection'
                elif status_value == 'standby':
                    reason = 'kws_reset_pending'
                    self.last_qualified_link_at = None
                    self.reset_since = None
                elif explicit_off:
                    reason = 'kws_relay_off'
                elif bad_voltage:
                    reason = 'kws_voltage_unqualified'
                elif not linked:
                    reason = 'kws_link_unknown'
                    # This only permits the caller to consider retaining an
                    # existing command; never authorizes a new HEAT or reclose.
                    continue_allowed = (self.last_qualified_link_at is not None and
                        0 <= now-self.last_qualified_link_at <= self.link_grace_seconds)
                elif not all(isinstance(r['value'], (int, float)) and isfinite(r['value'])
                             and minimum_v <= r['value'] <= maximum_v for r in voltages):
                    reason = 'kws_voltage_unqualified'
                elif any(r['at'] < self.grid_since for r in (*voltages, fault)):
                    # One explicit post-return OFF report is required. HA may
                    # then keep an unchanged OFF without periodically reporting it.
                    reason = 'kws_epoch_unconfirmed'
                elif (self.reset_since is None or now-self.reset_since < delay
                      or now-self.grid_since < delay
                      or now-self.stable_since < 30
                      or min(status['at'], relay['at']) < self.grid_since):
                    reason = 'kws_reset_pending'
                else:
                    reason = 'ready'
                    self.last_qualified_link_at = min(r['at'] for r in voltages)
        if reason in ('kws_protection', 'kws_relay_off', 'kws_voltage_unqualified') or (
                reason == 'kws_link_unknown' and not continue_allowed):
            self.reset_since = None
            self.last_qualified_link_at = None
        elif grid == 'on' and voltage_ok and self.reset_since is None:
            self.reset_since = now
        if reason == 'kws_reset_pending':
            if rows.get('status', {}).get('value') == 'standby':
                detail = 'KWS: апаратний відлік; очікуємо стан ON'
            elif min(rows['status']['at'], rows['relay']['at']) < self.grid_since:
                detail = 'KWS: очікуємо підтвердження реле і статусу після повернення мережі'
            else:
                remaining = ceil(max(0., delay-(now-self.reset_since),
                                     delay-(now-self.grid_since), 30-(now-self.stable_since)))
                detail = f'KWS: підтвердження готовності — ще {remaining} с із {delay:g} с'
        elif reason == 'kws_voltage_unqualified':
            phases = [f'L{i}: {r["value"]:.1f} В' if type(r.get('value')) in (int, float)
                      and isfinite(r['value']) else f'L{i}: немає виміру'
                      for i, r in enumerate((rows.get(p, {}) for p in 'abc'), 1)
                      if not (type(r.get('value')) in (int, float) and isfinite(r['value'])
                              and minimum_v <= r['value'] <= maximum_v)]
            detail = f'KWS: {", ".join(phases)}; потрібно {minimum_v:g}–{maximum_v:g} В'
        elif reason == 'kws_protection':
            detail = f'KWS: активний апаратний захист (код {rows.get("fault", {}).get("fault_code", "невідомий")})'
        elif reason == 'kws_link_unknown':
            detail = 'KWS: немає актуальних даних реле, статусу, аварії або напруги трьох фаз'
        elif reason == 'kws_relay_off':
            detail = 'KWS: реле або стан котла не ON; потрібне підтвердження відновлення'
        labels = dict(grid_absent='Електромережі немає', grid_unknown='Стан електромережі не підтверджено',
            voltage_unqualified='Напруга не підтверджена або поза безпечними межами',
            kws_link_unknown='KWS: немає актуального зв’язку', kws_protection='KWS: активний захист',
            kws_epoch_unconfirmed='KWS: потрібні покази фаз і стан аварії після повернення мережі',
            kws_reset_pending='KWS: очікування підтвердженого відновлення',
            kws_relay_off='KWS: реле вимкнене', kws_voltage_unqualified='KWS: напруга не в нормі', ready='Обладнання готове')
        if grid == 'on':
            if reason == 'ready':
                self.not_ready_since = None
            elif self.not_ready_since is None:
                self.not_ready_since = now
        return dict(hard_stop=hard_stop, ready=reason == 'ready', reason=reason, reason_text=detail or labels[reason],
                    reset_delay_seconds=delay, reset_remaining_seconds=remaining,
                    minimum_v=minimum_v, maximum_v=maximum_v,
                    continue_allowed=continue_allowed, last_qualified_link_at=self.last_qualified_link_at,
                    kws_relay_state=rows.get('relay', {}).get('value'),
                    kws_status=rows.get('status', {}).get('value'),
                    grid_state=grid,
                    kws_fault_state=rows.get('fault', {}).get('value'),
                    kws_relay_at=rows.get('relay', {}).get('at'),
                    kws_status_at=rows.get('status', {}).get('at'),
                    kws_fault_at=rows.get('fault', {}).get('at'),
                    kws_phases_v=[rows.get(p, {}).get('value') for p in 'abc'],
                    grid_confirmed=grid == 'on', grid_contact_on=contact_on is True,
                    voltage_qualified=voltage_ok,
                    kws_link_fresh=linked, kws_contactor_on=rows.get('relay', {}).get('value') == 'on',
                    kws_fault=rows.get('fault', {}).get('fault_code', rows.get('fault', {}).get('value')),
                    kws_reset_pending=reason == 'kws_reset_pending',
                    grid_since=self.grid_since, stable_since=self.stable_since,
                    diagnosis_overdue=self.not_ready_since is not None and
                    now-self.not_ready_since >= delay+300 and reason != 'ready')


class KWSRestorePolicy:
    """One-shot, volatile authorization to restore a previously energized relay.

    Only a witnessed outage or isolated voltage trip qualifies. No cached
    authorization is recovered after a process restart. Never clears a fault.
    All callers must still verify current grid, voltage and thermostat OFF.
    """
    def __init__(self):
        self.previous_grid = None
        self.previous_relay = None
        self.previous_ready = False
        self.last_ready_at = None
        self.outage_at = None
        self.witnessed_blackout = False
        self.outage_fault_seen = False
        self.voltage_only = False
        self.corroborated_stop_id = None
        self.attempted = False
        self.inflight = False
        self.manual_hold = False
        self.status = 'waiting_observation'
        self.unknown_since = None
        self.unknown_grace_seconds = 120

    @property
    def recovery_authorized(self):
        return self.witnessed_blackout or self.outage_fault_seen or bool(self.corroborated_stop_id)

    def cancel(self, reason):
        self.outage_at = None
        self.witnessed_blackout = False
        self.outage_fault_seen = False
        self.voltage_only = False
        self.corroborated_stop_id = None
        self.inflight = False
        self.previous_ready = False
        self.last_ready_at = None
        self.status = reason
        self.unknown_since = None

    def manual_intent(self, action):
        if action in ('turn_off', 'toggle'):
            self.manual_hold = True
            self.cancel('manual_hold')
        elif action == 'turn_on':
            self.manual_hold = False
            self.cancel('manual_on')

    def observe(self, now, report, enabled):
        grid = report.get('grid_state')
        relay = report.get('kws_relay_state')
        fault = report.get('kws_fault')
        if not enabled:
            self.cancel('disabled')
        elif self.manual_hold:
            self.cancel('manual_hold')
        elif grid == 'unknown':
            # Brief OFF -> unknown -> ON transport gap may retain the prior
            # witnessed outage while the fault evidence arrives. Unknown is
            # NEVER permission to close, even with an existing fault receipt.
            if (self.witnessed_blackout and self.outage_at is not None
                    and not self.attempted and report.get('grid_contact_on') is True):
                # A known contact ON with an incomplete phase is not a lost
                # contact. Preserve the observed outage without authorizing
                # any command until independent phase qualification returns.
                self.unknown_since = None
                self.status = 'waiting_phase_qualification'
            elif (self.outage_at is not None and not self.attempted
                    and self.previous_grid in ('off', 'unknown')):
                if self.unknown_since is None:
                    self.unknown_since = now
                if 0 <= now-self.unknown_since <= self.unknown_grace_seconds:
                    self.status = 'waiting_grid_confirmation'
                else:
                    self.cancel('grid_unknown_timeout')
            else:
                self.cancel('grid_unknown')
        elif self.unknown_since is not None:
            if not 0 <= now-self.unknown_since <= self.unknown_grace_seconds:
                self.cancel('grid_unknown_timeout')
            else:
                self.unknown_since = None
        elif grid == 'off' and self.previous_grid != 'off':
            # A real power-loss transition after qualified ON can erase the
            # KWS alarm before it is reported. Opt-in restoration of supply
            # does not require evidence of an over/undervoltage trip.
            recent_on = (self.previous_grid == 'on' and self.previous_relay == 'on'
                         and self.last_ready_at is not None and
                         0 <= now-self.last_ready_at <= 180)
            continuing = (self.witnessed_blackout and self.outage_at is not None
                          and not self.attempted and not self.inflight)
            # A second confirmed loss before our first attempt is part of the
            # same recovery episode. Its new grid epoch and fresh samples
            # still must qualify; no extra attempt is granted.
            if not continuing:
                self.outage_at = now if recent_on else None
                self.witnessed_blackout = recent_on
                self.attempted = self.inflight = False
                self.outage_fault_seen = False
                self.voltage_only = False
                self.corroborated_stop_id = None
            self.status = 'waiting_grid' if self.outage_at is not None else 'no_previous_on_proof'
        # A fresh fault and OFF relay immediately after previously qualified
        # ON also establishes an isolated voltage episode without a grid loss.
        fault_at = report.get('kws_fault_at')
        voltage_trip = (relay == 'off' and report.get('kws_fault_state') == 'on'
                        and is_voltage_fault(fault)
                        and type(fault_at) in (int, float) and -5 <= now-fault_at <= 180
                        and self.last_ready_at is not None and fault_at >= self.last_ready_at)
        other_fault = (not is_voltage_fault(fault) and
                       (report.get('kws_fault_state') == 'on'
                        or fault not in (None,0,'0','off','none','unknown','unavailable')))
        if (enabled and not self.manual_hold and self.outage_at is None
                and self.previous_grid == 'on' and self.previous_relay == 'on'
                and self.last_ready_at is not None and 0 <= now-self.last_ready_at <= 180
                and grid == 'on' and voltage_trip):
            self.outage_at = now
            self.voltage_only = True
            self.attempted = self.inflight = False
            self.outage_fault_seen = True
        if self.outage_at is not None:
            # Permit only documented individual voltage fault codes. Evidence
            # must be contemporaneous with this witnessed episode, never a
            # cached fault from before the prior qualified ON.
            if other_fault:
                self.cancel('other_protection')
            elif voltage_trip and self.outage_at-30 <= fault_at <= now+5:
                self.outage_fault_seen = True
            elif grid == 'on' and relay == 'on' and report.get('kws_status') == 'on':
                self.cancel('restored')
            elif grid == 'on' and not self.attempted:
                self.status = 'waiting_safe_recovery'
        elif enabled and not self.manual_hold and other_fault:
            # A contradictory non-voltage code is still an explicit veto even
            # if the binary alarm is OFF and later clears.
            self.cancel('other_protection')
        # Diagnostic-only outcome: a cleared relay after an unobserved trip
        # (including a restart during an outage) is not authority to reclose.
        if enabled and not self.manual_hold and grid == 'on':
            if report.get('ready') and self.outage_at is None:
                if self.status != 'restored':
                    self.status = 'ready'
            elif (report.get('diagnosis_overdue') and report.get('voltage_qualified')
                    and report.get('kws_link_fresh') and relay == 'off'
                    and report.get('kws_status') in ('off', 'standby')
                    and report.get('kws_fault_state') == 'off' and fault in (0, '0', 'off', 'none')
                    and not (self.outage_at is not None and self.recovery_authorized)):
                self.status = 'manual_confirmation_required'
        self.previous_grid = grid
        self.previous_relay = relay
        self.previous_ready = bool(enabled and not self.manual_hold and grid == 'on' and report.get('ready'))
        if self.previous_ready:
            self.last_ready_at = now

    def eligible(self, now, report, voltage, delay, *, claimed=False):
        if (self.manual_hold or self.unknown_since is not None or self.outage_at is None
                or not self.recovery_authorized
                or (self.attempted and not (claimed and self.inflight)) or
                report.get('grid_state') != 'on' or
                not report.get('voltage_qualified') or not report.get('kws_link_fresh') or
                report.get('kws_relay_state') != 'off' or report.get('kws_status') not in ('off', 'standby') or
                report.get('kws_fault_state') != 'off' or report.get('kws_fault') not in (0, '0', 'off', 'none')):
            return False
        if not isinstance(delay, (int, float)) or not isfinite(delay) or not 0 <= delay <= 900:
            return False
        grid_at, stable_at = report.get('grid_since'), report.get('stable_since')
        if (not isinstance(grid_at, (int, float)) or not isinstance(stable_at, (int, float)) or
                (not self.voltage_only and grid_at <= self.outage_at)
                or now-max(grid_at,self.outage_at) < max(120, delay)
                or now-stable_at < max(120, delay)
                or (self.witnessed_blackout and stable_at < grid_at)
                # No blind time expiry for an unconsumed, witnessed
                # blackout. Current telemetry and one-shot claim still gate
                # reclosure; retain the bounded isolated-trip window.
                or (not self.witnessed_blackout
                    and now-max(grid_at,self.outage_at) > max(600, delay+180))):
            return False
        # Fresh post-return OFF and cleared-fault reports are required, not
        # stale values from before a power failure or before a trip.
        for key in ('kws_relay_at', 'kws_status_at', 'kws_fault_at'):
            at = report.get(key)
            if not isinstance(at, (int, float)) or not max(grid_at,self.outage_at) <= at <= now+5 or now-at > 180:
                return False
        low, high = voltage.get('recovery_low_v'), voltage.get('recovery_high_v')
        if not all(isinstance(v, (int, float)) and isfinite(v) for v in (low, high)) or low >= high:
            return False
        for phases in (voltage.get('phases_v'), report.get('kws_phases_v')):
            if (not isinstance(phases, list) or len(phases) != 3 or
                    not all(isinstance(v, (int, float)) and isfinite(v) and low <= v <= high for v in phases)):
                return False
        return True

    def claim(self):
        if (self.outage_at is None or not self.recovery_authorized or self.attempted
                or self.manual_hold or self.unknown_since is not None
                or self.previous_grid == 'unknown'):
            return False
        self.attempted = self.inflight = True
        self.status = 'attempt_claimed'
        return True

    def finish(self, success):
        self.inflight = False
        if self.outage_at is not None:
            self.status = 'command_sent_waiting_echo' if success else 'attempt_failed_no_retry'
