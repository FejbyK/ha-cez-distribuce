"""Senzory pro ČEZ."""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
try:
    from homeassistant.helpers.device_registry import DeviceInfo
except ImportError:  # unit testy bez plného HA
    from homeassistant.helpers.entity import DeviceInfo  # type: ignore[no-redef]
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
try:
    from homeassistant.helpers.event import async_track_time_change
except ImportError:  # unit testy bez plného HA
    async_track_time_change = None  # type: ignore[assignment]
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    CONF_EAN,
    CONF_HDO_SIGNAL,
    CONF_OM_TYPE,
    CONF_PRICE_NT,
    CONF_PRICE_VT,
    DATA_READINGS,
    DATA_SIGNALS,
    DEVICE_GROUP_CONSUMPTION,
    DEVICE_GROUP_COSTS,
    DEVICE_GROUP_HDO,
    DEFAULT_PRICE_NT,
    DEFAULT_PRICE_VT,
    DOMAIN,
    HDO_STATE_NT,
    HDO_STATE_VT,
    OM_TYPE_CONSUMPTION,
    OM_TYPES_PRODUCTION,
    STATISTIC_CONSUMPTION,
    STATISTIC_CONSUMPTION_NT,
    STATISTIC_CONSUMPTION_VT,
    STATISTIC_COST_NT,
    STATISTIC_COST_TOTAL,
    STATISTIC_COST_VT,
    STATISTIC_PRODUCTION,
    STATISTIC_PRODUCTION_COST,
    mask_ean,
)
from .coordinator import CezDistribuceCoordinator

_LOGGER = logging.getLogger(__name__)


def _local_now() -> datetime:
    """Aktuální čas jako naivní datetime v ČASOVÉ ZÓNĚ NASTAVENÉ V HA.

    NIKDY nepoužívat holé `datetime.now()`/`date.today()` pro HDO výpočty
    (issue #26) - ty berou timezone systému, na kterém HA běží, což je u
    kontejnerových instalací (Docker) běžně UTC bez ohledu na to, že HA
    samo je správně nastavené na Europe/Prague. ČEZ vrací HDO intervaly
    ("casy") jako lokální wall-clock čas (CET/CEST) bez timezone info, a
    veškerá aritmetika níž (kombinování s `date`, přičítání minut) počítá
    s naivními datetime - `dt_util.now()` proto zbavujeme tzinfo, ať dál
    zůstane konzistentně naivní, jen se správnou lokální hodnotou.
    """
    return dt_util.now().replace(tzinfo=None)


def _local_iso(value: datetime | None) -> str | None:
    """Naivní lokální datetime -> ISO řetězec s timezone z HA (issue #50).

    HDO výpočty běží v naivních datetime (viz `_local_now()`), do atributů
    ale chceme jednoznačný čas s offsetem, např. `2026-11-17T22:35:00+01:00`.
    """
    if value is None:
        return None
    return value.replace(tzinfo=dt_util.get_default_time_zone()).isoformat()


