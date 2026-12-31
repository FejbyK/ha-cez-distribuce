"""Integration-style unit tests for coordinator, sensors, services, and API client sessions.

Uses lightweight stubs for Home Assistant, aiohttp, bs4, and voluptuous so the
entire test suite runs with the Python standard library (`python3 -m unittest`)
as well as `pytest` without requiring a full Home Assistant installation.
"""
from __future__ import annotations

import asyncio
import importlib
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

PRAGUE = ZoneInfo("Europe/Prague")


class _FakeRecorder:
    """Minimal in-memory Recorder backing external statistics for tests."""

    def __init__(self) -> None:
        self.stats: dict[str, dict[datetime, dict[str, Any]]] = {}
        self.write_calls: list[tuple[str, int]] = []
        self.executor_jobs = 0
        self.period_queries = 0

    async def async_add_executor_job(self, func, *args):
        self.executor_jobs += 1
        return func(*args)

    def add_external_statistics(self, metadata: dict[str, Any], statistics: list[dict[str, Any]]) -> None:
        stat_id = metadata["statistic_id"]
        self.write_calls.append((stat_id, len(statistics)))
        bucket = self.stats.setdefault(stat_id, {})
        for row in statistics:
            bucket[row["start"]] = dict(row)

    def get_last_statistics(self, _hass, number_of_stats: int, statistic_id: str, *_args):
        bucket = self.stats.get(statistic_id)
        if not bucket:
            return {}
        ordered = [
            {**bucket[ts], "start": ts.timestamp()}
            for ts in sorted(bucket)[-number_of_stats:]
        ]
        return {statistic_id: ordered}

    def statistics_during_period(
        self,
        _hass,
        start_time: datetime,
        end_time: datetime | None,
        statistic_ids: set[str],
        period: str,
        *_args,
    ):
        self.period_queries += 1
        result: dict[str, list[dict[str, Any]]] = {}
        for stat_id in statistic_ids:
            bucket = self.stats.get(stat_id, {})
            rows = []
            for ts in sorted(bucket):
                if ts < start_time:
                    continue
                if end_time is not None and ts >= end_time:
                    continue
                rows.append({**bucket[ts], "start": ts.timestamp()})
            if rows:
                if period == "month":
                    result[stat_id] = [rows[-1]]
                else:
                    result[stat_id] = rows
        return result


class _FakeServices:
    def __init__(self) -> None:
        self._services: dict[tuple[str, str], Any] = {}

    def has_service(self, domain: str, service: str) -> bool:
        return (domain, service) in self._services

    def async_register(
        self, domain: str, service: str, handler, schema=None, supports_response=None
    ) -> None:
        self._services[(domain, service)] = (handler, schema, supports_response)

    def async_remove(self, domain: str, service: str) -> None:
        self._services.pop((domain, service), None)

    async def async_call(self, domain: str, service: str, data: dict[str, Any]) -> Any:
        handler, _, _ = self._services[(domain, service)]
        call = types.SimpleNamespace(data=data)
        return await handler(call)


class _FakeHass:
    def __init__(self, recorder: _FakeRecorder, currency: str = "CZK") -> None:
        self.recorder = recorder
        self.config = types.SimpleNamespace(currency=currency, language="cs")
        self.data: dict[str, Any] = {}
        self.services = _FakeServices()


class _FakeEntry:
    def __init__(
        self,
        entry_id: str = "entry-1",
        title: str = "Doma",
        data: dict[str, Any] | None = None,
        options: dict[str, Any] | None = None,
    ) -> None:
        self.entry_id = entry_id
        self.title = title
        self.data = data or {}
        self.options = options or {}


def _install_stubs() -> dict[str, Any]:
    """Install lightweight stubs into sys.modules and return originals to restore."""
    saved: dict[str, Any] = {}

    def _put(name: str, mod: types.ModuleType) -> None:
        if name not in saved:
            saved[name] = sys.modules.get(name)
        sys.modules[name] = mod

    # Clear previously imported custom_components.cez_distribuce modules so they bind fresh stubs
    for key in list(sys.modules):
        if key == "custom_components" or key.startswith("custom_components.cez_distribuce"):
            saved.setdefault(key, sys.modules.pop(key))

    # --- aiohttp stub ---
    aiohttp_mod = types.ModuleType("aiohttp")

    class _FakeClientSession:
        def __init__(self, *args, **kwargs) -> None:
            self.closed = False
            self.kwargs = kwargs

        async def close(self) -> None:
            self.closed = True

    class _FakeCookieJar:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def clear(self) -> None:
            pass

    class _FakeClientTimeout:
        def __init__(self, total=None) -> None:
            self.total = total

    class _FakeClientError(Exception):
        pass

    aiohttp_mod.ClientSession = _FakeClientSession
    aiohttp_mod.CookieJar = _FakeCookieJar
    aiohttp_mod.DummyCookieJar = _FakeCookieJar
    aiohttp_mod.ClientTimeout = _FakeClientTimeout
    aiohttp_mod.ClientError = _FakeClientError
    _put("aiohttp", aiohttp_mod)

    # --- bs4 stub ---
    bs4_mod = types.ModuleType("bs4")
    bs4_mod.BeautifulSoup = object
    _put("bs4", bs4_mod)

    # --- voluptuous stub ---
    vol_mod = types.ModuleType("voluptuous")
    vol_mod.Schema = lambda schema: schema
    vol_mod.Optional = lambda key, default=None: key
    vol_mod.Required = lambda key, default=None: key
    vol_mod.All = lambda *validators: validators
    vol_mod.Coerce = lambda t: t
    vol_mod.Range = lambda **kwargs: kwargs
    vol_mod.In = lambda opts: opts
    _put("voluptuous", vol_mod)

    # --- homeassistant stubs ---
    ha = types.ModuleType("homeassistant")
    _put("homeassistant", ha)

    ha_const = types.ModuleType("homeassistant.const")

    class _Platform(StrEnum):
        SENSOR = "sensor"
        BINARY_SENSOR = "binary_sensor"

    class _UnitOfEnergy(StrEnum):
        KILO_WATT_HOUR = "kWh"

    ha_const.Platform = _Platform
    ha_const.UnitOfEnergy = _UnitOfEnergy
    _put("homeassistant.const", ha_const)

    ha_core = types.ModuleType("homeassistant.core")
    ha_core.HomeAssistant = object
    ha_core.ServiceCall = object
    ha_core.CALLBACK_TYPE = Any
    ha_core.callback = lambda fn: fn
    _put("homeassistant.core", ha_core)

    ha_loader = types.ModuleType("homeassistant.loader")

    async def _fake_async_get_integration(_hass, _domain):
        return types.SimpleNamespace(version="1.4.3")

    ha_loader.async_get_integration = _fake_async_get_integration
    _put("homeassistant.loader", ha_loader)

    ha_ce = types.ModuleType("homeassistant.config_entries")
    ha_ce.ConfigEntry = _FakeEntry
    ha_ce.ConfigFlow = type("ConfigFlow", (), {"__init_subclass__": classmethod(lambda cls, **kw: None)})
    ha_ce.OptionsFlow = type("OptionsFlow", (), {})
    ha_ce.OptionsFlowWithReload = type("OptionsFlowWithReload", (), {})
    _put("homeassistant.config_entries", ha_ce)

    ha_def = types.ModuleType("homeassistant.data_entry_flow")
    ha_def.FlowResult = dict
    ha_def.AbortFlow = type("AbortFlow", (Exception,), {})
    _put("homeassistant.data_entry_flow", ha_def)

    ha_exc = types.ModuleType("homeassistant.exceptions")
    _ha_error = type("HomeAssistantError", (Exception,), {})
    ha_exc.HomeAssistantError = _ha_error
    ha_exc.ConfigEntryAuthFailed = type("ConfigEntryAuthFailed", (_ha_error,), {})
    ha_exc.ConfigEntryError = type("ConfigEntryError", (_ha_error,), {})
    ha_exc.ConfigEntryNotReady = type("ConfigEntryNotReady", (_ha_error,), {})
    _put("homeassistant.exceptions", ha_exc)

    ha_util = types.ModuleType("homeassistant.util")
    _put("homeassistant.util", ha_util)

    ha_dt = types.ModuleType("homeassistant.util.dt")
    ha_dt._now_override = None
    ha_dt.DEFAULT_TIME_ZONE = PRAGUE
    ha_dt.get_default_time_zone = lambda: PRAGUE
    ha_dt.as_local = lambda dt: dt.astimezone(PRAGUE)
    ha_dt.now = lambda: (
        ha_dt._now_override
        if ha_dt._now_override is not None
        else datetime.now(PRAGUE)
    )
    ha_dt.utcnow = lambda: (
        ha_dt._now_override.astimezone(timezone.utc)
        if ha_dt._now_override is not None
        else datetime.now(timezone.utc)
    )
    ha_util.dt = ha_dt
    _put("homeassistant.util.dt", ha_dt)

    # Recorder stubs
    ha_comp = types.ModuleType("homeassistant.components")
    _put("homeassistant.components", ha_comp)

    ha_rec = types.ModuleType("homeassistant.components.recorder")
    ha_rec.get_instance = lambda hass: hass.recorder
    _put("homeassistant.components.recorder", ha_rec)

    ha_rec_models = types.ModuleType("homeassistant.components.recorder.models")
    ha_rec_models.StatisticData = dict
    ha_rec_models.StatisticMeanType = types.SimpleNamespace(NONE="none")
    ha_rec_models.StatisticMetaData = dict
    _put("homeassistant.components.recorder.models", ha_rec_models)

    ha_rec_stats = types.ModuleType("homeassistant.components.recorder.statistics")
    ha_rec_stats.async_add_external_statistics = lambda hass, meta, stats: hass.recorder.add_external_statistics(meta, stats)
    ha_rec_stats.get_last_statistics = lambda hass, n, sid, *a: hass.recorder.get_last_statistics(hass, n, sid, *a)
    ha_rec_stats.statistics_during_period = lambda hass, s, e, sids, p, *a: hass.recorder.statistics_during_period(hass, s, e, sids, p, *a)
    _put("homeassistant.components.recorder.statistics", ha_rec_stats)

    # Sensor stubs
    ha_sensor = types.ModuleType("homeassistant.components.sensor")
    ha_sensor.SensorDeviceClass = types.SimpleNamespace(
        ENERGY="energy", MONETARY="monetary", TIMESTAMP="timestamp"
    )
    ha_sensor.SensorStateClass = types.SimpleNamespace(
        TOTAL="total", TOTAL_INCREASING="total_increasing"
    )

    class _SensorEntity:
        @property
        def name(self):
            return getattr(self, "_attr_name", None)

        @property
        def unique_id(self):
            return getattr(self, "_attr_unique_id", None)

        @property
        def device_class(self):
            return getattr(self, "_attr_device_class", None)

        @property
        def state_class(self):
            return getattr(self, "_attr_state_class", None)

        @property
        def native_unit_of_measurement(self):
            return getattr(self, "_attr_native_unit_of_measurement", None)

    ha_sensor.SensorEntity = _SensorEntity
    _put("homeassistant.components.sensor", ha_sensor)

    # Binary sensor stubs
    ha_bsensor = types.ModuleType("homeassistant.components.binary_sensor")
    ha_bsensor.BinarySensorDeviceClass = types.SimpleNamespace(PROBLEM="problem")

    class _BinarySensorEntity:
        @property
        def name(self):
            return getattr(self, "_attr_name", None)

        @property
        def unique_id(self):
            return getattr(self, "_attr_unique_id", None)

        @property
        def device_class(self):
            return getattr(self, "_attr_device_class", None)

        @property
        def icon(self):
            return getattr(self, "_attr_icon", None)

    ha_bsensor.BinarySensorEntity = _BinarySensorEntity
    _put("homeassistant.components.binary_sensor", ha_bsensor)

    # Helpers stubs
    ha_helpers = types.ModuleType("homeassistant.helpers")
    _put("homeassistant.helpers", ha_helpers)

    ha_er = types.ModuleType("homeassistant.helpers.entity_registry")
    ha_er.async_get = lambda hass: types.SimpleNamespace(
        async_get_entity_id=lambda *a: None, async_remove=lambda *a: None
    )
    ha_helpers.entity_registry = ha_er
    _put("homeassistant.helpers.entity_registry", ha_er)

    ha_entity = types.ModuleType("homeassistant.helpers.entity")
    ha_entity.DeviceInfo = dict
    ha_entity.EntityCategory = types.SimpleNamespace(DIAGNOSTIC="diagnostic")
    _put("homeassistant.helpers.entity", ha_entity)

    ha_selector = types.ModuleType("homeassistant.helpers.selector")

    class _FakeDateSelector:
        pass

    class _FakeTextSelectorType(StrEnum):
        EMAIL = "email"
        PASSWORD = "password"
        TEXT = "text"

    class _FakeTextSelectorConfig:
        def __init__(
            self,
            *,
            type: Any = _FakeTextSelectorType.TEXT,
            autocomplete: str | None = None,
            **_kwargs,
        ) -> None:
            self.type = type
            self.autocomplete = autocomplete

    class _FakeTextSelector:
        def __init__(self, config: Any = None) -> None:
            self.config = config

    ha_selector.DateSelector = _FakeDateSelector
    ha_selector.TextSelector = _FakeTextSelector
    ha_selector.TextSelectorConfig = _FakeTextSelectorConfig
    ha_selector.TextSelectorType = _FakeTextSelectorType
    ha_helpers.selector = ha_selector
    _put("homeassistant.helpers.selector", ha_selector)

    ha_ep = types.ModuleType("homeassistant.helpers.entity_platform")
    ha_ep.AddEntitiesCallback = Any
    _put("homeassistant.helpers.entity_platform", ha_ep)

    ha_event = types.ModuleType("homeassistant.helpers.event")
    ha_event.async_track_time_interval = lambda *a, **kw: (lambda: None)
    _put("homeassistant.helpers.event", ha_event)

    ha_storage = types.ModuleType("homeassistant.helpers.storage")

    class _FakeStore:
        def __init__(self, hass, _version, key) -> None:
            self._hass = hass
            self._key = key
            self._data = None

        async def async_load(self):
            backing = getattr(self._hass, "store_backing", None)
            if backing is not None and self._key in backing:
                return backing[self._key]
            return self._data

        async def async_save(self, data) -> None:
            self._data = data
            backing = getattr(self._hass, "store_backing", None)
            if backing is not None:
                backing[self._key] = data

        def async_delay_save(self, data_func, _delay: float = 0) -> None:
            data = data_func()
            self._data = data
            backing = getattr(self._hass, "store_backing", None)
            if backing is not None:
                backing[self._key] = data

        async def async_remove(self) -> None:
            self._data = None
            backing = getattr(self._hass, "store_backing", None)
            if backing is not None:
                backing.pop(self._key, None)

    ha_storage.Store = _FakeStore
    _put("homeassistant.helpers.storage", ha_storage)

    ha_uc = types.ModuleType("homeassistant.helpers.update_coordinator")

    class _FakeCoordinator:
        def __class_getitem__(cls, _item):
            return cls

        def __init__(self, hass, logger, name, update_interval=None, config_entry=None) -> None:
            self.hass = hass
            self.logger = logger
            self.name = name
            self.update_interval = update_interval
            self.config_entry = config_entry
            self.data = None

        def async_set_updated_data(self, data) -> None:
            self.data = data

        async def async_refresh(self) -> None:
            self.data = await self._async_update_data()

    class _FakeCoordinatorEntity:
        def __class_getitem__(cls, _item):
            return cls

        def __init__(self, coordinator) -> None:
            self.coordinator = coordinator

        @property
        def available(self) -> bool:
            return True

    ha_uc.DataUpdateCoordinator = _FakeCoordinator
    ha_uc.CoordinatorEntity = _FakeCoordinatorEntity
    ha_uc.UpdateFailed = type("UpdateFailed", (Exception,), {})
    _put("homeassistant.helpers.update_coordinator", ha_uc)

    return saved


def _restore_stubs(saved: dict[str, Any]) -> None:
    for key in list(sys.modules):
        if key == "custom_components" or key.startswith("custom_components.cez_distribuce"):
            sys.modules.pop(key, None)
    for name, orig in saved.items():
        if orig is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = orig


class _FakeApiClient:
    """Fake API client returning deterministic 15-min PND data."""

    def __init__(
        self,
        pnd_values: list[dict[str, Any]],
        *,
        status_codes: list[str] | None = None,
        readings: list[dict[str, Any]] | None = None,
        signals: dict[str, Any] | None = None,
        outages: list[dict[str, Any]] | None = None,
        unit: str = "kW",
    ) -> None:
        self._pnd_values = pnd_values
        self._status_codes = status_codes if status_codes is not None else ["03", "05"]
        self._readings = readings if readings is not None else []
        self._signals = signals if signals is not None else {"signals": []}
        self._outages = outages if outages is not None else []
        self._unit = unit
        self.pnd_calls = 0
        self.pnd_status_calls = 0
        self.close_calls = 0
        self.requested_assembly_codes: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        await self.async_close()

    async def login(self) -> None:
        return None

    async def async_close(self) -> None:
        self.close_calls += 1

    async def get_readings(self, _uid: str):
        return list(self._readings)

    async def get_signals(self, _ean: str):
        return dict(self._signals)

    async def get_outages(self, _ean: str):
        return list(self._outages)

    async def get_pnd_data(self, **kwargs):
        self.pnd_calls += 1
        if "assembly_code" in kwargs:
            self.requested_assembly_codes.append(kwargs["assembly_code"])
        return [{"unit": self._unit, "values": list(self._pnd_values)}]

    async def get_pnd_status(self, _partner: str):
        self.pnd_status_calls += 1
        return {"assemblyCodes": list(self._status_codes)}


def _make_day_15min_values(local_date_str: str, kw_value: float = 2.0) -> list[dict[str, Any]]:
    """Generate 96 quarter-hour kW points covering one full Europe/Prague calendar day.

    MEPAS `pnd/data` returns `time` as the END of each interval in UTC.
    """
    day = datetime.fromisoformat(local_date_str).replace(tzinfo=PRAGUE)
    next_day = day + timedelta(days=1)
    cur = day.astimezone(timezone.utc)
    end = next_day.astimezone(timezone.utc)
    values = []
    while cur < end:
        cur += timedelta(minutes=15)
        values.append({"time": cur.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "value": kw_value})
    return values


