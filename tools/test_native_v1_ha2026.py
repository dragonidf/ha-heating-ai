"""Isolated import/observation smoke against actual HA 2026.11 Python APIs.

No production connection, no Home Assistant Core start, no actuator call.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import zipfile

from build_marketplace import build


def row(state, attributes=None, *, age_seconds=0):
    seen = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    return SimpleNamespace(
        state=str(state),
        attributes=attributes or {},
        last_reported=seen,
        last_updated=seen,
    )



async def lifecycle(readings, directory) -> None:
    """Exercise HA 2026.11 native panel lifecycle without production or writes."""
    from unittest.mock import AsyncMock, Mock, patch
    from homeassistant.components import frontend, panel_custom
    from custom_components import heating_ai_legacy as component
    from custom_components.heating_ai_legacy.native_runtime import V1ShadowCoordinator
    from custom_components.heating_ai_legacy.native_bridge import Hass
    from homeassistant.components.recorder.db_schema import StateAttributes
    from homeassistant.core import State

    events = {}
    def publish(entity_id, value, attributes, *, context, state_info=None):
        state = State(entity_id, value, attributes, context=context, state_info=state_info)
        events[entity_id] = SimpleNamespace(data={"new_state": state})

    io = object.__new__(Hass)
    io.hass = SimpleNamespace(states=SimpleNamespace(async_set=publish))
    io._on_loop = lambda callback: callback()
    io._running = True
    io._published = set()
    io._context = None
    large = "x" * 20000
    for entity_id, attribs in {
        "sensor.heating_model": {"active_version": 32, "learning_history": [large],
                                 "journal": [large], "learning_summary": {"analysis": {"status": "ready"}}},
        "sensor.heating_forecast_outlook": {"plan_id": "p1", "curve": [large], "advisory_48h": {"curve": [large]}},
        "sensor.heating_heartbeat": {"runtime": "native_v1"},
    }.items():
        io.set_state(entity_id, state="fixture", attributes=attribs)
        event = events[entity_id]
        assert dict(event.data["new_state"].attributes) == attribs
        stored = StateAttributes.shared_attrs_bytes_from_event(event, None)
        assert 2 < len(stored) <= 12 * 1024, (entity_id, stored)
        assert b"x" * 100 not in stored
        assert all(key.encode() in stored for key in ("active_version", "learning_summary")
                   if entity_id == "sensor.heating_model")

    async def first_refresh(self):
        self.data = await self._async_update_data()

    async def executor(func, *args):
        return func(*args)

    entry = SimpleNamespace(
        entry_id="synthetic-native-v1",
        domain="heating_ai_legacy",
        async_on_unload=Mock(),
        add_update_listener=Mock(return_value=lambda: None),
        data=dict(shadow=True, room="sensor.room", outside="sensor.outside"),
        options={},
        runtime_data=None,
    )
    source = dict(readings)
    source["sensor.heating_ui"] = row("0.3.23", {
        "entities": {"room": "sensor.room", "outside": "sensor.outside",
                     "weather": "weather.synthetic"}
    })
    config = SimpleNamespace(
        async_forward_entry_setups=AsyncMock(),
        async_unload_platforms=AsyncMock(return_value=True),
    )
    hass = SimpleNamespace(
        data={},
        states=SimpleNamespace(get=source.get),
        http=SimpleNamespace(async_register_static_paths=AsyncMock()),
        config=SimpleNamespace(path=lambda *parts: str(
            Path(directory).joinpath(*parts)
        )),
        config_entries=config,
        async_add_executor_job=executor,
        async_create_task=lambda coro, name=None: asyncio.create_task(coro, name=name),
    )
    with (
        patch.object(V1ShadowCoordinator, "async_config_entry_first_refresh", first_refresh),
        patch.object(panel_custom, "async_register_panel", new_callable=AsyncMock) as panel,
        patch.object(frontend, "async_remove_panel") as removed,
        patch("custom_components.heating_ai_legacy.native_api.websocket_api.async_register_command") as api,
    ):
        assert await component.async_setup_entry(hass, entry)
        assert panel.await_count == 1
        args = panel.await_args.kwargs
        assert args["frontend_url_path"] == "heating-v1-preview"
        assert args["module_url"].startswith("/heating_ai_legacy/assets/panel.js?v=")
        assert args["webcomponent_name"] == "heating-v1-native-" + args["module_url"].split("=")[-1]
        assert args["config"]["entry_id"] == entry.entry_id
        assert args["config"]["room"] == "sensor.room"
        assert args["require_admin"] is True
        commands = {call.args[1]._ws_command: call.args[1] for call in api.call_args_list}
        assert set(commands) == {
            "heating_ai_legacy/native_snapshot", "heating_ai_legacy/settings/read",
            "heating_ai_legacy/settings/save", "heating_ai_legacy/manual_energy",
            "heating_ai_legacy/forecast_accuracy", "heating_ai_legacy/learning_events",
        }
        accuracy = commands["heating_ai_legacy/forecast_accuracy"].__wrapped__
        request = {"id": 17}
        connection = SimpleNamespace(user=SimpleNamespace(is_admin=False),
                                     send_error=Mock(), send_result=Mock())
        await accuracy(hass, connection, request)
        connection.send_error.assert_called_once_with(17, "forbidden", "Administrator access required")
        connection.send_error.reset_mock()
        connection.user.is_admin = True
        await accuracy(hass, connection, request)
        connection.send_error.assert_called_once_with(17, "unavailable", "Forecast accuracy is not yet available")
        snapshot_payload = {"revision": "cached", "accuracy_periods": {"groups": []}}
        hass.data[component.DOMAIN]["production-fixture"] = SimpleNamespace(controller=SimpleNamespace(
            _running=True, _writer=True, quality_accuracy_payload=snapshot_payload))
        await accuracy(hass, connection, request)
        connection.send_result.assert_called_once_with(17, snapshot_payload)
        events = commands["heating_ai_legacy/learning_events"].__wrapped__
        payload = {"revision": "a1", "events": [{"kind": "applied", "version": 32}]}
        hass.data[component.DOMAIN]["production-fixture"].controller.learning_events_payload = payload
        request = {"id": 18, "revision": "a1"}
        connection.send_error.reset_mock()
        connection.send_result.reset_mock()
        connection.user.is_admin = False
        await events(hass, connection, request)
        connection.send_error.assert_called_once_with(18, "forbidden", "Administrator access required")
        connection.send_result.assert_not_called()
        connection.send_error.reset_mock()
        connection.user.is_admin = True
        await events(hass, connection, {**request, "revision": "old"})
        connection.send_error.assert_called_once_with(18, "stale", "Learning history changed")
        connection.send_result.assert_not_called()
        connection.send_error.reset_mock()
        await events(hass, connection, request)
        connection.send_result.assert_called_once_with(18, payload)
        connection.send_error.assert_not_called()
        del hass.data[component.DOMAIN]["production-fixture"]
        assert hass.data[component.DOMAIN][entry.entry_id] is entry.runtime_data
        assert entry.runtime_data.data["physical_commands_enabled"] is False
        assert entry.runtime_data.ledger_summary["fenced"] is True
        assert entry.runtime_data.ledger_summary["physical_commands_enabled"] is False
        assert entry.runtime_data.data["native_plan_status"] == "BLOCKED_INPUTS"
        native=entry.runtime_data
        native.native_plan=dict(status="VIRTUAL_CONDITIONAL",computed_at=0)
        native._latest_input_key="prior"
        native._accepted_plan_key="prior"
        native.receive_weather(None)
        assert native.native_plan is None
        assert native._accepted_plan_key is None
        assert native._latest_input_key is None
        snapshot=dict(
            model={"floor_air":.03},room=21.5,floor=25.,outside=5.,
            fire_delta=0.,assumed_kw=6.,
            weather=[dict(ts=1000.,temperature=4.),
                     dict(ts=4600.,temperature=5.)],
            settings=dict(
                target=22.,lower=21.5,upper=22.5,night_target=21.,
                night_lower=20.5,night_upper=21.5,start="23:00",
                end="07:00",sleep_start="23:00",sleep_end="06:30",
                strategy="Тільки в дозволені години",
                outage_schedule=dict(valid=False,outages=[]),
            ),
        )
        a=native._planning_key(snapshot)
        revised=dict(snapshot,weather=[
            dict(ts=1000.,temperature=4.5),snapshot["weather"][1]
        ])
        assert native._planning_key(revised)!=a
        revised=dict(snapshot,settings=dict(snapshot["settings"],
            outage_schedule=dict(valid=True,
                                 outages=[dict(start=6000.,end=7600.)])))
        assert native._planning_key(revised)!=a
        assert native._planning_key(dict(snapshot,assumed_kw=9.))!=a

        assert not hasattr(hass, "services"), "A device service transport must not be present"
        assert await component.async_unload_entry(hass, entry)
        assert entry.entry_id not in hass.data[component.DOMAIN]
        assert removed.call_count == 1
        assert config.async_unload_platforms.await_count == 1



async def source_options():
    """Exercise the actual HA options flow and selectors without touching live data."""
    from unittest.mock import Mock, patch
    from custom_components.heating_ai_legacy import config_flow

    legacy = {"room": "sensor.living", "return": "sensor.return_water",
              "thermostat": "climate.boiler", "grid": "input_boolean.grid"}
    option_entry = SimpleNamespace(data={"runtime": "native_v1", "installation_id": "test"}, options={})
    records = {
        "sensor.house_mean": SimpleNamespace(platform="template", config_entry_id="mean"),
        "sensor.living": SimpleNamespace(platform="mqtt", device_id="room"),
    }
    template = SimpleNamespace(entry_id="mean", data={}, options={
        "state": "{{ states.sensor.living.state | float }}"})
    flow = config_flow.HeatingAIV1OptionsFlow(option_entry)
    flow.hass = SimpleNamespace(config=SimpleNamespace(path=lambda *parts: "/".join(parts)),
        config_entries=SimpleNamespace(async_get_entry=lambda key: template if key=="mean" else None),
        states=SimpleNamespace(get=lambda entity: row(21, {
            "unit_of_measurement": "°C", "device_class": "temperature"}) if entity in records else None))
    async def run_job(function, *args):
        return function(*args)
    flow.hass.async_add_executor_job = run_job
    flow.async_show_form = Mock(side_effect=lambda **kwargs: kwargs)
    flow.async_create_entry = Mock(side_effect=lambda **kwargs: kwargs)
    original = dict(legacy)
    valid = {"min_voltage_v": 190, "max_voltage_v": 260, "voltage_recovery_seconds": 30}
    with (patch.object(config_flow, "load_installation", return_value=(legacy, {})),
          patch("homeassistant.helpers.entity_registry.async_get",
                return_value=SimpleNamespace(async_get=records.get))):
        form = await flow.async_step_init()
        assert "room_source" in [str(marker) for marker in form["data_schema"].schema]
        selected = await flow.async_step_init({**valid, "room_source": "sensor.house_mean"})
        assert selected["data"]["room_source"] == "sensor.house_mean"
        assert legacy == original
        effective = config_flow.with_source_metadata(flow.hass, legacy, selected["data"])
        assert effective["room"] == "sensor.house_mean"
        assert not effective.get("room_dependencies")
        assert not effective.get("observation_templates")
        assert all(effective[k] == original[k] for k in ("thermostat", "grid", "return"))
        option_entry.options.update(selected["data"])
        template.options["state"] = "{{ states.sensor.another_room.state }}"
        selected_again = await flow.async_step_init({**valid, "room_source": "sensor.house_mean"})
        assert selected_again["data"]["room_source"] == "sensor.house_mean"
        assert config_flow.with_source_metadata(flow.hass, legacy, selected_again["data"]) == effective
        restored = await flow.async_step_init({**valid, "restore_sources": True})
        assert config_flow.with_source_metadata(flow.hass, legacy, restored["data"]) == original


def main() -> None:
    with TemporaryDirectory() as temp:
        folder = Path(temp)
        archive = folder / "carrier.zip"
        summary = build(archive)
        assert summary["files"] == 56
        with zipfile.ZipFile(archive) as package:
            assert not any(name.startswith("legacy_app/") for name in package.namelist())
        target = folder / "isolated" / "custom_components" / "heating_ai_legacy"
        target.mkdir(parents=True)
        with zipfile.ZipFile(archive) as package:
            package.extractall(target)
        sys.path.insert(0, str(folder / "isolated"))
        try:
            from custom_components.heating_ai_legacy import async_setup
            from custom_components.heating_ai_legacy.config_flow import HeatingAIV1Flow
            from custom_components.heating_ai_legacy.native_runtime import (
                sample_v1_inputs, calculate_v1_coast,
            )

            assert issubclass(HeatingAIV1Flow, __import__(
                "homeassistant.config_entries", fromlist=["ConfigFlow"]
            ).ConfigFlow)
            assert asyncio.run(async_setup(None, {})) is True

            readings = {
                "sensor.room": row("21.3"),
                "sensor.outside": row("5.0"),
                "sensor.heating_environment": row("25.61", age_seconds=120),
                "sensor.heating_model": row("ok", {
                    "parameters": {
                        "floor_air": .0283966, "room_loss": .008192,
                        "floor_decay": .248832, "heat_gain": 1.0368,
                        "fire_gain": .025,
                        "version": 6,
                        "validated": "true",
                    }
                }, age_seconds=21600),
                "sensor.heating_forecast": row("21.03", {
                    "plan_id": "synthetic-forecast-ID",
                }),
            }
            hass = SimpleNamespace(states=SimpleNamespace(get=readings.get))
            snapshot = sample_v1_inputs(
                hass, {"room": "sensor.room", "outside": "sensor.outside"}
            )
            # Learned model is versioned calibration, not a physical
            # sensor: a six-hour-old unchanged calibration is valid.
            assert snapshot["parameters"]["heat_gain"] == 1.0368
            assert snapshot["learned_model_source"]["version"] == 6
            result = calculate_v1_coast(snapshot)
            assert result["mode"] == "COMPATIBILITY_SHADOW"
            assert result["physical_commands_enabled"] is False
            assert result["forecast_qualified"] is False
            assert result["source_plan_id"] == "synthetic-forecast-ID"
            assert result["legacy_plan"]["status"] == "LEGACY_UNAVAILABLE"
            assert isinstance(result["three_hour_end_c"], float)
            assert result["scenario"] == "three_hour_coast_without_heating_or_fire"
            asyncio.run(lifecycle(readings, folder / "private-shadow"))
            asyncio.run(source_options())
            from custom_components.heating_ai_legacy.plan_snapshot import mirror_legacy_plan
            timestamp = datetime.now(timezone.utc).timestamp()
            candidate = mirror_legacy_plan({
                "created_at": datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
                "execution_state": "advisory",
                "plan_id": "synthetic-plan",
                "planned_kwh": 3.5,
                "curve": [
                    {"ts": timestamp + 600, "temperature": 21.3, "target": 21.5},
                    {"ts": timestamp + 1200, "temperature": 21.4, "target": 21.5},
                ],
                "heat_segments": [
                    {"start": timestamp + 600, "end": timestamp + 1200, "power_kw": 6},
                ],
            }, timestamp)
            assert candidate["status"] == "LEGACY_MIRROR"
            assert len(candidate["curve"]) == 2 and len(candidate["segments"]) == 1
            assert candidate["execution_verified"] is False
            old = mirror_legacy_plan({
                "created_at": datetime.fromtimestamp(timestamp - 86400, timezone.utc).isoformat(),
                "curve": candidate["curve"],
            }, timestamp)
            assert old["status"] == "LEGACY_UNAVAILABLE"

            stale = dict(readings)
            stale["sensor.room"] = row("21.3", age_seconds=3600)
            try:
                sample_v1_inputs(
                    SimpleNamespace(states=SimpleNamespace(get=stale.get)),
                    {"room": "sensor.room", "outside": "sensor.outside"},
                )
            except ValueError:
                pass
            else:
                raise AssertionError("Stale room value incorrectly accepted")
            unavailable = dict(readings)
            unavailable["sensor.outside"] = row("unavailable")
            try:
                sample_v1_inputs(
                    SimpleNamespace(states=SimpleNamespace(get=unavailable.get)),
                    {"room": "sensor.room", "outside": "sensor.outside"},
                )
            except ValueError:
                pass
            else:
                raise AssertionError("Unknown outside temperature treated as zero")
            print("PASS: real HA import, original V1 coast and stale input guards; no physical calls")
        finally:
            sys.path.remove(str(folder / "isolated"))


if __name__ == "__main__":
    main()