def _local_today() -> date:
    """Dnešní datum v ČASOVÉ ZÓNĚ NASTAVENÉ V HA - viz `_local_now()`."""
    return _local_now().date()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Nastaví senzory z config entry."""
    coordinator: CezDistribuceCoordinator = getattr(entry, "runtime_data", None) or hass.data[DOMAIN][entry.entry_id]
    ean = entry.data[CONF_EAN]
    hdo_signal = entry.options.get(
        CONF_HDO_SIGNAL, entry.data.get(CONF_HDO_SIGNAL, "")
    )
    # Chybí u config entries založených před přidáním rozlišení OM typu -
    # bere se jako běžná spotřeba, aby se chování stávajících instalací
    # nezměnilo (viz const.py).
    om_type = entry.data.get(CONF_OM_TYPE) or OM_TYPE_CONSUMPTION
    is_production = om_type in OM_TYPES_PRODUCTION

    entities: list[SensorEntity] = [
        CezLastSuccessfulUpdateSensor(coordinator, entry, ean),
    ]
    if coordinator.enable_pnd:
        entities.append(
            CezConsumptionFreshnessSensor(coordinator, entry, ean, is_production)
        )

    if is_production:
        # Výroba/mikrozdroj (FVE) - dodávka aktivní energie DO sítě. HDO
        # spínání a cenové tarify se jí netýkají, žádný takový senzor tu
        # proto není (viz README a issue #24).
        #
        # Senzory "Stav elektroměru VT/NT" tu záměrně NEJSOU (issue #30):
        # historie odečtů vrací pro výrobní EAN registry ODBĚRU téhož
        # elektroměru (+E VT/NT) - přesně ty hodnoty, co má spotřební
        # config entry. Verze 2.0.7 je vytvářela (a z nich chybně sčítala
        # "Celkovou dodávku do sítě"), proto se tu po nich uklidí registr
        # entit, aby nezůstaly viset jako "nedostupné".
        _remove_stale_production_reading_entities(hass, ean)
        if coordinator.enable_pnd:
            entities.extend(
                [
                    CezTotalProductionSensor(coordinator, entry, ean),
                    CezMonthlyConsumptionSensor(
                        coordinator, entry, ean, is_production=True
                    ),
                    CezLastDayConsumptionSensor(
                        coordinator, entry, ean, is_production=True
                    ),
                ]
            )
            if coordinator.enable_costs:
                entities.append(
                    CezMonthlyCostSensor(
                        coordinator, entry, ean, is_production=True
                    )
                )
    else:
        signals_data = (coordinator.data or {}).get(DATA_SIGNALS)
        is_single_tariff = (
            not coordinator.enable_hdo
            or (
                not hdo_signal
                and isinstance(signals_data, dict)
                and not (signals_data.get("signals") or [])
            )
        )
        if coordinator.enable_readings:
            entities.extend(
                [
                    CezReadingSensor(coordinator, entry, ean, "VT"),
                    CezReadingSensor(coordinator, entry, ean, "NT"),
                    CezTotalConsumptionSensor(coordinator, entry, ean),
                ]
            )
        if coordinator.enable_hdo and not is_single_tariff:
            entities.extend(
                [
                    CezHdoStateSensor(coordinator, entry, ean, hdo_signal),
                    CezHdoScheduleSensor(coordinator, entry, ean, hdo_signal),
                    CezTariffBoundarySensor(coordinator, entry, ean, hdo_signal, HDO_STATE_VT, "start"),
                    CezTariffBoundarySensor(coordinator, entry, ean, hdo_signal, HDO_STATE_VT, "end"),
                    CezTariffBoundarySensor(coordinator, entry, ean, hdo_signal, HDO_STATE_NT, "start"),
                    CezTariffBoundarySensor(coordinator, entry, ean, hdo_signal, HDO_STATE_NT, "end"),
                    CezTariffCountdownSensor(coordinator, entry, ean, hdo_signal, HDO_STATE_VT),
                    CezTariffCountdownSensor(coordinator, entry, ean, hdo_signal, HDO_STATE_NT),
                ]
            )
        if coordinator.enable_pnd:
            entities.append(CezMonthlyConsumptionSensor(coordinator, entry, ean))
            if coordinator.enable_hdo and not is_single_tariff:
                entities.extend(
                    [
                        CezMonthlyConsumptionSensor(coordinator, entry, ean, HDO_STATE_VT),
                        CezMonthlyConsumptionSensor(coordinator, entry, ean, HDO_STATE_NT),
                    ]
                )
            if coordinator.enable_costs:
                entities.append(CezMonthlyCostSensor(coordinator, entry, ean))
                if coordinator.enable_hdo and not is_single_tariff:
                    entities.extend(
                        [
                            CezMonthlyCostSensor(coordinator, entry, ean, HDO_STATE_VT),
                            CezMonthlyCostSensor(coordinator, entry, ean, HDO_STATE_NT),
                        ]
                    )
            entities.append(CezLastDayConsumptionSensor(coordinator, entry, ean))
            if coordinator.enable_hdo and not is_single_tariff:
                entities.extend(
                    [
                        CezLastDayConsumptionSensor(coordinator, entry, ean, HDO_STATE_VT),
                        CezLastDayConsumptionSensor(coordinator, entry, ean, HDO_STATE_NT),
                    ]
                )
            if coordinator.enable_readings:
                entities.append(CezMeterEstimateSensor(coordinator, entry, ean))
                if coordinator.enable_hdo and not is_single_tariff:
                    entities.extend(
                        [
                            CezMeterEstimateTariffSensor(coordinator, entry, ean, HDO_STATE_VT),
                            CezMeterEstimateTariffSensor(coordinator, entry, ean, HDO_STATE_NT),
                        ]
                    )
        if coordinator.enable_costs:
            entities.append(CezCurrentPriceSensor(coordinator, entry, ean, hdo_signal))

    _remove_disabled_sensor_entities(
        hass,
        ean,
        {entity.unique_id for entity in entities if entity.unique_id},
        coordinator=coordinator,
        is_production=is_production,
    )
    async_add_entities(entities)


def _disabled_sensor_unique_ids(
    ean: str,
    coordinator: CezDistribuceCoordinator | None,
    is_production: bool,
) -> set[str]:
    """Vrátí unique_id senzorů, jejichž funkce uživatel explicitně vypnul.

    Nemazat HDO entity jen na základě dynamicky prázdné odpovědi `signals` z API
    (dočasný výpadek portálu nesmí zničit entity v registru).
    """
    if coordinator is None:
        return set()
    disabled: set[str] = set()
    if is_production:
        disabled.update(
            {
                f"{ean}_current_price",
                f"{ean}_hdo_state",
                f"{ean}_hdo_schedule",
                f"{ean}_vt_start",
                f"{ean}_vt_end",
                f"{ean}_nt_start",
                f"{ean}_nt_end",
                f"{ean}_vt_countdown",
                f"{ean}_nt_countdown",
                f"{ean}_reading_vt",
                f"{ean}_reading_nt",
                f"{ean}_total_consumption",
                f"{ean}_meter_estimate",
                f"{ean}_meter_estimate_vt",
                f"{ean}_meter_estimate_nt",
                f"{ean}_monthly_consumption",
                f"{ean}_monthly_consumption_vt",
                f"{ean}_monthly_consumption_nt",
                f"{ean}_monthly_cost",
                f"{ean}_monthly_cost_vt",
                f"{ean}_monthly_cost_nt",
                f"{ean}_last_day_consumption",
                f"{ean}_last_day_consumption_vt",
                f"{ean}_last_day_consumption_nt",
                f"{ean}_consumption_data_until",
            }
        )
        if not coordinator.enable_pnd:
            disabled.update(
                {
                    f"{ean}_total_production",
                    f"{ean}_monthly_production",
                    f"{ean}_last_day_production",
                    f"{ean}_monthly_production_cost",
                    f"{ean}_production_data_until",
                }
            )
        if not coordinator.enable_costs:
            disabled.add(f"{ean}_monthly_production_cost")
        return disabled

    disabled.update(
        {
            f"{ean}_total_production",
            f"{ean}_monthly_production",
            f"{ean}_last_day_production",
            f"{ean}_monthly_production_cost",
            f"{ean}_production_data_until",
        }
    )
    if not coordinator.enable_hdo:
        disabled.update(
            {
                f"{ean}_hdo_state",
                f"{ean}_hdo_schedule",
                f"{ean}_vt_start",
                f"{ean}_vt_end",
                f"{ean}_nt_start",
                f"{ean}_nt_end",
                f"{ean}_vt_countdown",
                f"{ean}_nt_countdown",
                f"{ean}_meter_estimate_vt",
                f"{ean}_meter_estimate_nt",
                f"{ean}_monthly_consumption_vt",
                f"{ean}_monthly_consumption_nt",
                f"{ean}_monthly_cost_vt",
                f"{ean}_monthly_cost_nt",
                f"{ean}_last_day_consumption_vt",
                f"{ean}_last_day_consumption_nt",
            }
        )
    if not coordinator.enable_readings:
        disabled.update(
            {
                f"{ean}_reading_vt",
                f"{ean}_reading_nt",
                f"{ean}_total_consumption",
                f"{ean}_meter_estimate",
                f"{ean}_meter_estimate_vt",
                f"{ean}_meter_estimate_nt",
            }
        )
    if not coordinator.enable_pnd:
        disabled.update(
            {
                f"{ean}_meter_estimate",
                f"{ean}_meter_estimate_vt",
                f"{ean}_meter_estimate_nt",
                f"{ean}_monthly_consumption",
                f"{ean}_monthly_consumption_vt",
                f"{ean}_monthly_consumption_nt",
                f"{ean}_monthly_cost",
                f"{ean}_monthly_cost_vt",
                f"{ean}_monthly_cost_nt",
                f"{ean}_last_day_consumption",
                f"{ean}_last_day_consumption_vt",
                f"{ean}_last_day_consumption_nt",
                f"{ean}_consumption_data_until",
            }
        )
    if not coordinator.enable_costs:
        disabled.update(
            {
                f"{ean}_current_price",
                f"{ean}_monthly_cost",
                f"{ean}_monthly_cost_vt",
                f"{ean}_monthly_cost_nt",
            }
        )
    return disabled


def _remove_disabled_sensor_entities(
    hass: HomeAssistant,
    ean: str,
    active_unique_ids: set[str],
    *,
    coordinator: CezDistribuceCoordinator | None = None,
    is_production: bool = False,
) -> None:
    """Odstraní z registru senzorů entity, jejichž funkce uživatel vypnul."""
    managed_unique_ids = (
        f"{ean}_current_price",
        f"{ean}_hdo_state",
        f"{ean}_hdo_schedule",
        f"{ean}_vt_start",
        f"{ean}_vt_end",
        f"{ean}_nt_start",
        f"{ean}_nt_end",
        f"{ean}_vt_countdown",
        f"{ean}_nt_countdown",
        f"{ean}_reading_vt",
        f"{ean}_reading_nt",
        f"{ean}_total_consumption",
        f"{ean}_meter_estimate",
        f"{ean}_meter_estimate_vt",
        f"{ean}_meter_estimate_nt",
        f"{ean}_monthly_consumption",
        f"{ean}_monthly_consumption_vt",
        f"{ean}_monthly_consumption_nt",
        f"{ean}_monthly_cost",
        f"{ean}_monthly_cost_vt",
        f"{ean}_monthly_cost_nt",
        f"{ean}_last_day_consumption",
        f"{ean}_last_day_consumption_vt",
        f"{ean}_last_day_consumption_nt",
        f"{ean}_total_production",
        f"{ean}_monthly_production",
        f"{ean}_last_day_production",
        f"{ean}_monthly_production_cost",
        f"{ean}_consumption_data_until",
        f"{ean}_production_data_until",
    )
    candidates = (
        _disabled_sensor_unique_ids(ean, coordinator, is_production)
        if coordinator is not None
        else set(managed_unique_ids)
    )
    registry = er.async_get(hass)
    for uid in managed_unique_ids:
        if uid in active_unique_ids or uid not in candidates:
            continue
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, uid)
        if entity_id:
            suffix = uid.removeprefix(f"{ean}_")
            _LOGGER.info(
                "Odstraňuji vypnutou entitu (%s) pro EAN %s z registru entit.",
                suffix,
                mask_ean(ean),
            )
            registry.async_remove(entity_id)


def _remove_stale_production_reading_entities(hass: HomeAssistant, ean: str) -> None:
    """Odstraní z registru entity odečtů VT/NT založené verzí 2.0.7 u
    výrobního/mikrozdrojového EAN (issue #30 - duplikovaly registry
    odběru ze spotřebního EAN). U čisté instalace 2.0.8+ nic nenajde."""
    registry = er.async_get(hass)
    for tariff in ("vt", "nt"):
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{ean}_reading_{tariff}")
        if entity_id:
            _LOGGER.info(
                "Odstraňuji entitu odečtu %s - odečty VT/NT u výrobního EAN %s jsou "
                "registry odběru, ne dodávky (issue #30).",
                tariff.upper(),
                mask_ean(ean),
            )
            registry.async_remove(entity_id)


class CezTimeAwareSensor(CoordinatorEntity[CezDistribuceCoordinator], SensorEntity):
    """Senzor závislý na aktuálním čase; přepočítá stav každou minutu."""

    async def async_added_to_hass(self) -> None:
        """Po přidání do HA spustí minutový přepočet stavu."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_time_interval(
                self.hass, self._handle_time_change, timedelta(minutes=1)
            )
        )

    @callback
    def _handle_time_change(self, _: datetime) -> None:
        """Zapíše nový stav na minutovém tiknutí."""
        self.async_write_ha_state()


_SUBDEVICE_METADATA: dict[str, tuple[str, str]] = {
    DEVICE_GROUP_HDO: ("HDO a tarify", "HDO a tarify"),
    DEVICE_GROUP_CONSUMPTION: ("Spotřeba", "Spotřeba (PND)"),
    DEVICE_GROUP_COSTS: ("Ceny a náklady", "Ceny a náklady"),
}