class TestCoordinatorAndSensors(unittest.IsolatedAsyncioTestCase):
    """End-to-end tests of deduplication, throttling, recalculation, sessions, and sensors."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._saved_modules = _install_stubs()
        cls.cez_init = importlib.import_module("custom_components.cez_distribuce")
        cls.cez_api = importlib.import_module("custom_components.cez_distribuce.api")
        cls.cez_const = importlib.import_module("custom_components.cez_distribuce.const")
        cls.cez_flow = importlib.import_module("custom_components.cez_distribuce.config_flow")
        cls.cez_coord = importlib.import_module("custom_components.cez_distribuce.coordinator")
        cls.cez_sensor = importlib.import_module("custom_components.cez_distribuce.sensor")
        cls.cez_bsensor = importlib.import_module("custom_components.cez_distribuce.binary_sensor")
        cls.dt_util = sys.modules["homeassistant.util.dt"]

    @classmethod
    def tearDownClass(cls) -> None:
        _restore_stubs(cls._saved_modules)

    def tearDown(self) -> None:
        self.dt_util._now_override = None

    async def test_dedup_throttling_monthly_and_last_day_sensors(self) -> None:
        # Pretend "now" is 2026-04-15 10:00 Prague (CEST = UTC+2)
        fixed_now = datetime(2026, 4, 15, 10, 0, tzinfo=PRAGUE)
        self.dt_util._now_override = fixed_now

        class _FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now.astimezone(tz) if tz else fixed_now.replace(tzinfo=None)

        orig_dt = self.cez_coord.datetime
        self.cez_coord.datetime = _FixedDatetime
        self.addCleanup(setattr, self.cez_coord, "datetime", orig_dt)
        recorder = _FakeRecorder()
        hass = _FakeHass(recorder, currency="CZK")

        # Provide 2 full local days: 2026-04-13 and 2026-04-14 (up to midnight 2026-04-15 00:00 CEST)
        # Each 15-min interval is 2.0 kW -> 0.5 kWh -> 2.0 kWh/hour -> 48.0 kWh/day
        # NT is 00:00-06:00 (6 hours = 12.0 kWh/day), VT is 18 hours = 36.0 kWh/day
        pnd_values = (
            _make_day_15min_values("2026-04-13", kw_value=2.0)
            + _make_day_15min_values("2026-04-14", kw_value=2.0)
        )
        client = _FakeApiClient(pnd_values)
        signals_data = {
            "signals": [
                {"signal": "a3b7dp01", "datum": "13.04.2026", "casy": "00:00-06:00"},
                {"signal": "a3b7dp01", "datum": "14.04.2026", "casy": "00:00-06:00"},
            ]
        }

        coordinator = self.cez_coord.CezDistribuceCoordinator(
            hass,
            client,
            ean="859182400100000001",
            uid="uid-1",
            partner="p-1",
            anlage="a-1",
            om_type="S",
            hdo_signal="a3b7dp01",
            price_vt=5.0,
            price_nt=2.0,
        )
        coordinator.data = {self.cez_const.DATA_SIGNALS: signals_data}
        await coordinator._async_update_hdo_history(signals_data)

        # First import writes all 6 external statistics (consumption, vt, nt, cost_vt, cost_nt, cost_total)
        await coordinator._async_update_pnd_statistics(signals_data)
        self.assertEqual(len(recorder.write_calls), 6)
        first_pnd_calls = client.pnd_calls
        self.assertGreater(first_pnd_calls, 0)

        # Second call immediately afterwards should be throttled (data already reaches today's local midnight)
        await coordinator._async_update_pnd_statistics(signals_data)
        self.assertEqual(client.pnd_calls, first_pnd_calls)
        self.assertEqual(len(recorder.write_calls), 6)

        # Force fetch with identical data -> fetches from MEPAS, but dedup skips ALL 6 Recorder writes!
        await coordinator._async_update_pnd_statistics(
            signals_data,
            force_fetch_start=datetime(2026, 4, 13, 0, 0, tzinfo=timezone.utc),
        )
        self.assertGreater(client.pnd_calls, first_pnd_calls)
        self.assertEqual(len(recorder.write_calls), 6)

        # Compute monthly & last-day summaries
        await coordinator._async_update_monthly_consumption(signals_data)
        entry = _FakeEntry(data={self.cez_const.CONF_EAN: coordinator.ean})

        # Monthly consumption: 2 days * 48 kWh = 96 kWh (VT=72, NT=24)
        m_tot = self.cez_sensor.CezMonthlyConsumptionSensor(coordinator, entry, coordinator.ean)
        m_vt = self.cez_sensor.CezMonthlyConsumptionSensor(coordinator, entry, coordinator.ean, "VT")
        m_nt = self.cez_sensor.CezMonthlyConsumptionSensor(coordinator, entry, coordinator.ean, "NT")
        self.assertAlmostEqual(m_tot.native_value, 96.0, places=3)
        self.assertAlmostEqual(m_vt.native_value, 72.0, places=3)
        self.assertAlmostEqual(m_nt.native_value, 24.0, places=3)

        # Monthly cost: VT = 72 * 5 = 360 CZK, NT = 24 * 2 = 48 CZK, total = 408 CZK
        mc_tot = self.cez_sensor.CezMonthlyCostSensor(coordinator, entry, coordinator.ean)
        mc_vt = self.cez_sensor.CezMonthlyCostSensor(coordinator, entry, coordinator.ean, "VT")
        mc_nt = self.cez_sensor.CezMonthlyCostSensor(coordinator, entry, coordinator.ean, "NT")
        self.assertEqual(mc_tot.device_class, "monetary")
        self.assertEqual(mc_tot.state_class, "total")
        self.assertEqual(mc_tot.native_unit_of_measurement, "CZK")
        self.assertEqual(mc_tot.last_reset, datetime(2026, 4, 1, 0, 0, tzinfo=PRAGUE))
        self.assertAlmostEqual(mc_tot.native_value, 408.0, places=2)
        self.assertAlmostEqual(mc_vt.native_value, 360.0, places=2)
        self.assertAlmostEqual(mc_nt.native_value, 48.0, places=2)

        # Last complete day (2026-04-14): 48 kWh total, 36 VT, 12 NT
        ld_tot = self.cez_sensor.CezLastDayConsumptionSensor(coordinator, entry, coordinator.ean)
        ld_vt = self.cez_sensor.CezLastDayConsumptionSensor(coordinator, entry, coordinator.ean, "VT")
        ld_nt = self.cez_sensor.CezLastDayConsumptionSensor(coordinator, entry, coordinator.ean, "NT")
        self.assertEqual(ld_tot.last_reset, datetime(2026, 4, 14, 0, 0, tzinfo=PRAGUE))
        self.assertAlmostEqual(ld_tot.native_value, 48.0, places=3)
        self.assertAlmostEqual(ld_vt.native_value, 36.0, places=3)
        self.assertAlmostEqual(ld_nt.native_value, 12.0, places=3)
        self.assertEqual(ld_tot.extra_state_attributes["datum"], "2026-04-14")
        self.assertAlmostEqual(ld_tot.extra_state_attributes["naklady"], 204.0, places=2)

        # Now change prices and run recalculate_costs_only=True via coordinator -> NO MEPAS call, costs updated!
        coordinator._price_vt = 10.0
        coordinator._price_nt = 4.0
        pnd_before_recalc = client.pnd_calls
        writes_before_recalc = len(recorder.write_calls)

        await coordinator.async_recalculate_statistics(days=30, recalculate_costs_only=True)
        self.assertEqual(client.pnd_calls, pnd_before_recalc)
        # All 3 cost stats changed so exactly 3 writes occurred
        self.assertEqual(len(recorder.write_calls) - writes_before_recalc, 3)
        self.assertAlmostEqual(mc_tot.native_value, 816.0, places=2)
        self.assertAlmostEqual(mc_vt.native_value, 720.0, places=2)
        self.assertAlmostEqual(mc_nt.native_value, 96.0, places=2)

        # Full recalculation (recalculate_costs_only=False) after changing HDO signal
        # Switch to a different schedule with 12h NT (00:00-12:00) -> 24 kWh NT + 24 kWh VT per day
        signals_data["signals"] = [
            {"signal": "b2c3dp02", "datum": "13.04.2026", "casy": "00:00-12:00"},
            {"signal": "b2c3dp02", "datum": "14.04.2026", "casy": "00:00-12:00"},
        ]
        coordinator._hdo_signal = "b2c3dp02"
        coordinator._hdo_history = None
        await coordinator._async_update_hdo_history(signals_data)
        await coordinator.async_recalculate_statistics(days=30, recalculate_costs_only=False)
        self.assertAlmostEqual(m_vt.native_value, 48.0, places=3)
        self.assertAlmostEqual(m_nt.native_value, 48.0, places=3)

    async def test_single_tariff_hides_hdo_sensors_and_exposes_price(self) -> None:
        recorder = _FakeRecorder()
        hass = _FakeHass(recorder)
        ean = "859182400100000002"
        entry = _FakeEntry(
            entry_id="entry-single",
            data={
                self.cez_const.CONF_EAN: ean,
                self.cez_const.CONF_HDO_SIGNAL: "",
                self.cez_const.CONF_PRICE_VT: 6.5,
                self.cez_const.CONF_PRICE_NT: 3.0,
            },
        )
        coordinator = self.cez_coord.CezDistribuceCoordinator(
            hass, _FakeApiClient([]), ean=ean, uid="u", hdo_signal="", price_vt=6.5, price_nt=3.0
        )
        coordinator.data = {self.cez_const.DATA_SIGNALS: {"signals": []}}
        hass.data[self.cez_const.DOMAIN] = {entry.entry_id: coordinator}

        added: list[Any] = []
        await self.cez_sensor.async_setup_entry(hass, entry, added.extend)

        added_types = {type(ent) for ent in added}
        self.assertNotIn(self.cez_sensor.CezHdoStateSensor, added_types)
        self.assertNotIn(self.cez_sensor.CezHdoScheduleSensor, added_types)
        self.assertNotIn(self.cez_sensor.CezTariffBoundarySensor, added_types)
        self.assertNotIn(self.cez_sensor.CezTariffCountdownSensor, added_types)
        self.assertIn(self.cez_sensor.CezMonthlyCostSensor, added_types)
        self.assertIn(self.cez_sensor.CezLastDayConsumptionSensor, added_types)

        price_sensor = next(
            ent for ent in added if isinstance(ent, self.cez_sensor.CezCurrentPriceSensor)
        )
        self.assertAlmostEqual(price_sensor.native_value, 6.5, places=2)
        self.assertEqual(price_sensor.extra_state_attributes["stav_hdo"], "VT")

    async def test_api_client_reuses_and_closes_sessions(self) -> None:
        client = self.cez_api.CezDistribuceApiClient(username="u", password="p")
        async with client:
            auth1 = client._get_auth_session()
            auth2 = client._get_auth_session()
            anon1 = client._get_anon_session()
            anon2 = client._get_anon_session()
            mepas1 = client._get_mepas_session()
            mepas2 = client._get_mepas_session()
            self.assertIs(auth1, auth2)
            self.assertIs(anon1, anon2)
            self.assertIs(mepas1, mepas2)
            self.assertIsNot(auth1, anon1)
            self.assertIsNot(auth1, mepas1)
            self.assertFalse(auth1.closed)
            self.assertFalse(anon1.closed)
            self.assertFalse(mepas1.closed)

        self.assertTrue(auth1.closed)
        self.assertTrue(anon1.closed)
        self.assertTrue(mepas1.closed)
        self.assertIsNone(client._auth_session)
        self.assertIsNone(client._anon_session)
        self.assertIsNone(client._mepas_session)

    async def test_service_registration_and_filtering(self) -> None:
        recorder = _FakeRecorder()
        hass = _FakeHass(recorder)
        called: list[tuple[str, int, bool]] = []

        c_cons = self.cez_coord.CezDistribuceCoordinator(
            hass, _FakeApiClient([]), ean="859182400100000010", uid="u1", om_type="S"
        )
        c_prod = self.cez_coord.CezDistribuceCoordinator(
            hass, _FakeApiClient([]), ean="859182400100000020", uid="u2", om_type="V"
        )

        async def _rec_cons(*, days=30, recalculate_costs_only=False):
            called.append((c_cons.ean, days, recalculate_costs_only))

        async def _rec_prod(*, days=30, recalculate_costs_only=False):
            called.append((c_prod.ean, days, recalculate_costs_only))

        c_cons.async_recalculate_statistics = _rec_cons  # type: ignore[method-assign]
        c_prod.async_recalculate_statistics = _rec_prod  # type: ignore[method-assign]

        hass.data[self.cez_const.DOMAIN] = {"e1": c_cons, "e2": c_prod}
        self.cez_init._async_register_services(hass)
        self.assertTrue(
            hass.services.has_service(
                self.cez_const.DOMAIN, self.cez_const.SERVICE_RECALCULATE_STATISTICS
            )
        )

        # Without EAN -> skips production coordinator
        await hass.services.async_call(
            self.cez_const.DOMAIN,
            self.cez_const.SERVICE_RECALCULATE_STATISTICS,
            {"days": 14, "recalculate_costs_only": True},
        )
        self.assertEqual(called, [("859182400100000010", 14, True)])

        # With non-existent EAN -> calls nothing
        called.clear()
        await hass.services.async_call(
            self.cez_const.DOMAIN,
            self.cez_const.SERVICE_RECALCULATE_STATISTICS,
            {"ean": "000000000000000000", "days": 7, "recalculate_costs_only": False},
        )
        self.assertEqual(called, [])

    async def test_options_flow_includes_hdo_signal_when_available(self) -> None:
        recorder = _FakeRecorder()
        hass = _FakeHass(recorder)
        entry = _FakeEntry(
            entry_id="entry-opt",
            data={
                self.cez_const.CONF_EAN: "859182400100000099",
                self.cez_const.CONF_HDO_SIGNAL: "a3b7dp01",
                self.cez_const.CONF_PRICE_VT: 5.0,
                self.cez_const.CONF_PRICE_NT: 2.5,
            },
        )
        coordinator = self.cez_coord.CezDistribuceCoordinator(
            hass, _FakeApiClient([]), ean="859182400100000099", uid="u"
        )
        coordinator.data = {
            self.cez_const.DATA_SIGNALS: {
                "signals": [
                    {"signal": "a3b7dp01", "datum": "01.04.2026", "casy": "00:00-06:00"},
                    {"signal": "b2c3dp02", "datum": "01.04.2026", "casy": "00:00-08:00"},
                ]
            }
        }
        hass.data[self.cez_const.DOMAIN] = {entry.entry_id: coordinator}

        flow = self.cez_flow.CezOptionsFlow()
        flow.hass = hass
        flow.config_entry = entry
        flow.async_show_form = lambda **kwargs: {"type": "form", **kwargs}
        flow.async_create_entry = lambda **kwargs: {"type": "create_entry", **kwargs}

        form = await flow.async_step_init()
        self.assertIn(self.cez_const.CONF_HDO_SIGNAL, form["data_schema"])
        self.assertIn(self.cez_const.CONF_PRICE_VT, form["data_schema"])
        self.assertIn(self.cez_const.CONF_PRICE_NT, form["data_schema"])

        saved = await flow.async_step_init(
            {self.cez_const.CONF_HDO_SIGNAL: "b2c3dp02", self.cez_const.CONF_PRICE_VT: 6.0, self.cez_const.CONF_PRICE_NT: 3.0}
        )
        self.assertEqual(saved["data"][self.cez_const.CONF_HDO_SIGNAL], "b2c3dp02")
        self.assertEqual(saved["data"][self.cez_const.CONF_PRICE_VT], 6.0)
        self.assertEqual(saved["data"][self.cez_const.CONF_PRICE_NT], 3.0)

    async def test_tariff_binary_sensors_invert_and_respect_single_tariff_and_production(self) -> None:
        recorder = _FakeRecorder()
        hass = _FakeHass(recorder)
        ean = "859182400100000055"
        entry = _FakeEntry(
            entry_id="entry-dual",
            data={
                self.cez_const.CONF_EAN: ean,
                self.cez_const.CONF_HDO_SIGNAL: "a3b7dp01",
            },
        )
        coordinator = self.cez_coord.CezDistribuceCoordinator(
            hass, _FakeApiClient([]), ean=ean, uid="u", hdo_signal="a3b7dp01"
        )
        coordinator.data = {
            self.cez_const.DATA_SIGNALS: {
                "signals": [
                    {"signal": "a3b7dp01", "datum": "15.04.2026", "casy": "00:00-06:00;22:00-24:00"},
                ]
            }
        }
        hass.data[self.cez_const.DOMAIN] = {entry.entry_id: coordinator}

        added: list[Any] = []
        await self.cez_bsensor.async_setup_entry(hass, entry, added.extend)
        self.assertEqual(len(added), 3)
        nt_bin = next(ent for ent in added if ent.unique_id == f"{ean}_low_tariff")
        vt_bin = next(ent for ent in added if ent.unique_id == f"{ean}_high_tariff")
        self.assertEqual(nt_bin.name, "Nízký tarif")
        self.assertEqual(vt_bin.name, "Vysoký tarif")

        # Inside NT window (03:00 Prague) -> NT=True, VT=False
        self.dt_util._now_override = datetime(2026, 4, 15, 3, 0, tzinfo=PRAGUE)
        self.assertTrue(nt_bin.is_on)
        self.assertFalse(vt_bin.is_on)
        self.assertEqual(nt_bin.extra_state_attributes["stav_hdo"], "NT")
        self.assertEqual(vt_bin.extra_state_attributes["stav_hdo"], "NT")

        # Inside VT window (12:00 Prague) -> NT=False, VT=True
        self.dt_util._now_override = datetime(2026, 4, 15, 12, 0, tzinfo=PRAGUE)
        self.assertFalse(nt_bin.is_on)
        self.assertTrue(vt_bin.is_on)
        self.assertEqual(nt_bin.extra_state_attributes["stav_hdo"], "VT")
        self.assertEqual(vt_bin.extra_state_attributes["stav_hdo"], "VT")

        # Missing HDO data -> both unknown (None)
        coordinator.data = {}
        self.assertIsNone(nt_bin.is_on)
        self.assertIsNone(vt_bin.is_on)

        # Single-tariff OM -> only outage binary sensor
        entry_single = _FakeEntry(
            entry_id="entry-single-bin",
            data={self.cez_const.CONF_EAN: ean, self.cez_const.CONF_HDO_SIGNAL: ""},
        )
        coord_single = self.cez_coord.CezDistribuceCoordinator(
            hass, _FakeApiClient([]), ean=ean, uid="u", hdo_signal=""
        )
        coord_single.data = {self.cez_const.DATA_SIGNALS: {"signals": []}}
        hass.data[self.cez_const.DOMAIN][entry_single.entry_id] = coord_single
        added_single: list[Any] = []
        await self.cez_bsensor.async_setup_entry(hass, entry_single, added_single.extend)
        self.assertEqual([type(e) for e in added_single], [self.cez_bsensor.CezOutageSensor])

        # Production / FVE OM -> only outage binary sensor
        entry_prod = _FakeEntry(
            entry_id="entry-prod-bin",
            data={
                self.cez_const.CONF_EAN: ean,
                self.cez_const.CONF_OM_TYPE: "V",
                self.cez_const.CONF_HDO_SIGNAL: "a3b7dp01",
            },
        )
        hass.data[self.cez_const.DOMAIN][entry_prod.entry_id] = coordinator
        added_prod: list[Any] = []
        await self.cez_bsensor.async_setup_entry(hass, entry_prod, added_prod.extend)
        self.assertEqual([type(e) for e in added_prod], [self.cez_bsensor.CezOutageSensor])

    async def test_deferred_initial_pnd_sync_hydrates_locally_and_skips_unknown_probes(self) -> None:
        fixed_now = datetime(2026, 4, 15, 10, 0, tzinfo=PRAGUE)
        self.dt_util._now_override = fixed_now

        class _FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now.astimezone(tz) if tz else fixed_now.replace(tzinfo=None)

        orig_dt = self.cez_coord.datetime
        self.cez_coord.datetime = _FixedDatetime
        self.addCleanup(setattr, self.cez_coord, "datetime", orig_dt)

        recorder = _FakeRecorder()
        hass = _FakeHass(recorder, currency="CZK")
        pnd_values = (
            _make_day_15min_values("2026-04-13", kw_value=2.0)
            + _make_day_15min_values("2026-04-14", kw_value=2.0)
        )
        signals_data = {
            "signals": [
                {"signal": "a3b7dp01", "datum": "13.04.2026", "casy": "00:00-06:00"},
                {"signal": "a3b7dp01", "datum": "14.04.2026", "casy": "00:00-06:00"},
            ]
        }
        # Seed Recorder with existing data from a previous HA run
        seed_client = _FakeApiClient(pnd_values, signals=signals_data)
        seed_coord = self.cez_coord.CezDistribuceCoordinator(
            hass,
            seed_client,
            ean="859182400100000077",
            uid="uid-77",
            partner="p-77",
            anlage="a-77",
            hdo_signal="a3b7dp01",
            price_vt=5.0,
            price_nt=2.0,
        )
        await seed_coord._async_update_hdo_history(signals_data)
        await seed_coord._async_update_pnd_statistics(signals_data)

        # Now simulate HA startup with defer_initial_pnd_sync=True and many unknown codes in pnd/status
        client = _FakeApiClient(
            pnd_values,
            status_codes=["01", "03", "05", "07", "09", "11", "17"],
            signals=signals_data,
        )
        # Startup refresh with defer_initial_pnd_sync=True must NOT touch MEPAS
        # OR Recorder DB during async_setup_entry (everything runs in background).
        recorder.executor_jobs = 0
        coordinator = self.cez_coord.CezDistribuceCoordinator(
            hass,
            client,
            ean="859182400100000077",
            uid="uid-77",
            partner="p-77",
            anlage="a-77",
            hdo_signal="a3b7dp01",
            price_vt=5.0,
            price_nt=2.0,
            defer_initial_pnd_sync=True,
        )
        data = await coordinator._async_update_data()
        coordinator.data = data
        self.assertEqual(client.pnd_calls, 0)
        self.assertEqual(client.pnd_status_calls, 0)
        self.assertEqual(recorder.executor_jobs, 0)
        self.assertIsNone(coordinator.last_pnd_timestamp)

        # Background sync hydrates from Recorder, runs MEPAS once, and NEVER probes unknown assembly codes (01/07/09/11/17)
        await coordinator.async_sync_pnd_in_background()
        self.assertEqual(client.pnd_status_calls, 1)
        self.assertGreater(client.pnd_calls, 0)
        self.assertEqual(set(client.requested_assembly_codes), {"03"})
        self.assertIsNotNone(coordinator.last_pnd_timestamp)
        self.assertIsNotNone(coordinator.monthly_consumption)
        self.assertAlmostEqual(coordinator.monthly_consumption["total_kwh"], 96.0, places=3)
        self.assertIsNotNone(coordinator.last_day_consumption)
        self.assertAlmostEqual(coordinator.last_day_consumption["total_kwh"], 48.0, places=3)
        self.assertIsNotNone(coordinator._pnd_store._data)
        self.assertIsNotNone(coordinator._pnd_store._data["last_pnd_fetch"])

    async def test_persisted_pnd_state_skips_mepas_after_restart(self) -> None:
        fixed_now = datetime(2026, 4, 15, 10, 0, tzinfo=PRAGUE)
        self.dt_util._now_override = fixed_now

        class _FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now.astimezone(tz) if tz else fixed_now.replace(tzinfo=None)

        orig_dt = self.cez_coord.datetime
        self.cez_coord.datetime = _FixedDatetime
        self.addCleanup(setattr, self.cez_coord, "datetime", orig_dt)

        recorder = _FakeRecorder()
        hass = _FakeHass(recorder, currency="CZK")
        pnd_values = (
            _make_day_15min_values("2026-04-13", kw_value=2.0)
            + _make_day_15min_values("2026-04-14", kw_value=2.0)
        )
        signals_data = {
            "signals": [
                {"signal": "a3b7dp01", "datum": "13.04.2026", "casy": "00:00-06:00"},
                {"signal": "a3b7dp01", "datum": "14.04.2026", "casy": "00:00-06:00"},
            ]
        }
        first_client = _FakeApiClient(pnd_values, signals=signals_data)
        first_coord = self.cez_coord.CezDistribuceCoordinator(
            hass,
            first_client,
            ean="859182400100000088",
            uid="uid-88",
            partner="p-88",
            anlage="a-88",
            hdo_signal="a3b7dp01",
        )
        await first_coord._async_update_hdo_history(signals_data)
        await first_coord._async_update_pnd_statistics(signals_data)
        saved_pnd_state = dict(first_coord._pnd_store._data)

        # New coordinator instance (simulating HA restart 30 minutes later) with persisted store
        restarted_client = _FakeApiClient(pnd_values, signals=signals_data)
        restarted_coord = self.cez_coord.CezDistribuceCoordinator(
            hass,
            restarted_client,
            ean="859182400100000088",
            uid="uid-88",
            partner="p-88",
            anlage="a-88",
            hdo_signal="a3b7dp01",
        )
        restarted_coord._pnd_store._data = saved_pnd_state
        await restarted_coord._async_update_hdo_history(signals_data)
        recorder.period_queries = 0
        await restarted_coord._async_update_pnd_statistics(signals_data)

        # Fresh data + recent persisted fetch -> 0 MEPAS calls and 0 period DB scans!
        self.assertEqual(restarted_client.pnd_calls, 0)
        self.assertEqual(restarted_client.pnd_status_calls, 0)
        self.assertEqual(recorder.period_queries, 0)
        self.assertIsNotNone(restarted_coord.pnd_first_timestamp)

    async def test_parallel_portal_fetches_and_batched_recorder_prefetch(self) -> None:
        fixed_now = datetime(2026, 4, 15, 10, 0, tzinfo=PRAGUE)
        self.dt_util._now_override = fixed_now

        class _FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now.astimezone(tz) if tz else fixed_now.replace(tzinfo=None)

        orig_dt = self.cez_coord.datetime
        self.cez_coord.datetime = _FixedDatetime
        self.addCleanup(setattr, self.cez_coord, "datetime", orig_dt)

        in_flight = 0
        max_in_flight = 0

        class _SlowParallelClient(_FakeApiClient):
            async def _track(self, result):
                nonlocal in_flight, max_in_flight
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                await asyncio.sleep(0.02)
                in_flight -= 1
                return result

            async def get_readings(self, _uid: str):
                return await self._track(list(self._readings))

            async def get_signals(self, _ean: str):
                return await self._track(dict(self._signals))

            async def get_outages(self, _ean: str):
                return await self._track(list(self._outages))

        recorder = _FakeRecorder()
        hass = _FakeHass(recorder, currency="CZK")
        day1 = _make_day_15min_values("2026-04-13", kw_value=2.0)
        day2 = _make_day_15min_values("2026-04-14", kw_value=2.0)
        signals_data = {
            "signals": [
                {"signal": "a3b7dp01", "datum": "13.04.2026", "casy": "00:00-06:00"},
                {"signal": "a3b7dp01", "datum": "14.04.2026", "casy": "00:00-06:00"},
            ]
        }
        client = _SlowParallelClient(day1 + day2, signals=signals_data)
        coordinator = self.cez_coord.CezDistribuceCoordinator(
            hass,
            client,
            ean="859182400100000066",
            uid="uid-66",
            partner="p-66",
            anlage="a-66",
            hdo_signal="a3b7dp01",
        )
        await coordinator._async_update_data()
        # All 3 independent portal requests must run concurrently
        self.assertEqual(max_in_flight, 3)

        # Now re-import only day 2 (where min_hour - 1h exists from day 1):
        # all 6 statistics must be prefetched in ONE single statistics_during_period query!
        client._pnd_values = day2
        recorder.period_queries = 0
        await coordinator._async_update_pnd_statistics(
            signals_data,
            force_fetch_start=datetime(2026, 4, 14, 0, 0, tzinfo=PRAGUE).astimezone(timezone.utc),
        )
        self.assertEqual(recorder.period_queries, 1)

    async def test_concurrent_relogin_and_mepas_login_deduplication(self) -> None:
        client = self.cez_api.CezDistribuceApiClient(username="u", password="p")
        login_calls = 0
        mepas_calls = 0

        async def _fake_login() -> None:
            nonlocal login_calls
            login_calls += 1
            await asyncio.sleep(0.02)
            client._api_token = f"tok-{login_calls}"
            client._auth_generation += 1

        async def _fake_mepas_login() -> None:
            nonlocal mepas_calls
            mepas_calls += 1
            await asyncio.sleep(0.02)
            client._mepas_access_token = f"mepas-{mepas_calls}"
            client._mepas_generation += 1

        client.login = _fake_login  # type: ignore[method-assign]
        client.login_mepas = _fake_mepas_login  # type: ignore[method-assign]

        # Two concurrent 401 failures on generation 0 trigger only ONE login()
        await asyncio.gather(
            client._ensure_auth_relogin(0),
            client._ensure_auth_relogin(0),
        )
        self.assertEqual(login_calls, 1)
        self.assertEqual(client._auth_generation, 1)

        # Two concurrent initial MEPAS requests trigger only ONE login_mepas()
        await asyncio.gather(
            client._ensure_mepas_token(),
            client._ensure_mepas_token(),
        )
        self.assertEqual(mepas_calls, 1)

    async def test_async_setup_entry_defers_pnd_to_background_task(self) -> None:
        recorder = _FakeRecorder()
        hass = _FakeHass(recorder, currency="CZK")
        bg_tasks: list[asyncio.Task[Any]] = []
        unload_callbacks: list[Any] = []

        def _create_bg_task(coro, name):
            task = asyncio.create_task(coro, name=name)
            bg_tasks.append(task)
            return task

        hass.async_create_background_task = _create_bg_task

        async def _forward(_entry, _platforms):
            return True

        hass.config_entries = types.SimpleNamespace(
            async_forward_entry_setups=_forward,
            async_update_entry=lambda *a, **kw: None,
        )

        entry = _FakeEntry(
            entry_id="entry-bg",
            title="Doma",
            data={
                self.cez_const.CONF_USERNAME: "u",
                self.cez_const.CONF_PASSWORD: "p",
                self.cez_const.CONF_EAN: "859182400100000044",
                "uid": "uid-44",
                self.cez_const.CONF_PARTNER: "p-44",
                self.cez_const.CONF_ANLAGE: "a-44",
                self.cez_const.CONF_HDO_SIGNAL: "a3b7dp01",
            },
        )
        entry.async_on_unload = unload_callbacks.append

        fake_client = _FakeApiClient(
            _make_day_15min_values("2026-04-14", kw_value=2.0),
            signals={
                "signals": [
                    {"signal": "a3b7dp01", "datum": "14.04.2026", "casy": "00:00-06:00"},
                ]
            },
        )
        fake_client.environment_options = []
        fake_client.preferred_environment_missing = False
        fake_client.login = lambda: asyncio.sleep(0)
        fake_client.async_close = lambda: asyncio.sleep(0)

        orig_client_cls = self.cez_init.CezDistribuceApiClient
        orig_first_refresh = getattr(
            self.cez_coord.CezDistribuceCoordinator, "async_config_entry_first_refresh", None
        )

        async def _first_refresh(coord_self):
            coord_self.data = await coord_self._async_update_data()

        self.cez_init.CezDistribuceApiClient = lambda **_kw: fake_client
        self.cez_coord.CezDistribuceCoordinator.async_config_entry_first_refresh = _first_refresh
        self.addCleanup(setattr, self.cez_init, "CezDistribuceApiClient", orig_client_cls)
        if orig_first_refresh is None:
            self.addCleanup(
                delattr,
                self.cez_coord.CezDistribuceCoordinator,
                "async_config_entry_first_refresh",
            )
        else:
            self.addCleanup(
                setattr,
                self.cez_coord.CezDistribuceCoordinator,
                "async_config_entry_first_refresh",
                orig_first_refresh,
            )

        ok = await self.cez_init.async_setup_entry(hass, entry)
        self.assertTrue(ok)
        # Setup finished without blocking on MEPAS!
        self.assertEqual(fake_client.pnd_calls, 0)
        self.assertEqual(fake_client.pnd_status_calls, 0)
        self.assertEqual(len(bg_tasks), 1)

        # Let the background task finish -> MEPAS sync completes and writes statistics
        await asyncio.gather(*bg_tasks)
        self.assertEqual(fake_client.pnd_status_calls, 1)
        self.assertGreater(fake_client.pnd_calls, 0)

    async def test_async_setup_entry_uses_portal_cache_and_defers_login_to_background(self) -> None:
        fixed_now = datetime(2026, 4, 15, 10, 0, tzinfo=PRAGUE)
        self.dt_util._now_override = fixed_now

        class _FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now.astimezone(tz) if tz else fixed_now.replace(tzinfo=None)

        orig_dt = self.cez_coord.datetime
        self.cez_coord.datetime = _FixedDatetime
        self.addCleanup(setattr, self.cez_coord, "datetime", orig_dt)

        recorder = _FakeRecorder()
        hass = _FakeHass(recorder, currency="CZK")
        hass.store_backing = {}
        bg_tasks: list[asyncio.Task[Any]] = []

        def _create_bg_task(coro, name):
            task = asyncio.create_task(coro, name=name)
            bg_tasks.append(task)
            return task

        hass.async_create_background_task = _create_bg_task

        async def _forward(_entry, _platforms):
            return True

        hass.config_entries = types.SimpleNamespace(
            async_forward_entry_setups=_forward,
            async_update_entry=lambda *a, **kw: None,
        )

        ean = "859182400100000033"
        signals_data = {
            "signals": [
                {"signal": "a3b7dp01", "datum": "13.04.2026", "casy": "00:00-06:00"},
                {"signal": "a3b7dp01", "datum": "14.04.2026", "casy": "00:00-06:00"},
            ]
        }
        pnd_values = (
            _make_day_15min_values("2026-04-13", kw_value=2.0)
            + _make_day_15min_values("2026-04-14", kw_value=2.0)
        )

        class _TrackingClient(_FakeApiClient):
            def __init__(self) -> None:
                super().__init__(
                    pnd_values,
                    readings=[{"datumOdectu": "2026-04-12", "stavVt": "100", "stavNt": "50"}],
                    signals=signals_data,
                    outages=[],
                )
                self.environment_options = []
                self.preferred_environment_missing = False
                self.login_calls = 0
                self.portal_calls = 0

            async def login(self) -> None:
                self.login_calls += 1

            async def async_close(self) -> None:
                return None

            async def get_readings(self, uid: str):
                self.portal_calls += 1
                return await super().get_readings(uid)

            async def get_signals(self, e: str):
                self.portal_calls += 1
                return await super().get_signals(e)

            async def get_outages(self, e: str):
                self.portal_calls += 1
                return await super().get_outages(e)

        clients: list[_TrackingClient] = []

        def _make_client(**_kw):
            c = _TrackingClient()
            clients.append(c)
            return c

        orig_client_cls = self.cez_init.CezDistribuceApiClient
        orig_first_refresh = getattr(
            self.cez_coord.CezDistribuceCoordinator, "async_config_entry_first_refresh", None
        )

        async def _first_refresh(coord_self):
            coord_self.data = await coord_self._async_update_data()

        self.cez_init.CezDistribuceApiClient = _make_client
        self.cez_coord.CezDistribuceCoordinator.async_config_entry_first_refresh = _first_refresh
        self.addCleanup(setattr, self.cez_init, "CezDistribuceApiClient", orig_client_cls)
        if orig_first_refresh is None:
            self.addCleanup(
                delattr,
                self.cez_coord.CezDistribuceCoordinator,
                "async_config_entry_first_refresh",
            )
        else:
            self.addCleanup(
                setattr,
                self.cez_coord.CezDistribuceCoordinator,
                "async_config_entry_first_refresh",
                orig_first_refresh,
            )

        entry = _FakeEntry(
            entry_id="entry-cached",
            title="Doma",
            data={
                self.cez_const.CONF_USERNAME: "u",
                self.cez_const.CONF_PASSWORD: "p",
                self.cez_const.CONF_EAN: ean,
                "uid": "uid-33",
                self.cez_const.CONF_PARTNER: "p-33",
                self.cez_const.CONF_ANLAGE: "a-33",
                self.cez_const.CONF_HDO_SIGNAL: "a3b7dp01",
            },
        )
        entry.async_on_unload = lambda _cb: None

        # 1st startup (cold, empty cache): performs synchronous login + portal fetch, saves cache
        self.assertTrue(await self.cez_init.async_setup_entry(hass, entry))
        self.assertEqual(clients[0].login_calls, 1)
        self.assertEqual(clients[0].portal_calls, 3)
        await asyncio.gather(*bg_tasks)
        bg_tasks.clear()
        self.assertIn(f"{self.cez_const.DOMAIN}.portal_cache.{ean}", hass.store_backing)

        # 2nd startup (simulated HA restart with warm cache):
        # ZERO network calls AND ZERO Recorder DB queries during async_setup_entry!
        recorder.executor_jobs = 0
        self.assertTrue(await self.cez_init.async_setup_entry(hass, entry))
        restarted_client = clients[1]
        restarted_coord = hass.data[self.cez_const.DOMAIN][entry.entry_id]
        self.assertEqual(restarted_client.login_calls, 0)
        self.assertEqual(restarted_client.portal_calls, 0)
        self.assertEqual(restarted_client.pnd_calls, 0)
        self.assertEqual(recorder.executor_jobs, 0)
        # Entities already have valid data AND PND snapshots purely from JSON cache!
        self.assertIsNotNone(restarted_coord.data)
        self.assertIn(self.cez_const.DATA_SIGNALS, restarted_coord.data)
        self.assertIsNotNone(restarted_coord.last_successful_update)
        self.assertIsNotNone(restarted_coord.last_pnd_timestamp)
        self.assertIsNotNone(restarted_coord.monthly_consumption)
        self.assertAlmostEqual(restarted_coord.monthly_consumption["total_kwh"], 96.0, places=3)
        self.assertIsNotNone(restarted_coord.last_day_consumption)
        self.assertAlmostEqual(restarted_coord.last_day_consumption["total_kwh"], 48.0, places=3)
        self.assertIsNotNone(restarted_coord.meter_estimate)
        self.assertIsNotNone(restarted_coord.meter_estimate["tariffs"]["last_day"]["date"])

        # Verify derived sensor entities serialize attributes cleanly from restored snapshot
        monthly_sensor = self.cez_sensor.CezMonthlyConsumptionSensor(restarted_coord, entry, ean)
        self.assertAlmostEqual(monthly_sensor.native_value, 96.0, places=3)
        self.assertIn("hodinova_data_do", monthly_sensor.extra_state_attributes)
        last_day_sensor = self.cez_sensor.CezLastDayConsumptionSensor(restarted_coord, entry, ean)
        self.assertAlmostEqual(last_day_sensor.native_value, 48.0, places=3)
        self.assertIn("hodinova_data_do", last_day_sensor.extra_state_attributes)
        est_sensor = self.cez_sensor.CezMeterEstimateSensor(restarted_coord, entry, ean)
        self.assertIsNotNone(est_sensor.native_value)
        self.assertIn("posledni_odecet_k", est_sensor.extra_state_attributes)
        est_vt = self.cez_sensor.CezMeterEstimateTariffSensor(restarted_coord, entry, ean, "VT")
        self.assertIsNotNone(est_vt.native_value)
        self.assertIn("posledni_den", est_vt.extra_state_attributes)
        self.assertEqual(len(bg_tasks), 1)

        # Background startup completes login + fresh portal refresh (and skips MEPAS via persisted throttle)
        await asyncio.gather(*bg_tasks)
        bg_tasks.clear()
        self.assertEqual(restarted_client.login_calls, 1)
        self.assertEqual(restarted_client.portal_calls, 3)
        self.assertEqual(restarted_client.pnd_calls, 0)

        # 3rd startup simulating legacy cache without pnd_snapshot:
        # still 0 DB queries during setup, and background task hydrates PND from Recorder!
        hass.store_backing[f"{self.cez_const.DOMAIN}.portal_cache.{ean}"].pop("pnd_snapshot", None)
        recorder.executor_jobs = 0
        self.assertTrue(await self.cez_init.async_setup_entry(hass, entry))
        legacy_coord = hass.data[self.cez_const.DOMAIN][entry.entry_id]
        self.assertEqual(recorder.executor_jobs, 0)
        self.assertIsNone(legacy_coord.last_pnd_timestamp)
        await asyncio.gather(*bg_tasks)
        self.assertIsNotNone(legacy_coord.last_pnd_timestamp)
        self.assertIsNotNone(legacy_coord.monthly_consumption)

    async def test_cached_startup_background_auth_error_triggers_reauth_and_outage_keeps_cache(self) -> None:
        recorder = _FakeRecorder()
        hass = _FakeHass(recorder, currency="CZK")
        ean = "859182400100000034"
        hass.store_backing = {
            f"{self.cez_const.DOMAIN}.portal_cache.{ean}": {
                "om_type": "S",
                "last_successful_update": "2026-04-15T07:00:00+00:00",
                "data": {
                    self.cez_const.DATA_READINGS: [],
                    self.cez_const.DATA_SIGNALS: {"signals": []},
                    self.cez_const.DATA_OUTAGES: [],
                },
            }
        }
        bg_tasks: list[asyncio.Task[Any]] = []
        hass.async_create_background_task = lambda coro, name: (
            bg_tasks.append(t := asyncio.create_task(coro, name=name)) or t
        )

        async def _forward(_entry, _platforms):
            return True

        hass.config_entries = types.SimpleNamespace(
            async_forward_entry_setups=_forward,
            async_update_entry=lambda *a, **kw: None,
        )
        reauth_called: list[Any] = []
        entry = _FakeEntry(
            entry_id="entry-reauth",
            title="Doma",
            data={
                self.cez_const.CONF_USERNAME: "u",
                self.cez_const.CONF_PASSWORD: "bad",
                self.cez_const.CONF_EAN: ean,
                "uid": "uid-34",
            },
        )
        entry.async_on_unload = lambda _cb: None
        entry.async_start_reauth = reauth_called.append

        login_exc: Exception = self.cez_api.CezInvalidCredentialsError("bad pass")

        class _FailingLoginClient(_FakeApiClient):
            def __init__(self) -> None:
                super().__init__([])
                self.environment_options = []
                self.preferred_environment_missing = False

            async def login(self) -> None:
                raise login_exc

            async def async_close(self) -> None:
                return None

        orig_client_cls = self.cez_init.CezDistribuceApiClient
        self.cez_init.CezDistribuceApiClient = lambda **_kw: _FailingLoginClient()
        self.addCleanup(setattr, self.cez_init, "CezDistribuceApiClient", orig_client_cls)

        # Case 1: Invalid credentials in background -> triggers reauth
        self.assertTrue(await self.cez_init.async_setup_entry(hass, entry))
        await asyncio.gather(*bg_tasks)
        bg_tasks.clear()
        self.assertEqual(len(reauth_called), 1)

        # Case 2: Transient outage in background -> does NOT trigger reauth, keeps cached data
        reauth_called.clear()
        login_exc = self.cez_api.CezPortalUnavailableError("night maintenance")
        self.assertTrue(await self.cez_init.async_setup_entry(hass, entry))
        await asyncio.gather(*bg_tasks)
        self.assertEqual(len(reauth_called), 0)
        coord = hass.data[self.cez_const.DOMAIN][entry.entry_id]
        self.assertIn(self.cez_const.DATA_SIGNALS, coord.data)

        # Verify lazy _ensure_auth_login in CezDistribuceApiClient when _api_token is None
        api_client = self.cez_api.CezDistribuceApiClient(username="u", password="p")
        lazy_logins = 0

        async def _fake_login() -> None:
            nonlocal lazy_logins
            lazy_logins += 1
            api_client._api_token = "fresh-tok"
            api_client._auth_generation += 1

        api_client.login = _fake_login  # type: ignore[method-assign]
        await asyncio.gather(api_client._ensure_auth_login(), api_client._ensure_auth_login())
        self.assertEqual(lazy_logins, 1)

    async def test_config_flow_hdo_signal_times_and_feature_toggles(self) -> None:
        self.dt_util._now_override = datetime(2026, 4, 15, 10, 0, tzinfo=PRAGUE)
        recorder = _FakeRecorder()
        hass = _FakeHass(recorder)

        signals_data = {
            "signals": [
                {"signal": "a3b7dp01", "datum": "15.04.2026", "casy": "00:00-06:00;22:00-24:00"},
                {"signal": "b2c3dp02", "datum": "15.04.2026", "casy": "00:00-20:00"},
            ]
        }
        fake_client = _FakeApiClient([], signals=signals_data)

        flow = self.cez_flow.CezDistribuceConfigFlow()
        flow.hass = hass
        flow._username = "u"
        flow._password = "p"
        flow._selected_ean = "859182400100000011"
        flow._selected_uid = "uid-11"
        flow._selected_title = "Doma"
        flow._selected_om_type = "S"
        flow._create_client = lambda: fake_client  # type: ignore[method-assign]
        flow.async_show_form = lambda **kwargs: {"type": "form", **kwargs}
        flow.async_create_entry = lambda **kwargs: {"type": "create_entry", **kwargs}
        flow.async_set_unique_id = lambda _uid: asyncio.sleep(0)
        flow._abort_if_unique_id_configured = lambda: None

        form = await flow.async_step_select_hdo_signal()
        self.assertEqual(fake_client.close_calls, 1)
        self.assertEqual(form["step_id"], "select_hdo_signal")
        hdo_options = form["data_schema"][self.cez_const.CONF_HDO_SIGNAL]
        self.assertIn("00:00-06:00, 22:00-24:00", hdo_options["a3b7dp01"])
        self.assertIn("8 h NT", hdo_options["a3b7dp01"])
        self.assertIn("20 h NT", hdo_options["b2c3dp02"])
        self.assertIn("**a3b7dp01**", form["description_placeholders"]["signals_overview"])
        self.assertIn(self.cez_const.CONF_ENABLE_HDO, form["data_schema"])
        self.assertIn(self.cez_const.CONF_ENABLE_PND, form["data_schema"])

        # Disabling all features is rejected with no_features_enabled
        invalid = await flow.async_step_select_hdo_signal(
            {
                self.cez_const.CONF_HDO_SIGNAL: "a3b7dp01",
                self.cez_const.CONF_PRICE_VT: 5.0,
                self.cez_const.CONF_PRICE_NT: 2.5,
                self.cez_const.CONF_ENABLE_HDO: False,
                self.cez_const.CONF_ENABLE_READINGS: False,
                self.cez_const.CONF_ENABLE_OUTAGES: False,
                self.cez_const.CONF_ENABLE_PND: False,
                self.cez_const.CONF_ENABLE_COSTS: False,
            }
        )
        self.assertEqual(invalid["errors"]["base"], "no_features_enabled")

        # Valid submission saves selected features into entry data
        created = await flow.async_step_select_hdo_signal(
            {
                self.cez_const.CONF_HDO_SIGNAL: "b2c3dp02",
                self.cez_const.CONF_PRICE_VT: 5.5,
                self.cez_const.CONF_PRICE_NT: 2.2,
                self.cez_const.CONF_ENABLE_HDO: True,
                self.cez_const.CONF_ENABLE_READINGS: True,
                self.cez_const.CONF_ENABLE_OUTAGES: False,
                self.cez_const.CONF_ENABLE_PND: False,
                self.cez_const.CONF_ENABLE_COSTS: True,
            }
        )
        self.assertEqual(created["type"], "create_entry")
        self.assertEqual(created["data"][self.cez_const.CONF_HDO_SIGNAL], "b2c3dp02")
        self.assertFalse(created["data"][self.cez_const.CONF_ENABLE_OUTAGES])
        self.assertFalse(created["data"][self.cez_const.CONF_ENABLE_PND])
        self.assertTrue(created["data"][self.cez_const.CONF_ENABLE_HDO])

        # Production (FVE) OM goes to configure_features with outages, PND, costs and feed-in price
        prod_flow = self.cez_flow.CezDistribuceConfigFlow()
        prod_flow.hass = hass
        prod_flow._selected_ean = "859182400100000012"
        prod_flow._selected_title = "FVE"
        prod_flow._selected_om_type = "V"
        prod_flow.async_show_form = lambda **kwargs: {"type": "form", **kwargs}
        prod_form = await prod_flow.async_step_select_hdo_signal()
        self.assertEqual(prod_form["step_id"], "configure_features")
        self.assertEqual(
            set(prod_form["data_schema"].keys()),
            {
                self.cez_const.CONF_PRICE_PRODUCTION,
                self.cez_const.CONF_ENABLE_OUTAGES,
                self.cez_const.CONF_ENABLE_PND,
                self.cez_const.CONF_ENABLE_COSTS,
            },
        )

        # OptionsFlow is supported for production too and shows feed-in price, date and toggles
        prod_entry = _FakeEntry(
            entry_id="entry-fve",
            data={self.cez_const.CONF_EAN: "859182400100000012", self.cez_const.CONF_OM_TYPE: "V"},
        )
        self.assertTrue(self.cez_flow.CezDistribuceConfigFlow.async_supports_options_flow(prod_entry))
        opt_flow = self.cez_flow.CezOptionsFlow()
        opt_flow.hass = hass
        opt_flow.config_entry = prod_entry
        opt_flow.async_show_form = lambda **kwargs: {"type": "form", **kwargs}
        opt_flow.async_create_entry = lambda **kwargs: {"type": "create_entry", **kwargs}
        opt_form = await opt_flow.async_step_init()
        self.assertEqual(
            set(opt_form["data_schema"].keys()),
            {
                self.cez_const.CONF_PRICE_PRODUCTION,
                self.cez_const.CONF_PRICE_VALID_FROM,
                self.cez_const.CONF_ENABLE_OUTAGES,
                self.cez_const.CONF_ENABLE_PND,
                self.cez_const.CONF_ENABLE_COSTS,
            },
        )
        opt_saved = await opt_flow.async_step_init(
            {
                self.cez_const.CONF_PRICE_PRODUCTION: 1.75,
                self.cez_const.CONF_ENABLE_OUTAGES: False,
                self.cez_const.CONF_ENABLE_PND: True,
                self.cez_const.CONF_ENABLE_COSTS: True,
            }
        )
        self.assertFalse(opt_saved["data"][self.cez_const.CONF_ENABLE_OUTAGES])
        self.assertTrue(opt_saved["data"][self.cez_const.CONF_ENABLE_PND])
        self.assertTrue(opt_saved["data"][self.cez_const.CONF_ENABLE_COSTS])
        self.assertEqual(opt_saved["data"][self.cez_const.CONF_PRICE_PRODUCTION], 1.75)

    async def test_feature_toggles_skip_api_calls_and_cleanup_disabled_entities(self) -> None:
        self.dt_util._now_override = datetime(2026, 4, 15, 10, 0, tzinfo=PRAGUE)
        recorder = _FakeRecorder()
        hass = _FakeHass(recorder)
        ean = "859182400100000022"

        calls = {"readings": 0, "signals": 0, "outages": 0}

        class _CountingClient(_FakeApiClient):
            async def get_readings(self, uid: str):
                calls["readings"] += 1
                return await super().get_readings(uid)

            async def get_signals(self, e: str):
                calls["signals"] += 1
                return await super().get_signals(e)

            async def get_outages(self, e: str):
                calls["outages"] += 1
                return await super().get_outages(e)

        client = _CountingClient(
            _make_day_15min_values("2026-04-14", kw_value=2.0),
            readings=[{"datumOdectu": "2026-04-12", "stavVt": "100", "stavNt": "50"}],
            signals={"signals": [{"signal": "a3b7dp01", "datum": "15.04.2026", "casy": "00:00-06:00"}]},
            outages=[],
        )
        # Only readings + costs enabled; HDO, outages, and PND disabled
        coordinator = self.cez_coord.CezDistribuceCoordinator(
            hass,
            client,
            ean=ean,
            uid="uid-22",
            partner="p-22",
            anlage="a-22",
            hdo_signal="a3b7dp01",
            price_vt=6.2,
            price_nt=2.4,
            enable_hdo=False,
            enable_readings=True,
            enable_outages=False,
            enable_pnd=False,
            enable_costs=True,
        )
        coordinator.data = await coordinator._async_update_data()
        self.assertEqual(calls, {"readings": 1, "signals": 0, "outages": 0})
        self.assertEqual(client.pnd_calls, 0)
        self.assertEqual(recorder.executor_jobs, 0)
        self.assertEqual(coordinator.statistic_ids, {})

        # Simulate entity registry containing previously created entities that are now disabled
        existing_registry = {
            ("sensor", self.cez_const.DOMAIN, f"{ean}_hdo_state"): "sensor.cez_hdo_state",
            ("sensor", self.cez_const.DOMAIN, f"{ean}_monthly_consumption"): "sensor.cez_monthly",
            ("sensor", self.cez_const.DOMAIN, f"{ean}_reading_vt"): "sensor.cez_reading_vt",
            ("binary_sensor", self.cez_const.DOMAIN, f"{ean}_outage"): "binary_sensor.cez_outage",
            ("binary_sensor", self.cez_const.DOMAIN, f"{ean}_low_tariff"): "binary_sensor.cez_nt",
        }
        removed_entities: list[str] = []
        fake_reg = types.SimpleNamespace(
            async_get_entity_id=lambda platform, domain, uid: existing_registry.get((platform, domain, uid)),
            async_remove=removed_entities.append,
        )
        er_mod = sys.modules["homeassistant.helpers.entity_registry"]
        orig_er_get = er_mod.async_get
        er_mod.async_get = lambda _hass: fake_reg
        self.addCleanup(setattr, er_mod, "async_get", orig_er_get)

        entry = _FakeEntry(
            entry_id="entry-toggles",
            data={
                self.cez_const.CONF_EAN: ean,
                self.cez_const.CONF_HDO_SIGNAL: "a3b7dp01",
                self.cez_const.CONF_PRICE_VT: 6.2,
                self.cez_const.CONF_PRICE_NT: 2.4,
            },
        )
        hass.data[self.cez_const.DOMAIN] = {entry.entry_id: coordinator}

        sensors: list[Any] = []
        await self.cez_sensor.async_setup_entry(hass, entry, sensors.extend)
        sensor_uids = {s.unique_id for s in sensors}
        self.assertEqual(
            sensor_uids,
            {
                f"{ean}_last_successful_update",
                f"{ean}_reading_vt",
                f"{ean}_reading_nt",
                f"{ean}_total_consumption",
                f"{ean}_current_price",
            },
        )
        price_sensor = next(s for s in sensors if s.unique_id == f"{ean}_current_price")
        self.assertAlmostEqual(price_sensor.native_value, 6.2, places=2)

        bsensors: list[Any] = []
        await self.cez_bsensor.async_setup_entry(hass, entry, bsensors.extend)
        self.assertEqual(bsensors, [])
        self.assertEqual(
            set(removed_entities),
            {
                "sensor.cez_hdo_state",
                "sensor.cez_monthly",
                "binary_sensor.cez_outage",
                "binary_sensor.cez_nt",
            },
        )

    async def test_entities_grouped_into_logical_subdevices_and_empty_cleanup(self) -> None:
        """Entity jsou rozdělené do logických podzařízení a prázdná podzařízení se uklidí."""
        ean = "859182400123456799"
        hass = _FakeHass(_FakeRecorder())
        signals_payload = {
            "signals": [
                {"signal": "a3b7dp01", "den": "20.04.2026", "casy": "00:00-06:00"}
            ]
        }
        client = _FakeApiClient([], signals=signals_payload)
        coordinator = self.cez_coord.CezDistribuceCoordinator(
            hass,
            client,
            uid="u-sub",
            ean=ean,
            hdo_signal="a3b7dp01",
            price_vt=5.0,
            price_nt=2.5,
        )
        coordinator.data = {
            self.cez_const.DATA_SIGNALS: signals_payload,
            self.cez_const.DATA_READINGS: {},
            self.cez_const.DATA_OUTAGES: [],
        }
        entry = _FakeEntry(
            entry_id="entry-sub",
            title="Byt Praha",
            data={
                self.cez_const.CONF_EAN: ean,
                self.cez_const.CONF_HDO_SIGNAL: "a3b7dp01",
                self.cez_const.CONF_PRICE_VT: 5.0,
                self.cez_const.CONF_PRICE_NT: 2.5,
            },
        )
        hass.data[self.cez_const.DOMAIN] = {entry.entry_id: coordinator}

        sensors: list[Any] = []
        await self.cez_sensor.async_setup_entry(hass, entry, sensors.extend)
        bsensors: list[Any] = []
        await self.cez_bsensor.async_setup_entry(hass, entry, bsensors.extend)

        by_uid = {e.unique_id: e for e in [*sensors, *bsensors]}
        domain = self.cez_const.DOMAIN

        # Hlavní elektroměr: odečty, odhad, poruchy, diagnostika
        for uid in (
            f"{ean}_reading_vt",
            f"{ean}_total_consumption",
            f"{ean}_meter_estimate",
            f"{ean}_outage",
            f"{ean}_last_successful_update",
            f"{ean}_consumption_data_until",
        ):
            info = by_uid[uid]._attr_device_info
            self.assertEqual(info["identifiers"], {(domain, ean)})
            self.assertNotIn("via_device", info)

        # HDO a tarify podzařízení (včetně binárních senzorů NT/VT)
        for uid in (
            f"{ean}_hdo_state",
            f"{ean}_hdo_schedule",
            f"{ean}_vt_start",
            f"{ean}_low_tariff",
            f"{ean}_high_tariff",
        ):
            info = by_uid[uid]._attr_device_info
            self.assertEqual(info["identifiers"], {(domain, f"{ean}_hdo")})
            self.assertEqual(info["via_device"], (domain, ean))
            self.assertIn("HDO a tarify", info["name"])

        # Spotřeba (PND) podzařízení
        for uid in (f"{ean}_monthly_consumption", f"{ean}_last_day_consumption"):
            info = by_uid[uid]._attr_device_info
            self.assertEqual(info["identifiers"], {(domain, f"{ean}_consumption")})
            self.assertEqual(info["via_device"], (domain, ean))

        # Ceny a náklady podzařízení
        for uid in (f"{ean}_current_price", f"{ean}_monthly_cost"):
            info = by_uid[uid]._attr_device_info
            self.assertEqual(info["identifiers"], {(domain, f"{ean}_costs")})
            self.assertEqual(info["via_device"], (domain, ean))

        # Úklid prázdných podzařízení v __init__._cleanup_empty_subdevices
        removed_devices: list[str] = []
        fake_devices = {
            (domain, f"{ean}_hdo"): types.SimpleNamespace(id="dev-hdo", name="HDO"),
            (domain, f"{ean}_costs"): types.SimpleNamespace(id="dev-costs", name="Costs"),
        }
        fake_dev_reg = types.SimpleNamespace(
            async_get_device=lambda identifiers: fake_devices.get(next(iter(identifiers))),
            async_remove_device=lambda dev_id: removed_devices.append(dev_id),
        )
        fake_dr = types.SimpleNamespace(async_get=lambda _h: fake_dev_reg)
        fake_er = types.SimpleNamespace(
            async_get=lambda _h: object(),
            async_entries_for_device=lambda _reg, dev_id, include_disabled_entities=True: (
                ["ent-1"] if dev_id == "dev-hdo" else []
            ),
        )
        orig_dr, orig_er = self.cez_init.dr, self.cez_init.er
        self.cez_init.dr = fake_dr
        self.cez_init.er = fake_er
        try:
            self.cez_init._cleanup_empty_subdevices(hass, ean)
        finally:
            self.cez_init.dr = orig_dr
            self.cez_init.er = orig_er
        self.assertEqual(removed_devices, ["dev-costs"])

    async def test_config_flow_nested_features_section_and_translations(self) -> None:
        """ConfigFlow/OptionsFlow přijímá vnořenou sekci 'features' a překlady mají všechny klíče."""
        import json

        ean = "859182400123456800"
        hass = _FakeHass(_FakeRecorder())
        entry = _FakeEntry(
            entry_id="entry-sec",
            title="Dům",
            data={
                self.cez_const.CONF_EAN: ean,
                self.cez_const.CONF_HDO_SIGNAL: "a3b7dp01",
                self.cez_const.CONF_PRICE_VT: 4.5,
                self.cez_const.CONF_PRICE_NT: 2.2,
            },
        )
        opt_flow = self.cez_flow.CezOptionsFlow()
        opt_flow.hass = hass
        opt_flow.config_entry = entry
        opt_flow.async_show_form = lambda **kwargs: {"type": "form", **kwargs}
        opt_flow.async_create_entry = lambda **kwargs: {"type": "create_entry", **kwargs}

        res = await opt_flow.async_step_init(
            {
                self.cez_const.CONF_PRICE_VT: 5.1,
                self.cez_const.CONF_PRICE_NT: 2.3,
                "features": {
                    self.cez_const.CONF_ENABLE_HDO: True,
                    self.cez_const.CONF_ENABLE_READINGS: True,
                    self.cez_const.CONF_ENABLE_OUTAGES: False,
                    self.cez_const.CONF_ENABLE_PND: True,
                    self.cez_const.CONF_ENABLE_COSTS: False,
                },
            }
        )
        self.assertEqual(res["type"], "create_entry")
        self.assertFalse(res["data"][self.cez_const.CONF_ENABLE_OUTAGES])
        self.assertFalse(res["data"][self.cez_const.CONF_ENABLE_COSTS])
        self.assertTrue(res["data"][self.cez_const.CONF_ENABLE_HDO])

        # Ověření překladů (cs.json, en.json, strings.json) pro sekci features i data_description
        base = Path(__file__).resolve().parent.parent / "custom_components" / "cez_distribuce"
        for rel in ("translations/cs.json", "translations/en.json", "strings.json"):
            payload = json.loads((base / rel).read_text(encoding="utf-8"))
            for step_obj in (
                payload["config"]["step"]["select_hdo_signal"],
                payload["options"]["step"]["init"],
            ):
                sec = step_obj["sections"]["features"]
                for key in ("enable_hdo", "enable_readings", "enable_outages", "enable_pnd", "enable_costs"):
                    self.assertIn(key, sec["data"], f"{rel} missing {key} in section data")
                    self.assertIn(key, sec["data_description"], f"{rel} missing {key} in section data_description")
                    self.assertNotEqual(sec["data"][key], key)
            # Ověření nových klíčů pro cenový kalendář, FVE kompenzaci a službu
            opt_init = payload["options"]["step"]["init"]
            self.assertIn("{price_schedule_overview}", opt_init["description"])
            self.assertIn("price_production", opt_init["data"])
            self.assertIn("price_valid_from", opt_init["data"])
            self.assertIn("invalid_price_date", payload["options"]["error"])
            svc_fields = payload["services"]["recalculate_statistics"]["fields"]
            for f in ("start_date", "end_date", "dry_run"):
                self.assertIn(f, svc_fields, f"{rel} missing service field {f}")

    async def test_production_compensation_and_monthly_last_day_sensors(self) -> None:
        """FVE výroba má měsíční/denní dodávku s pokrytím a volitelnou kompenzaci."""
        self.dt_util._now_override = datetime(2026, 5, 3, 10, 0, tzinfo=PRAGUE)
        ean = "859182400100000077"
        recorder = _FakeRecorder()
        hass = _FakeHass(recorder, currency="CZK")

        # 24 hodin za 2026-05-02 (celý uzavřený den v UTC: 2026-05-01 22:00 .. 2026-05-02 22:00)
        day_start_utc = datetime(2026, 5, 1, 22, 0, tzinfo=timezone.utc)
        pnd_values = [
            {
                "time": (day_start_utc + timedelta(hours=h + 1)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "value": 1.0,
            }
            for h in range(24)
        ]
        client = _FakeApiClient(pnd_values, unit="kWh")
        coordinator = self.cez_coord.CezDistribuceCoordinator(
            hass,
            client,
            ean=ean,
            uid="u-fve",
            partner="p-fve",
            anlage="a-fve",
            om_type="V",
            price_production=1.5,
            enable_costs=True,
        )
        coordinator.data = {self.cez_const.DATA_OUTAGES: []}
        await coordinator._async_run_pnd_sync(coordinator.data)

        prod_stat = coordinator.statistic_id_for(self.cez_const.STATISTIC_PRODUCTION)
        comp_stat = coordinator.statistic_id_for(self.cez_const.STATISTIC_PRODUCTION_COST)
        self.assertIn(prod_stat, recorder.stats)
        self.assertIn(comp_stat, recorder.stats)
        self.assertEqual(len(recorder.stats[comp_stat]), 24)
        last_comp = recorder.stats[comp_stat][day_start_utc + timedelta(hours=23)]
        self.assertAlmostEqual(last_comp["sum"], 36.0, places=3)  # 24 kWh * 1.5 CZK

        entry = _FakeEntry(
            entry_id="entry-fve-1",
            title="FVE Střecha",
            data={
                self.cez_const.CONF_EAN: ean,
                self.cez_const.CONF_OM_TYPE: "V",
                self.cez_const.CONF_ENABLE_COSTS: True,
                self.cez_const.CONF_PRICE_PRODUCTION: 1.5,
            },
        )
        hass.data[self.cez_const.DOMAIN] = {entry.entry_id: coordinator}
        sensors: list[Any] = []
        await self.cez_sensor.async_setup_entry(hass, entry, sensors.extend)
        by_uid = {e.unique_id: e for e in sensors}

        self.assertIn(f"{ean}_monthly_production", by_uid)
        self.assertIn(f"{ean}_last_day_production", by_uid)
        self.assertIn(f"{ean}_monthly_production_cost", by_uid)

        monthly_prod = by_uid[f"{ean}_monthly_production"]
        self.assertAlmostEqual(monthly_prod.native_value, 24.0, places=2)
        m_attrs = monthly_prod.extra_state_attributes
        self.assertEqual(m_attrs["pocet_hodin"], 24)
        self.assertEqual(m_attrs["ocekavany_pocet_hodin"], 58)  # 2*24 + 10h
        self.assertFalse(m_attrs["kompletni"])
        self.assertAlmostEqual(m_attrs["kompenzace_mesic"], 36.0, places=2)

        last_day = by_uid[f"{ean}_last_day_production"]
        self.assertAlmostEqual(last_day.native_value, 24.0, places=2)
        d_attrs = last_day.extra_state_attributes
        self.assertEqual(d_attrs["datum"], "2026-05-02")
        self.assertEqual(d_attrs["pocet_hodin"], 24)
        self.assertEqual(d_attrs["ocekavany_pocet_hodin"], 24)
        self.assertTrue(d_attrs["kompletni"])
        self.assertAlmostEqual(d_attrs["kompenzace"], 36.0, places=2)

        comp_sensor = by_uid[f"{ean}_monthly_production_cost"]
        self.assertAlmostEqual(comp_sensor.native_value, 36.0, places=2)

        # Výchozí FVE bez zapnutých nákladů nevytváří kompenzační statistiku ani senzor
        coord_default = self.cez_coord.CezDistribuceCoordinator(
            hass, _FakeApiClient([]), ean=ean, uid="u2", om_type="V"
        )
        self.assertFalse(coord_default.enable_costs)
        self.assertNotIn(self.cez_const.STATISTIC_PRODUCTION_COST, coord_default.statistic_ids)

    async def test_price_schedule_options_single_tariff_and_currency_guard(self) -> None:
        """Cenový kalendář, dynamická aktuální cena, skrytí NT u jednotarifu a ochrana měny."""
        self.dt_util._now_override = datetime(2026, 6, 15, 12, 0, tzinfo=PRAGUE)
        ean = "859182400100000088"
        recorder = _FakeRecorder()
        hass = _FakeHass(recorder, currency="CZK")

        # 1) Jednotarifní OM v OptionsFlow skryje price_nt a uloží price_nt == price_vt
        single_entry = _FakeEntry(
            entry_id="entry-single-opt",
            data={
                self.cez_const.CONF_EAN: ean,
                self.cez_const.CONF_HDO_SIGNAL: "",
                self.cez_const.CONF_PRICE_VT: 4.5,
                self.cez_const.CONF_PRICE_NT: 4.5,
            },
        )
        single_coord = self.cez_coord.CezDistribuceCoordinator(
            hass, _FakeApiClient([]), ean=ean, uid="u-s", hdo_signal="", price_vt=4.5, price_nt=4.5
        )
        single_coord.data = {self.cez_const.DATA_SIGNALS: {"signals": []}}
        hass.data[self.cez_const.DOMAIN] = {single_entry.entry_id: single_coord}

        opt_flow = self.cez_flow.CezOptionsFlow()
        opt_flow.hass = hass
        opt_flow.config_entry = single_entry
        opt_flow.async_show_form = lambda **kwargs: {"type": "form", **kwargs}
        opt_flow.async_create_entry = lambda **kwargs: {"type": "create_entry", **kwargs}

        form = await opt_flow.async_step_init()
        self.assertIn(self.cez_const.CONF_PRICE_VT, form["data_schema"])
        self.assertNotIn(self.cez_const.CONF_PRICE_NT, form["data_schema"])
        self.assertIn(self.cez_const.CONF_PRICE_VALID_FROM, form["data_schema"])

        # Neplatné datum vrátí chybu formuláře
        bad = await opt_flow.async_step_init(
            {self.cez_const.CONF_PRICE_VT: 5.0, self.cez_const.CONF_PRICE_VALID_FROM: "not-a-date"}
        )
        self.assertEqual(bad["type"], "form")
        self.assertEqual(bad["errors"][self.cez_const.CONF_PRICE_VALID_FROM], "invalid_price_date")

        # Platné datum platnosti uloží původní cenu jako baseline + nové období
        saved = await opt_flow.async_step_init(
            {self.cez_const.CONF_PRICE_VT: 5.2, self.cez_const.CONF_PRICE_VALID_FROM: "2026-07-01"}
        )
        self.assertEqual(saved["type"], "create_entry")
        self.assertEqual(saved["data"][self.cez_const.CONF_PRICE_NT], 5.2)
        schedule = saved["data"][self.cez_const.CONF_PRICE_SCHEDULE]
        self.assertEqual(len(schedule), 2)
        self.assertEqual(schedule[0]["price_vt"], 4.5)
        self.assertEqual(schedule[1]["valid_from"], "2026-07-01")
        self.assertEqual(schedule[1]["price_vt"], 5.2)

        # 2) CezCurrentPriceSensor bere cenu platnou DNES (15. 6. -> 4.5, 1. 7. -> 5.2)
        sched_coord = self.cez_coord.CezDistribuceCoordinator(
            hass,
            _FakeApiClient([]),
            ean=ean,
            uid="u-s",
            hdo_signal="",
            price_vt=5.2,
            price_nt=5.2,
            price_schedule=schedule,
        )
        sched_coord.data = {self.cez_const.DATA_SIGNALS: {"signals": []}}
        price_sensor = self.cez_sensor.CezCurrentPriceSensor(
            sched_coord, single_entry, ean, ""
        )
        self.assertEqual(price_sensor.native_value, 4.5)
        self.dt_util._now_override = datetime(2026, 7, 1, 8, 0, tzinfo=PRAGUE)
        self.assertEqual(price_sensor.native_value, 5.2)

        # 3) Ochrana měny: při změně měny HA na EUR se pozastaví zápis nákladů
        hass_eur = _FakeHass(recorder, currency="EUR")
        eur_coord = self.cez_coord.CezDistribuceCoordinator(
            hass_eur,
            _FakeApiClient([]),
            ean=ean,
            uid="u-eur",
            price_schedule=schedule,
        )
        self.assertEqual(eur_coord.currency_mismatch, "CZK")
        self.assertFalse(eur_coord.can_write_costs)

    async def test_recalculate_service_date_range_dry_run_and_production(self) -> None:
        """Služba recalculate_statistics umí start_date/end_date, dry_run a FVE kompenzaci."""
        self.dt_util._now_override = datetime(2026, 5, 5, 10, 0, tzinfo=PRAGUE)
        recorder = _FakeRecorder()
        hass = _FakeHass(recorder, currency="CZK")
        ean_c = "859182400100000031"
        ean_p = "859182400100000032"

        c_cons = self.cez_coord.CezDistribuceCoordinator(
            hass,
            _FakeApiClient([]),
            ean=ean_c,
            uid="uc",
            price_vt=5.0,
            price_nt=2.0,
            price_schedule=[
                {"valid_from": "2026-05-01", "currency": "CZK", "price_vt": 5.0, "price_nt": 2.0},
                {"valid_from": "2026-05-03", "currency": "CZK", "price_vt": 6.0, "price_nt": 3.0},
            ],
        )
        c_cons.data = {self.cez_const.DATA_SIGNALS: {"signals": []}}
        # Nasypeme VT/NT spotřebu za 2. 5. (1 hodina) a 3. 5. (1 hodina)
        h_may2 = datetime(2026, 5, 2, 10, 0, tzinfo=timezone.utc)
        h_may3 = datetime(2026, 5, 3, 10, 0, tzinfo=timezone.utc)
        recorder.add_external_statistics(
            {"statistic_id": c_cons.statistic_id_for(self.cez_const.STATISTIC_CONSUMPTION_VT)},
            [{"start": h_may2, "state": 2.0, "sum": 2.0}, {"start": h_may3, "state": 2.0, "sum": 4.0}],
        )
        recorder.add_external_statistics(
            {"statistic_id": c_cons.statistic_id_for(self.cez_const.STATISTIC_CONSUMPTION_NT)},
            [{"start": h_may2, "state": 1.0, "sum": 1.0}, {"start": h_may3, "state": 1.0, "sum": 2.0}],
        )

        c_prod = self.cez_coord.CezDistribuceCoordinator(
            hass,
            _FakeApiClient([]),
            ean=ean_p,
            uid="up",
            om_type="V",
            price_production=2.0,
            enable_costs=True,
        )
        c_prod.data = {}
        recorder.add_external_statistics(
            {"statistic_id": c_prod.statistic_id_for(self.cez_const.STATISTIC_PRODUCTION)},
            [{"start": h_may2, "state": 3.0, "sum": 3.0}],
        )

        hass.data[self.cez_const.DOMAIN] = {"ec": c_cons, "ep": c_prod}
        self.cez_init._async_register_services(hass)
        writes_before = len(recorder.write_calls)

        # dry_run=True nic nezapíše do Recorderu a vrátí přehled pro oba
        preview = await hass.services.async_call(
            self.cez_const.DOMAIN,
            self.cez_const.SERVICE_RECALCULATE_STATISTICS,
            {
                "start_date": "2026-05-02",
                "end_date": "2026-05-03",
                "recalculate_costs_only": True,
                "dry_run": True,
            },
        )
        self.assertEqual(len(recorder.write_calls), writes_before)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["matched"], 2)
        by_type = {r["is_production"]: r for r in preview["results"]}
        # May 2: 2*5 + 1*2 = 12; May 3: 2*6 + 1*3 = 15 -> total 27.0 CZK
        self.assertEqual(by_type[False]["status"], "preview")
        self.assertAlmostEqual(by_type[False]["cost_total"], 27.0, places=2)
        self.assertEqual(by_type[True]["status"], "preview")
        self.assertAlmostEqual(by_type[True]["production_compensation"], 6.0, places=2)

        # Ostrý přepočet zapíše náklady i FVE kompenzaci
        applied = await hass.services.async_call(
            self.cez_const.DOMAIN,
            self.cez_const.SERVICE_RECALCULATE_STATISTICS,
            {
                "start_date": "2026-05-02",
                "end_date": "2026-05-03",
                "recalculate_costs_only": True,
                "dry_run": False,
            },
        )
        self.assertGreater(len(recorder.write_calls), writes_before)
        self.assertEqual(applied["results"][0]["status"], "completed")
        self.assertIn(
            c_prod.statistic_id_for(self.cez_const.STATISTIC_PRODUCTION_COST),
            recorder.stats,
        )

        # Neplatná kombinace days + start_date vyhodí chybu validace
        with self.assertRaises(Exception):
            await hass.services.async_call(
                self.cez_const.DOMAIN,
                self.cez_const.SERVICE_RECALCULATE_STATISTICS,
                {"days": 10, "start_date": "2026-05-01", "end_date": "2026-05-02"},
            )

    async def test_diagnostics_redacts_secrets_and_masks_ean(self) -> None:
        """diagnostics.py anonymizuje heslo, e-mail, EAN, partnera i statistic_ids."""
        diag_mod = importlib.import_module("custom_components.cez_distribuce.diagnostics")
        ean = "859182400123456789"
        hass = _FakeHass(_FakeRecorder(), currency="CZK")
        coord = self.cez_coord.CezDistribuceCoordinator(
            hass,
            _FakeApiClient([]),
            ean=ean,
            uid="secret-uid",
            partner="0012345678",
            anlage="0098765432",
            price_schedule=[
                {"valid_from": "2026-01-01", "currency": "CZK", "price_vt": 5.0, "price_nt": 2.5}
            ],
        )
        coord._hdo_history = {"2026-05-01": "00:00-06:00", "2026-05-02": "00:00-06:00"}
        coord.pnd_status_info = {
            "partner": "0012345678",
            "assembly_code_used": "03",
            "codes_found": ["03", "05"],
            "error": "HTTP 403 pro .../pnd/status/0012345678",
        }
        entry = _FakeEntry(
            entry_id="entry-diag",
            title=f"Dlouhá 123, 110 00 Praha 1 ({ean})",
            data={
                self.cez_const.CONF_USERNAME: "jan.novak@example.cz",
                self.cez_const.CONF_PASSWORD: "super-secret-password",
                self.cez_const.CONF_EAN: ean,
                "uid": "secret-uid",
                self.cez_const.CONF_PARTNER: "0012345678",
                self.cez_const.CONF_ANLAGE: "0098765432",
            },
        )
        hass.data[self.cez_const.DOMAIN] = {entry.entry_id: coord}

        payload = await diag_mod.async_get_config_entry_diagnostics(hass, entry)
        import json

        dumped = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("jan.novak@example.cz", dumped)
        self.assertNotIn("super-secret-password", dumped)
        self.assertNotIn(ean, dumped)
        self.assertNotIn("secret-uid", dumped)
        self.assertNotIn("0012345678", dumped)
        self.assertNotIn("0098765432", dumped)
        self.assertNotIn("title", payload["entry"])
        self.assertNotIn("Dlouhá", dumped)
        self.assertNotIn("Praha", dumped)
        self.assertEqual(payload["entry"]["ean_masked"], "8591**********6789")
        self.assertEqual(payload["coordinator"]["hdo_history"]["days_stored"], 2)
        self.assertEqual(payload["coordinator"]["price_schedule_periods"], 1)
        self.assertFalse(hasattr(diag_mod, "_integration_version"))
        self.assertEqual(payload["integration"]["version"], "1.4.3")

    async def test_mepas_proactive_jwt_expiry_refresh(self) -> None:
        """MEPAS klient proaktivně obnoví token před vypršením JWT `exp`."""
        import base64
        import json
        import time

        def _fake_jwt(exp: float) -> str:
            hdr = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
            pay = base64.urlsafe_b64encode(
                json.dumps({"exp": int(exp)}).encode()
            ).rstrip(b"=").decode()
            return f"{hdr}.{pay}.sig"

        client = self.cez_api.CezDistribuceApiClient("u@e.cz", "pw")
        logins = 0

        async def _fake_login_mepas() -> None:
            nonlocal logins
            logins += 1
            client._mepas_access_token = _fake_jwt(time.time() + 3600)
            client._mepas_token_expires_at = time.time() + 3600
            client._mepas_generation += 1

        client.login_mepas = _fake_login_mepas  # type: ignore[method-assign]

        # Expirovaný / těsně před expirací (< 60 s margin) -> _mepas_token_valid() je False
        client._mepas_access_token = _fake_jwt(time.time() + 10)
        client._mepas_token_expires_at = time.time() + 10
        self.assertFalse(client._mepas_token_valid())
        await client._ensure_mepas_token()
        self.assertEqual(logins, 1)
        self.assertTrue(client._mepas_token_valid())

        # Platný token (> 60 s zbývá) -> žádný další login
        await client._ensure_mepas_token()
        self.assertEqual(logins, 1)

        # Ověření dekodéru JWT claims
        decoded = self.cez_api._decode_jwt_claims(_fake_jwt(1893456000))
        self.assertEqual(decoded.get("exp"), 1893456000)
        self.assertEqual(self.cez_api._decode_jwt_claims("not-a-jwt"), {})

    async def test_api_client_transient_retries_and_mepas_forbidden(self) -> None:
        """_mepas_request a _request_with_retry opakují timeout/503 a ne 400."""
        import json

        class _FakeResp:
            def __init__(
                self,
                status: int,
                body: str,
                url: str,
                content_type: str = "application/json",
            ) -> None:
                self.status = status
                self._body = body
                self.url = url
                self.headers = {"Content-Type": content_type}
                self.history = ()

            async def text(self) -> str:
                return self._body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return None

        class _QueuedSession:
            def __init__(self, outcomes: list[Any]) -> None:
                self.outcomes = list(outcomes)
                self.closed = False
                self.calls = 0

            def _next(self, _method: str, url: str, **_kwargs):
                self.calls += 1
                item = self.outcomes.pop(0)
                if isinstance(item, BaseException):
                    raise item
                return item

            def get(self, url: str, **kwargs):
                return self._next("GET", url, **kwargs)

            def post(self, url: str, **kwargs):
                return self._next("POST", url, **kwargs)

            async def close(self) -> None:
                self.closed = True

        client = self.cez_api.CezDistribuceApiClient(
            "u@e.cz", "pw", retry_delays=(0.0, 0.0)
        )
        mepas_logins = 0

        async def _fake_login_mepas() -> None:
            nonlocal mepas_logins
            mepas_logins += 1
            client._mepas_access_token = "tok"
            client._mepas_token_expires_at = None
            client._mepas_generation += 1

        client.login_mepas = _fake_login_mepas  # type: ignore[method-assign]
        client._mepas_access_token = "tok"
        client._api_token = "api-tok"

        # _mepas_request: TimeoutError -> HTTP 503 -> HTTP 200
        m_sess = _QueuedSession(
            [
                TimeoutError("timed out"),
                _FakeResp(503, "busy", "https://prodng.cezdis-cloudapps.net/pnd/data/1"),
                _FakeResp(
                    200,
                    json.dumps({"ok": True}),
                    "https://prodng.cezdis-cloudapps.net/pnd/data/1",
                ),
            ]
        )
        client._mepas_session = m_sess  # type: ignore[assignment]
        res = await client._mepas_request("POST", "pnd/data/1", json_body={})
        self.assertEqual(res, {"ok": True})
        self.assertEqual(m_sess.calls, 3)

        # _mepas_request: HTTP 400 se neopakuje
        m_sess_400 = _QueuedSession(
            [_FakeResp(400, "bad req", "https://prodng.cezdis-cloudapps.net/pnd/data/1")]
        )
        client._mepas_session = m_sess_400  # type: ignore[assignment]
        with self.assertRaises(self.cez_api.CezApiError) as ctx400:
            await client._mepas_request("POST", "pnd/data/1", json_body={})
        self.assertEqual(ctx400.exception.status_code, 400)
        self.assertEqual(m_sess_400.calls, 1)

        # _mepas_request: HTTP 403 obnoví token jednou a vyhodí CezMepasForbiddenError
        m_sess_403 = _QueuedSession(
            [
                _FakeResp(403, "forbidden-1", "https://prodng.cezdis-cloudapps.net/pnd/data/1"),
                _FakeResp(403, "forbidden-2", "https://prodng.cezdis-cloudapps.net/pnd/data/1"),
            ]
        )
        client._mepas_session = m_sess_403  # type: ignore[assignment]
        with self.assertRaises(self.cez_api.CezMepasForbiddenError) as ctx403:
            await client._mepas_request("POST", "pnd/data/1", json_body={})
        self.assertEqual(ctx403.exception.status_code, 403)
        self.assertEqual(mepas_logins, 1)
        self.assertEqual(m_sess_403.calls, 2)

        # _request_with_retry: ClientError -> HTTP 503 -> HTTP 200
        aiohttp_mod = sys.modules["aiohttp"]
        a_sess = _QueuedSession(
            [
                aiohttp_mod.ClientError("reset"),
                _FakeResp(503, "maintenance", "https://dip.cezdistribuce.cz/irj/portal/x"),
                _FakeResp(
                    200,
                    json.dumps({"statusCode": 200, "data": {"x": 1}}),
                    "https://dip.cezdistribuce.cz/irj/portal/x",
                ),
            ]
        )
        client._auth_session = a_sess  # type: ignore[assignment]
        portal_res = await client._request_with_retry(True, "GET", "x")
        self.assertEqual(portal_res, {"x": 1})
        self.assertEqual(a_sess.calls, 3)

        # _request_with_retry: HTTP 400 se neopakuje
        a_sess_400 = _QueuedSession(
            [_FakeResp(400, "bad", "https://dip.cezdistribuce.cz/irj/portal/x")]
        )
        client._auth_session = a_sess_400  # type: ignore[assignment]
        with self.assertRaises(self.cez_api.CezApiError) as pctx400:
            await client._request_with_retry(True, "GET", "x")
        self.assertEqual(pctx400.exception.status_code, 400)
        self.assertEqual(a_sess_400.calls, 1)

        await client.async_close()

    async def test_api_client_pnd_portal_sso_relogin_discovery_and_close(self) -> None:
        """Samostatné PND CAS SSO přihlášení, re-login, discovery a zavření session."""
        import json

        class _FakeNode:
            def __init__(self, attrs: dict[str, Any], children: list[Any] | None = None):
                self._attrs = attrs
                self._children = children or []

            def get(self, key: str, default=None):
                return self._attrs.get(key, default)

            def find(self, tag: str, attrs: dict[str, Any] | None = None):
                for child in self._children:
                    if child.get("_tag") == tag and (
                        not attrs or all(child.get(k) == v for k, v in attrs.items())
                    ):
                        return child
                return None

            def find_all(self, tag: str):
                return [c for c in self._children if c.get("_tag") == tag]

        class _FakeSoup:
            def __init__(self, html: str, _parser: str = "html.parser"):
                self._html = html

            def find(self, tag: str, id: str | None = None, attrs: dict[str, Any] | None = None):
                if "id=\"fm1\"" in self._html and tag == "form" and id in (None, "fm1"):
                    return _FakeNode(
                        {"_tag": "form", "id": "fm1", "action": "/cas/login?service=pnd"},
                        [
                            _FakeNode({"_tag": "input", "name": "execution", "value": "exec-1"}),
                            _FakeNode({"_tag": "input", "name": "lt", "value": "lt-1"}),
                            _FakeNode({"_tag": "input", "type": "password", "name": "password"}),
                        ],
                    )
                if attrs and attrs.get("name") == "execution" and 'name="execution"' in self._html:
                    return _FakeNode({"_tag": "input", "name": "execution", "value": "exec-1"})
                if attrs and attrs.get("type") == "password" and 'type="password"' in self._html:
                    return _FakeNode({"_tag": "input", "type": "password", "name": "password"})
                return None

        class _FakeResp:
            def __init__(self, status: int, body: str, url: str, content_type: str):
                self.status = status
                self._body = body
                self.url = url
                self.headers = {"Content-Type": content_type}
                self.history = ()

            async def text(self) -> str:
                return self._body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return None

        cas_html = (
            '<form id="fm1" action="/cas/login?service=pnd">'
            '<input name="execution" value="exec-1">'
            '<input name="lt" value="lt-1">'
            '<input type="password" name="password"></form>'
        )
        ean = "859182400123456789"
        defn_json = json.dumps(
            {
                "deviceSets": [{"value": 11, "label": "Doma"}],
                "electrometers": [
                    {"value": "ELM-1", "label": f"{ean} - old"},
                    {"value": "ELM-2", "label": f"{ean} - new"},
                ],
            }
        )
        dash_json = json.dumps(
            [{"idDeviceSet": 42, "electrometerId": "ELM-2", "ean": ean}]
        )
        profile_json = json.dumps({"hasData": True, "columns": [], "values": []})

        class _FakePortalSession:
            def __init__(self) -> None:
                self.closed = False
                self.calls: list[tuple[str, str, dict[str, Any]]] = []
                self.defn_count = 0
                self.fail_login_bad_pw = False

            def get(self, url: str, **kwargs):
                self.calls.append(("GET", url, kwargs))
                if url == self_ref.cez_const.PND_PORTAL_LOGIN_URL:
                    return _FakeResp(
                        200,
                        cas_html,
                        "https://mepas.cez.cz/cas/login?service=pnd",
                        "text/html",
                    )
                if url == self_ref.cez_const.PND_PORTAL_DEFINITION_URL:
                    self.defn_count += 1
                    if self.defn_count == 1:
                        return _FakeResp(
                            200,
                            "<html>expired session</html>",
                            "https://pnd.cezdistribuce.cz/cezpnd2/external/dashboard/window/definition",
                            "text/html",
                        )
                    return _FakeResp(200, defn_json, url, "application/json")
                if url == self_ref.cez_const.PND_PORTAL_DASHBOARD_DATA_URL:
                    return _FakeResp(200, dash_json, url, "application/json")
                raise AssertionError(f"Unexpected GET {url}")

            def post(self, url: str, **kwargs):
                self.calls.append(("POST", url, kwargs))
                if "mepas.cez.cz/cas/login" in url:
                    if self.fail_login_bad_pw:
                        return _FakeResp(
                            200,
                            "<html>Nesprávné přihlašovací údaje</html>",
                            "https://mepas.cez.cz/cas/login?service=pnd",
                            "text/html",
                        )
                    return _FakeResp(
                        200,
                        "<html>OK</html>",
                        "https://pnd.cezdistribuce.cz/cezpnd2/external/dashboard/view",
                        "text/html",
                    )
                if url == self_ref.cez_const.PND_PORTAL_DATA_URL:
                    return _FakeResp(200, profile_json, url, "application/json")
                raise AssertionError(f"Unexpected POST {url}")

            async def close(self) -> None:
                self.closed = True

        self_ref = self
        orig_bs = self.cez_api.BeautifulSoup
        self.cez_api.BeautifulSoup = _FakeSoup  # type: ignore[assignment]
        try:
            client = self.cez_api.CezDistribuceApiClient(
                "u@e.cz", "secret-pw", retry_delays=(0.0, 0.0)
            )
            fake_sess = _FakePortalSession()
            client._pnd_portal_session = fake_sess  # type: ignore[assignment]

            # Nejdřív ověření duplicitního EAN -> HTML re-login -> dashboard disambiguace
            resolved = await client.discover_pnd_portal_ids(ean)
            self.assertEqual(resolved, (42, "ELM-2"))
            self.assertEqual(fake_sess.defn_count, 2)
            login_posts = [c for c in fake_sess.calls if c[0] == "POST" and "cas/login" in c[1]]
            self.assertEqual(len(login_posts), 2)
            self.assertEqual(login_posts[0][2]["data"]["execution"], "exec-1")
            self.assertEqual(login_posts[0][2]["data"]["lt"], "lt-1")
            self.assertEqual(login_posts[0][2]["data"]["username"], "u@e.cz")
            self.assertEqual(login_posts[0][2]["data"]["password"], "secret-pw")

            # Profil odešle správné parametry (-1001, dd.mm.yyyy HH:MM)
            dt1 = datetime(2026, 5, 1, 0, 0)
            dt2 = datetime(2026, 5, 2, 0, 0)
            prof = await client.get_pnd_portal_profile(42, "ELM-2", dt1, dt2)
            self.assertTrue(prof.get("hasData"))
            data_post = [c for c in fake_sess.calls if c[1] == self.cez_const.PND_PORTAL_DATA_URL][-1]
            self.assertEqual(
                data_post[2]["json"],
                {
                    "format": "table",
                    "idAssembly": -1001,
                    "idDeviceSet": 42,
                    "intervalFrom": "01.05.2026 00:00",
                    "intervalTo": "02.05.2026 00:00",
                    "compareFrom": None,
                    "opmId": None,
                    "electrometerId": "ELM-2",
                },
            )

            # Špatné heslo vyhodí CezInvalidCredentialsError
            fake_sess.fail_login_bad_pw = True
            with self.assertRaises(self.cez_api.CezInvalidCredentialsError):
                await client.login_pnd_portal()

            # async_close zavře i _pnd_portal_session
            await client.async_close()
            self.assertTrue(fake_sess.closed)
            self.assertIsNone(client._pnd_portal_session)
        finally:
            self.cez_api.BeautifulSoup = orig_bs  # type: ignore[assignment]

    async def test_coordinator_pnd_portal_fallback_consumption_and_diagnostics(self) -> None:
        """Při MEPAS HTTP 403 se spotřeba stáhne přes PND portál, uloží ID a zaloguje zdroj."""
        import json

        diag_mod = importlib.import_module("custom_components.cez_distribuce.diagnostics")
        self.dt_util._now_override = datetime(2026, 5, 3, 10, 0, tzinfo=PRAGUE)
        ean = "859182400123456789"
        recorder = _FakeRecorder()
        hass = _FakeHass(recorder, currency="CZK")
        hass.store_backing = {}

        class _PortalFallbackClient(_FakeApiClient):
            def __init__(self) -> None:
                super().__init__(
                    [],
                    status_codes=["03"],
                    signals={
                        "signals": [
                            {"signal": "a3b7dp01", "datum": "02.05.2026", "casy": "00:00-06:00"}
                        ]
                    },
                )
                self.discover_calls = 0
                self.portal_calls: list[dict[str, Any]] = []

            async def get_pnd_data(self, partner, ean, date_from, date_to, assembly_code):
                self.pnd_calls += 1
                self.requested_assembly_codes.append(assembly_code)
                raise self.mepas_err

            @property
            def mepas_err(self):
                return cez_api_ref.CezMepasForbiddenError("HTTP 403 Forbidden")

            async def discover_pnd_portal_ids(self, _ean: str):
                self.discover_calls += 1
                return (77, "ELM-77")

            async def get_pnd_portal_profile(
                self, device_set_id, electrometer_id, date_from, date_to, *, production=False, assembly_id=None
            ):
                self.portal_calls.append(
                    {
                        "ds": device_set_id,
                        "elm": electrometer_id,
                        "production": production,
                        "assembly_id": assembly_id,
                    }
                )
                # 05:00..06:00 (NT) a 06:00..07:00 (VT) dne 02.05.2026, 2 kW => 2 kWh každá hodina
                return {
                    "hasData": True,
                    "columns": [
                        {"id": "1000", "name": "Čas"},
                        {"id": "2001", "name": "+A [kW]"},
                    ],
                    "values": [
                        {"1000": {"v": "02.05.2026 05:15"}, "2001": {"v": "2,000", "s": 32}},
                        {"1000": {"v": "02.05.2026 05:30"}, "2001": {"v": "2,000", "s": 32}},
                        {"1000": {"v": "02.05.2026 05:45"}, "2001": {"v": "2,000", "s": 32}},
                        {"1000": {"v": "02.05.2026 06:00"}, "2001": {"v": "2,000", "s": 32}},
                        {"1000": {"v": "02.05.2026 06:15"}, "2001": {"v": "2,000", "s": 32}},
                        {"1000": {"v": "02.05.2026 06:30"}, "2001": {"v": "2,000", "s": 32}},
                        {"1000": {"v": "02.05.2026 06:45"}, "2001": {"v": "2,000", "s": 32}},
                        {"1000": {"v": "02.05.2026 07:00"}, "2001": {"v": "2,000", "s": 32}},
                    ],
                }

        cez_api_ref = self.cez_api
        client = _PortalFallbackClient()
        coord = self.cez_coord.CezDistribuceCoordinator(
            hass,
            client,
            ean=ean,
            uid="u-fb",
            partner="p-fb",
            anlage="a-fb",
            hdo_signal="a3b7dp01",
            price_vt=5.0,
            price_nt=2.5,
        )
        await coord.async_refresh()

        # MEPAS selhal na 1. okně s 403 a nezkoušel "05" (není v codes_found)
        self.assertEqual(client.requested_assembly_codes, ["03"])
        self.assertEqual(client.discover_calls, 1)
        self.assertEqual(coord.pnd_data_source, "pnd_portal")
        self.assertEqual(
            hass.store_backing[f"{self.cez_const.DOMAIN}.pnd_state.{ean}"]["pnd_device_set_id"],
            77,
        )
        self.assertEqual(
            hass.store_backing[f"{self.cez_const.DOMAIN}.pnd_state.{ean}"]["pnd_electrometer_id"],
            "ELM-77",
        )

        # Kontrola 15min VT/NT statistik a nákladů
        h_nt = datetime(2026, 5, 2, 3, 0, tzinfo=timezone.utc)  # 05:00 CEST
        h_vt = datetime(2026, 5, 2, 4, 0, tzinfo=timezone.utc)  # 06:00 CEST
        self.assertAlmostEqual(
            recorder.stats[coord.statistic_id_for(self.cez_const.STATISTIC_CONSUMPTION_NT)][h_nt]["state"],
            2.0,
        )
        self.assertAlmostEqual(
            recorder.stats[coord.statistic_id_for(self.cez_const.STATISTIC_CONSUMPTION_VT)][h_vt]["state"],
            2.0,
        )
        self.assertAlmostEqual(
            recorder.stats[coord.statistic_id_for(self.cez_const.STATISTIC_COST_NT)][h_nt]["state"],
            5.0,
        )
        self.assertAlmostEqual(
            recorder.stats[coord.statistic_id_for(self.cez_const.STATISTIC_COST_VT)][h_vt]["state"],
            10.0,
        )
        self.assertAlmostEqual(
            recorder.stats[coord.statistic_id_for(self.cez_const.STATISTIC_COST_TOTAL)][h_vt]["sum"],
            15.0,
        )

        # Senzor čerstvosti vystaví pnd_zdroj_dat a diagnostics zamaskuje ID
        entry = _FakeEntry(
            entry_id="entry-fb",
            title="Doma",
            data={
                self.cez_const.CONF_EAN: ean,
                self.cez_const.CONF_PND_DEVICE_SET_ID: 77,
                self.cez_const.CONF_PND_ELECTROMETER_ID: "ELM-77",
            },
        )
        hass.data[self.cez_const.DOMAIN] = {entry.entry_id: coord}
        freshness = self.cez_sensor.CezConsumptionFreshnessSensor(coord, entry, ean)
        self.assertEqual(freshness.extra_state_attributes["pnd_zdroj_dat"], "pnd_portal")

        diag = await diag_mod.async_get_config_entry_diagnostics(hass, entry)
        dumped = json.dumps(diag, ensure_ascii=False)
        self.assertNotIn("ELM-77", dumped)
        self.assertEqual(diag["entry"]["data"][self.cez_const.CONF_PND_DEVICE_SET_ID], "**REDACTED**")
        self.assertEqual(diag["coordinator"]["pnd_data_source"], "pnd_portal")
        self.assertTrue(diag["coordinator"]["pnd_portal_ids_cached"])

    async def test_coordinator_pnd_portal_fallback_production_alt_assembly(self) -> None:
        """U FVE výroby zkusí PND fallback po selhání -1002 záložní assembly -1003 a zapamatuje ji."""
        self.dt_util._now_override = datetime(2026, 5, 3, 10, 0, tzinfo=PRAGUE)
        ean = "859182400100000099"
        recorder = _FakeRecorder()
        hass = _FakeHass(recorder, currency="CZK")

        cez_api_ref = self.cez_api

        class _ProdFallbackClient(_FakeApiClient):
            def __init__(self) -> None:
                super().__init__([], status_codes=["06"])
                self.assemblies_called: list[int | None] = []

            async def get_pnd_data(self, partner, ean, date_from, date_to, assembly_code):
                raise cez_api_ref.CezMepasForbiddenError("HTTP 403")

            async def discover_pnd_portal_ids(self, _ean: str):
                return (55, "ELM-PROD")

            async def get_pnd_portal_profile(
                self, device_set_id, electrometer_id, date_from, date_to, *, production=False, assembly_id=None
            ):
                self.assemblies_called.append(assembly_id)
                if assembly_id == -1002:
                    raise cez_api_ref.CezApiError("unsupported assembly", status_code=400)
                return {
                    "hasData": True,
                    "columns": [
                        {"id": "1000", "name": "Čas"},
                        {"id": "2002", "name": "-A [kW]"},
                    ],
                    "values": [
                        {"1000": {"v": "02.05.2026 10:15"}, "2002": {"v": "4,000", "s": 32}},
                        {"1000": {"v": "02.05.2026 10:30"}, "2002": {"v": "4,000", "s": 32}},
                        {"1000": {"v": "02.05.2026 10:45"}, "2002": {"v": "4,000", "s": 32}},
                        {"1000": {"v": "02.05.2026 11:00"}, "2002": {"v": "4,000", "s": 32}},
                    ],
                }

        client = _ProdFallbackClient()
        coord = self.cez_coord.CezDistribuceCoordinator(
            hass,
            client,
            ean=ean,
            uid="u-p",
            partner="p-p",
            anlage="a-p",
            om_type="V",
        )
        await coord._async_update_pnd_statistics(
            force_fetch_start=datetime(2026, 5, 2, 0, 0, tzinfo=timezone.utc),
            force_fetch_end=datetime(2026, 5, 2, 22, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(coord.pnd_data_source, "pnd_portal")
        self.assertEqual(coord._pnd_portal_production_assembly, -1003)
        self.assertEqual(client.assemblies_called, [-1002, -1003])
        h_prod = datetime(2026, 5, 2, 8, 0, tzinfo=timezone.utc)  # 10:00 CEST
        self.assertAlmostEqual(
            recorder.stats[coord.statistic_id_for(self.cez_const.STATISTIC_PRODUCTION)][h_prod]["state"],
            4.0,
        )

        # Další běh už jde rovnou na -1003
        client.assemblies_called.clear()
        await coord._async_update_pnd_statistics(
            force_fetch_start=datetime(2026, 5, 2, 0, 0, tzinfo=timezone.utc),
            force_fetch_end=datetime(2026, 5, 2, 22, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(client.assemblies_called, [-1003])

    async def test_recalculate_statistics_bounded_end_date_preserves_future(self) -> None:
        """recalculate_statistics(start_date, end_date, recalculate_costs_only=False) respektuje end_date."""
        from datetime import date

        self.dt_util._now_override = datetime(2026, 5, 5, 10, 0, tzinfo=PRAGUE)
        ean = "859182400100000055"
        recorder = _FakeRecorder()
        hass = _FakeHass(recorder, currency="CZK")

        # 3 kompletní lokální dny: 01.05., 02.05., 03.05. 2026 (72 hodin po 1.0 kWh)
        start_all = datetime(2026, 4, 30, 22, 0, tzinfo=timezone.utc)
        cons_id = f"{self.cez_const.DOMAIN}:{ean}_consumption"
        vt_id = f"{self.cez_const.DOMAIN}:{ean}_consumption_vt"
        nt_id = f"{self.cez_const.DOMAIN}:{ean}_consumption_nt"
        cvt_id = f"{self.cez_const.DOMAIN}:{ean}_cost_vt"
        cnt_id = f"{self.cez_const.DOMAIN}:{ean}_cost_nt"
        ctot_id = f"{self.cez_const.DOMAIN}:{ean}_cost_total"
        for idx in range(72):
            ts = start_all + timedelta(hours=idx)
            s = float(idx + 1)
            recorder.add_external_statistics({"statistic_id": cons_id}, [{"start": ts, "state": 1.0, "sum": s}])
            recorder.add_external_statistics({"statistic_id": vt_id}, [{"start": ts, "state": 1.0, "sum": s}])
            recorder.add_external_statistics({"statistic_id": nt_id}, [{"start": ts, "state": 0.0, "sum": 0.0}])
            recorder.add_external_statistics({"statistic_id": cvt_id}, [{"start": ts, "state": 4.0, "sum": s * 4.0}])
            recorder.add_external_statistics({"statistic_id": cnt_id}, [{"start": ts, "state": 0.0, "sum": 0.0}])
            recorder.add_external_statistics({"statistic_id": ctot_id}, [{"start": ts, "state": 4.0, "sum": s * 4.0}])

        day2_start_utc = datetime(2026, 5, 1, 22, 0, tzinfo=timezone.utc)
        # Přesně 2.0 kWh/h (celkem 48 kWh za 24 h): 2.0 kW * 0.25 h = 0.5 kWh * 4 = 2.0 kWh/h
        day2_15min = [
            {
                "time": (day2_start_utc + timedelta(minutes=15 * (i + 1))).strftime(
                    "%Y-%m-%dT%H:%M:%S.000Z"
                ),
                "value": 2.0,
            }
            for i in range(96)
        ]

        class _BoundedClient(_FakeApiClient):
            def __init__(self) -> None:
                super().__init__(day2_15min, signals={"signals": []})
                self.ranges: list[tuple[str, str]] = []

            async def get_pnd_data(self, partner, ean, date_from, date_to, assembly_code):
                self.ranges.append((date_from, date_to))
                return [{"unit": "kW", "values": self._pnd_values}]

        client = _BoundedClient()
        coord = self.cez_coord.CezDistribuceCoordinator(
            hass,
            client,
            ean=ean,
            uid="u-b",
            partner="p-b",
            anlage="a-b",
            price_vt=4.0,
            price_nt=2.0,
        )
        coord.data = {self.cez_const.DATA_SIGNALS: {"signals": []}, self.cez_const.DATA_READINGS: []}
        coord.last_pnd_timestamp = start_all + timedelta(hours=72)
        orig_last_fetch = datetime(2026, 5, 5, 6, 0, tzinfo=timezone.utc)
        coord._last_pnd_fetch = orig_last_fetch

        summary = await coord.async_recalculate_statistics(
            start_date=date(2026, 5, 2),
            end_date=date(2026, 5, 2),
            recalculate_costs_only=False,
        )

        # MEPAS dotaz dostal ohraničené datum do konce 02.05. CEST (= 2026-05-02T22:00:00.000Z)
        self.assertEqual(
            client.ranges,
            [("2026-05-01T22:00:00.000Z", "2026-05-02T22:00:00.000Z")],
        )
        # Hodiny dne 03.05. zůstaly na state=1.0, kumulativní sum se posunula o +24.0 (72 -> 96)
        last_ts = start_all + timedelta(hours=71)
        self.assertAlmostEqual(recorder.stats[cons_id][last_ts]["state"], 1.0)
        self.assertAlmostEqual(recorder.stats[cons_id][last_ts]["sum"], 96.0)
        # Den 02.05. má 2.0 kWh/h
        self.assertAlmostEqual(recorder.stats[cons_id][day2_start_utc]["state"], 2.0)
        # last_pnd_timestamp ani _last_pnd_fetch nebyly posunuty zpět/přepsány
        self.assertEqual(coord.last_pnd_timestamp, start_all + timedelta(hours=72))
        self.assertEqual(coord._last_pnd_fetch, orig_last_fetch)
        # Souhrn obsahuje úplné součty
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["hours"], 24)
        self.assertAlmostEqual(summary["total_kwh"], 48.0, places=3)
        self.assertAlmostEqual(summary["vt_kwh"], 48.0, places=3)
        self.assertAlmostEqual(summary["nt_kwh"], 0.0, places=3)
        self.assertAlmostEqual(summary["cost_vt"], 192.0, places=2)
        self.assertAlmostEqual(summary["cost_nt"], 0.0, places=2)
        self.assertAlmostEqual(summary["cost_total"], 192.0, places=2)

    async def test_config_flow_password_fields_use_password_selector(self) -> None:
        """Heslo ve user, reauth_confirm i reconfigure používá PASSWORD TextSelector."""
        sel = sys.modules["homeassistant.helpers.selector"]
        user_pw = self.cez_flow.STEP_USER_DATA_SCHEMA[self.cez_const.CONF_PASSWORD]
        self.assertIsInstance(user_pw, sel.TextSelector)
        self.assertEqual(user_pw.config.type, sel.TextSelectorType.PASSWORD)

        flow = self.cez_flow.CezDistribuceConfigFlow()
        entry = _FakeEntry(
            data={
                self.cez_const.CONF_USERNAME: "u@example.cz",
                self.cez_const.CONF_EAN: "859182400123456789",
            }
        )
        flow._get_reauth_entry = lambda: entry  # type: ignore[method-assign]
        flow._get_reconfigure_entry = lambda: entry  # type: ignore[method-assign]
        flow.async_show_form = lambda **kwargs: {"type": "form", **kwargs}  # type: ignore[method-assign]

        reauth_form = await flow.async_step_reauth_confirm(None)
        reauth_pw = reauth_form["data_schema"][self.cez_const.CONF_PASSWORD]
        self.assertIsInstance(reauth_pw, sel.TextSelector)
        self.assertEqual(reauth_pw.config.type, sel.TextSelectorType.PASSWORD)

        reconf_form = await flow.async_step_reconfigure(None)
        reconf_pw = reconf_form["data_schema"][self.cez_const.CONF_PASSWORD]
        self.assertIsInstance(reconf_pw, sel.TextSelector)
        self.assertEqual(reconf_pw.config.type, sel.TextSelectorType.PASSWORD)

    async def test_mepas_login_invalid_credentials_and_token_response_redaction(self) -> None:
        """login_mepas vyhodí CezInvalidCredentialsError při vrácení formuláře a neloguje tokeny."""
        import json

        class _FakeNode:
            def __init__(self, attrs: dict[str, Any]):
                self._attrs = attrs

            def get(self, key: str, default=None):
                return self._attrs.get(key, default)

        class _FakeSoup:
            def __init__(self, html: str, _parser: str = "html.parser"):
                self._html = html

            def find(self, tag: str, attrs: dict[str, Any] | None = None):
                if attrs and attrs.get("name") == "execution" and 'name="execution"' in self._html:
                    return _FakeNode({"name": "execution", "value": "exec-1"})
                if attrs and attrs.get("type") == "password" and 'type="password"' in self._html:
                    return _FakeNode({"type": "password", "name": "password"})
                return None

        class _FakeResp:
            def __init__(self, status: int, body: str, url: str, headers: dict[str, str] | None = None):
                self.status = status
                self._body = body
                self.url = url
                self.headers = headers or {"Content-Type": "text/html"}
                self.history = ()

            async def text(self) -> str:
                return self._body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return None

        login_form_html = (
            '<form id="fm1"><input name="execution" value="exec-1">'
            '<input type="password" name="password"></form>'
        )

        class _ScriptedMepasSession:
            def __init__(self, mode: str) -> None:
                self._mode = mode
                self._state = ""

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return None

            def get(self, url: str, **_kwargs):
                if "/oidc/authorize" in url:
                    import urllib.parse

                    parsed = urllib.parse.urlparse(url)
                    self._state = urllib.parse.parse_qs(parsed.query).get("state", [""])[0]
                    return _FakeResp(
                        302,
                        "",
                        url,
                        {"Location": "https://mepas.cez.cz/cas/login?service=x"},
                    )
                if "/cas/login" in url:
                    return _FakeResp(200, login_form_html, url)
                raise AssertionError(f"Unexpected GET {url}")

            def post(self, url: str, **_kwargs):
                if "/cas/login" in url:
                    if self._mode == "bad_pw_401":
                        return _FakeResp(401, login_form_html, url)
                    if self._mode == "bad_pw_200":
                        return _FakeResp(200, login_form_html, url)
                    if self._mode == "bad_state":
                        return _FakeResp(
                            302,
                            "",
                            url,
                            {"Location": "cda://validation/?code=secret-auth-code&state=wrong-state"},
                        )
                    return _FakeResp(
                        302,
                        "",
                        url,
                        {
                            "Location": (
                                f"cda://validation/?code=secret-auth-code&state={self._state}"
                            )
                        },
                    )
                if "/accessToken" in url:
                    if self._mode == "token_error_400":
                        return _FakeResp(
                            400,
                            '{"error":"invalid_grant","id_token":"LEAKED-TOKEN"}',
                            url,
                            {"Content-Type": "application/json"},
                        )
                    if self._mode == "token_invalid_json":
                        return _FakeResp(
                            200,
                            "SECRET-RAW-TOKEN-BODY",
                            url,
                            {"Content-Type": "text/plain"},
                        )
                    return _FakeResp(
                        200,
                        json.dumps(
                            {
                                "id_token": "SECRET-ID-JWT",
                                "refresh_token": "SECRET-REFRESH-TOKEN",
                            }
                        ),
                        url,
                        {"Content-Type": "application/json"},
                    )
                raise AssertionError(f"Unexpected POST {url}")

        aiohttp_mod = sys.modules["aiohttp"]
        orig_session = aiohttp_mod.ClientSession
        orig_bs = self.cez_api.BeautifulSoup
        self.cez_api.BeautifulSoup = _FakeSoup  # type: ignore[assignment]
        try:
            client = self.cez_api.CezDistribuceApiClient("u@e.cz", "wrong-pw")

            for mode in ("bad_pw_401", "bad_pw_200"):
                aiohttp_mod.ClientSession = lambda **_kw: _ScriptedMepasSession(mode)
                with self.assertRaises(self.cez_api.CezInvalidCredentialsError):
                    await client.login_mepas()

            aiohttp_mod.ClientSession = lambda **_kw: _ScriptedMepasSession("no_access_token")
            with self.assertRaises(self.cez_api.CezAuthError) as ctx:
                await client.login_mepas()
            self.assertNotIsInstance(ctx.exception, self.cez_api.CezInvalidCredentialsError)
            msg = str(ctx.exception)
            self.assertIn("id_token", msg)
            self.assertIn("refresh_token", msg)
            self.assertNotIn("SECRET-ID-JWT", msg)
            self.assertNotIn("SECRET-REFRESH-TOKEN", msg)

            aiohttp_mod.ClientSession = lambda **_kw: _ScriptedMepasSession("bad_state")
            with self.assertRaises(self.cez_api.CezAuthError) as state_ctx:
                await client.login_mepas()
            self.assertIn("state", str(state_ctx.exception))

            aiohttp_mod.ClientSession = lambda **_kw: _ScriptedMepasSession("token_error_400")
            with self.assertRaises(self.cez_api.CezApiError) as tok400_ctx:
                await client.login_mepas()
            self.assertNotIn("LEAKED-TOKEN", str(tok400_ctx.exception))

            aiohttp_mod.ClientSession = lambda **_kw: _ScriptedMepasSession("token_invalid_json")
            with self.assertRaises(self.cez_api.CezApiError) as tokbad_ctx:
                await client.login_mepas()
            self.assertNotIn("SECRET-RAW-TOKEN-BODY", str(tokbad_ctx.exception))
        finally:
            aiohttp_mod.ClientSession = orig_session
            self.cez_api.BeautifulSoup = orig_bs  # type: ignore[assignment]

    async def test_coordinator_mepas_invalid_credentials_raises_auth_failed(self) -> None:
        """Neplatné heslo v MEPAS vyvolá ConfigEntryAuthFailed bez fallbacku a opakování."""
        ha_exc = sys.modules["homeassistant.exceptions"]
        cez_api_ref = self.cez_api

        class _AuthFailClient(_FakeApiClient):
            def __init__(self) -> None:
                super().__init__([], status_codes=["03", "05"])
                self.portal_fallback_calls = 0

            async def get_pnd_data(self, partner, ean, date_from, date_to, assembly_code):
                self.pnd_calls += 1
                self.requested_assembly_codes.append(assembly_code)
                raise cez_api_ref.CezInvalidCredentialsError("Nesprávné přihlašovací údaje.")

            async def get_pnd_portal_profile(self, *args, **kwargs):
                self.portal_fallback_calls += 1
                raise AssertionError("PND fallback nesmí běžet při neplatném hesle")

        # 1. Výrobní odběrné místo (om_type="V")
        prod_client = _AuthFailClient()
        prod_coord = self.cez_coord.CezDistribuceCoordinator(
            _FakeHass(_FakeRecorder()),
            prod_client,
            ean="859182400100000111",
            uid="u-v",
            partner="p-v",
            anlage="a-v",
            om_type="V",
            enable_outages=False,
            enable_pnd=True,
        )
        with self.assertRaises(ha_exc.ConfigEntryAuthFailed):
            await prod_coord._async_update_data()
        self.assertEqual(prod_client.pnd_calls, 1)
        self.assertEqual(prod_client.portal_fallback_calls, 0)

        # 2. Spotřební OM s vypnutými odečty i HDO
        cons_client = _AuthFailClient()
        cons_coord = self.cez_coord.CezDistribuceCoordinator(
            _FakeHass(_FakeRecorder()),
            cons_client,
            ean="859182400100000222",
            uid="u-s",
            partner="p-s",
            anlage="a-s",
            enable_hdo=False,
            enable_readings=False,
            enable_outages=False,
            enable_pnd=True,
        )
        with self.assertRaises(ha_exc.ConfigEntryAuthFailed):
            await cons_coord._async_update_data()
        self.assertEqual(cons_client.pnd_calls, 1)
        self.assertEqual(cons_client.requested_assembly_codes, ["03"])
        self.assertEqual(cons_client.portal_fallback_calls, 0)

        # 3. Pozadí (async_sync_pnd_in_background) spustí callback on_auth_failed
        reauth_called = 0

        def _on_auth_failed() -> None:
            nonlocal reauth_called
            reauth_called += 1

        bg_client = _AuthFailClient()
        bg_coord = self.cez_coord.CezDistribuceCoordinator(
            _FakeHass(_FakeRecorder()),
            bg_client,
            ean="859182400100000333",
            uid="u-bg",
            partner="p-bg",
            anlage="a-bg",
            om_type="V",
            enable_outages=False,
            enable_pnd=True,
            on_auth_failed=_on_auth_failed,
        )
        await bg_coord.async_sync_pnd_in_background()
        self.assertEqual(reauth_called, 1)
        self.assertEqual(bg_client.pnd_calls, 1)

    async def test_audit_selectors_abort_and_session_cleanup(self) -> None:
        """Config flow používá EMAIL/PASSWORD s autocomplete, zavře session i při abortu a ihned detekuje duplicitní EAN."""
        sel = sys.modules["homeassistant.helpers.selector"]
        abort_exc = sys.modules["homeassistant.data_entry_flow"].AbortFlow

        user_un = self.cez_flow.STEP_USER_DATA_SCHEMA[self.cez_const.CONF_USERNAME]
        user_pw = self.cez_flow.STEP_USER_DATA_SCHEMA[self.cez_const.CONF_PASSWORD]
        self.assertIsInstance(user_un, sel.TextSelector)
        self.assertEqual(user_un.config.type, sel.TextSelectorType.EMAIL)
        self.assertEqual(user_un.config.autocomplete, "username")
        self.assertEqual(user_pw.config.autocomplete, "current-password")

        ean = "859182400100000999"
        signal_calls = 0

        class _SinglePointClient(_FakeApiClient):
            environment_options: list[dict[str, str]] = []
            portal_environment = None

            async def get_supply_points(self):
                return {
                    "vstelleBlocks": {
                        "blocks": [
                            {
                                "vstelles": [
                                    {
                                        "ean": ean,
                                        "uid": "u-1",
                                        "partner": "p-1",
                                        "typ": "S",
                                        "adresa": {"adresaComplete": "Test 1"},
                                    }
                                ]
                            }
                        ]
                    }
                }

            async def get_signals(self, _ean: str):
                nonlocal signal_calls
                signal_calls += 1
                return {"signals": []}

        client = _SinglePointClient([])
        flow = self.cez_flow.CezDistribuceConfigFlow()
        flow.hass = _FakeHass(_FakeRecorder())
        flow._create_client = lambda: client  # type: ignore[method-assign]
        flow.async_set_unique_id = lambda _uid: asyncio.sleep(0)

        def _abort() -> None:
            raise abort_exc("already_configured")

        flow._abort_if_unique_id_configured = _abort
        with self.assertRaises(abort_exc):
            await flow.async_step_user(
                {self.cez_const.CONF_USERNAME: "u@e.cz", self.cez_const.CONF_PASSWORD: "pw"}
            )
        self.assertEqual(client.close_calls, 1)
        self.assertEqual(signal_calls, 0)

        # Reconfigure má EMAIL selector
        reconf_entry = _FakeEntry(
            data={self.cez_const.CONF_USERNAME: "u@e.cz", self.cez_const.CONF_EAN: ean}
        )
        flow._get_reconfigure_entry = lambda: reconf_entry  # type: ignore[method-assign]
        flow.async_show_form = lambda **kwargs: {"type": "form", **kwargs}  # type: ignore[method-assign]
        reconf = await flow.async_step_reconfigure(None)
        reconf_un = reconf["data_schema"][self.cez_const.CONF_USERNAME]
        self.assertEqual(reconf_un.config.type, sel.TextSelectorType.EMAIL)
        self.assertEqual(reconf_un.config.autocomplete, "username")

    async def test_audit_api_portal_login_401_and_safe_endpoint(self) -> None:
        """login() rozpozná HTTP 401 formulář jako špatné heslo a _safe_endpoint maskuje citlivá ID."""
        self.assertEqual(
            self.cez_api._safe_endpoint(
                "https://prodng.cezdis-cloudapps.net/pnd/status/0012345678?token=abc"
            ),
            "prodng.cezdis-cloudapps.net/pnd/status/<redacted>?keys=token",
        )
        self.assertEqual(
            self.cez_api._safe_endpoint(
                "https://prodng.cezdis-cloudapps.net/pnd/data/p-short"
            ),
            "prodng.cezdis-cloudapps.net/pnd/data/<redacted>",
        )
        self.assertEqual(
            self.cez_api._safe_endpoint(
                "https://dip.cezdistribuce.cz/irj/portal/signals/859182400123456789"
            ),
            "dip.cezdistribuce.cz/irj/portal/signals/<redacted>",
        )

        class _FakeNode:
            def __init__(self, value: str) -> None:
                self._value = value

            def get(self, _k: str, default=None):
                return self._value if _k == "value" else default

        class _FakeSoup:
            def __init__(self, html: str, _parser: str = "html.parser") -> None:
                self._html = html

            def find(self, _tag: str, attrs: dict[str, Any] | None = None):
                if attrs and attrs.get("name") == "execution" and 'name="execution"' in self._html:
                    return _FakeNode("exec-42")
                if attrs and attrs.get("type") == "password" and 'type="password"' in self._html:
                    return _FakeNode("")
                return None

        class _FakeResp:
            def __init__(self, status: int, body: str, url: str) -> None:
                self.status = status
                self._body = body
                self.url = types.SimpleNamespace(
                    host="mepas.cez.cz", path="/cas/login", query={}
                )
                self._url_str = url
                self.headers = {"Content-Type": "text/html"}
                self.history = ()

            async def text(self) -> str:
                return self._body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return None

        login_html = (
            '<form><input name="execution" value="exec-42">'
            '<input type="password" name="password"></form>'
        )

        class _FakeAuthSession:
            closed = False

            def get(self, _url: str, **_kw):
                resp = _FakeResp(200, login_html, "https://mepas.cez.cz/cas/login")
                resp.url = "https://mepas.cez.cz/cas/login"  # type: ignore[assignment]
                return resp

            def post(self, _url: str, **_kw):
                return _FakeResp(401, login_html, "https://mepas.cez.cz/cas/login")

            async def close(self) -> None:
                self.closed = True

        orig_bs = self.cez_api.BeautifulSoup
        self.cez_api.BeautifulSoup = _FakeSoup  # type: ignore[assignment]
        try:
            client = self.cez_api.CezDistribuceApiClient("u@e.cz", "wrong")
            client._get_auth_session = lambda: _FakeAuthSession()  # type: ignore[method-assign]
            with self.assertRaises(self.cez_api.CezInvalidCredentialsError):
                await client.login()
        finally:
            self.cez_api.BeautifulSoup = orig_bs  # type: ignore[assignment]

    async def test_audit_coordinator_privacy_lifecycle_and_reauth(self) -> None:
        """pnd_status neukládá/neloguje partner ani syrový JSON, unload flushne a remove smaže Store, služby spouští reauth."""
        import logging

        ha_exc = sys.modules["homeassistant.exceptions"]
        ean = "859182400100000888"
        partner = "0099887766"
        hass = _FakeHass(_FakeRecorder())
        hass.store_backing = {}
        entry = _FakeEntry(
            entry_id="entry-audit",
            data={
                self.cez_const.CONF_EAN: ean,
                self.cez_const.CONF_PARTNER: partner,
            },
        )

        class _StatusClient(_FakeApiClient):
            async def get_pnd_status(self, _p: str):
                return {
                    "supplyPointList": [
                        {"ean": ean, "partner": partner, "assemblyCode": "03", "typMereni": "C"}
                    ]
                }

        coord = self.cez_coord.CezDistribuceCoordinator(
            hass,
            _StatusClient([]),
            ean=ean,
            uid="u-audit",
            partner=partner,
            anlage="a-audit",
            config_entry=entry,
        )
        self.assertIs(coord.config_entry, entry)

        with self.assertLogs(self.cez_coord._LOGGER, level=logging.DEBUG) as cm:
            await coord._async_log_pnd_status()
        joined_logs = "\n".join(cm.output)
        self.assertNotIn(partner, joined_logs)
        self.assertNotIn(ean, joined_logs)
        self.assertNotIn("supplyPointList\": [", joined_logs)
        self.assertNotIn("partner", coord.pnd_status_info or {})

        # Unload flush + remove deletes all 3 stores & dismisses notification
        coord._hdo_history = {"2026-05-01": "00:00-06:00"}
        coord._hdo_store_dirty = True
        coord._pnd_store_dirty = True
        coord._portal_cache_dirty = True
        coord.data = {self.cez_const.DATA_OUTAGES: []}
        hass.data[self.cez_const.DOMAIN] = {entry.entry_id: coord}

        async def _fake_unload_platforms(_entry, _platforms):
            return True

        hass.config_entries = types.SimpleNamespace(
            async_unload_platforms=_fake_unload_platforms
        )
        unloaded = await self.cez_init.async_unload_entry(hass, entry)
        self.assertTrue(unloaded)
        self.assertEqual(len(hass.store_backing), 3)

        dismissed: list[str] = []
        orig_pn = self.cez_coord.persistent_notification
        self.cez_coord.persistent_notification = types.SimpleNamespace(
            async_dismiss=lambda _h, nid: dismissed.append(nid)
        )
        try:
            await self.cez_init.async_remove_entry(hass, entry)
        finally:
            self.cez_coord.persistent_notification = orig_pn
        self.assertEqual(hass.store_backing, {})
        self.assertEqual(dismissed, [f"{self.cez_const.DOMAIN}_currency_mismatch_{ean}"])

        # _async_enrich_partner_and_anlage triggers reauth on CezInvalidCredentialsError
        reauth_hits = 0

        def _count_reauth(_h):
            nonlocal reauth_hits
            reauth_hits += 1

        cez_api_ref = self.cez_api

        class _CredFailClient(_FakeApiClient):
            async def get_supply_points(self):
                raise cez_api_ref.CezInvalidCredentialsError("bad pw")

        entry_no_partner = _FakeEntry(
            entry_id="entry-enrich",
            data={self.cez_const.CONF_EAN: ean, "uid": "u-1"},
        )
        entry_no_partner.async_start_reauth = _count_reauth  # type: ignore[attr-defined]
        await self.cez_init._async_enrich_partner_and_anlage(
            hass, entry_no_partner, _CredFailClient([]), coord, "u-1"
        )
        self.assertEqual(reauth_hits, 1)

        # recalculate_statistics service triggers reauth + raises HomeAssistantError
        svc_reauth = 0

        def _svc_reauth():
            nonlocal svc_reauth
            svc_reauth += 1

        svc_coord = self.cez_coord.CezDistribuceCoordinator(
            hass, _FakeApiClient([]), ean=ean, uid="u-svc", on_auth_failed=_svc_reauth
        )

        async def _raise_auth(**_kw):
            raise ha_exc.ConfigEntryAuthFailed("expired")

        svc_coord.async_recalculate_statistics = _raise_auth  # type: ignore[method-assign]
        hass.data[self.cez_const.DOMAIN] = {"svc": svc_coord}
        self.cez_init._async_register_services(hass)
        with self.assertRaises(ha_exc.HomeAssistantError):
            await hass.services.async_call(
                self.cez_const.DOMAIN,
                self.cez_const.SERVICE_RECALCULATE_STATISTICS,
                {},
            )
        self.assertEqual(svc_reauth, 1)

    async def test_audit_sensor_currency_time_aware_and_no_partner(self) -> None:
        """Senzory: dynamická měna, CezTimeAwareSensor pro HDO a bez pnd_status_partner."""
        hass = _FakeHass(_FakeRecorder(), currency="EUR")
        ean = "859182400100000777"
        entry = _FakeEntry(entry_id="entry-s", title="Doma", data={self.cez_const.CONF_EAN: ean})
        coord = self.cez_coord.CezDistribuceCoordinator(
            hass, _FakeApiClient([]), ean=ean, uid="u-s"
        )
        coord.pnd_status_info = {
            "assembly_code_used": "03",
            "codes_found": ["03"],
            "error": "HTTP 403",
        }

        price_sensor = self.cez_sensor.CezCurrentPriceSensor(coord, entry, ean, "sig1")
        self.assertEqual(price_sensor.native_unit_of_measurement, "EUR/kWh")

        freshness = self.cez_sensor.CezConsumptionFreshnessSensor(coord, entry, ean)
        self.assertNotIn("pnd_status_partner", freshness.extra_state_attributes)

        self.assertTrue(
            issubclass(self.cez_sensor.CezHdoScheduleSensor, self.cez_sensor.CezTimeAwareSensor)
        )
        self.assertTrue(
            issubclass(
                self.cez_sensor.CezTariffBoundarySensor, self.cez_sensor.CezTimeAwareSensor
            )
        )
        self.assertTrue(
            issubclass(
                self.cez_sensor.CezTariffCountdownSensor, self.cez_sensor.CezTimeAwareSensor
            )
        )


if __name__ == "__main__":
    unittest.main()
