"""Boot the complete native V1 against real HA APIs and synthetic equipment."""
from __future__ import annotations

import asyncio
import gzip
import io
import os
import tarfile
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import zipfile
from unittest.mock import patch

from build_marketplace import build, ROOT


async def exercise_backup(hass, controller, directory):
    """Use Core's real backup writer; restore representative private files locally."""
    from homeassistant.components.backup.manager import BackupManager, CoreBackupReaderWriter, DATA_MANAGER
    from custom_components.heating_ai_legacy import backup

    writer = CoreBackupReaderWriter(hass)
    manager = BackupManager(hass, writer)
    hass.data[DATA_MANAGER] = manager
    await manager._add_platform(hass, "heating_ai_legacy", backup)
    guard = backup.backup_state(hass)
    guard.controllers[id(controller)] = controller
    journal = controller.decision_journal
    journal.directory.mkdir(exist_ok=True)
    assert journal._backup_pause is guard.pause
    (Path(controller.cfg["atomic_staging_dir"]) / "pending.tmp").write_text("test staging")
    journal.auto_capacity = False
    journal.max_bytes = 20_000
    past = time.time() - 20 * 86400
    old = journal.directory / "backup-regression.json.gz"
    old.write_bytes(gzip.compress(b'{"test":true}'))
    os.utime(old, (past, past))
    (journal.directory / "recent.log.jsonl").write_bytes(b' ' * 15_000)
    journal.used_bytes = None
    gate_hit = False
    original = writer._mkdir_and_generate_backup_contents

    def generate(*args):
        nonlocal gate_hit
        gate_hit = guard.pause.is_set()
        # Rotate would remove the input file while the backup walks it.
        journal.append({"reason": "during backup"}, snapshot={"synthetic": True}, stamp=time.time())
        return original(*args)

    kwargs = dict(agent_ids=[], backup_id="heating065", backup_name="Heating smoke",
                  extra_metadata={}, include_database=False, date_str="2026-11-30T00:00:00+00:00",
                  on_progress=lambda event: None, password=None)
    with patch.object(writer, "_mkdir_and_generate_backup_contents", side_effect=generate):
        archive = await writer._async_create_backup(**kwargs)
    assert gate_hit and old.is_file() and not guard.pause.is_set()
    archive_path = writer.temp_backup_dir / "heating065.tar"
    with tarfile.open(archive_path) as outer:
        inner = outer.extractfile(next(m for m in outer if m.name.endswith("homeassistant.tar.gz")))
        with tarfile.open(fileobj=io.BytesIO(inner.read()), mode="r:gz") as core:
            restored = {m.name: core.extractfile(m).read() for m in core if m.isfile()}
    assert gzip.decompress(restored["data/" + str(old.relative_to(directory))]) == b'{"test":true}'
    state_path = "data/" + str(controller.statefile.relative_to(directory))
    assert json.loads(restored[state_path])["model"] == controller.model
    assert not any(name.startswith("data/.cache/heating-ai/") for name in restored)
    await archive.release_stream()

    with patch.object(writer, "_mkdir_and_generate_backup_contents", side_effect=OSError("simulated disk failure")):
        try:
            await writer._async_create_backup(**kwargs)
        except Exception as exc:
            assert "simulated disk failure" in str(exc)
        else:
            raise AssertionError("Expected backup failure")
    assert not guard.pause.is_set()
    journal.append({"reason": "after backup"}, stamp=time.time())
    assert not old.exists()
    print("PASS: real HA backup callbacks, archive and model restored from tar; maintenance resumes after failure")

    # Diagnostic on the actual Core/SecureTar writer, not a release acceptance.
    # This probe uses synthetic JSON; no real controller state is modified.
    # A valid old/new snapshot is safe; a short read or invalid JSON is not.
    probe = controller.statefile.parent / "heating-ai-backup-race-probe.json"
    staging = Path(controller.cfg["atomic_staging_dir"]) / "backup-race-probe.tmp"
    original_gettarinfo = tarfile.TarFile.gettarinfo
    for scenario, before, after in (
        ("shrink", b'{"payload":"' + b'x' * 8192 + b'"}', b'{"payload":"x"}'),
        ("growth", b'{"payload":"x"}', b'{"payload":"' + b'x' * 8192 + b'"}'),
        ("fixed_size", b'{"payload":"x"}'.ljust(16384),
         (b'{"payload":"' + b'x' * 8192 + b'"}').ljust(16384)),
    ):
        probe.write_bytes(before)
        injected = False
        result = None

        def replace_after_stat(tar, name=None, arcname=None, fileobj=None):
            nonlocal injected
            info = original_gettarinfo(tar, name, arcname, fileobj)
            if (not injected and info is not None
                    and Path(info.name).name == probe.name):
                staging.write_bytes(after)
                os.replace(staging, probe)
                injected = True
            return info

        diagnostic_id = "heatrace-" + scenario
        diagnostic_kwargs = {**kwargs, "backup_id": diagnostic_id}
        try:
            with patch.object(tarfile.TarFile, "gettarinfo", replace_after_stat):
                try:
                    diagnostic_archive = await writer._async_create_backup(**diagnostic_kwargs)
                except Exception as exc:
                    if not injected:
                        raise
                    result = "writer_error:" + type(exc).__name__ + ":" + str(exc)
                else:
                    try:
                        with tarfile.open(writer.temp_backup_dir / (diagnostic_id + ".tar")) as outer:
                            inner = outer.extractfile(next(m for m in outer if m.name.endswith("homeassistant.tar.gz")))
                            with tarfile.open(fileobj=io.BytesIO(inner.read()), mode="r:gz") as core:
                                member = "data/" + str(probe.relative_to(directory))
                                captured = core.extractfile(member).read()
                        try:
                            json.loads(captured)
                        except (ValueError, UnicodeError):
                            result = "invalid_json"
                        else:
                            result = ("valid_old" if captured == before else
                                      "valid_new" if captured == after else "unexpected_contents")
                    finally:
                        await diagnostic_archive.release_stream()
            assert injected, "Core backup did not exercise the targeted stat/open boundary"
            assert result is not None
            assert not guard.pause.is_set()
            print("HA_BACKUP_RACE_DIAGNOSTIC", scenario, result)
            if scenario == "fixed_size":
                assert result in ("valid_old", "valid_new"), result
        finally:
            probe.unlink(missing_ok=True)
            staging.unlink(missing_ok=True)



    # Exercise actual Core cancellation while its executor still owns the
    # backup reader. No production controller state or external devices used.
    from threading import Event
    entered = asyncio.Event()
    finished = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()

    def blocked_generate(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        try:
            if not release.wait(10):
                raise TimeoutError("diagnostic release not signalled")
            return original(*args, **kwargs)
        finally:
            loop.call_soon_threadsafe(finished.set)

    cancellation_kwargs = {**kwargs, "backup_id": "heatrace-cancel"}
    with patch.object(writer, "_mkdir_and_generate_backup_contents", side_effect=blocked_generate):
        task = asyncio.create_task(writer._async_create_backup(**cancellation_kwargs))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert guard.pause.is_set()
            task.cancel()
            done, _ = await asyncio.wait({task}, timeout=0.25)
            early_return = bool(done) and not finished.is_set()
            early_unpause = not guard.pause.is_set() and not finished.is_set()
            print("HA_BACKUP_CANCEL_DIAGNOSTIC", "early_return", early_return,
                  "early_unpause", early_unpause)
        finally:
            release.set()
            try:
                await asyncio.wait_for(finished.wait(), timeout=15)
            finally:
                try:
                    result = await asyncio.wait_for(task, timeout=15)
                except asyncio.CancelledError:
                    pass
                else:
                    await result.release_stream()
    assert not guard.pause.is_set()


async def exercise(directory):
    from homeassistant.core import HomeAssistant
    from custom_components.heating_ai_legacy.critical_ledger import CriticalLedger
    from custom_components.heating_ai_legacy.production import NativeController
    from custom_components.heating_ai_legacy.native_controller.heating_model import DEFAULT_MODEL
    from custom_components.heating_ai_legacy.config_flow import HeatingAIV1OptionsFlow
    from types import SimpleNamespace

    hass = HomeAssistant(str(directory))
    cfg = json.loads((ROOT / "examples/heating_climate.yaml.example").read_text())["heating_climate_controller"]
    cfg.update(allow_actuation=True, data_dir=str(directory / "private"),
        ui_www_dir=str(directory / "www/heating-ai"), ui_url="/heating-ai-v1",
        grid_presence_helper="input_select.grid_presence",
        voltage_entities=["sensor.input_l1", "sensor.input_l2", "sensor.input_l3"])
    Path(cfg["data_dir"]).mkdir()
    state = dict(model=dict(DEFAULT_MODEL, version=6, validated=True), weather=[], energy_bins=[])
    Path(cfg["data_dir"], "state.json").write_text(json.dumps(state))
    telemetry = Path(cfg["data_dir"], "telemetry.jsonl")
    archived = dict(ts=time.time()-300, room=21.8, **{"return":25.},
                    outside=5., power=0., quality=True, measurement_version=3)
    telemetry.write_bytes(json.dumps(archived).encode() + b'\n[]\n\xff\n{"ts":')
    for value in cfg.values():
        if isinstance(value, str) and "." in value and "/" not in value and " " not in value:
            hass.states.async_set(value, "0")
    for role, value in dict(mode="Спостереження", armed="off", room=21.8,
        outside=5, return_=25, fan_control="off", fan_mode="Вимкнено",
        start="23:00:00", end="07:00:00", strategy="Тільки в дозволені години",
        sleep_start="23:00:00", sleep_end="07:00:00",
        night_target=21.5, night_lower=21, night_upper=22,
        target=22, lower=21.5, upper=22.5, grid="on", connection="on",
        grid_voltage=230, energy=125, fan="off").items():
        hass.states.async_set(cfg["return" if role == "return_" else role], value)
    hass.states.async_set(cfg["thermostat"], "heat", {
        "current_temperature":22, "temperature":24, "min_temp":5,
        "max_temp":35, "target_temp_step":.5})
    hass.states.async_set(cfg["grid_presence_helper"], "Наявна мережа")
    for entity in cfg["voltage_entities"]:
        hass.states.async_set(entity,230)
    commands = []
    async def set_temperature(call):
        commands.append(dict(call.data))
        current = hass.states.get(cfg["thermostat"])
        attributes = dict(current.attributes)
        attributes["temperature"] = call.data["temperature"]
        hass.states.async_set(cfg["thermostat"], current.state, attributes)
    async def hvac(call):
        commands.append(dict(call.data))
        current = hass.states.get(cfg["thermostat"])
        hass.states.async_set(cfg["thermostat"], call.data["hvac_mode"], dict(current.attributes))
    hass.services.async_register("climate", "set_temperature", set_temperature)
    hass.services.async_register("climate", "set_hvac_mode", hvac)
    hass.services.async_register("persistent_notification", "create", lambda call: None)
    hass.services.async_register("persistent_notification", "dismiss", lambda call: None)
    from custom_components.heating_ai_legacy.backup import backup_state
    staging = directory / ".cache/heating-ai/test"
    staging.mkdir(parents=True)
    cfg["atomic_staging_dir"] = str(staging)
    controller = NativeController(hass,cfg)
    controller._backup_pause = backup_state(hass).pause
    # Production never receives command authority without the same durable,
    # boot-fenced journal used by the config-entry runtime.  Keep the smoke
    # test on that real safety path instead of injecting a permissive fake.
    journal_dir = directory / "command-journal"
    journal_dir.mkdir()
    owner_id = "synthetic-ha-2026-smoke"
    ledger = CriticalLedger(
        journal_dir,
        owner_id=owner_id,
        boot_id="bootstrap-synthetic-ha-2026-smoke",
        owner_epoch=0,
    )
    controller.attach_command_ledger(
        ledger,
        ledger.claim_boot(
            "synthetic-ha-2026-smoke-boot", expected_owner_id=owner_id
        ),
    )
    try:
        # Real OptionsFlow APIs reject assigning the platform's read-only
        # config_entry property; the options constructor must remain portable.
        options = HeatingAIV1OptionsFlow(SimpleNamespace(data={}, options={}))
        assert (await options.async_step_init())["type"] == "form"
        await controller.async_start(writer=True)
        assert controller.runtime_ready
        migrated_model={**state["model"],"version":state["model"]["version"]+1}
        assert controller.model == migrated_model
        hass.states.async_set("sensor.heating_test_dynamic_input", "21")
        def read_dynamic_input():
            controller.refresh_tick_snapshot()
            snapshot = controller._tick_read_local
            try:
                assert "sensor.heating_test_dynamic_input" not in snapshot.states
                assert controller.get_state("sensor.heating_test_dynamic_input") == "21"
                assert "sensor.heating_test_dynamic_input" in snapshot.states
            finally:
                snapshot.states = None
        with patch.object(type(hass.states),"async_all",
                          side_effect=AssertionError("Heating must only read its bound entities")):
            await asyncio.to_thread(read_dynamic_input)
        assert controller.samples == [archived], controller.samples
        await exercise_backup(hass, controller, directory)
        assert hass.states.get("sensor.heating_ui").attributes["release_verified"] is True
        assert hass.states.get("sensor.heating_ui").attributes["runtime"] == "native_v1"
        # Exercise the packaged spawn import under real HA, not only a stub.
        # Invalid numerical inputs must return the normal job-error protocol
        # without blocking HA or sending any physical service call.
        from custom_components.heating_ai_legacy.native_controller.heating_stability import stable_plan
        finished = asyncio.Event()
        worker_result = {}
        async def collect(payload):
            worker_result.update(payload["result"])
            finished.set()
        # Real HA's package loader does not require /config on sys.path.
        # Remove the fixture's import shortcut before spawning, reproducing it.
        component_root = str(Path(sys.modules["custom_components.heating_ai_legacy"].__file__).resolve().parents[2])
        saved_path = list(sys.path)
        sys.path[:] = [p for p in sys.path if p != component_root]
        try:
            controller.submit_to_executor(controller.calculate_snapshot, "plan", "spawn-smoke",
                                          stable_plan, (), {}, callback=collect)
            await asyncio.wait_for(finished.wait(), 30)
        finally:
            sys.path[:] = saved_path
        assert worker_result["id"] == "spawn-smoke" and worker_result.get("error")
        # A valid production job must return the new dict protocol, even
        # during temporary grid loss. The old stable_plan tuple silently
        # failed the controller's contract after release 0.6.9.
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from custom_components.heating_ai_legacy.native_engine.heating_stability import background_plan_worker
        now = datetime(2026, 12, 1, 19, 11, tzinfo=ZoneInfo("Europe/Kyiv"))
        stamp = now.timestamp()
        plan_model = dict(DEFAULT_MODEL, version=9, validated=True)
        plan_settings = dict(start="23:00", end="07:00",
            strategy="Тільки в дозволені години", target=21.5, lower=21., upper=22.5,
            night_target=21., night_lower=20.5, night_upper=22.,
            sleep_start="23:00", sleep_end="06:30", split_comfort=True,
            morning_min_minutes=30, night_price=2.16, day_price=4.32,
            outage_schedule=dict(valid=True, mode="scheduled", known_until=stamp+172800,
                outages=[dict(start=stamp-600, end=stamp+3600)],
                slots=[dict(start=stamp, end=stamp+172800, off=False)]),
            actuator=dict(action="off", changed_at=stamp-900, safety_stop=True,
                          safety_stop_reason="temporary_supply"))
        worker_result.clear()
        finished.clear()
        before_commands = len(commands)
        controller.submit_to_executor(controller.calculate_snapshot, "plan", "spawn-valid-plan",
            background_plan_worker, (now, 19.8, 20., -8., 0., plan_model, [], plan_settings),
            dict(power_kw=3.), callback=collect)
        await asyncio.wait_for(finished.wait(), 30)
        assert worker_result["id"] == "spawn-valid-plan" and not worker_result.get("error"), worker_result
        ready = worker_result["result"]
        assert isinstance(ready, dict) and ready["status"] == "ready", ready
        assert ready["forecast"]["curve"] and ready["reference"]["segments"], ready
        assert all(s["start"] >= stamp+3600 for s in ready["reference"]["segments"])
        assert len(commands) == before_commands
        print("NATIVE_VALID_PLAN_CONTRACT_OK")
        # The same packaged process must return a coast projection when
        # a held heat request invalidates every numerical candidate.
        worker_result.clear()
        finished.clear()
        earlier = now.replace(hour=8, minute=34)
        exhausted_settings = dict(plan_settings, strategy="Переважно вночі",
            outage_schedule=dict(valid=True, mode="scheduled", known_until=earlier.timestamp()+7200,
                                 outages=[], slots=[]),
            actuator=dict(action="heat", changed_at=earlier.timestamp()-60))
        controller.submit_to_executor(controller.calculate_snapshot, "plan", "spawn-no-feasible-plan",
            background_plan_worker, (earlier, 19.77, 54., -4., 0., plan_model, [], exhausted_settings),
            dict(power_kw=3.), callback=collect)
        await asyncio.wait_for(finished.wait(), 30)
        assert worker_result.get("error") is None, worker_result
        coast = worker_result["result"]
        assert coast["status"] == "no_feasible_plan" and coast["reference"] is None, coast["status"]
        assert len(coast["forecast"]["curve"]) == 48 and not coast["forecast"]["heat_segments"]
        assert len(commands) == before_commands
        print("NATIVE_NO_FEASIBLE_PLAN_CONTRACT_OK")
        strict, preferred, comfort = ("Тільки в дозволені години", "Переважно вночі", "Комфорт протягом доби")
        transitions = (
            (strict, preferred, "off", "auto"),
            (strict, comfort, "on", "fixed_3"),
            (preferred, strict, "unknown", "fixed_6"),
            (preferred, comfort, "recovered", "fixed_9"),
            (comfort, strict, "on", "auto"),
            (comfort, preferred, "unknown", "fixed_9"),
        )
        for previous_strategy, strategy, supply, physical_mode in transitions:
            settings = dict(plan_settings, strategy=strategy,
                actuator=dict(action="off", changed_at=stamp-900, safety_stop=supply in ("off", "unknown"),
                              safety_stop_reason="temporary_supply" if supply in ("off", "unknown") else None),
                modulation_profile=dict(physical_mode=physical_mode, validated=False,
                    electrical_validated=physical_mode=="auto", assumption="electrical_auto_estimate",
                    source_schema="kws_auto_v1", power_source="kws_phases", observed_upper_kw=9.))
            old_settings = dict(settings, strategy=previous_strategy)
            args = (now, 19.8, 20., -8., 0., plan_model, [])
            worker_result.clear()
            finished.clear()
            controller.submit_to_executor(controller.calculate_snapshot, "plan", "matrix-previous",
                background_plan_worker, (*args, old_settings), {}, callback=collect)
            await asyncio.wait_for(finished.wait(), 30)
            old_reference = worker_result["result"]["reference"]
            assert old_reference["policy"]["strategy"] == previous_strategy
            worker_result.clear()
            finished.clear()
            job_id = f"matrix-{previous_strategy}-{strategy}"
            controller.submit_to_executor(controller.calculate_snapshot, "plan", job_id,
                background_plan_worker, (*args, settings), dict(previous=old_reference), callback=collect)
            await asyncio.wait_for(finished.wait(), 30)
            assert worker_result["id"] == job_id and not worker_result.get("error"), worker_result
            result = worker_result["result"]
            assert result["status"] == "ready", (strategy, supply, physical_mode, result["status"])
            assert result["reference"]["policy"]["strategy"] == strategy
            forecast = result["forecast"]
            assert len(forecast["curve"]) == 48
            segments = forecast["heat_segments"]
            assert all(segment["start"] >= stamp+3600 for segment in segments)
            assert all(a["end"] <= b["start"] for a,b in zip(segments,segments[1:]))
            assert len(commands) == before_commands
        print("NATIVE_STRATEGY_SUPPLY_POWER_MATRIX_OK")
        await controller._dispatch(controller.tick,{})
        assert controller.memory.get("last_successful_tick"), controller.memory.get("control_incident")
        assert not commands, "Manual observation must not actuate equipment at startup"
        hass.states.async_set(cfg["mode"], "Автоматичне керування")
        hass.states.async_set(cfg["armed"], "on")
        hass.states.async_set(cfg["voltage_entities"][1],196)
        await controller._dispatch(controller.apply_action,"heat",False)
        assert commands[-1]["hvac_mode"] == "off"
        assert "L2" in hass.states.get("sensor.heating_controller").attributes["reason"]
        try:
            await asyncio.to_thread(controller.call_service,"climate/set_hvac_mode",
                                    entity_id=cfg["thermostat"],hvac_mode="auto")
        except PermissionError:
            pass
        else:
            raise AssertionError("Voltage interlock allowed AUTO")
        hass.states.async_set(cfg["voltage_entities"][1],230)
        controller.async_voltage_status()
        controller.voltage_guard.stable_since = time.time()-31
        assert controller.async_voltage_status()["voltage_qualified"]
        # A positive command must be dispatched by the controller with a live
        # manual-intent token; a bare call_service("heat") is intentionally
        # rejected by the final gateway.
        await controller._dispatch(controller.apply_action,"heat",False)
        assert commands[-1]["hvac_mode"] == "heat"
        await controller.async_close()
        hass.states.async_set(cfg["mode"], "Спостереження")
        hass.states.async_set(cfg["armed"], "off")
        command_count = len(commands)
        restarted = NativeController(hass,cfg)
        try:
            await restarted.async_start(writer=False)
            assert restarted.runtime_ready and restarted.model == migrated_model
            assert restarted.samples[0] == archived
            assert not restarted._learning_rows
            assert len(commands) == command_count
        finally:
            await restarted.async_close()
    finally:
        await controller.async_close()
        assert not controller._handles
        assert not controller._writer
        await hass.async_stop()
    print("PASS: V1 startup and restart on real HA, damaged archive, preserved model, manual pause, physical-service boundary and voltage recovery (synthetic services only)")


def main():
    with TemporaryDirectory() as temp:
        root = Path(temp)
        build(root / "controller.zip")
        target = root / "isolated/custom_components/heating_ai_legacy"
        target.mkdir(parents=True)
        with zipfile.ZipFile(root / "controller.zip") as archive:
            archive.extractall(target)
        sys.path.insert(0, str(root / "isolated"))
        (root / "ha").mkdir()
        asyncio.run(exercise(root / "ha"))


if __name__ == "__main__":
    main()