def build_device_info(
    entry: ConfigEntry, ean: str, group: str | None = None
) -> DeviceInfo:
    """Vrátí DeviceInfo pro hlavní elektroměr nebo logické podzařízení.

    Existující `unique_id` entit zůstávají beze změny, takže přechod na
    podzařízení nemění stávající `entity_id` ani automatizace.
    """
    if group and group in _SUBDEVICE_METADATA:
        suffix_name, model = _SUBDEVICE_METADATA[group]
        return DeviceInfo(
            identifiers={(DOMAIN, f"{ean}_{group}")},
            via_device=(DOMAIN, ean),
            name=f"{entry.title} – {suffix_name}",
            manufacturer="ČEZ",
            model=model,
        )
    return DeviceInfo(
        identifiers={(DOMAIN, ean)},
        name=entry.title,
        manufacturer="ČEZ",
        model="Elektroměr",
    )


_device_info = build_device_info


class CezCurrentPriceSensor(CezTimeAwareSensor):
    """Aktuální cena za kWh podle HDO stavu."""

    _attr_icon = "mdi:alpha-c-circle"
    _attr_has_entity_name = True
    if hasattr(SensorStateClass, "MEASUREMENT"):
        _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_unit_of_measurement(self) -> str:
        return f"{self.coordinator.currency}/kWh"

    def __init__(
        self,
        coordinator: CezDistribuceCoordinator,
        entry: ConfigEntry,
        ean: str,
        hdo_signal: str,
    ) -> None:
        super().__init__(coordinator)
        self._hdo_signal = hdo_signal
        # entry.options = ceny změněné přes „Konfigurovat“ (issue #44),
        # entry.data = ceny zadané při přidání odběrného místa.
        self._price_vt = float(
            entry.options.get(CONF_PRICE_VT, entry.data.get(CONF_PRICE_VT, DEFAULT_PRICE_VT))
        )
        self._price_nt = float(
            entry.options.get(CONF_PRICE_NT, entry.data.get(CONF_PRICE_NT, DEFAULT_PRICE_NT))
        )
        self._attr_unique_id = f"{ean}_current_price"
        self._attr_name = "Aktuální cena"
        self._attr_device_info = _device_info(entry, ean, DEVICE_GROUP_COSTS)

    def _is_single_tariff(self) -> bool:
        if not self.coordinator.enable_hdo:
            return True
        if self._hdo_signal:
            return False
        signals_data = (self.coordinator.data or {}).get(DATA_SIGNALS)
        return isinstance(signals_data, dict) and not (signals_data.get("signals") or [])

    def _active_prices(self) -> tuple[float, float]:
        if self.coordinator.price_schedule:
            p_vt, p_nt, _ = self.coordinator.effective_prices_for(_local_today())
            return p_vt, p_nt
        return self._price_vt, self._price_nt

    @property
    def native_value(self) -> float | None:
        if self.coordinator.currency_mismatch is not None:
            return None
        price_vt, price_nt = self._active_prices()
        if self._is_single_tariff():
            return price_vt
        windows = _get_nt_windows_around_now(self.coordinator.data, self._hdo_signal)
        if windows is None:
            return None

        hdo_state = _current_hdo_state_from_windows(windows)
        if hdo_state == HDO_STATE_NT:
            return price_nt
        return price_vt

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        hdo_state: str | None
        if self._is_single_tariff():
            hdo_state = HDO_STATE_VT
        else:
            windows = _get_nt_windows_around_now(self.coordinator.data, self._hdo_signal)
            hdo_state = (
                _current_hdo_state_from_windows(windows)
                if windows is not None
                else None
            )

        if self.coordinator.currency_mismatch is not None:
            return {
                "stav_hdo": hdo_state,
                "cena_vt": None,
                "cena_nt": None,
                "neshoda_meny": self.coordinator.currency_mismatch,
            }

        price_vt, price_nt = self._active_prices()
        return {
            "stav_hdo": hdo_state,
            "cena_vt": price_vt,
            "cena_nt": price_nt,
        }


class CezHdoStateSensor(CezTimeAwareSensor):
    """Aktuální stav HDO – VT nebo NT dle časového plánu spínání."""

    _attr_icon = "mdi:transmission-tower"
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: CezDistribuceCoordinator,
        entry: ConfigEntry,
        ean: str,
        hdo_signal: str,
    ) -> None:
        super().__init__(coordinator)
        self._ean = ean
        self._hdo_signal = hdo_signal
        self._attr_unique_id = f"{ean}_hdo_state"
        self._attr_name = "Stav HDO"
        self._attr_device_info = _device_info(entry, ean, DEVICE_GROUP_HDO)

    @property
    def native_value(self) -> str | None:
        """Vrátí VT nebo NT podle toho, jestli aktuální čas leží v NT intervalu, jinak None."""
        windows = _get_nt_windows_around_now(self.coordinator.data, self._hdo_signal)
        if windows is None:
            return None
        return _current_hdo_state_from_windows(windows)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        now = _local_now()
        intervals = _get_todays_intervals(self.coordinator.data, self._hdo_signal) or []
        windows = _get_nt_windows_around_now(self.coordinator.data, self._hdo_signal)
        current_state = (
            _current_hdo_state_from_windows(windows)
            if windows is not None
            else _state_for_minute(intervals, now.hour * 60 + now.minute)
        )

        current_window = _resolve_current_tariff_window(
            windows, intervals, current_state, now
        )
        next_window = _resolve_next_tariff_window(
            windows, intervals, HDO_STATE_NT, now
        )
        return {
            "hdo_signal": self._hdo_signal,
            "nt_intervals_dnes": _format_nt_intervals(intervals),
            "od": _local_iso(current_window[0]) if current_window else None,
            "do": _local_iso(current_window[1]) if current_window else None,
            "dalsi_sepnuti": _local_iso(next_window[0]) if next_window else None,
        }


class CezHdoScheduleSensor(CezTimeAwareSensor):
    """Přehled NT intervalů HDO pro dnešní den."""

    _attr_icon = "mdi:clock-time-eight-outline"
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: CezDistribuceCoordinator,
        entry: ConfigEntry,
        ean: str,
        hdo_signal: str,
    ) -> None:
        super().__init__(coordinator)
        self._ean = ean
        self._hdo_signal = hdo_signal
        self._attr_unique_id = f"{ean}_hdo_schedule"
        self._attr_name = "Spínání HDO dnes"
        self._attr_device_info = _device_info(entry, ean, DEVICE_GROUP_HDO)

    async def async_added_to_hass(self) -> None:
        """Dnešní plán HDO se mění jen při přechodu půlnoci, ne každou minutu."""
        if callable(async_track_time_change):
            await CoordinatorEntity.async_added_to_hass(self)
            self.async_on_remove(
                async_track_time_change(
                    self.hass,
                    self._handle_time_change,
                    hour=0,
                    minute=0,
                    second=1,
                )
            )
            return
        await super().async_added_to_hass()

    @property
    def native_value(self) -> int | None:
        """Počet NT intervalů dnes."""
        intervals = _get_todays_intervals(self.coordinator.data, self._hdo_signal)
        return len(intervals) if intervals is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Detailní rozpis NT intervalů jako atributy."""
        intervals = _get_todays_intervals(self.coordinator.data, self._hdo_signal) or []
        normalized_intervals = _normalize_nt_intervals(intervals)
        formatted_intervals = _format_nt_intervals(intervals)
        return {
            "hdo_signal": self._hdo_signal,
            "datum": _local_today().strftime("%d.%m.%Y"),
            "pocet_intervalu": len(formatted_intervals),
            "intervaly": formatted_intervals,
            "nt_celkem_minut": sum(end - start for start, end in normalized_intervals),
        }


class CezTariffBoundarySensor(CezTimeAwareSensor):
    """Čas začátku / konce aktuálního nebo nejbližšího VT/NT období."""

    _attr_icon = "mdi:clock-outline"
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: CezDistribuceCoordinator,
        entry: ConfigEntry,
        ean: str,
        hdo_signal: str,
        tariff: str,
        boundary: str,
    ) -> None:
        super().__init__(coordinator)
        self._hdo_signal = hdo_signal
        self._tariff = tariff
        self._boundary = boundary

        tariff_name = "Vysoký tarif" if tariff == HDO_STATE_VT else "Nízký tarif"
        suffix = "start" if boundary == "start" else "end"
        boundary_name = "start" if boundary == "start" else "konec"

        self._attr_unique_id = f"{ean}_{tariff.lower()}_{suffix}"
        self._attr_name = f"{tariff_name} {boundary_name}"
        self._attr_device_info = _device_info(entry, ean, DEVICE_GROUP_HDO)

    @property
    def native_value(self) -> str | None:
        intervals = _get_todays_intervals(self.coordinator.data, self._hdo_signal)
        windows = _get_nt_windows_around_now(self.coordinator.data, self._hdo_signal)
        if intervals is None and windows is None:
            return None
        now = _local_now()
        active_window = _resolve_current_tariff_window(
            windows, intervals or [], self._tariff, now
        )
        if active_window is None:
            active_window = _resolve_next_tariff_window(
                windows, intervals or [], self._tariff, now
            )
        if active_window is not None:
            target = active_window[0] if self._boundary == "start" else active_window[1]
            return target.strftime("%H:%M")
        if intervals is None:
            return None
        window = _tariff_window(intervals, self._tariff)
        if window is None:
            return None
        minute = window[0] if self._boundary == "start" else window[1]
        return _minute_to_hhmm(minute)


class CezTariffCountdownSensor(CezTimeAwareSensor):
    """Minutový odpočet do konce VT/NT období."""

    if hasattr(SensorDeviceClass, "DURATION"):
        _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_icon = "mdi:timer-outline"
    _attr_has_entity_name = True
    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        coordinator: CezDistribuceCoordinator,
        entry: ConfigEntry,
        ean: str,
        hdo_signal: str,
        tariff: str,
    ) -> None:
        super().__init__(coordinator)
        self._hdo_signal = hdo_signal
        self._tariff = tariff
        label = "Vysoký tarif" if tariff == HDO_STATE_VT else "Nízký tarif"

        self._attr_unique_id = f"{ean}_{tariff.lower()}_countdown"
        self._attr_name = f"Odpočet do konce {label.lower()}"
        self._attr_device_info = _device_info(entry, ean, DEVICE_GROUP_HDO)

    @property
    def native_value(self) -> int | None:
        intervals = _get_todays_intervals(self.coordinator.data, self._hdo_signal)
        windows = _get_nt_windows_around_now(self.coordinator.data, self._hdo_signal)
        if intervals is None and windows is None:
            return None
        now = _local_now().replace(second=0, microsecond=0)
        active_window = _resolve_current_tariff_window(
            windows, intervals or [], self._tariff, now
        )
        if active_window is None:
            active_window = _resolve_next_tariff_window(
                windows, intervals or [], self._tariff, now
            )
        if active_window is not None:
            remaining = int((active_window[1] - now).total_seconds() // 60)
            if remaining >= 0:
                return remaining
        if intervals is None:
            return None
        return _minutes_until_tariff_end(intervals, self._tariff)


class CezReadingSensor(CoordinatorEntity[CezDistribuceCoordinator], SensorEntity):
    """Poslední naměřená hodnota elektroměru (VT nebo NT)."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_icon = "mdi:lightning-bolt"
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: CezDistribuceCoordinator,
        entry: ConfigEntry,
        ean: str,
        tariff: str,
    ) -> None:
        super().__init__(coordinator)
        self._ean = ean
        self._tariff = tariff
        self._attr_unique_id = f"{ean}_reading_{tariff.lower()}"
        self._attr_name = f"Stav elektroměru {tariff}"
        self._attr_device_info = _device_info(entry, ean)

    @property
    def native_value(self) -> float | None:
        """Poslední hodnota odečtu v kWh."""
        latest = _latest_reading(self.coordinator.data)
        if latest is None:
            return None
        key = "stavVt" if self._tariff == "VT" else "stavNt"
        return _reading_value(latest, key)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        readings = self.coordinator.data.get(DATA_READINGS) if self.coordinator.data else []
        if not readings or not isinstance(readings, list):
            return {}
        latest = readings[0]
        if not isinstance(latest, dict):
            return {}
        return {
            "datum_odectu": (latest.get("datumOdectu") or "").split("T")[0],
            "cas_odectu": latest.get("casOdectu"),
            "duvod_odectu": latest.get("duvodOdectuText"),
            "provedl": latest.get("istablartText"),
            "status": latest.get("statusText"),
            "jednotka": latest.get("vtUnitRead" if self._tariff == "VT" else "ntUnitRead"),
        }


class CezTotalConsumptionSensor(CoordinatorEntity[CezDistribuceCoordinator], SensorEntity):
    """Celková spotřeba (odběr) aktivní energie – součet VT a NT z posledního odečtu."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_icon = "mdi:transmission-tower-export"
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: CezDistribuceCoordinator,
        entry: ConfigEntry,
        ean: str,
    ) -> None:
        super().__init__(coordinator)
        self._ean = ean
        self._attr_unique_id = f"{ean}_total_consumption"
        self._attr_name = "Celková spotřeba"
        self._attr_device_info = _device_info(entry, ean)

    @property
    def native_value(self) -> float | None:
        """Součet posledních odečtů VT a NT v kWh."""
        latest = _latest_reading(self.coordinator.data)
        if latest is None:
            return None

        vt = _reading_value(latest, "stavVt")
        nt = _reading_value(latest, "stavNt")
        if vt is None and nt is None:
            return None
        return (vt or 0.0) + (nt or 0.0)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        latest = _latest_reading(self.coordinator.data)
        if latest is None:
            return {}
        return {
            "spotreba_vt": _reading_value(latest, "stavVt"),
            "spotreba_nt": _reading_value(latest, "stavNt"),
            "datum_odectu": (latest.get("datumOdectu") or "").split("T")[0],
            "cas_odectu": latest.get("casOdectu"),
        }


class CezMeterEstimateSensor(CoordinatorEntity[CezDistribuceCoordinator], SensorEntity):
    """Odhad aktuálního stavu elektroměru (VT+NT) - issue #40.

    "Stav elektroměru VT/NT" a "Celková spotřeba" ukazují poslední odečet
    z portálu, který se u většiny odběrných míst mění jen jednou měsíčně.
    Tahle entita k němu přičítá hodinovou spotřebu z pnd/data od
    okamžiku odečtu (výpočet v coordinator._async_update_meter_estimate),
    takže se posouvá jednou denně - ČEZ hodinová data zveřejňuje zpětně
    obvykle kolem 1:00 za celý předchozí den.

    state_class TOTAL (ne TOTAL_INCREASING): při novém odečtu se základ
    přepne na skutečný stav a odhad se může nepatrně snížit - u
    TOTAL_INCREASING by to HA vyložil jako výměnu elektroměru. Pro
    Energy dashboard je i tak lepší statistika cez_distribuce:<ean>_consumption."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 1
    _attr_icon = "mdi:counter"
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: CezDistribuceCoordinator,
        entry: ConfigEntry,
        ean: str,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{ean}_meter_estimate"
        self._attr_name = "Odhadovaný stav elektroměru"
        self._attr_device_info = _device_info(entry, ean)

    @property
    def native_value(self) -> float | None:
        estimate = self.coordinator.meter_estimate
        if not estimate:
            return None
        return round(estimate["value"], 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        estimate = self.coordinator.meter_estimate
        if not estimate:
            return {}
        return {
            "posledni_odecet_kwh": round(estimate["base_kwh"], 3),
            "posledni_odecet_k": dt_util.as_local(estimate["base_time"]).isoformat(),
            "spotreba_od_odectu_kwh": round(estimate["increment_kwh"], 3),
            "hodinova_data_do": dt_util.as_local(estimate["data_until"]).isoformat(),
            "statistic_id": self.coordinator.statistic_id,
            "chybejici_hodiny": estimate.get("missing_hours", 0),
            "nulove_hodiny": estimate.get("zero_hours", 0),
            "poznamka": "Součet VT+NT; odhad po tarifech viz Odhadovaný stav elektroměru VT/NT.",
        }


class CezMeterEstimateTariffSensor(CoordinatorEntity[CezDistribuceCoordinator], SensorEntity):
    """Odhad aktuálního stavu registru VT nebo NT (issue #49).

    Rozšiřuje CezMeterEstimateSensor: přírůstek spotřeby od posledního
    odečtu se rozdělí na VT/NT podle plánu spínání HDO (hodina po hodině,
    viz hdo_split.py). Jde o ODHAD - hodinová data tarif nerozlišují,
    uvnitř hodiny se počítá s rovnoměrnou spotřebou a relé může spínat
    o pár minut jinak než plán. Při novém odečtu se oba registry srovnají
    na skutečný stav, proto state_class TOTAL (viz CezMeterEstimateSensor).
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 1
    _attr_icon = "mdi:counter"
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: CezDistribuceCoordinator,
        entry: ConfigEntry,
        ean: str,
        tariff: str,
    ) -> None:
        super().__init__(coordinator)
        self._tariff = tariff
        self._key = "vt" if tariff == HDO_STATE_VT else "nt"
        self._attr_unique_id = f"{ean}_meter_estimate_{self._key}"
        self._attr_name = f"Odhadovaný stav elektroměru {tariff}"
        self._attr_device_info = _device_info(entry, ean)

    def _tariffs(self) -> dict[str, Any] | None:
        estimate = self.coordinator.meter_estimate
        return estimate.get("tariffs") if estimate else None

    @property
    def available(self) -> bool:
        return super().available and self._tariffs() is not None

    @property
    def native_value(self) -> float | None:
        tariffs = self._tariffs()
        if not tariffs:
            return None
        return round(tariffs[f"base_{self._key}"] + tariffs[f"increment_{self._key}"], 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        estimate = self.coordinator.meter_estimate
        tariffs = self._tariffs()
        if not estimate or not tariffs:
            return {}
        attrs: dict[str, Any] = {
            "posledni_odecet_kwh": round(tariffs[f"base_{self._key}"], 3),
            "posledni_odecet_k": dt_util.as_local(estimate["base_time"]).isoformat(),
            "spotreba_od_odectu_kwh": round(tariffs[f"increment_{self._key}"], 3),
            "hodinova_data_do": dt_util.as_local(estimate["data_until"]).isoformat(),
            "statistic_id": self.coordinator.statistic_id_for(
                STATISTIC_CONSUMPTION_VT if self._key == "vt" else STATISTIC_CONSUMPTION_NT
            ),
            "dny_s_planem_hdo_z_portalu": tariffs["days_known"],
            "dny_s_planem_podle_dne_v_tydnu": tariffs["days_weekday"],
            "dny_s_nejblizsim_planem": tariffs["days_nearest"],
            "chybejici_hodiny": estimate.get("missing_hours", 0),
            "poznamka": "Odhad podle plánu spínání HDO (15min profil rozdělený podle HDO).",
        }
        last_day = tariffs.get("last_day")
        if last_day:
            attrs["posledni_den"] = last_day["date"].isoformat()
            attrs["posledni_den_spotreba_kwh"] = round(last_day[self._key], 3)
        return attrs


class CezMonthlyConsumptionSensor(CoordinatorEntity[CezDistribuceCoordinator], SensorEntity):
    """Měsíční spotřeba elektřiny (celkem, VT nebo NT) za aktuální kalendářní měsíc.

    Sčítá hodinové přírůstky dlouhodobých statistik (`consumption`,
    `consumption_vt`, `consumption_nt`) od 1. dne aktuálního měsíce v lokální
    časové zóně HA. Resetuje se každý 1. den v měsíci (state_class TOTAL +
    last_reset). V atributech zobrazuje i náklady a souhrn minulého měsíce.
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:calendar-month"
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: CezDistribuceCoordinator,
        entry: ConfigEntry,
        ean: str,
        tariff: str | None = None,
        *,
        is_production: bool = False,
    ) -> None:
        super().__init__(coordinator)
        self._tariff = tariff
        self._is_production = is_production
        if is_production:
            self._value_key = "total_kwh"
            self._cost_key = "cost_total"
            self._prev_value_key = "prev_total_kwh"
            self._prev_cost_key = "prev_cost_total"
            self._stat_suffix = STATISTIC_PRODUCTION
            self._attr_unique_id = f"{ean}_monthly_production"
            self._attr_name = "Měsíční dodávka do sítě"
            self._attr_icon = "mdi:transmission-tower-import"
            self._attr_device_info = _device_info(entry, ean)
            return
        if tariff == HDO_STATE_VT:
            self._value_key = "vt_kwh"
            self._cost_key = "cost_vt"
            self._prev_value_key = "prev_vt_kwh"
            self._prev_cost_key = "prev_cost_vt"
            self._stat_suffix = STATISTIC_CONSUMPTION_VT
            self._attr_unique_id = f"{ean}_monthly_consumption_vt"
            self._attr_name = "Měsíční VT spotřeba"
        elif tariff == HDO_STATE_NT:
            self._value_key = "nt_kwh"
            self._cost_key = "cost_nt"
            self._prev_value_key = "prev_nt_kwh"
            self._prev_cost_key = "prev_cost_nt"
            self._stat_suffix = STATISTIC_CONSUMPTION_NT
            self._attr_unique_id = f"{ean}_monthly_consumption_nt"
            self._attr_name = "Měsíční NT spotřeba"
        else:
            self._value_key = "total_kwh"
            self._cost_key = "cost_total"
            self._prev_value_key = "prev_total_kwh"
            self._prev_cost_key = "prev_cost_total"
            self._stat_suffix = STATISTIC_CONSUMPTION
            self._attr_unique_id = f"{ean}_monthly_consumption"
            self._attr_name = "Celková měsíční spotřeba"
        self._attr_device_info = _device_info(entry, ean, DEVICE_GROUP_CONSUMPTION)

    @property
    def last_reset(self) -> datetime | None:
        """Začátek aktuálního kalendářního měsíce v časové zóně HA."""
        monthly = self.coordinator.monthly_consumption
        if not monthly:
            return None
        return monthly.get("month_start")

    @property
    def native_value(self) -> float | None:
        """Spotřeba za aktuální kalendářní měsíc v kWh."""
        monthly = self.coordinator.monthly_consumption
        if not monthly:
            return None
        val = monthly.get(self._value_key)
        return round(val, 3) if val is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        monthly = self.coordinator.monthly_consumption
        if not monthly:
            return {}
        attrs: dict[str, Any] = {
            "mesic": monthly["month"],
            "od": monthly["month_start"].isoformat(),
            "hodinova_data_do": dt_util.as_local(monthly["data_until"]).isoformat(),
            "pocet_hodin": monthly["hours"],
            "statistic_id": self.coordinator.statistic_id_for(self._stat_suffix),
        }
        if monthly.get("expected_hours") is not None:
            attrs["ocekavany_pocet_hodin"] = monthly["expected_hours"]
            attrs["kompletni"] = bool(monthly.get("complete"))
        if not self._is_production and self._tariff is None:
            if monthly.get("vt_kwh") is not None:
                attrs["vt_kwh"] = monthly["vt_kwh"]
            if monthly.get("nt_kwh") is not None:
                attrs["nt_kwh"] = monthly["nt_kwh"]
        if monthly.get(self._cost_key) is not None:
            cost_attr = "kompenzace_mesic" if self._is_production else "naklady_mesic"
            attrs[cost_attr] = monthly[self._cost_key]
            attrs["mena"] = monthly["currency"]
        attrs["minuly_mesic"] = monthly["prev_month"]
        if monthly.get(self._prev_value_key) is not None:
            attrs["minuly_mesic_kwh"] = monthly[self._prev_value_key]
        if monthly.get(self._prev_cost_key) is not None:
            prev_cost_attr = (
                "minuly_mesic_kompenzace" if self._is_production else "minuly_mesic_naklady"
            )
            attrs[prev_cost_attr] = monthly[self._prev_cost_key]
        if monthly.get("prev_expected_hours") is not None:
            attrs["minuly_mesic_kompletni"] = bool(monthly.get("prev_complete"))
        return attrs


class CezMonthlyCostSensor(CoordinatorEntity[CezDistribuceCoordinator], SensorEntity):
    """Měsíční náklady na elektřinu (celkem, VT nebo NT) za aktuální kalendářní měsíc.

    Vychází z dlouhodobých nákladových statistik (`cost_total`, `cost_vt`, `cost_nt`)
    spočítaných z 15min profilu spotřeby a nastavených cen VT/NT.
    """

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:cash-multiple"
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: CezDistribuceCoordinator,
        entry: ConfigEntry,
        ean: str,
        tariff: str | None = None,
        *,
        is_production: bool = False,
    ) -> None:
        super().__init__(coordinator)
        self._tariff = tariff
        self._is_production = is_production
        if is_production:
            self._cost_key = "cost_total"
            self._energy_key = "total_kwh"
            self._prev_cost_key = "prev_cost_total"
            self._stat_suffix = STATISTIC_PRODUCTION_COST
            self._attr_unique_id = f"{ean}_monthly_production_cost"
            self._attr_name = "Měsíční kompenzace za dodávku"
            self._attr_icon = "mdi:cash-plus"
            self._attr_device_info = _device_info(entry, ean)
            return
        if tariff == HDO_STATE_VT:
            self._cost_key = "cost_vt"
            self._energy_key = "vt_kwh"
            self._prev_cost_key = "prev_cost_vt"
            self._stat_suffix = STATISTIC_COST_VT
            self._attr_unique_id = f"{ean}_monthly_cost_vt"
            self._attr_name = "Měsíční náklady VT"
        elif tariff == HDO_STATE_NT:
            self._cost_key = "cost_nt"
            self._energy_key = "nt_kwh"
            self._prev_cost_key = "prev_cost_nt"
            self._stat_suffix = STATISTIC_COST_NT
            self._attr_unique_id = f"{ean}_monthly_cost_nt"
            self._attr_name = "Měsíční náklady NT"
        else:
            self._cost_key = "cost_total"
            self._energy_key = "total_kwh"
            self._prev_cost_key = "prev_cost_total"
            self._stat_suffix = STATISTIC_COST_TOTAL
            self._attr_unique_id = f"{ean}_monthly_cost"
            self._attr_name = "Celkové měsíční náklady"
        self._attr_device_info = _device_info(entry, ean, DEVICE_GROUP_COSTS)

    @property
    def native_unit_of_measurement(self) -> str:
        monthly = self.coordinator.monthly_consumption
        if monthly and monthly.get("currency"):
            return str(monthly["currency"])
        return self.coordinator.currency

    @property
    def last_reset(self) -> datetime | None:
        monthly = self.coordinator.monthly_consumption
        if not monthly:
            return None
        return monthly.get("month_start")

    @property
    def native_value(self) -> float | None:
        monthly = self.coordinator.monthly_consumption
        if not monthly:
            return None
        val = monthly.get(self._cost_key)
        return round(val, 2) if val is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        monthly = self.coordinator.monthly_consumption
        if not monthly:
            return {}
        attrs: dict[str, Any] = {
            "mesic": monthly["month"],
            "od": monthly["month_start"].isoformat(),
            "hodinova_data_do": dt_util.as_local(monthly["data_until"]).isoformat(),
            "pocet_hodin": monthly["hours"],
            "statistic_id": self.coordinator.statistic_id_for(self._stat_suffix),
        }
        if monthly.get("expected_hours") is not None:
            attrs["ocekavany_pocet_hodin"] = monthly["expected_hours"]
            attrs["kompletni"] = bool(monthly.get("complete"))
        if monthly.get(self._energy_key) is not None:
            energy_attr = "dodavka_kwh" if self._is_production else "spotreba_kwh"
            attrs[energy_attr] = monthly[self._energy_key]
        if not self._is_production and self._tariff is None:
            if monthly.get("cost_vt") is not None:
                attrs["naklady_vt"] = monthly["cost_vt"]
            if monthly.get("cost_nt") is not None:
                attrs["naklady_nt"] = monthly["cost_nt"]
        attrs["minuly_mesic"] = monthly["prev_month"]
        if monthly.get(self._prev_cost_key) is not None:
            prev_cost_attr = (
                "minuly_mesic_kompenzace" if self._is_production else "minuly_mesic_naklady"
            )
            attrs[prev_cost_attr] = monthly[self._prev_cost_key]
        if monthly.get("prev_expected_hours") is not None:
            attrs["minuly_mesic_kompletni"] = bool(monthly.get("prev_complete"))
        return attrs


class CezLastDayConsumptionSensor(CoordinatorEntity[CezDistribuceCoordinator], SensorEntity):
    """Spotřeba elektřiny (celkem, VT nebo NT) za poslední uzavřený kalendářní den.

    ČEZ hodinová data zveřejňuje zpětně kolem 1:00 v noci za předchozí den;
    entita proto ukazuje vždy poslední kompletně dostupný den (typicky včerejšek).
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:calendar-today"
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: CezDistribuceCoordinator,
        entry: ConfigEntry,
        ean: str,
        tariff: str | None = None,
        *,
        is_production: bool = False,
    ) -> None:
        super().__init__(coordinator)
        self._tariff = tariff
        self._is_production = is_production
        if is_production:
            self._value_key = "total_kwh"
            self._cost_key = "cost_total"
            self._stat_suffix = STATISTIC_PRODUCTION
            self._attr_unique_id = f"{ean}_last_day_production"
            self._attr_name = "Poslední den dodávka do sítě"
            self._attr_device_info = _device_info(entry, ean)
            return
        if tariff == HDO_STATE_VT:
            self._value_key = "vt_kwh"
            self._cost_key = "cost_vt"
            self._stat_suffix = STATISTIC_CONSUMPTION_VT
            self._attr_unique_id = f"{ean}_last_day_consumption_vt"
            self._attr_name = "Poslední den VT spotřeba"
        elif tariff == HDO_STATE_NT:
            self._value_key = "nt_kwh"
            self._cost_key = "cost_nt"
            self._stat_suffix = STATISTIC_CONSUMPTION_NT
            self._attr_unique_id = f"{ean}_last_day_consumption_nt"
            self._attr_name = "Poslední den NT spotřeba"
        else:
            self._value_key = "total_kwh"
            self._cost_key = "cost_total"
            self._stat_suffix = STATISTIC_CONSUMPTION
            self._attr_unique_id = f"{ean}_last_day_consumption"
            self._attr_name = "Poslední den spotřeba"
        self._attr_device_info = _device_info(entry, ean, DEVICE_GROUP_CONSUMPTION)

    @property
    def last_reset(self) -> datetime | None:
        last_day = self.coordinator.last_day_consumption
        if not last_day:
            return None
        return last_day.get("day_start")

    @property
    def native_value(self) -> float | None:
        last_day = self.coordinator.last_day_consumption
        if not last_day:
            return None
        val = last_day.get(self._value_key)
        return round(val, 3) if val is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        last_day = self.coordinator.last_day_consumption
        if not last_day:
            return {}
        attrs: dict[str, Any] = {
            "datum": last_day["date"],
            "od": last_day["day_start"].isoformat(),
            "hodinova_data_do": dt_util.as_local(last_day["data_until"]).isoformat(),
            "pocet_hodin": last_day["hours"],
            "statistic_id": self.coordinator.statistic_id_for(self._stat_suffix),
        }
        if last_day.get("expected_hours") is not None:
            attrs["ocekavany_pocet_hodin"] = last_day["expected_hours"]
            attrs["kompletni"] = bool(last_day.get("complete"))
        if not self._is_production and self._tariff is None:
            if last_day.get("vt_kwh") is not None:
                attrs["vt_kwh"] = last_day["vt_kwh"]
            if last_day.get("nt_kwh") is not None:
                attrs["nt_kwh"] = last_day["nt_kwh"]
        if last_day.get(self._cost_key) is not None:
            cost_attr = "kompenzace" if self._is_production else "naklady"
            attrs[cost_attr] = last_day[self._cost_key]
            attrs["mena"] = last_day["currency"]
        return attrs


class CezTotalProductionSensor(CoordinatorEntity[CezDistribuceCoordinator], SensorEntity):
    """Celková dodávka (přetok) aktivní energie do sítě - odběrné místo
    typu výroba/mikrozdroj (FVE apod.).

    Zdrojem je součet hodinové dodávky z pnd/data (assemblyCode 06 -
    stejná data, která jdou do dlouhodobé statistiky
    "cez_distribuce:<ean>_production"), NE historie odečtů. Ta totiž pro výrobní
    EAN vrací registry ODBĚRU téhož elektroměru (+E VT/NT) - verze
    2.0.7 je sčítala a "dodávka" tak byla do kWh shodná se spotřebou
    (issue #30, potvrzeno třemi nezávislými účty). Registr dodávky (-E)
    portál v odečtech nemá vůbec.

    Hodnota je tedy součet od nejstarší dohledané hodiny (integrace při
    prvním spuštění zkouší až MAX_BACKFILL_YEARS let zpátky), ne stav
    registru elektroměru od jeho instalace - odkdy platí, říká atribut
    'od'. Pro Energy dashboard je vhodnější přímo statistika
    "cez_distribuce:<ean>_production" (viz README)."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:transmission-tower-import"
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: CezDistribuceCoordinator,
        entry: ConfigEntry,
        ean: str,
    ) -> None:
        super().__init__(coordinator)
        self._ean = ean
        self._attr_unique_id = f"{ean}_total_production"
        self._attr_name = "Celková dodávka do sítě"
        self._attr_device_info = _device_info(entry, ean)

    @property
    def native_value(self) -> float | None:
        """Kumulativní součet hodinové dodávky (kWh) naimportované do statistik."""
        total = self.coordinator.pnd_total_kwh
        if total is None:
            return None
        return round(total, 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        first = self.coordinator.pnd_first_timestamp
        last = self.coordinator.last_pnd_timestamp
        return {
            "od": first.isoformat() if first else None,
            "do": last.isoformat() if last else None,
            "zdroj": "pnd/data (hodinová dodávka, assemblyCode 06) - součet od 'od'",
            "statistic_id": self.coordinator.statistic_id,
        }


class CezLastSuccessfulUpdateSensor(CoordinatorEntity[CezDistribuceCoordinator], SensorEntity):
    """Čas posledního úspěšného stažení všech dat z ČEZ.

    Při selhání obnovy (např. auth chyba) koordinátor ponechá poslední známá
    data a entity díky lokálně dopočítávanému odpočtu vypadají dál "živě" –
    obyčejný hlídač dostupnosti nebo stáří entity to nepozná. Tento senzor
    slouží jako spolehlivý indikátor, kdy se data skutečně naposledy podařilo
    stáhnout (viz issue #21).
    """

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:cloud-check-outline"
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: CezDistribuceCoordinator,
        entry: ConfigEntry,
        ean: str,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{ean}_last_successful_update"
        self._attr_name = "Poslední úspěšná aktualizace"
        self._attr_device_info = _device_info(entry, ean)

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.last_successful_update


class CezConsumptionFreshnessSensor(CoordinatorEntity[CezDistribuceCoordinator], SensorEntity):
    """Do kdy máme uložená hodinová data spotřeby (diagnostická entita).

    Ukazuje konec poslední hodiny, kterou se podařilo naimportovat do
    dlouhodobých statistik (statistic_id cez_distribuce:<ean>_consumption). Pokud
    tahle hodnota přestane růst (zůstane trčet v minulosti), znamená to,
    že import hodinové spotřeby z nějakého důvodu selhává - podívej se
    do logu na hlášky z custom_components.cez_distribuce.coordinator. U odběratelů
    bez chytrého elektroměru (nebo bez dohledaného 'partner'/'anlage')
    zůstane trvale "Neznámý" - to je očekávané, ostatní senzory fungují
    normálně dál.
    """

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:clock-check-outline"
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: CezDistribuceCoordinator,
        entry: ConfigEntry,
        ean: str,
        is_production: bool = False,
    ) -> None:
        super().__init__(coordinator)
        # DŮLEŽITÉ: unique_id u existujících (spotřebových) instalací se
        # nesmí měnit, jinak HA založí novou entitu a ztratí historii -
        # jiné unique_id proto dostávají jen NOVĚ vytvářené produkční
        # config entries (viz issue #24).
        suffix = "production_data_until" if is_production else "consumption_data_until"
        self._attr_unique_id = f"{ean}_{suffix}"
        self._attr_name = "Hodinová data dodávky k" if is_production else "Hodinová data spotřeby k"
        self._attr_device_info = _device_info(entry, ean)

    @property
    def native_value(self) -> datetime | None:
        """Konec poslední naimportované hodiny (UTC)."""
        return self.coordinator.last_pnd_timestamp

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Diagnostika pnd/status (issue #30) - jaké assemblyCode kódy ČEZ
        pro tohoto partnera/EAN nabízí, ať je to vidět i bez čtení logu
        (Nastavení → Zařízení a služby → ČEZ → zařízení → tahle entita →
        Atributy)."""
        attrs: dict[str, Any] = {
            "statistiky": self.coordinator.statistic_ids,
        }
        if self.coordinator.pnd_data_source:
            attrs["pnd_zdroj_dat"] = self.coordinator.pnd_data_source
        info = self.coordinator.pnd_status_info
        if not info:
            return attrs
        attrs.update(
            {
                "pnd_status_assembly_code_pouzity": info.get("assembly_code_used"),
                "pnd_status_kody_nalezene": info.get("codes_found"),
                "pnd_status_pouzity_kod_nabizen": info.get("assembly_code_offered"),
                "pnd_status_chyba": info.get("error"),
                "pnd_denni_registry_17_nabizeny": info.get("daily_registers_offered"),
                "pnd_typ_mereni": info.get("measurement_types"),
            }
        )
        return attrs


def _latest_reading(data: dict | None) -> dict | None:
    """Vrátí poslední záznam odečtu, pokud existuje a je slovník."""
    readings = data.get(DATA_READINGS) if data else None
    if not readings or not isinstance(readings, list):
        return None
    latest = readings[0]
    return latest if isinstance(latest, dict) else None


def _reading_value(reading: dict, key: str) -> float | None:
    """Bezpečně převede hodnotu odečtu na float (podporuje tečku i čárku)."""
    raw = reading.get(key)
    if raw is None:
        return None
    try:
        return float(str(raw).strip().replace(",", "."))
    except (ValueError, TypeError):
        _LOGGER.warning("Nelze převést hodnotu '%s' na float (klíč %s)", raw, key)
        return None


def _get_todays_intervals(
    data: dict | None, hdo_signal: str
) -> list[dict] | None:
    """Najde záznamy pro dnešní datum a daný signál a vrátí list intervalů."""
    if not data:
        return None

    signals_data = data.get(DATA_SIGNALS)
    if not signals_data:
        return None

    signal_list = signals_data.get("signals", [])
    if not signal_list:
        return None

    today_str = _local_today().strftime("%d.%m.%Y")

    for entry in signal_list:
        if entry.get("datum") != today_str:
            continue
        if hdo_signal and entry.get("signal") != hdo_signal:
            continue
        casy_raw = entry.get("casy", "")
        return _parse_casy(casy_raw)

    return []


def _parse_casy(casy_str: str) -> list[dict]:
    """Parsuje string s intervaly HDO do listu slovníků s klíči from/to."""
    intervals = []
    for part in casy_str.split(";"):
        part = part.strip().rstrip(";").strip()
        if not part:
            continue
        if "-" in part:
            start, _, end = part.partition("-")
            start = start.strip()
            end = end.strip()
            if start and end:
                intervals.append({"from": start, "to": end})
    return intervals


def _current_hdo_state(intervals: list[dict]) -> str:
    """Vrátí NT pokud aktuální čas leží v NT intervalu, jinak VT."""
    now_minute = _current_minute()
    return _state_for_minute(intervals, now_minute)


def _get_nt_windows_around_now(data: dict | None, hdo_signal: str) -> list[tuple[datetime, datetime]] | None:
    """Vrátí NT okna kolem dneška (včera, dnes, zítra) jako absolutní datetime."""
    if not data:
        return None

    signals_data = data.get(DATA_SIGNALS)
    if not signals_data:
        return None

    signal_list = signals_data.get("signals", [])
    if not signal_list:
        return None

    today = _local_today()
    relevant_dates = {today - timedelta(days=1), today, today + timedelta(days=1)}
    windows: list[tuple[datetime, datetime]] = []

    for entry in signal_list:
        if hdo_signal and entry.get("signal") != hdo_signal:
            continue
        datum = _parse_signal_date(entry.get("datum"))
        if datum is None or datum not in relevant_dates:
            continue

        for interval in _parse_casy(entry.get("casy", "")):
            start_minute = _parse_hhmm(interval.get("from", ""))
            end_minute = _parse_hhmm(interval.get("to", ""))
            if start_minute is None or end_minute is None or start_minute == end_minute:
                continue

            start_dt = datetime.combine(datum, datetime.min.time()) + timedelta(minutes=start_minute)
            end_dt = datetime.combine(datum, datetime.min.time()) + timedelta(minutes=end_minute)
            if end_minute <= start_minute:
                end_dt += timedelta(days=1)

            windows.append((start_dt, end_dt))

    windows.sort(key=lambda item: item[0])
    merged: list[tuple[datetime, datetime]] = []
    for start_dt, end_dt in windows:
        if merged and start_dt <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end_dt))
        else:
            merged.append((start_dt, end_dt))
    return merged


def _parse_signal_date(raw: Any) -> date | None:
    try:
        return datetime.strptime(str(raw), "%d.%m.%Y").date()
    except (TypeError, ValueError):
        return None


def _current_hdo_state_from_windows(windows: list[tuple[datetime, datetime]]) -> str:
    now = _local_now()
    return HDO_STATE_NT if _current_nt_window(windows, now) else HDO_STATE_VT


def _current_nt_window(
    windows: list[tuple[datetime, datetime]], now: datetime
) -> tuple[datetime, datetime] | None:
    for start, end in windows:
        if start <= now < end:
            return start, end
    return None


def _next_nt_window(
    windows: list[tuple[datetime, datetime]], now: datetime
) -> tuple[datetime, datetime] | None:
    current = _current_nt_window(windows, now)
    if current:
        _, current_end = current
        for start, end in windows:
            if start >= current_end:
                return start, end

    for start, end in windows:
        if start > now:
            return start, end
    return None


def _resolve_current_tariff_window(
    windows: list[tuple[datetime, datetime]] | None,
    intervals: list[dict],
    tariff: str,
    now: datetime,
) -> tuple[datetime, datetime] | None:
    """Vrátí aktuální okno tarifu konzistentní s vícedenními NT okny (i přes půlnoc)."""
    now_min = now.replace(second=0, microsecond=0)
    if windows:
        current_nt = _current_nt_window(windows, now_min)
        if tariff == HDO_STATE_NT:
            return current_nt
        if tariff == HDO_STATE_VT:
            if current_nt is not None:
                return None
            prev_ends = [end for _, end in windows if end <= now_min]
            next_starts = [start for start, _ in windows if start > now_min]
            if prev_ends and next_starts:
                return max(prev_ends), min(next_starts)
    return _current_tariff_window_absolute(intervals, tariff, now_min)


def _resolve_next_tariff_window(
    windows: list[tuple[datetime, datetime]] | None,
    intervals: list[dict],
    tariff: str,
    now: datetime,
) -> tuple[datetime, datetime] | None:
    """Vrátí nejbližší budoucí okno tarifu s podporou přechodu přes půlnoc."""
    now_min = now.replace(second=0, microsecond=0)
    if windows:
        if tariff == HDO_STATE_NT:
            nxt = _next_nt_window(windows, now_min)
            if nxt is not None:
                return nxt
        elif tariff == HDO_STATE_VT:
            current_nt = _current_nt_window(windows, now_min)
            if current_nt is not None:
                vt_start = current_nt[1]
                following = [s for s, _ in windows if s > vt_start]
                if following:
                    return vt_start, min(following)
            else:
                nxt_nt = _next_nt_window(windows, now_min)
                if nxt_nt is not None:
                    vt_start = nxt_nt[1]
                    following = [s for s, _ in windows if s > vt_start]
                    if following:
                        return vt_start, min(following)
    return _next_tariff_window_absolute(intervals, tariff, now_min)


def _current_minute() -> int:
    now = _local_now()
    return now.hour * 60 + now.minute


def _parse_hhmm(value: str) -> int | None:
    try:
        hour_str, minute_str = value.split(":", 1)
        hour = int(hour_str)
        minute = int(minute_str)
    except (ValueError, AttributeError):
        return None

    if hour == 24 and minute == 0:
        return 24 * 60
    if 0 <= hour < 24 and 0 <= minute < 60:
        return hour * 60 + minute
    return None


def _normalize_nt_intervals(intervals: list[dict]) -> list[tuple[int, int]]:
    """Normalizuje NT intervaly do minut a sloučí překryvy i návaznosti přes půlnoc."""
    segments: list[tuple[int, int]] = []
    for interval in intervals:
        start = _parse_hhmm(interval.get("from", ""))
        end = _parse_hhmm(interval.get("to", ""))
        if start is None or end is None or start == end:
            continue

        if end > start:
            segments.append((start, end))
        else:
            segments.append((start, 24 * 60))
            segments.append((0, end))

    if not segments:
        return []

    segments.sort(key=lambda x: (x[0], x[1]))
    merged: list[list[int]] = []
    for start, end in segments:
        if not merged:
            merged.append([start, end])
            continue

        last = merged[-1]
        if start <= last[1]:
            last[1] = max(last[1], end)
        else:
            merged.append([start, end])

    normalized = [(start, end) for start, end in merged]

    if normalized and normalized[0][0] == 0 and normalized[-1][1] == 24 * 60:
        wrapped = (normalized[-1][0], normalized[0][1] + 24 * 60)
        middle = normalized[1:-1]
        return middle + [wrapped]

    return normalized


def _is_minute_in_segments(segments: list[tuple[int, int]], minute: int) -> bool:
    minute %= 24 * 60
    for start, end in segments:
        if start <= minute < end:
            return True
        if end > 24 * 60 and start <= minute + 24 * 60 < end:
            return True
    return False


def _state_for_minute_segments(segments: list[tuple[int, int]], minute: int) -> str:
    return HDO_STATE_NT if _is_minute_in_segments(segments, minute) else HDO_STATE_VT


def _is_minute_in_nt(intervals: list[dict], minute: int) -> bool:
    return _is_minute_in_segments(_normalize_nt_intervals(intervals), minute)


def _state_for_minute(intervals: list[dict], minute: int) -> str:
    return _state_for_minute_segments(_normalize_nt_intervals(intervals), minute)


def _tariff_window(intervals: list[dict], tariff: str) -> tuple[int, int] | None:
    """Vrátí start/end (v minutách dne) pro aktuální nebo nejbližší období tarifu."""
    now = _current_minute()
    segments = _normalize_nt_intervals(intervals)

    def _is_tariff(minute: int) -> bool:
        return _state_for_minute_segments(segments, minute) == tariff

    if _is_tariff(now):
        start_offset = 0
        for back in range(1, 24 * 60 + 1):
            if not _is_tariff(now - back):
                break
            start_offset = -back
    else:
        start_offset = None
        for offset in range(1, 24 * 60 + 1):
            if _is_tariff(now + offset):
                start_offset = offset
                break
        if start_offset is None:
            return None

    start_absolute = now + start_offset
    end_absolute = None
    for offset in range(max(0, start_offset), max(0, start_offset) + 24 * 60 + 1):
        if not _is_tariff(now + offset):
            end_absolute = now + offset
            break

    if end_absolute is None:
        return None

    return start_absolute % (24 * 60), end_absolute % (24 * 60)


def _minutes_until_tariff_end(intervals: list[dict], tariff: str) -> int | None:
    """Vrátí počet minut do konce aktuálního nebo nejbližšího období tarifu."""
    now = _current_minute()
    segments = _normalize_nt_intervals(intervals)

    def _is_tariff(minute: int) -> bool:
        return _state_for_minute_segments(segments, minute) == tariff

    started = False
    for offset in range(0, 2 * 24 * 60 + 1):
        if _is_tariff(now + offset):
            started = True
        elif started:
            return offset

    return None


def _current_tariff_window_absolute(
    intervals: list[dict], tariff: str, now: datetime
) -> tuple[datetime, datetime] | None:
    """Vrátí absolutní začátek/konec aktuálního období tarifu vůči `now`."""
    # HDO spíná vždy na celou minutu - sekundy/mikrosekundy z `now` by se
    # propsaly do atributů a každá aktualizace by zapsala nový stav do DB
    # (issue #50).
    now = now.replace(second=0, microsecond=0)
    now_minute = now.hour * 60 + now.minute
    segments = _normalize_nt_intervals(intervals)

    if _state_for_minute_segments(segments, now_minute) != tariff:
        return None

    start_offset = 0
    for back in range(1, 24 * 60 + 1):
        if _state_for_minute_segments(segments, now_minute - back) != tariff:
            break
        start_offset = -back

    end_offset = 0
    for forward in range(1, 24 * 60 + 1):
        if _state_for_minute_segments(segments, now_minute + forward) != tariff:
            end_offset = forward
            break

    if end_offset == 0:
        return None

    start_dt = now + timedelta(minutes=start_offset)
    end_dt = now + timedelta(minutes=end_offset)
    return start_dt, end_dt


def _next_tariff_window_absolute(
    intervals: list[dict], tariff: str, now: datetime
) -> tuple[datetime, datetime] | None:
    """Vrátí absolutní začátek/konec nejbližšího budoucího období tarifu vůči `now`."""
    # HDO spíná vždy na celou minutu - sekundy/mikrosekundy z `now` by se
    # propsaly do atributů a každá aktualizace by zapsala nový stav do DB
    # (issue #50).
    now = now.replace(second=0, microsecond=0)
    now_minute = now.hour * 60 + now.minute
    segments = _normalize_nt_intervals(intervals)

    in_tariff = _state_for_minute_segments(segments, now_minute) == tariff
    search_start = 1

    if in_tariff:
        for offset in range(1, 24 * 60 + 1):
            if _state_for_minute_segments(segments, now_minute + offset) != tariff:
                search_start = offset + 1
                break

    start_offset = None
    for offset in range(search_start, 2 * 24 * 60 + 1):
        if _state_for_minute_segments(segments, now_minute + offset) == tariff:
            start_offset = offset
            break

    if start_offset is None:
        return None

    end_offset = None
    for offset in range(start_offset + 1, start_offset + 24 * 60 + 1):
        if _state_for_minute_segments(segments, now_minute + offset) != tariff:
            end_offset = offset
            break

    if end_offset is None:
        return None

    start_dt = now + timedelta(minutes=start_offset)
    end_dt = now + timedelta(minutes=end_offset)
    return start_dt, end_dt


def _minute_to_hhmm(minute: int) -> str:
    minute %= 24 * 60
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _format_nt_intervals(intervals: list[dict]) -> list[str]:
    """Vrátí intervaly v normalizované podobě vhodné pro atributy senzorů."""
    formatted: list[str] = []
    for start, end in _normalize_nt_intervals(intervals):
        start_str = _minute_to_hhmm(start)
        if end == 24 * 60:
            end_str = "24:00"
        else:
            end_str = _minute_to_hhmm(end)
        formatted.append(f"{start_str}-{end_str}")
    return formatted


def _interval_minutes(interval: dict) -> int:
    """Vrátí délku intervalu v minutách, včetně přechodu přes půlnoc."""
    start = _parse_hhmm(interval.get("from", ""))
    end = _parse_hhmm(interval.get("to", ""))
    if start is None or end is None or start == end:
        return 0
    if end >= start:
        return end - start
    return (24 * 60 - start) + end
