"""Koordinátor aktualizací dat pro ČEZ Distribuce."""
from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)

try:
    from homeassistant.components.recorder.models import StatisticMeanType
except ImportError:
    try:
        from homeassistant.components.recorder.statistics import StatisticMeanType
    except ImportError:  # unit testy bez plného HA
        StatisticMeanType = None  # type: ignore[assignment,misc]
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

try:
    from homeassistant.helpers import issue_registry as ir
except ImportError:  # unit testy bez plného HA
    ir = None  # type: ignore[assignment]

try:
    from homeassistant.components import persistent_notification
except ImportError:  # unit testy bez plného HA
    persistent_notification = None  # type: ignore[assignment]

from .api import (
    CezApiError,
    CezAuthError,
    CezDistribuceApiClient,
    CezInvalidCredentialsError,
    CezMepasForbiddenError,
    CezSupplyPointUidRejectedError,
)
from .const import (
    DATA_OUTAGES,
    DATA_READINGS,
    DATA_SIGNALS,
    DEFAULT_ENABLE_COSTS,
    DEFAULT_ENABLE_HDO,
    DEFAULT_ENABLE_OUTAGES,
    DEFAULT_ENABLE_PND,
    DEFAULT_ENABLE_PRODUCTION_COSTS,
    DEFAULT_ENABLE_READINGS,
    DEFAULT_PRICE_NT,
    DEFAULT_PRICE_PRODUCTION,
    DEFAULT_PRICE_VT,
    DOMAIN,
    MAX_BACKFILL_YEARS,
    OM_TYPE_CONSUMPTION,
    OM_TYPES_PRODUCTION,
    PND_ASSEMBLY_15MIN,
    PND_ASSEMBLY_DAILY_REGISTERS,
    PND_ASSEMBLY_HOURLY,
    PND_FRESH_POLL_INTERVAL_HOURS,
    PND_GAP_REPAIR_INTERVAL_HOURS,
    PND_GAP_SCAN_DAYS,
    PND_GAP_ZERO_RUN_HOURS,
    PND_INTERVAL_MINUTES_BY_ASSEMBLY,
    PND_PORTAL_ASSEMBLY_CONSUMPTION,
    PND_PORTAL_ASSEMBLY_PRODUCTION,
    PND_PORTAL_ASSEMBLY_PRODUCTION_ALT,
    PND_PORTAL_MAX_INTERVAL_DAYS,
    PND_TRAILING_SAFETY_DAYS,
    STATISTIC_CONSUMPTION,
    STATISTIC_CONSUMPTION_NT,
    STATISTIC_CONSUMPTION_VT,
    STATISTIC_COST_NT,
    STATISTIC_COST_TOTAL,
    STATISTIC_COST_VT,
    STATISTIC_PRODUCTION,
    STATISTIC_PRODUCTION_COST,
    UPDATE_INTERVAL_SECONDS,
    mask_ean,
    pnd_assembly_code_for,
    pnd_max_interval_days_for,
)
from .hdo_split import (
    SOURCE_KNOWN,
    SOURCE_NEAREST,
    SOURCE_WEEKDAY,
    ScheduleLookup,
    calculate_hourly_costs,
    calculate_hourly_production_compensation,
    count_schedule_sources,
    extract_signal_schedules,
    merge_schedule_history,
    split_hourly_consumption,
    split_interval_consumption,
)
from .pricing import (
    normalize_price_schedule,
    resolve_prices_for_date,
    schedule_currency_mismatch,
)
from .pnd_processing import (
    build_statistic_rows,
    fetch_pnd_chunked,
    find_statistic_gaps,
    infer_and_process_pnd_points,
    portal_profile_to_mepas_entries,
    reading_baseline,
    reading_registers,
    rows_differ_from_existing,
    summarize_pnd_points,
)

_LOGGER = logging.getLogger(__name__)

# Úložiště zapamatovaných plánů HDO (issue #49) - portál vrací plán jen
# pro dnešek a pár dní dopředu, pro rozdělení spotřeby na VT/NT potřebujeme
# i plány dní, které už portál neukazuje.
HDO_HISTORY_STORAGE_VERSION = 1
# Úložiště metadat PND synchronizace (čas posledního dotazu na MEPAS,
# posledního skenu děr a začátku historie) - přežije restart HA, takže
# rychlý restart zbytečně znovu netahá MEPAS ani neskenuje 62 dní děr.
PND_STATE_STORAGE_VERSION = 1
# Cache posledních portálových dat (odečty, HDO signály, odstávky) - umožňuje
# nastartovat integraci pod ~0,5 s z lokálního úložiště a provést přihlášení
# i stažení čerstvých dat na pozadí.
PORTAL_CACHE_STORAGE_VERSION = 1


def _parse_utc_iso(raw: Any) -> datetime | None:
    """Bezpečně naparsuje ISO 8601 řetězec na tz-aware UTC datetime."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_local_iso(raw: Any) -> datetime | None:
    """Bezpečně naparsuje ISO 8601 řetězec na tz-aware lokální datetime HA."""
    parsed = _parse_utc_iso(raw)
    return dt_util.as_local(parsed) if parsed is not None else None


def _iso_if_temporal(val: Any) -> Any:
    """Převede datetime/date (včetně podtříd) na ISO řetězec pro JSON Store."""
    iso = getattr(val, "isoformat", None)
    return iso() if callable(iso) else val


def _serialize_pnd_snapshot(
    *,
    last_pnd_timestamp: datetime | None,
    pnd_total_kwh: float | None,
    pnd_first_timestamp: datetime | None,
    monthly_consumption: dict[str, Any] | None,
    last_day_consumption: dict[str, Any] | None,
    meter_estimate: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Serializuje vypočtené PND souhrny do čistého JSON slovníku pro cache."""
    if last_pnd_timestamp is None and monthly_consumption is None and meter_estimate is None:
        return None

    ser_monthly: dict[str, Any] | None = None
    if isinstance(monthly_consumption, dict):
        ser_monthly = dict(monthly_consumption)
        ser_monthly["month_start"] = _iso_if_temporal(ser_monthly.get("month_start"))
        ser_monthly["data_until"] = _iso_if_temporal(ser_monthly.get("data_until"))

    ser_last_day: dict[str, Any] | None = None
    if isinstance(last_day_consumption, dict):
        ser_last_day = dict(last_day_consumption)
        ser_last_day["day_start"] = _iso_if_temporal(ser_last_day.get("day_start"))
        ser_last_day["data_until"] = _iso_if_temporal(ser_last_day.get("data_until"))

    ser_estimate: dict[str, Any] | None = None
    if isinstance(meter_estimate, dict):
        ser_estimate = dict(meter_estimate)
        ser_estimate["base_time"] = _iso_if_temporal(ser_estimate.get("base_time"))
        ser_estimate["data_until"] = _iso_if_temporal(ser_estimate.get("data_until"))
        tariffs = ser_estimate.get("tariffs")
        if isinstance(tariffs, dict):
            tariffs_copy = dict(tariffs)
            last_day = tariffs_copy.get("last_day")
            if isinstance(last_day, dict):
                last_day_copy = dict(last_day)
                last_day_copy["date"] = _iso_if_temporal(last_day_copy.get("date"))
                tariffs_copy["last_day"] = last_day_copy
            ser_estimate["tariffs"] = tariffs_copy

    return {
        "last_pnd_timestamp": _iso_if_temporal(last_pnd_timestamp),
        "pnd_total_kwh": pnd_total_kwh,
        "pnd_first_timestamp": _iso_if_temporal(pnd_first_timestamp),
        "monthly_consumption": ser_monthly,
        "last_day_consumption": ser_last_day,
        "meter_estimate": ser_estimate,
    }


def _deserialize_dict_dates(
    raw: Any,
    *,
    local_dt_keys: tuple[str, ...] = (),
    utc_dt_keys: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    """Obnoví datetime pole v uloženém souhrnu z cache (vrací None při neplatných datech)."""
    if not isinstance(raw, dict):
        return None
    result = dict(raw)
    for key in local_dt_keys:
        parsed = _parse_local_iso(result.get(key))
        if parsed is None:
            return None
        result[key] = parsed
    for key in utc_dt_keys:
        parsed = _parse_utc_iso(result.get(key))
        if parsed is None:
            return None
        result[key] = parsed
    return result


def _mask_stat_id(stat_id: str, ean: str) -> str:
    """Zamaskuje EAN uvnitř statistic_id pro bezpečné logování."""
    return stat_id.replace(ean, mask_ean(ean)) if ean else stat_id


def _sanitize_pnd_error(err: Exception, ean: str, partner: str) -> str:
    """Odstraní EAN a partner ID z chybového textu pro diagnostiku a log."""
    text = str(err or "")
    if ean:
        text = text.replace(ean, mask_ean(ean))
    if partner:
        text = text.replace(partner, "<redacted>")
    return text


def currency_mismatch_notification_id(
    ean: str, entry_id: str | None = None
) -> str:
    """Vrátí ID oznámení o neshodě měny bez vystavení surového EAN."""
    if entry_id:
        return f"{DOMAIN}_currency_mismatch_{entry_id}"
    digest = hashlib.sha256(str(ean or "").encode("utf-8")).hexdigest()[:12]
    return f"{DOMAIN}_currency_mismatch_{digest}"


def _default_local_tz() -> Any:
    """Vrátí lokální časovou zónu Home Assistantu bezpečně pro práci s DST."""
    if hasattr(dt_util, "get_default_time_zone"):
        return dt_util.get_default_time_zone()
    return getattr(dt_util, "DEFAULT_TIME_ZONE", dt_util.now().tzinfo)


@dataclass(frozen=True)
class _PreparedStatWrite:
    """Výsledek čistého sestavení řádků jedné externí statistiky mimo event loop."""

    stat_id: str
    stat_name: str
    unit_of_measurement: str | None
    unit_class: str | None
    rows: list[dict[str, Any]] | None
    final_sum: float | None
    row_count: int
    needs_baseline_at: datetime | None = None
    hourly_deltas: dict[datetime, float] | None = None
    existing_in_window: list[tuple[datetime, float | None, float | None]] | None = None
    subsequent_rows: list[tuple[datetime, float | None, float | None]] | None = None


@dataclass
class _PndWritePlan:
    """Hotový plán zápisů do Recorderu sestavený synchronně v executoru."""

    primary_write: _PreparedStatWrite | None
    primary_batch: dict[str, dict[datetime, float]]
    tariff_writes: list[_PreparedStatWrite] = field(default_factory=list)
    tariff_batch: dict[str, dict[datetime, float]] = field(default_factory=dict)
    cost_writes: list[_PreparedStatWrite] = field(default_factory=list)
    cost_batch: dict[str, dict[datetime, float]] = field(default_factory=dict)


@dataclass
class _PndParsedBatch:
    """Výsledek synchronního parsování syrových PND dat v executoru."""

    interval_minutes: int
    debug_summary_json: str | None
    debug_summary_error: str | None
    trimmed: int
    hourly_buckets: dict[datetime, float]
    oldest_hour_start: datetime | None
    newest_hour_start: datetime | None
    hourly_vt: dict[datetime, float] | None
    hourly_nt: dict[datetime, float] | None
    ready_plan: _PndWritePlan | None = None


def _parse_raw_stat_rows(
    raw_rows: list[dict[str, Any]] | None,
) -> list[tuple[datetime, float | None, float | None]]:
    """Převede syrové řádky z `statistics_during_period` na seřazené trojice."""
    parsed: list[tuple[datetime, float | None, float | None]] = []
    for row in raw_rows or []:
        start = _stat_row_start(row)
        if start is None:
            continue
        state = row.get("state")
        total = row.get("sum")
        parsed.append(
            (
                start,
                float(state) if state is not None else None,
                float(total) if total is not None else None,
            )
        )
    parsed.sort(key=lambda item: item[0])
    return parsed


def _build_prepared_stat_write(
    stat_id: str,
    stat_name: str,
    hourly_deltas: dict[datetime, float],
    existing_in_window: list[tuple[datetime, float | None, float | None]],
    baseline_sum: float,
    subsequent_rows: list[tuple[datetime, float | None, float | None]],
    *,
    unit_of_measurement: str | None,
    unit_class: str | None,
    force_write: bool = False,
    precision: int = 4,
) -> _PreparedStatWrite | None:
    """Sestaví finální řádky pro `async_add_external_statistics` a vyhodnotí změny."""
    statistics, final_sum = build_statistic_rows(
        hourly_deltas,
        existing_in_window,
        baseline_sum,
        subsequent_rows,
        precision=precision,
    )
    if not statistics:
        return None
    should_write = force_write or rows_differ_from_existing(
        statistics, existing_in_window, precision=precision
    )
    return _PreparedStatWrite(
        stat_id=stat_id,
        stat_name=stat_name,
        unit_of_measurement=unit_of_measurement,
        unit_class=unit_class,
        rows=statistics if should_write else None,
        final_sum=final_sum,
        row_count=len(statistics),
    )


def _prepare_single_stat_write(
    stat_id: str,
    stat_name: str,
    hourly_deltas: dict[datetime, float],
    *,
    unit_of_measurement: str | None,
    unit_class: str | None,
    known_empty: bool,
    prefetched_rows: list[tuple[datetime, float | None, float | None]] | None,
    force_write: bool = False,
    precision: int = 4,
) -> _PreparedStatWrite | None:
    """Rozdělí přednačtené DB řádky a sestaví řádky statistiky (nebo vyžádá baseline)."""
    if not hourly_deltas:
        return None

    min_hour = min(hourly_deltas)
    max_hour = max(hourly_deltas)

    if known_empty:
        baseline_sum: float | None = 0.0
        existing_in_window: list[tuple[datetime, float | None, float | None]] = []
        subsequent_rows: list[tuple[datetime, float | None, float | None]] = []
    else:
        prior_sum: float | None = None
        existing_in_window = []
        subsequent_rows = []
        for row in prefetched_rows or ():
            ts = row[0]
            if ts < min_hour:
                if row[2] is not None:
                    prior_sum = row[2]
            elif ts <= max_hour:
                existing_in_window.append(row)
            else:
                subsequent_rows.append(row)
        baseline_sum = prior_sum

    if baseline_sum is None:
        return _PreparedStatWrite(
            stat_id=stat_id,
            stat_name=stat_name,
            unit_of_measurement=unit_of_measurement,
            unit_class=unit_class,
            rows=None,
            final_sum=None,
            row_count=0,
            needs_baseline_at=min_hour,
            hourly_deltas=hourly_deltas,
            existing_in_window=existing_in_window,
            subsequent_rows=subsequent_rows,
        )

    return _build_prepared_stat_write(
        stat_id,
        stat_name,
        hourly_deltas,
        existing_in_window,
        baseline_sum,
        subsequent_rows,
        unit_of_measurement=unit_of_measurement,
        unit_class=unit_class,
        force_write=force_write,
        precision=precision,
    )


def _rebuild_prepared_writes_with_baselines(
    items_with_baselines: list[tuple[_PreparedStatWrite, float]],
    *,
    force_write: bool = False,
    precision: int = 4,
) -> dict[str, _PreparedStatWrite | None]:
    """Dokončí v executoru sestavení řádků statistik, kterým bylo potřeba dočíst baseline."""
    rebuilt: dict[str, _PreparedStatWrite | None] = {}
    for item, baseline_sum in items_with_baselines:
        rebuilt[item.stat_id] = _build_prepared_stat_write(
            item.stat_id,
            item.stat_name,
            item.hourly_deltas or {},
            item.existing_in_window or [],
            baseline_sum,
            item.subsequent_rows or [],
            unit_of_measurement=item.unit_of_measurement,
            unit_class=item.unit_class,
            force_write=force_write,
            precision=precision,
        )
    return rebuilt


def _build_pnd_write_plan(
    *,
    ean: str,
    is_production: bool,
    can_split_tariffs: bool,
    fallback_all_vt: bool,
    can_write_costs: bool,
    currency: str,
    price_vt: float,
    price_nt: float,
    price_production: float,
    price_schedule: list[dict[str, Any]],
    lookup: ScheduleLookup,
    to_local: Any,
    statistic_id: str,
    prod_cost_stat_id: str,
    vt_stat_id: str,
    nt_stat_id: str,
    cost_vt_stat_id: str,
    cost_nt_stat_id: str,
    cost_total_stat_id: str,
    has_existing_data: bool,
    has_prod_cost_stats: bool,
    has_vt_stats: bool,
    has_nt_stats: bool,
    has_cost_vt_stats: bool,
    has_cost_nt_stats: bool,
    has_cost_total_stats: bool,
    has_all_cost_stats: bool,
    pnd_first_timestamp: datetime | None,
    hourly_buckets: dict[datetime, float],
    oldest_hour_start: datetime,
    hourly_vt: dict[datetime, float] | None,
    hourly_nt: dict[datetime, float] | None,
    raw_prefetched: dict[str, list[dict[str, Any]]] | None,
    force_write: bool = False,
) -> _PndWritePlan:
    """Čistá synchronní příprava všech řádků statistik (tarify, náklady, merge s DB)."""
    prefetched_map: dict[str, list[tuple[datetime, float | None, float | None]]] = {}
    if raw_prefetched:
        for stat_id, raw_rows in raw_prefetched.items():
            prefetched_map[stat_id] = _parse_raw_stat_rows(raw_rows)

    stat_name = (
        f"ČEZ dodávka do sítě {ean}"
        if is_production
        else f"ČEZ spotřeba {ean}"
    )
    primary_write = _prepare_single_stat_write(
        statistic_id,
        stat_name,
        hourly_buckets,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class="energy",
        known_empty=not has_existing_data,
        prefetched_rows=prefetched_map.get(statistic_id),
        force_write=force_write,
    )
    primary_key = STATISTIC_PRODUCTION if is_production else STATISTIC_CONSUMPTION
    primary_batch = {
        primary_key: {
            ts: round(max(float(val), 0.0), 4) for ts, val in hourly_buckets.items()
        }
    }

    if is_production:
        if not can_write_costs:
            return _PndWritePlan(
                primary_write=primary_write,
                primary_batch=primary_batch,
            )

        comp_source = dict(hourly_buckets)
        if (
            not has_prod_cost_stats
            and has_existing_data
            and pnd_first_timestamp is not None
            and pnd_first_timestamp < oldest_hour_start
        ):
            for ts, state, _ in prefetched_map.get(statistic_id, ()):
                if (
                    pnd_first_timestamp <= ts < oldest_hour_start
                    and state is not None
                ):
                    comp_source.setdefault(ts, max(state, 0.0))

        prod_costs = calculate_hourly_production_compensation(
            comp_source,
            price_production,
            price_schedule=price_schedule,
            to_local=to_local,
        )
        prod_cost_write = _prepare_single_stat_write(
            prod_cost_stat_id,
            f"ČEZ kompenzace za dodávku {ean}",
            prod_costs,
            unit_of_measurement=currency,
            unit_class=None,
            known_empty=not has_prod_cost_stats,
            prefetched_rows=prefetched_map.get(prod_cost_stat_id),
            force_write=force_write,
        )
        return _PndWritePlan(
            primary_write=primary_write,
            primary_batch=primary_batch,
            cost_writes=[prod_cost_write] if prod_cost_write is not None else [],
            cost_batch={STATISTIC_PRODUCTION_COST: dict(prod_costs)},
        )

    if not can_split_tariffs or hourly_vt is None or hourly_nt is None:
        return _PndWritePlan(
            primary_write=primary_write,
            primary_batch=primary_batch,
        )

    merged_vt = dict(hourly_vt)
    merged_nt = dict(hourly_nt)

    # Pokud při prvním vytvoření VT/NT statistik existují v celkové spotřebě
    # ještě starší hodiny než nejstarší stažený 15min bod, doplníme je hodinovým
    # rozpadem podle HDO, aby se časová osa všech statistik přesně kryla.
    if (
        (not has_vt_stats or not has_nt_stats)
        and has_existing_data
        and pnd_first_timestamp is not None
        and pnd_first_timestamp < oldest_hour_start
    ):
        older_points = [
            (ts, max(state, 0.0))
            for ts, state, _ in prefetched_map.get(statistic_id, ())
            if pnd_first_timestamp <= ts < oldest_hour_start and state is not None
        ]
        if older_points:
            older_split = split_interval_consumption(
                older_points,
                60,
                lookup,
                to_local,
                fallback_all_vt=fallback_all_vt,
            )
            if older_split is not None:
                for ts, val in older_split.hourly_vt.items():
                    merged_vt.setdefault(ts, val)
                for ts, val in older_split.hourly_nt.items():
                    merged_nt.setdefault(ts, val)

    vt_write = _prepare_single_stat_write(
        vt_stat_id,
        f"ČEZ spotřeba VT {ean}",
        merged_vt,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class="energy",
        known_empty=not has_vt_stats,
        prefetched_rows=prefetched_map.get(vt_stat_id),
        force_write=force_write,
    )
    nt_write = _prepare_single_stat_write(
        nt_stat_id,
        f"ČEZ spotřeba NT {ean}",
        merged_nt,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class="energy",
        known_empty=not has_nt_stats,
        prefetched_rows=prefetched_map.get(nt_stat_id),
        force_write=force_write,
    )
    tariff_writes = [w for w in (vt_write, nt_write) if w is not None]
    tariff_batch = {
        STATISTIC_CONSUMPTION_VT: dict(merged_vt),
        STATISTIC_CONSUMPTION_NT: dict(merged_nt),
    }

    if not can_write_costs:
        return _PndWritePlan(
            primary_write=primary_write,
            primary_batch=primary_batch,
            tariff_writes=tariff_writes,
            tariff_batch=tariff_batch,
        )

    cost_source_vt = dict(merged_vt)
    cost_source_nt = dict(merged_nt)
    min_tariff_hour = min(cost_source_vt) if cost_source_vt else oldest_hour_start
    if (
        not has_all_cost_stats
        and has_vt_stats
        and has_nt_stats
        and pnd_first_timestamp is not None
        and pnd_first_timestamp < min_tariff_hour
    ):
        for ts, state, _ in prefetched_map.get(vt_stat_id, ()):
            if pnd_first_timestamp <= ts < min_tariff_hour and state is not None:
                cost_source_vt.setdefault(ts, max(state, 0.0))
        for ts, state, _ in prefetched_map.get(nt_stat_id, ()):
            if pnd_first_timestamp <= ts < min_tariff_hour and state is not None:
                cost_source_nt.setdefault(ts, max(state, 0.0))

    costs_vt, costs_nt, costs_total = calculate_hourly_costs(
        cost_source_vt,
        cost_source_nt,
        price_vt,
        price_nt,
        price_schedule=price_schedule,
        to_local=to_local,
    )
    cost_vt_write = _prepare_single_stat_write(
        cost_vt_stat_id,
        f"ČEZ náklady VT {ean}",
        costs_vt,
        unit_of_measurement=currency,
        unit_class=None,
        known_empty=not has_cost_vt_stats,
        prefetched_rows=prefetched_map.get(cost_vt_stat_id),
        force_write=force_write,
    )
    cost_nt_write = _prepare_single_stat_write(
        cost_nt_stat_id,
        f"ČEZ náklady NT {ean}",
        costs_nt,
        unit_of_measurement=currency,
        unit_class=None,
        known_empty=not has_cost_nt_stats,
        prefetched_rows=prefetched_map.get(cost_nt_stat_id),
        force_write=force_write,
    )
    cost_total_write = _prepare_single_stat_write(
        cost_total_stat_id,
        f"ČEZ celkové náklady {ean}",
        costs_total,
        unit_of_measurement=currency,
        unit_class=None,
        known_empty=not has_cost_total_stats,
        prefetched_rows=prefetched_map.get(cost_total_stat_id),
        force_write=force_write,
    )
    cost_writes = [
        w for w in (cost_vt_write, cost_nt_write, cost_total_write) if w is not None
    ]
    cost_batch = {
        STATISTIC_COST_VT: dict(costs_vt),
        STATISTIC_COST_NT: dict(costs_nt),
        STATISTIC_COST_TOTAL: dict(costs_total),
    }

    return _PndWritePlan(
        primary_write=primary_write,
        primary_batch=primary_batch,
        tariff_writes=tariff_writes,
        tariff_batch=tariff_batch,
        cost_writes=cost_writes,
        cost_batch=cost_batch,
    )


def _process_pnd_raw_batch(
    *,
    raw_points: list[dict[str, Any]],
    unit: str | None,
    expected_interval: int,
    fetch_start: datetime,
    fetch_end: datetime,
    trim_trailing_zeros: bool,
    include_debug_summary: bool,
    ean: str,
    is_production: bool,
    can_split_tariffs: bool,
    fallback_all_vt: bool,
    can_write_costs: bool,
    currency: str,
    price_vt: float,
    price_nt: float,
    price_production: float,
    price_schedule: list[dict[str, Any]],
    lookup: ScheduleLookup,
    to_local: Any,
    statistic_id: str,
    prod_cost_stat_id: str,
    vt_stat_id: str,
    nt_stat_id: str,
    cost_vt_stat_id: str,
    cost_nt_stat_id: str,
    cost_total_stat_id: str,
    all_target_stats_empty: bool,
    force_write: bool = False,
) -> _PndParsedBatch:
    """Synchronní zpracování syrových PND bodů mimo event loop.

    Provádí jednoprůchodové parsování časů a odvození kroku, volitelně DEBUG
    souhrn, agregaci úplných hodin, rozpad VT/NT a při úvodním backfillu
    (kdy v DB ještě neexistují žádné cílové statistiky) rovnou i výpočet
    nákladů a sestavení všech řádků statistik v jediném skoku do executoru.
    """
    debug_summary_json: str | None = None
    debug_summary_error: str | None = None
    if include_debug_summary:
        try:
            debug_summary_json = json.dumps(
                summarize_pnd_points(raw_points), ensure_ascii=False
            )
        except Exception as err:  # noqa: BLE001 - diagnostika nesmí shodit import
            debug_summary_error = str(err)

    interval_minutes, complete_points, hourly_buckets, trimmed = (
        infer_and_process_pnd_points(
            raw_points,
            unit,
            expected_interval,
            fetch_start,
            fetch_end,
            trim_trailing_zeros=trim_trailing_zeros,
        )
    )
    if not hourly_buckets:
        return _PndParsedBatch(
            interval_minutes=interval_minutes,
            debug_summary_json=debug_summary_json,
            debug_summary_error=debug_summary_error,
            trimmed=trimmed,
            hourly_buckets={},
            oldest_hour_start=None,
            newest_hour_start=None,
            hourly_vt=None,
            hourly_nt=None,
            ready_plan=None,
        )

    oldest_hour_start = min(hourly_buckets)
    newest_hour_start = max(hourly_buckets)
    hourly_vt: dict[datetime, float] | None = None
    hourly_nt: dict[datetime, float] | None = None
    if not is_production and can_split_tariffs:
        split = split_interval_consumption(
            complete_points,
            interval_minutes,
            lookup,
            to_local,
            fallback_all_vt=fallback_all_vt,
        )
        if split is not None:
            hourly_vt = dict(split.hourly_vt)
            hourly_nt = dict(split.hourly_nt)

    ready_plan: _PndWritePlan | None = None
    if all_target_stats_empty:
        ready_plan = _build_pnd_write_plan(
            ean=ean,
            is_production=is_production,
            can_split_tariffs=can_split_tariffs,
            fallback_all_vt=fallback_all_vt,
            can_write_costs=can_write_costs,
            currency=currency,
            price_vt=price_vt,
            price_nt=price_nt,
            price_production=price_production,
            price_schedule=price_schedule,
            lookup=lookup,
            to_local=to_local,
            statistic_id=statistic_id,
            prod_cost_stat_id=prod_cost_stat_id,
            vt_stat_id=vt_stat_id,
            nt_stat_id=nt_stat_id,
            cost_vt_stat_id=cost_vt_stat_id,
            cost_nt_stat_id=cost_nt_stat_id,
            cost_total_stat_id=cost_total_stat_id,
            has_existing_data=False,
            has_prod_cost_stats=False,
            has_vt_stats=False,
            has_nt_stats=False,
            has_cost_vt_stats=False,
            has_cost_nt_stats=False,
            has_cost_total_stats=False,
            has_all_cost_stats=False,
            pnd_first_timestamp=None,
            hourly_buckets=hourly_buckets,
            oldest_hour_start=oldest_hour_start,
            hourly_vt=hourly_vt,
            hourly_nt=hourly_nt,
            raw_prefetched=None,
            force_write=force_write,
        )

    return _PndParsedBatch(
        interval_minutes=interval_minutes,
        debug_summary_json=debug_summary_json,
        debug_summary_error=debug_summary_error,
        trimmed=trimmed,
        hourly_buckets=hourly_buckets,
        oldest_hour_start=oldest_hour_start,
        newest_hour_start=newest_hour_start,
        hourly_vt=hourly_vt,
        hourly_nt=hourly_nt,
        ready_plan=ready_plan,
    )


def _recalculate_production_costs_sync(
    *,
    ean: str,
    prod_stat_id: str,
    prod_cost_id: str,
    raw_prefetched: dict[str, list[dict[str, Any]]] | None,
    start_utc: datetime,
    end_utc: datetime | None,
    price_production: float,
    price_schedule: list[dict[str, Any]],
    currency: str,
    to_local: Any,
    dry_run: bool,
) -> tuple[dict[str, Any], dict[datetime, float], _PreparedStatWrite | None] | None:
    """Synchronní přepočet kompenzace za dodávku (FVE) mimo event loop."""
    prod_rows = _parse_raw_stat_rows((raw_prefetched or {}).get(prod_stat_id))
    hourly_prod = {
        ts: max(state, 0.0)
        for ts, state, _ in prod_rows
        if ts >= start_utc and (end_utc is None or ts < end_utc) and state is not None
    }
    if not hourly_prod:
        return None
    prod_costs = calculate_hourly_production_compensation(
        hourly_prod,
        price_production,
        price_schedule=price_schedule,
        to_local=to_local,
    )
    summary_fields = {
        "hours": len(prod_costs),
        "production_kwh": round(sum(hourly_prod.values()), 3),
        "production_compensation": round(sum(prod_costs.values()), 2),
    }
    if dry_run:
        return summary_fields, prod_costs, None
    cost_rows = _parse_raw_stat_rows((raw_prefetched or {}).get(prod_cost_id))
    prepared = _prepare_single_stat_write(
        prod_cost_id,
        f"ČEZ kompenzace za dodávku {ean}",
        prod_costs,
        unit_of_measurement=currency,
        unit_class=None,
        known_empty=False,
        prefetched_rows=cost_rows,
    )
    return summary_fields, prod_costs, prepared


def _recalculate_consumption_costs_sync(
    *,
    ean: str,
    vt_stat_id: str,
    nt_stat_id: str,
    cost_vt_id: str,
    cost_nt_id: str,
    cost_total_id: str,
    raw_prefetched: dict[str, list[dict[str, Any]]] | None,
    start_utc: datetime,
    end_utc: datetime | None,
    price_vt: float,
    price_nt: float,
    price_schedule: list[dict[str, Any]],
    currency: str,
    to_local: Any,
    dry_run: bool,
) -> tuple[
    dict[str, Any],
    dict[str, dict[datetime, float]],
    list[_PreparedStatWrite],
] | None:
    """Synchronní přepočet nákladů spotřeby (VT/NT/celkem) mimo event loop."""
    vt_rows = _parse_raw_stat_rows((raw_prefetched or {}).get(vt_stat_id))
    nt_rows = _parse_raw_stat_rows((raw_prefetched or {}).get(nt_stat_id))
    hourly_vt = {
        ts: max(state, 0.0)
        for ts, state, _ in vt_rows
        if ts >= start_utc and (end_utc is None or ts < end_utc) and state is not None
    }
    hourly_nt = {
        ts: max(state, 0.0)
        for ts, state, _ in nt_rows
        if ts >= start_utc and (end_utc is None or ts < end_utc) and state is not None
    }
    if not hourly_vt and not hourly_nt:
        return None
    costs_vt, costs_nt, costs_total = calculate_hourly_costs(
        hourly_vt,
        hourly_nt,
        price_vt,
        price_nt,
        price_schedule=price_schedule,
        to_local=to_local,
    )
    summary_fields = {
        "hours": len(costs_total),
        "vt_kwh": round(sum(hourly_vt.values()), 3),
        "nt_kwh": round(sum(hourly_nt.values()), 3),
        "cost_vt": round(sum(costs_vt.values()), 2),
        "cost_nt": round(sum(costs_nt.values()), 2),
        "cost_total": round(sum(costs_total.values()), 2),
    }
    batch = {
        STATISTIC_COST_VT: dict(costs_vt),
        STATISTIC_COST_NT: dict(costs_nt),
        STATISTIC_COST_TOTAL: dict(costs_total),
    }
    if dry_run:
        return summary_fields, batch, []
    prepared_writes = [
        w
        for w in (
            _prepare_single_stat_write(
                cost_vt_id,
                f"ČEZ náklady VT {ean}",
                costs_vt,
                unit_of_measurement=currency,
                unit_class=None,
                known_empty=False,
                prefetched_rows=_parse_raw_stat_rows(
                    (raw_prefetched or {}).get(cost_vt_id)
                ),
            ),
            _prepare_single_stat_write(
                cost_nt_id,
                f"ČEZ náklady NT {ean}",
                costs_nt,
                unit_of_measurement=currency,
                unit_class=None,
                known_empty=False,
                prefetched_rows=_parse_raw_stat_rows(
                    (raw_prefetched or {}).get(cost_nt_id)
                ),
            ),
            _prepare_single_stat_write(
                cost_total_id,
                f"ČEZ celkové náklady {ean}",
                costs_total,
                unit_of_measurement=currency,
                unit_class=None,
                known_empty=False,
                prefetched_rows=_parse_raw_stat_rows(
                    (raw_prefetched or {}).get(cost_total_id)
                ),
            ),
        )
        if w is not None
    ]
    return summary_fields, batch, prepared_writes


def _summarize_pnd_batch_sync(
    batch_snapshot: dict[str, dict[datetime, float]],
    start_utc: datetime,
    end_utc: datetime | None,
    *,
    is_production: bool,
) -> dict[str, Any]:
    """Spočítá souhrn nově zapsané dávky PND pro návratovou hodnotu služby."""

    def _filtered_sum(key: str) -> tuple[int, float]:
        count = 0
        total = 0.0
        for ts, val in batch_snapshot.get(key, {}).items():
            if ts >= start_utc and (end_utc is None or ts < end_utc):
                count += 1
                total += val
        return count, total

    if is_production:
        hours, prod_kwh = _filtered_sum(STATISTIC_PRODUCTION)
        result: dict[str, Any] = {
            "hours": hours,
            "production_kwh": round(prod_kwh, 3),
        }
        if STATISTIC_PRODUCTION_COST in batch_snapshot:
            _, comp = _filtered_sum(STATISTIC_PRODUCTION_COST)
            result["production_compensation"] = round(comp, 2)
        return result

    hours, total_kwh = _filtered_sum(STATISTIC_CONSUMPTION)
    result = {
        "hours": hours,
        "total_kwh": round(total_kwh, 3),
    }
    if STATISTIC_CONSUMPTION_VT in batch_snapshot:
        _, vt_kwh = _filtered_sum(STATISTIC_CONSUMPTION_VT)
        result["vt_kwh"] = round(vt_kwh, 3)
    if STATISTIC_CONSUMPTION_NT in batch_snapshot:
        _, nt_kwh = _filtered_sum(STATISTIC_CONSUMPTION_NT)
        result["nt_kwh"] = round(nt_kwh, 3)
    if STATISTIC_COST_VT in batch_snapshot:
        _, cost_vt = _filtered_sum(STATISTIC_COST_VT)
        result["cost_vt"] = round(cost_vt, 2)
    if STATISTIC_COST_NT in batch_snapshot:
        _, cost_nt = _filtered_sum(STATISTIC_COST_NT)
        result["cost_nt"] = round(cost_nt, 2)
    if STATISTIC_COST_TOTAL in batch_snapshot:
        _, cost_total = _filtered_sum(STATISTIC_COST_TOTAL)
        result["cost_total"] = round(cost_total, 2)
    return result


async def async_remove_storage_for_ean(
    hass: HomeAssistant, ean: str, *, entry_id: str | None = None
) -> None:
    """Odstraní všechna lokální Store úložiště a oznámení pro daný EAN."""
    if ean:
        for version, suffix in (
            (HDO_HISTORY_STORAGE_VERSION, "hdo_history"),
            (PND_STATE_STORAGE_VERSION, "pnd_state"),
            (PORTAL_CACHE_STORAGE_VERSION, "portal_cache"),
        ):
            key = f"{DOMAIN}.{suffix}.{ean}"
            try:
                await Store(hass, version, key).async_remove()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Odstranění úložiště %s.%s.%s selhalo (%s).",
                    DOMAIN,
                    suffix,
                    mask_ean(ean),
                    err,
                )
    notif_ids: list[str] = []
    if entry_id:
        notif_ids.append(currency_mismatch_notification_id(ean, entry_id))
    if ean:
        hashed_id = currency_mismatch_notification_id(ean, None)
        if hashed_id not in notif_ids:
            notif_ids.append(hashed_id)
        legacy_id = f"{DOMAIN}_currency_mismatch_{ean}"
        if legacy_id not in notif_ids:
            notif_ids.append(legacy_id)
    for notif_id in notif_ids:
        if ir is not None and hasattr(ir, "async_delete_issue"):
            try:
                ir.async_delete_issue(hass, DOMAIN, notif_id)
            except Exception:  # noqa: BLE001
                pass
        if persistent_notification is not None and hasattr(
            persistent_notification, "async_dismiss"
        ):
            try:
                persistent_notification.async_dismiss(hass, notif_id)
            except Exception:  # noqa: BLE001
                pass


class CezDistribuceCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Koordinátor dat ČEZ Distribuce."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: CezDistribuceApiClient,
        ean: str,
        uid: str,
        partner: str = "",
        anlage: str = "",
        om_type: str = OM_TYPE_CONSUMPTION,
        hdo_signal: str = "",
        price_vt: float = DEFAULT_PRICE_VT,
        price_nt: float = DEFAULT_PRICE_NT,
        price_production: float = DEFAULT_PRICE_PRODUCTION,
        price_schedule: list[dict[str, Any]] | None = None,
        on_uid_changed: Callable[[str], None] | None = None,
        on_auth_failed: Callable[[], None] | None = None,
        defer_initial_pnd_sync: bool = False,
        enable_hdo: bool = DEFAULT_ENABLE_HDO,
        enable_readings: bool = DEFAULT_ENABLE_READINGS,
        enable_outages: bool = DEFAULT_ENABLE_OUTAGES,
        enable_pnd: bool = DEFAULT_ENABLE_PND,
        enable_costs: bool | None = None,
        pnd_device_set_id: str | int | None = None,
        pnd_electrometer_id: str | int | None = None,
        config_entry: Any = None,
    ) -> None:
        self._client = client
        self._hdo_signal = hdo_signal or ""
        self._om_type = om_type or OM_TYPE_CONSUMPTION
        # Výroba/mikrozdroj (FVE) - dodávka aktivní energie DO sítě, ne
        # odběr z ní. HDO signály/tarify se jí netýkají a hodinová
        # statistika se pojmenovává jinak (viz issue #24).
        self._is_production = self._om_type in OM_TYPES_PRODUCTION
        self._price_vt = float(price_vt)
        self._price_nt = float(price_nt)
        self._price_production = float(price_production)
        self._price_schedule: list[dict[str, Any]] = normalize_price_schedule(price_schedule)
        self._enable_hdo = bool(enable_hdo)
        self._enable_readings = bool(enable_readings)
        self._enable_outages = bool(enable_outages)
        self._enable_pnd = bool(enable_pnd)
        if enable_costs is None:
            self._enable_costs = (
                DEFAULT_ENABLE_PRODUCTION_COSTS
                if self._is_production
                else DEFAULT_ENABLE_COSTS
            )
        else:
            self._enable_costs = bool(enable_costs)
        # Plány HDO po dnech {'YYYY-MM-DD': casy} (issue #49) - načtou se
        # líně při první aktualizaci, viz _async_update_hdo_history.
        self._hdo_store: Store[dict[str, Any]] = Store(
            hass, HDO_HISTORY_STORAGE_VERSION, f"{DOMAIN}.hdo_history.{ean}"
        )
        self._hdo_history: dict[str, str] | None = None
        self._pnd_store: Store[dict[str, Any]] = Store(
            hass, PND_STATE_STORAGE_VERSION, f"{DOMAIN}.pnd_state.{ean}"
        )
        self._portal_cache_store: Store[dict[str, Any]] = Store(
            hass, PORTAL_CACHE_STORAGE_VERSION, f"{DOMAIN}.portal_cache.{ean}"
        )
        self._hdo_store_dirty = False
        self._pnd_store_dirty = False
        self._portal_cache_dirty = False
        self._portal_cache_snapshot: dict[str, Any] | None = None
        self._pnd_state_loaded = False
        self.cache_miss_reason: str | None = None
        self._defer_initial_pnd_sync = defer_initial_pnd_sync
        self._pnd_lock = asyncio.Lock()
        self._background_tasks: set[Any] = set()
        self._last_pnd_sync_ok = False
        # Uloží nově dohledané UID do config entry (issue #43) - viz
        # _async_fetch_readings.
        self._on_uid_changed = on_uid_changed
        self._on_auth_failed = on_auth_failed
        self._ean = ean
        self._uid = uid
        self._partner = partner
        self._anlage = anlage
        # Spotřeba a dodávka mají u MEPAS gateway oddělené assemblyCode
        # řady (issue #24) - viz pnd_assembly_code_for()/const.py.
        self._assembly_code = pnd_assembly_code_for(self._om_type)
        self._assembly_interval_minutes = PND_INTERVAL_MINUTES_BY_ASSEMBLY[self._assembly_code]
        self._pnd_device_set_id: str | int | None = pnd_device_set_id
        self._pnd_electrometer_id: str | int | None = pnd_electrometer_id
        self.pnd_data_source: str | None = None
        self._pnd_portal_production_assembly: int | None = None
        self._mepas_403_fallback_logged = False

        # Kdy se naposledy podařilo stáhnout úplně všechna data (bez fallbacku
        # na poslední známá data). Entity vypadají "živě" i při rozbitém
        # stahování (lokálně tikající odpočty), takže tohle je způsob, jak
        # obnovu skutečně ověřit – např. přes automatizaci nebo šablonu
        # (viz issue #21).
        self.last_successful_update: datetime | None = None

        # Časové razítko "data máme uložená až do..." (konec poslední
        # úspěšně naimportované hodiny spotřeby) - čte ho
        # CezConsumptionFreshnessSensor v sensor.py. None dokud neproběhne
        # první úspěšný import (nebo pokud tahle instalace 'partner'/'anlage'
        # vůbec nemá - viz __init__.py).
        self.last_pnd_timestamp: datetime | None = None

        # Kumulativní součet (kWh) hodinových dat naimportovaných do
        # dlouhodobé statistiky - tj. poslední hodnota 'sum' statistiky
        # "{DOMAIN}:<ean>_consumption/_production". U výroby/mikrozdroje
        # je to JEDINÝ použitelný zdroj pro entitu "Celková dodávka do
        # sítě" (issue #30): historie odečtů (get_readings) vrací i pro
        # výrobní EAN registry ODBĚRU (+E VT/NT, stejný fyzický
        # elektroměr), registr dodávky (-E) v ní portál vůbec nemá.
        # Počítá se od nejstarší hodiny, kterou se podařilo dohledat (viz
        # MAX_BACKFILL_YEARS), ne od instalace elektroměru - proto se
        # vedle toho drží i 'pnd_first_timestamp', aby entita uměla říct,
        # od kdy součet platí. None dokud statistika neexistuje.
        self.pnd_total_kwh: float | None = None
        self.pnd_first_timestamp: datetime | None = None

        # Diagnostika pnd/status (issue #30) - jednou za běh HA zjistíme a
        # zalogujeme, jaké assemblyCode kódy ČEZ pro tohoto partnera/EAN
        # vůbec nabízí, ať to nemusí uživatelé zjišťovat ručně přes
        # scripts/test_pnd_consumption.py --status. 'pnd_status_info' je
        # navíc vystavené jako atribut diagnostické entity (sensor.py), ať
        # je to vidět i bez čtení logu.
        self._pnd_status_checked = False
        self.pnd_status_info: dict[str, Any] | None = None

        # Odhad aktuálního stavu elektroměru (issue #40): poslední odečet
        # z portálu (VT+NT, typicky měsíční/fakturační) + hodinová
        # spotřeba z pnd/data od okamžiku odečtu. Čte ho
        # CezMeterEstimateSensor. None, dokud nejsou odečty i statistika,
        # nebo když statistika okamžik odečtu nepokrývá.
        self.meter_estimate: dict[str, Any] | None = None

        # Měsíční souhrn spotřeby (celkem / VT / NT + náklady) pro aktuální a
        # předchozí kalendářní měsíc a poslední uzavřený den v lokální zóně HA.
        # Čtou ho entity CezMonthlyConsumptionSensor, CezMonthlyCostSensor a
        # CezLastDayConsumptionSensor v sensor.py.
        self.monthly_consumption: dict[str, Any] | None = None
        self.last_day_consumption: dict[str, Any] | None = None
        # Hodinové delty zapsané v posledním běhu _async_update_pnd_statistics
        # (aby měsíční senzory ihned po importu/backfillu nečekaly na flush
        # fronty Recorderu).
        self._latest_pnd_batch: dict[str, dict[datetime, float]] = {}

        # Kdy naposledy proběhl dotaz na MEPAS/pnd/data a kontrola starších děr.
        self._last_pnd_fetch: datetime | None = None
        self._last_gap_scan: datetime | None = None

        coord_kwargs: dict[str, Any] = {
            "name": DOMAIN,
            "update_interval": timedelta(seconds=UPDATE_INTERVAL_SECONDS),
        }
        if config_entry is not None:
            coord_kwargs["config_entry"] = config_entry
        super().__init__(
            hass,
            _LOGGER,
            **coord_kwargs,
        )
        self._currency_mismatch: str | None = None
        self._last_logged_currency_mismatch: tuple[str, str] | None = None
        self._sync_currency_guard()

    def _sync_currency_guard(self) -> None:
        """Ověří shodu měny cenového kalendáře s měnou Home Assistantu.

        Při změně měny HA (např. CZK -> EUR) pozastaví zápis nákladových
        statistik a vytvoří lokalizovaný Repair issue (s fallbackem na
        persistent_notification), aby se nesmíchaly různé měny v jedné
        kumulativní sumě.
        """
        current_currency = self._currency()
        mismatch = (
            schedule_currency_mismatch(self._price_schedule, current_currency)
            if (self._enable_costs and self._price_schedule)
            else None
        )
        self._currency_mismatch = mismatch
        entry_id = getattr(getattr(self, "config_entry", None), "entry_id", None)
        notif_id = currency_mismatch_notification_id(self._ean, entry_id)
        if mismatch is not None:
            mismatch_key = (mismatch, current_currency)
            if self._last_logged_currency_mismatch != mismatch_key:
                self._last_logged_currency_mismatch = mismatch_key
                _LOGGER.error(
                    "Cost statistics paused for EAN %s: price schedule uses %s, "
                    "but Home Assistant is configured for %s. Open Configure and "
                    "save current prices.",
                    mask_ean(self._ean),
                    mismatch,
                    current_currency,
                )
            issue_created = False
            if (
                ir is not None
                and hasattr(ir, "async_create_issue")
                and hasattr(ir, "IssueSeverity")
            ):
                try:
                    ir.async_create_issue(
                        self.hass,
                        DOMAIN,
                        notif_id,
                        is_fixable=False,
                        is_persistent=False,
                        severity=ir.IssueSeverity.WARNING,
                        translation_key="currency_mismatch",
                        translation_placeholders={
                            "ean_masked": mask_ean(self._ean),
                            "stored_currency": mismatch,
                            "ha_currency": current_currency,
                        },
                    )
                    issue_created = True
                except Exception:  # noqa: BLE001
                    _LOGGER.debug(
                        "Vytvoření Repair issue o neshodě měny selhalo.", exc_info=True
                    )
            if (
                not issue_created
                and persistent_notification is not None
                and hasattr(persistent_notification, "async_create")
            ):
                try:
                    persistent_notification.async_create(
                        self.hass,
                        f"Cost statistics for ČEZ Distribuce ({mask_ean(self._ean)}) "
                        f"are paused because the saved price schedule uses {mismatch} "
                        f"while Home Assistant uses {current_currency}. Open "
                        "Settings → Devices & services → ČEZ Distribuce → Configure "
                        "and save prices in the current currency.",
                        title="ČEZ Distribuce: price schedule currency mismatch",
                        notification_id=notif_id,
                    )
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("Vytvoření oznámení o neshodě měny selhalo.", exc_info=True)
        else:
            self._last_logged_currency_mismatch = None
            if ir is not None and hasattr(ir, "async_delete_issue"):
                try:
                    ir.async_delete_issue(self.hass, DOMAIN, notif_id)
                except Exception:  # noqa: BLE001
                    pass
            if persistent_notification is not None and hasattr(
                persistent_notification, "async_dismiss"
            ):
                try:
                    persistent_notification.async_dismiss(self.hass, notif_id)
                except Exception:  # noqa: BLE001
                    pass

    @property
    def price_schedule(self) -> list[dict[str, Any]]:
        """Normalizovaný cenový kalendář s platností od data."""
        return [dict(item) for item in self._price_schedule]

    @property
    def price_production(self) -> float:
        """Základní cena za dodávku do sítě (Kč/kWh)."""
        return self._price_production

    @property
    def currency_mismatch(self) -> str | None:
        """Uložená měna kalendáře při neshodě s měnou HA, jinak None."""
        return self._currency_mismatch

    @property
    def can_write_costs(self) -> bool:
        """True, pokud lze bezpečně zapisovat nákladové/kompenzační statistiky."""
        return self._enable_costs and self._currency_mismatch is None

    def effective_prices_for(self, target_day: date | None = None) -> tuple[float, float, float]:
        """Vrátí `(price_vt, price_nt, price_production)` platné pro daný den."""
        day = target_day or dt_util.now().date()
        return resolve_prices_for_date(
            self._price_schedule,
            day,
            fallback_vt=self._price_vt,
            fallback_nt=self._price_nt,
            fallback_production=self._price_production,
        )

    @property
    def ean(self) -> str:
        """EAN odběrného místa tohoto koordinátoru."""
        return self._ean

    @property
    def is_production(self) -> bool:
        """True, pokud jde o výrobní / mikrozdrojové odběrné místo."""
        return self._is_production

    @property
    def uid(self) -> str:
        """Aktuálně používané UID odběrného místa (může se změnit, issue #43)."""
        return self._uid

    @property
    def enable_hdo(self) -> bool:
        """True, pokud je zapnuto sledování HDO a tarifů."""
        return self._enable_hdo

    @property
    def enable_readings(self) -> bool:
        """True, pokud je zapnuto stahování odečtů elektroměru."""
        return self._enable_readings

    @property
    def enable_outages(self) -> bool:
        """True, pokud je zapnuto sledování poruch a odstávek."""
        return self._enable_outages

    @property
    def enable_pnd(self) -> bool:
        """True, pokud je zapnut import hodinových dat (MEPAS/PND)."""
        return self._enable_pnd

    @property
    def enable_costs(self) -> bool:
        """True, pokud jsou zapnuty ceny a nákladové senzory/statistiky."""
        return self._enable_costs

    @property
    def needs_portal_fetch(self) -> bool:
        """True, pokud je zapnutá alespoň jedna funkce využívající DIP portál."""
        if self._is_production:
            return self._enable_outages
        return self._enable_readings or self._enable_hdo or self._enable_outages

    @property
    def needs_portal_auth(self) -> bool:
        """True, pokud je zapnutá funkce vyžadující přihlášenou session na DIP portálu.

        Plánované odstávky (`get_outages`) používají anonymní endpoint, takže
        výrobní OM (FVE) ani spotřební OM se samotnými odstávkami nepotřebují
        přihlášení k DIP portálu.
        """
        if self._is_production:
            return False
        return self._enable_readings or self._enable_hdo

    def trigger_reauth(self, entry: Any = None) -> None:
        """Spustí re-autorizaci config entry, pokud je k dispozici callback nebo entry."""
        if callable(self._on_auth_failed):
            self._on_auth_failed()
            return
        target_entry = entry if entry is not None else getattr(self, "config_entry", None)
        start_reauth = (
            getattr(target_entry, "async_start_reauth", None)
            if target_entry is not None
            else None
        )
        if callable(start_reauth):
            start_reauth(self.hass)

    async def async_handle_auth_failed(
        self, err: Exception, *, entry: Any = None
    ) -> None:
        """Zastaví další periodické dotazování, označí chybu a spustí reauth.

        Používá se v místech mimo `_async_update_data` (úvodní background sync,
        doplnění metadat, služba), aby koordinátor přestal každou hodinu
        odesílat neplatné heslo a entity neukazovaly zastaralou cache jako živou.
        """
        auth_err = (
            err
            if isinstance(err, ConfigEntryAuthFailed)
            else ConfigEntryAuthFailed(str(err))
        )
        self.update_interval = None
        shutdown = getattr(self, "async_shutdown", None)
        if callable(shutdown):
            await shutdown()
        set_err = getattr(self, "async_set_update_error", None)
        if callable(set_err):
            set_err(auth_err)
        else:
            self.last_update_success = False
        self.trigger_reauth(entry=entry)

    def track_background_task(self, task: Any) -> None:
        """Sleduje úlohu na pozadí pro čisté zrušení a vyčkání při unloadu."""
        self._background_tasks.add(task)
        add_done = getattr(task, "add_done_callback", None)
        if callable(add_done):
            add_done(self._background_tasks.discard)

    async def async_cancel_background_tasks(self) -> None:
        """Zruší všechny běžící úlohy na pozadí a počká na jejich ukončení."""
        pending = [
            task
            for task in list(self._background_tasks)
            if not (callable(getattr(task, "done", None)) and task.done())
        ]
        for task in pending:
            cancel = getattr(task, "cancel", None)
            if callable(cancel):
                cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._background_tasks.clear()

    async def async_close_client(self) -> None:
        """Bezpečně zavře HTTP sessions API klienta."""
        close = getattr(self._client, "async_close", None)
        if callable(close):
            await close()

    def _get_recorder(self) -> Any:
        """Vrátí instanci HA Recorderu, nebo None pokud komponenta recorder není načtena."""
        components = getattr(getattr(self.hass, "config", None), "components", None)
        if components is not None and "recorder" not in components:
            return None
        try:
            return get_instance(self.hass)
        except KeyError:
            return None

    def set_partner_and_anlage(self, partner: str, anlage: str) -> None:
        """Aktualizuje metadata potřebná pro hodinová data."""
        self._partner = partner
        self._anlage = anlage

    async def _async_update_data(self) -> dict[str, Any]:
        """Stáhne všechna potřebná data z ČEZ API."""
        self._sync_currency_guard()
        previous_data = self.data or {}
        merged_data: dict[str, Any] = dict(previous_data)
        all_fresh = True

        async def _load_dataset(key: str, fetcher: Any) -> None:
            nonlocal all_fresh
            try:
                merged_data[key] = await fetcher()
            except CezInvalidCredentialsError as err:
                # Heslo se změnilo - HA nabídne reauth flow.
                raise ConfigEntryAuthFailed(str(err)) from err
            except CezAuthError as err:
                all_fresh = False
                if key in previous_data:
                    _LOGGER.warning(
                        "Nelze obnovit %s kvůli autentizaci (%s), ponechávám poslední známá data.",
                        key,
                        err,
                    )
                    return
                raise UpdateFailed(f"Chyba autentizace ČEZ: {err}") from err
            except CezApiError as err:
                all_fresh = False
                if key in previous_data:
                    _LOGGER.warning(
                        "Nelze obnovit %s (%s), ponechávám poslední známá data.",
                        key,
                        err,
                    )
                    return
                raise UpdateFailed(f"Chyba ČEZ API: {err}") from err
            except Exception as err:
                all_fresh = False
                if key in previous_data:
                    _LOGGER.warning(
                        "Neočekávaná chyba při obnově %s (%s), ponechávám poslední známá data.",
                        key,
                        err,
                    )
                    return
                raise UpdateFailed(f"Neočekávaná chyba: {err}") from err

        fetch_tasks: list[Awaitable[None]] = []
        if not self._is_production:
            # Historie odečtů (stavVt/stavNt) a HDO spínací signály
            # dávají smysl jen u odběrného místa běžné spotřeby. U
            # výroby/mikrozdroje vrací get_readings registry ODBĚRU
            # téhož elektroměru (issue #30 - tři nezávislé účty,
            # hodnoty do kWh shodné se spotřebním EAN), takže by šlo
            # jen o zbytečné volání API a zavádějící entity; HDO
            # signály výrobní OM nemá vůbec.
            if self._enable_readings:
                fetch_tasks.append(_load_dataset(DATA_READINGS, self._async_fetch_readings))
            if self._enable_hdo:
                fetch_tasks.append(
                    _load_dataset(DATA_SIGNALS, lambda: self._client.get_signals(self._ean))
                )
        if self._enable_outages:
            fetch_tasks.append(_load_dataset(DATA_OUTAGES, lambda: self._client.get_outages(self._ean)))

        if fetch_tasks:
            results = await asyncio.gather(*fetch_tasks, return_exceptions=True)
            auth_error = next((r for r in results if isinstance(r, ConfigEntryAuthFailed)), None)
            if auth_error is not None:
                raise auth_error
            for result in results:
                if isinstance(result, BaseException):
                    raise result

            if not merged_data:
                raise UpdateFailed("ČEZ nevrátil žádná data.")

        if not self._is_production and self._enable_hdo:
            try:
                await self._async_update_hdo_history(merged_data.get(DATA_SIGNALS))
            except Exception:  # noqa: BLE001
                _LOGGER.exception(
                    "Uložení plánu HDO pro rozdělení spotřeby na VT/NT selhalo "
                    "(ostatní senzory tím nejsou dotčeny, issue #49)."
                )

        # Import hodinové/15min spotřeby do dlouhodobých statistik NIKDY
        # nesmí shodit zbytek aktualizace (odečty, HDO, odstávky mají dál
        # fungovat i kdyby se recorder API mezi verzemi HA změnilo, nebo
        # kdyby MEPAS přihlášení zrovna selhalo). Tahle část je nezávislá
        # na 'all_fresh' výše - last_successful_update sleduje portálová
        # data, nebo při vypnutých portálových dotazech / FVE výsledek PND syncu.
        ran_pnd_sync = False
        if self._enable_pnd and self._partner and self._anlage:
            if self._defer_initial_pnd_sync:
                # Při startu HA neblokujeme setup síťovým MEPAS přihlášením ani
                # dotazy do Recorderu - vše dotáhne úloha na pozadí hned po
                # vytvoření platforem.
                self._defer_initial_pnd_sync = False
            else:
                ran_pnd_sync = True
                await self._async_run_pnd_sync(merged_data)
        elif self._enable_pnd:
            _LOGGER.debug(
                "Přeskakuji import hodinové spotřeby - chybí 'partner'/'anlage' "
                "v config entry (stará instalace před touto funkcí, nebo "
                "odběratel bez chytrého elektroměru)."
            )

        if fetch_tasks and all_fresh:
            if self.needs_portal_auth or not ran_pnd_sync or self._last_pnd_sync_ok:
                self.last_successful_update = dt_util.utcnow()
        elif not fetch_tasks and ran_pnd_sync and self._last_pnd_sync_ok:
            self.last_successful_update = dt_util.utcnow()
        self._schedule_save_portal_cache(merged_data)

        return merged_data

    def _build_portal_cache_payload(self, data: dict[str, Any]) -> dict[str, Any]:
        """Sestaví JSON payload lokální cache včetně vypočtených PND souhrnů."""
        return {
            "om_type": self._om_type,
            "last_successful_update": (
                self.last_successful_update.isoformat()
                if self.last_successful_update
                else None
            ),
            "data": dict(data),
            "pnd_snapshot": _serialize_pnd_snapshot(
                last_pnd_timestamp=self.last_pnd_timestamp,
                pnd_total_kwh=self.pnd_total_kwh,
                pnd_first_timestamp=self.pnd_first_timestamp,
                monthly_consumption=self.monthly_consumption,
                last_day_consumption=self.last_day_consumption,
                meter_estimate=self.meter_estimate,
            ),
        }

    def _schedule_save_portal_cache(self, data: dict[str, Any]) -> None:
        """Odloženě uloží poslední portálová data pro rychlý start po restartu HA."""
        snapshot = dict(data)
        self._portal_cache_snapshot = snapshot
        self._portal_cache_dirty = True

        def _payload() -> dict[str, Any]:
            self._portal_cache_dirty = False
            return self._build_portal_cache_payload(snapshot)

        self._portal_cache_store.async_delay_save(_payload, 5)

    async def async_save_portal_cache_now(self, data: dict[str, Any] | None = None) -> None:
        """Okamžitě zapíše cache portálových dat na disk (pro jistotu i při rychlém restartu)."""
        target = data if data is not None else self.data
        if not isinstance(target, dict) or (not target and self.needs_portal_fetch):
            return
        try:
            await self._portal_cache_store.async_save(self._build_portal_cache_payload(target))
            self._portal_cache_dirty = False
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Okamžité uložení cache portálových dat selhalo (%s).", err)

    async def async_flush_stores(self) -> None:
        """Okamžitě uloží rozpracovaná úložiště a zruší čekající async_delay_save."""
        if self._hdo_store_dirty and self._hdo_history is not None:
            try:
                await self._hdo_store.async_save(
                    {"signal": self._hdo_signal, "schedules": dict(self._hdo_history)}
                )
                self._hdo_store_dirty = False
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Flush HDO historie při unloadu selhal (%s).", err)
        if self._pnd_store_dirty:
            try:
                await self._pnd_store.async_save(self._build_pnd_state_payload())
                self._pnd_store_dirty = False
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Flush PND stavu při unloadu selhal (%s).", err)
        if self._portal_cache_dirty:
            target = (
                self._portal_cache_snapshot
                if self._portal_cache_snapshot is not None
                else self.data
            )
            if isinstance(target, dict) and (target or not self.needs_portal_fetch):
                try:
                    await self._portal_cache_store.async_save(
                        self._build_portal_cache_payload(target)
                    )
                    self._portal_cache_dirty = False
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Flush cache portálu při unloadu selhal (%s).", err)

    def _restore_pnd_snapshot(self, snapshot: Any) -> bool:
        """Obnoví PND souhrny čistě z JSON cache bez jakéhokoliv dotazu do Recorderu."""
        if not isinstance(snapshot, dict):
            return False
        last_ts = _parse_utc_iso(snapshot.get("last_pnd_timestamp"))
        if last_ts is not None:
            self.last_pnd_timestamp = last_ts
        raw_total = snapshot.get("pnd_total_kwh")
        if isinstance(raw_total, (int, float)):
            self.pnd_total_kwh = float(raw_total)
        first_ts = _parse_utc_iso(snapshot.get("pnd_first_timestamp"))
        if first_ts is not None:
            self.pnd_first_timestamp = first_ts

        self.monthly_consumption = _deserialize_dict_dates(
            snapshot.get("monthly_consumption"),
            local_dt_keys=("month_start",),
            utc_dt_keys=("data_until",),
        )
        self.last_day_consumption = _deserialize_dict_dates(
            snapshot.get("last_day_consumption"),
            local_dt_keys=("day_start",),
            utc_dt_keys=("data_until",),
        )
        estimate = _deserialize_dict_dates(
            snapshot.get("meter_estimate"),
            utc_dt_keys=("base_time", "data_until"),
        )
        if estimate is not None and isinstance(estimate.get("tariffs"), dict):
            tariffs = dict(estimate["tariffs"])
            last_day = tariffs.get("last_day")
            if isinstance(last_day, dict) and isinstance(last_day.get("date"), str):
                try:
                    last_day_copy = dict(last_day)
                    last_day_copy["date"] = date.fromisoformat(last_day_copy["date"])
                    tariffs["last_day"] = last_day_copy
                except ValueError:
                    tariffs["last_day"] = None
            estimate["tariffs"] = tariffs
        self.meter_estimate = estimate
        return last_ts is not None

    async def async_hydrate_from_cache(self) -> bool:
        """Načte uložená portálová data a PND souhrny čistě z JSON Store.

        Během startu integrace NEVOLÁ síť ani Recorder DB (Recorder bývá při
        bootu HA vytížený a blokuje start o mnoho sekund). Pokud PND snapshot
        v cache ještě chybí, doplní se z Recorderu v úloze na pozadí.
        """
        self.cache_miss_reason = None
        try:
            stored = await self._portal_cache_store.async_load()
        except Exception as err:  # noqa: BLE001
            sanitized = _sanitize_pnd_error(err, self._ean, self._partner)
            _LOGGER.debug("Načtení cache portálových dat selhalo (%s).", sanitized)
            self.cache_miss_reason = f"chyba načtení: {sanitized}"
            return False
        if not isinstance(stored, dict):
            self.cache_miss_reason = "není uložená"
            return False
        if stored.get("om_type") != self._om_type:
            self.cache_miss_reason = f"jiný om_type ({stored.get('om_type')} != {self._om_type})"
            return False
        cached_data = stored.get("data")
        if not isinstance(cached_data, dict) or (not cached_data and self.needs_portal_fetch):
            self.cache_miss_reason = "prázdná data"
            return False
        if not self._is_production and self._enable_hdo and DATA_SIGNALS not in cached_data:
            self.cache_miss_reason = "chybí HDO signály"
            return False
        if not self._is_production and self._enable_readings and DATA_READINGS not in cached_data:
            self.cache_miss_reason = "chybí odečty"
            return False
        if self._enable_outages and DATA_OUTAGES not in cached_data:
            self.cache_miss_reason = "chybí odstávky"
            return False

        self.data = dict(cached_data)
        self.last_successful_update = _parse_utc_iso(stored.get("last_successful_update"))
        self._defer_initial_pnd_sync = False
        if not self._is_production and self._enable_hdo:
            try:
                await self._async_update_hdo_history(self.data.get(DATA_SIGNALS))
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Načtení historie HDO při startu z cache selhalo (%s).", err)
        if self._enable_pnd and self._partner and self._anlage:
            await self._async_load_pnd_state()
            self._restore_pnd_snapshot(stored.get("pnd_snapshot"))
        return True

    async def _async_load_pnd_state(self) -> None:
        """Jednou po startu načte uložené časy PND synchronizace ze Store."""
        if self._pnd_state_loaded:
            return
        self._pnd_state_loaded = True
        try:
            stored = await self._pnd_store.async_load()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Načtení stavu PND synchronizace selhalo (%s).", err)
            return
        if not isinstance(stored, dict):
            return
        if self._last_pnd_fetch is None:
            self._last_pnd_fetch = _parse_utc_iso(stored.get("last_pnd_fetch"))
        if self._last_gap_scan is None:
            self._last_gap_scan = _parse_utc_iso(stored.get("last_gap_scan"))
        if self.pnd_first_timestamp is None:
            self.pnd_first_timestamp = _parse_utc_iso(stored.get("first_timestamp"))
        stored_partner = stored.get("partner")
        partner_matches = (
            not stored_partner
            or not self._partner
            or str(stored_partner) == str(self._partner)
        )
        if partner_matches:
            if self._pnd_device_set_id is None and stored.get("pnd_device_set_id") is not None:
                self._pnd_device_set_id = stored["pnd_device_set_id"]
            if self._pnd_electrometer_id is None and stored.get("pnd_electrometer_id") is not None:
                self._pnd_electrometer_id = stored["pnd_electrometer_id"]

    def _build_pnd_state_payload(self) -> dict[str, Any]:
        """Sestaví JSON payload pro uložení stavu PND synchronizace."""
        return {
            "partner": self._partner or None,
            "last_pnd_fetch": (
                self._last_pnd_fetch.isoformat() if self._last_pnd_fetch else None
            ),
            "last_gap_scan": (
                self._last_gap_scan.isoformat() if self._last_gap_scan else None
            ),
            "first_timestamp": (
                self.pnd_first_timestamp.isoformat()
                if self.pnd_first_timestamp
                else None
            ),
            "pnd_device_set_id": self._pnd_device_set_id,
            "pnd_electrometer_id": self._pnd_electrometer_id,
        }

    def _schedule_save_pnd_state(self) -> None:
        """Odloženě uloží časy PND synchronizace na disk (bez blokování startu)."""
        self._pnd_store_dirty = True

        def _payload() -> dict[str, Any]:
            self._pnd_store_dirty = False
            return self._build_pnd_state_payload()

        self._pnd_store.async_delay_save(_payload, 60)

    async def _async_hydrate_pnd_from_recorder(self, data: dict[str, Any]) -> None:
        """Rychle naplní PND senzory z lokálního Recorderu bez volání MEPAS."""
        await self._async_load_pnd_state()
        statistic_id = self._statistic_id()
        recorder = self._get_recorder()
        if recorder is None:
            return
        try:
            last_stats = await recorder.async_add_executor_job(
                get_last_statistics, self.hass, 1, statistic_id, True, {"start", "sum"}
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Rychlé načtení posledních statistik %s při startu selhalo (%s).",
                _mask_stat_id(statistic_id, self._ean),
                err,
            )
            return
        if last_stats and last_stats.get(statistic_id):
            row = last_stats[statistic_id][0]
            last_known_start = datetime.fromtimestamp(row["start"], tz=timezone.utc)
            self.last_pnd_timestamp = last_known_start + timedelta(hours=1)
            if row.get("sum") is not None:
                self.pnd_total_kwh = float(row["sum"])
        else:
            self.pnd_first_timestamp = None
            return

        await self._async_refresh_pnd_derived_sensors(data)

    async def _async_refresh_pnd_derived_sensors(self, data: dict[str, Any]) -> None:
        """Přepočítá odhad stavu elektroměru a měsíční/denní souhrny z Recorderu."""
        if not self._is_production and self._enable_readings:
            try:
                await self._async_update_meter_estimate(data.get(DATA_READINGS))
            except Exception:  # noqa: BLE001
                self.meter_estimate = None
                _LOGGER.exception(
                    "Výpočet odhadovaného stavu elektroměru selhal "
                    "(ostatní senzory tím nejsou dotčeny, issue #40)."
                )
        else:
            self.meter_estimate = None
        try:
            await self._async_update_monthly_consumption(data.get(DATA_SIGNALS))
        except Exception:  # noqa: BLE001
            self.monthly_consumption = None
            self.last_day_consumption = None
            _LOGGER.exception(
                "Výpočet měsíčních a denních souhrnů selhal "
                "(ostatní senzory tím nejsou dotčeny)."
            )

    async def _async_run_pnd_sync(
        self,
        data: dict[str, Any],
        *,
        skip_derived_if_unchanged: bool = False,
    ) -> bool:
        """Stáhne PND data z MEPAS, zapíše statistiky a aktualizuje odvozené senzory."""
        updated = False
        self._last_pnd_sync_ok = False
        async with self._pnd_lock:
            try:
                updated = await self._async_update_pnd_statistics(data.get(DATA_SIGNALS))
            except CezInvalidCredentialsError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except Exception:  # noqa: BLE001
                self._last_pnd_sync_ok = False
                _LOGGER.exception(
                    "Import hodinové spotřeby (pnd/data) selhal "
                    "(ostatní senzory tím nejsou dotčeny)."
                )
            if not (
                skip_derived_if_unchanged
                and not updated
                and self.monthly_consumption is not None
            ):
                await self._async_refresh_pnd_derived_sensors(data)
        if data or not self.needs_portal_fetch:
            self._schedule_save_portal_cache(data)
        return updated

    async def async_sync_pnd_in_background(self) -> None:
        """Provede úvodní synchronizaci MEPAS/PND na pozadí po startu integrace."""
        if not (self._enable_pnd and self._partner and self._anlage):
            return
        try:
            data = dict(self.data or {})
            # Pokud po studeném startu ještě nejsou naplněné odvozené senzory,
            # rychle je naplníme z lokálního Recorderu ještě před síťovým MEPAS.
            if data:
                await self.async_save_portal_cache_now(data)
            if self.last_pnd_timestamp is None:
                await self._async_hydrate_pnd_from_recorder(data)
                if self.last_pnd_timestamp is not None and self.data is not None:
                    self.async_set_updated_data(self.data)

            status_before = self.pnd_status_info
            last_success_before = self.last_successful_update
            updated = await self._async_run_pnd_sync(
                data, skip_derived_if_unchanged=True
            )
            if not self.needs_portal_fetch and self._last_pnd_sync_ok:
                self.last_successful_update = dt_util.utcnow()
            if (
                updated
                or self.pnd_status_info is not status_before
                or self.last_successful_update != last_success_before
            ) and self.data is not None:
                self.async_set_updated_data(self.data)
            await self.async_save_portal_cache_now(data)
        except asyncio.CancelledError:
            raise
        except ConfigEntryAuthFailed as err:
            _LOGGER.warning(
                "Přihlášení k MEPAS/PND selhalo (%s); spouštím re-autorizaci.", err
            )
            await self.async_handle_auth_failed(err)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Úvodní synchronizace hodinových dat na pozadí selhala.")

    async def _async_fetch_readings(self) -> Any:
        """Historie odečtů s obnovou zastaralého UID (issue #43)."""
        return await self.async_call_with_uid_recovery(self._client.get_readings)

    async def async_call_with_uid_recovery(
        self, fetch: Callable[[str], Awaitable[Any]]
    ) -> Any:
        """Zavolá portálový endpoint adresovaný UID odběrného místa; při
        odmítnutém UID (ZDIP-360) dohledá aktuální UID podle EAN a dotaz
        zopakuje (issue #43).

        Portál může pro stejný EAN časem vrátit jiné UID, než je uložené
        v config entry. Nové UID se použije jen při jednoznačné shodě EAN
        a uloží se až po úspěšném dotazu s ním. Používá se pro historii
        odečtů (spotřeba) i pro detail OM při dohledání 'anlage' na
        pozadí (__init__.py) - výroba/mikrozdroj odečty nestahuje, takže
        by se jinak zastaralé UID u ní nikdy neobnovilo. Prázdné UID
        (neúplná config entry) se dohledá rovnou."""
        if self._uid:
            try:
                return await fetch(self._uid)
            except CezSupplyPointUidRejectedError as err:
                _LOGGER.info(
                    "Portál odmítl uložené UID odběrného místa (ZDIP-360), "
                    "dohledávám aktuální UID podle EAN (issue #43)."
                )
                rejected: Exception | None = err
        else:
            rejected = None
            _LOGGER.info("Config entry nemá UID odběrného místa, dohledávám ho podle EAN.")

        new_uid = await self._client.resolve_supply_point_uid(self._ean)
        if not new_uid:
            raise CezApiError(
                "Portál odmítl uložené UID odběrného místa (ZDIP-360) nebo "
                "chybí a podle EAN se nepodařilo jednoznačně dohledat nové. "
                "Zkontrolujte odběrné místo na dip.cezdistribuce.cz, "
                "případně integraci překonfigurujte (issue #43)."
            ) from rejected
        if new_uid == self._uid:
            _LOGGER.warning(
                "Portál vrací pro EAN stejné UID, a přesto ho odmítá "
                "(ZDIP-360) - nejspíš chybí oprávnění k odběrnému místu "
                "(issue #43)."
            )
            if rejected is not None:
                raise rejected
            raise CezApiError("Portál odmítl UID odběrného místa (issue #43).")
        result = await fetch(new_uid)
        self._uid = new_uid
        _LOGGER.warning(
            "UID odběrného místa se na portálu změnilo; dotaz s novým UID "
            "prošel a nové UID ukládám do konfigurace (issue #43)."
        )
        if self._on_uid_changed is not None:
            self._on_uid_changed(new_uid)
        return result

    # ------------------------------------------------------------------
    # 15min/hodinová spotřeba (appka Proud, MEPAS/AWS Gateway) jako
    # externí dlouhodobé statistiky pro HA Energy Dashboard:
    # - celková spotřeba (cez_distribuce:<ean>_consumption)
    # - spotřeba VT / NT podle plánu HDO (cez_distribuce:<ean>_consumption_vt / _nt)
    # - náklady VT / NT / celkem (cez_distribuce:<ean>_cost_vt / _nt / _total)
    # - dodávka do sítě u FVE (cez_distribuce:<ean>_production)
    # ------------------------------------------------------------------

    def statistic_id_for(self, suffix: str) -> str:
        """ID externí dlouhodobé statistiky pro danou příponu."""
        # DŮLEŽITÉ: statistic_id smí obsahovat jen [a-z0-9_] za dvojtečkou.
        safe_id = re.sub(r"[^a-z0-9_]", "_", self._ean.lower())
        return f"{DOMAIN}:{safe_id}_{suffix}"

    @property
    def statistic_id(self) -> str:
        """ID hlavní dlouhodobé statistiky tohoto odběrného místa
        ("cez_distribuce:<ean>_consumption" / "cez_distribuce:<ean>_production")."""
        return self._statistic_id()

    @property
    def statistic_ids(self) -> dict[str, str]:
        """Mapa všech externích statistik vytvářených pro toto odběrné místo."""
        if not self._enable_pnd:
            return {}
        if self._is_production:
            result = {STATISTIC_PRODUCTION: self.statistic_id_for(STATISTIC_PRODUCTION)}
            if self._enable_costs:
                result[STATISTIC_PRODUCTION_COST] = self.statistic_id_for(
                    STATISTIC_PRODUCTION_COST
                )
            return result
        result: dict[str, str] = {
            STATISTIC_CONSUMPTION: self.statistic_id_for(STATISTIC_CONSUMPTION),
        }
        if self._enable_hdo or self._enable_costs:
            result[STATISTIC_CONSUMPTION_VT] = self.statistic_id_for(STATISTIC_CONSUMPTION_VT)
            result[STATISTIC_CONSUMPTION_NT] = self.statistic_id_for(STATISTIC_CONSUMPTION_NT)
        if self._enable_costs:
            result[STATISTIC_COST_VT] = self.statistic_id_for(STATISTIC_COST_VT)
            result[STATISTIC_COST_NT] = self.statistic_id_for(STATISTIC_COST_NT)
            result[STATISTIC_COST_TOTAL] = self.statistic_id_for(STATISTIC_COST_TOTAL)
        return result

    def _statistic_id(self) -> str:
        suffix = STATISTIC_PRODUCTION if self._is_production else STATISTIC_CONSUMPTION
        return self.statistic_id_for(suffix)

    def _currency(self) -> str:
        """Měna nastavená v Home Assistantu pro nákladové statistiky."""
        currency = getattr(getattr(self.hass, "config", None), "currency", None)
        return str(currency or "CZK").upper()

    @property
    def currency(self) -> str:
        """Veřejná měna pro nákladové senzory."""
        return self._currency()

    def _build_metadata(
        self,
        statistic_id: str,
        stat_name: str,
        *,
        unit_of_measurement: str | None,
        unit_class: str | None,
    ) -> dict[str, Any]:
        return {
            "has_sum": True,
            "mean_type": StatisticMeanType.NONE if StatisticMeanType is not None else 0,
            "name": stat_name,
            "source": DOMAIN,
            "statistic_id": statistic_id,
            "unit_of_measurement": unit_of_measurement,
            # Vyžadováno v HA 2026.11+ (pro měnu je None).
            "unit_class": unit_class,
        }

    async def _async_get_last_statistics_batch(
        self,
        recorder: Any,
        statistic_ids: tuple[str, ...],
        types: set[str],
    ) -> dict[str, list[dict[str, Any]]]:
        """Načte poslední řádek pro více statistik v jediném skoku do executoru."""

        def _fetch_all() -> dict[str, list[dict[str, Any]]]:
            result: dict[str, list[dict[str, Any]]] = {}
            for stat_id in statistic_ids:
                res = get_last_statistics(self.hass, 1, stat_id, True, types)
                if res and res.get(stat_id):
                    result[stat_id] = res[stat_id]
            return result

        return await recorder.async_add_executor_job(_fetch_all)

    async def _async_get_baseline_sum(
        self, recorder: Any, statistic_id: str, before_time: datetime
    ) -> float:
        """Kumulativní `sum` statistiky těsně před `before_time` (0.0 když nic není).

        Rychlá cesta čte jedinou předchozí hodinu; pokud tam je mezera, spadne
        na měsíční dotaz a poslední hodinu v nalezeném měsíci, takže nikdy
        nespadne chybně na 0.0 ani u starších děr.
        """
        prior = await recorder.async_add_executor_job(
            statistics_during_period,
            self.hass,
            before_time - timedelta(hours=1),
            before_time,
            {statistic_id},
            "hour",
            None,
            {"sum"},
        )
        rows = prior.get(statistic_id) if prior else None
        if rows and rows[-1].get("sum") is not None:
            return float(rows[-1]["sum"])

        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        end_before = before_time - timedelta(microseconds=1)
        if end_before <= epoch:
            return 0.0

        monthly = await recorder.async_add_executor_job(
            statistics_during_period,
            self.hass,
            epoch,
            end_before,
            {statistic_id},
            "month",
            None,
            {"sum"},
        )
        month_rows = monthly.get(statistic_id) if monthly else None
        if not month_rows:
            return 0.0
        last_month_start = _stat_row_start(month_rows[-1])
        if last_month_start is not None:
            hourly = await recorder.async_add_executor_job(
                statistics_during_period,
                self.hass,
                last_month_start,
                end_before,
                {statistic_id},
                "hour",
                None,
                {"sum"},
            )
            hour_rows = hourly.get(statistic_id) if hourly else None
            if hour_rows and hour_rows[-1].get("sum") is not None:
                return float(hour_rows[-1]["sum"])
        if month_rows[-1].get("sum") is not None:
            return float(month_rows[-1]["sum"])
        return 0.0

    async def _async_read_stat_rows(
        self,
        recorder: Any,
        statistic_id: str,
        start_time: datetime,
        end_time: datetime | None,
    ) -> list[tuple[datetime, float | None, float | None]]:
        """Načte řádky `(start_utc, state, sum)` z Recorderu pro dané období."""
        rows_by_id = await recorder.async_add_executor_job(
            statistics_during_period,
            self.hass,
            start_time,
            end_time,
            {statistic_id},
            "hour",
            None,
            {"state", "sum"},
        )
        return await self.hass.async_add_executor_job(
            _parse_raw_stat_rows, (rows_by_id or {}).get(statistic_id)
        )

    async def _async_resolve_missing_baselines(
        self,
        recorder: Any,
        writes: list[_PreparedStatWrite],
        *,
        force_write: bool = False,
        precision: int = 4,
    ) -> dict[str, _PreparedStatWrite | None]:
        """Dočte chybějící baseline_sum (při díře těsně před oknem) a dokončí řádky v executoru."""
        resolved: dict[str, _PreparedStatWrite | None] = {
            item.stat_id: item for item in writes
        }
        needing_baseline = [
            item for item in writes if item.needs_baseline_at is not None
        ]
        if not needing_baseline:
            return resolved

        items_with_baselines: list[tuple[_PreparedStatWrite, float]] = []
        for item in needing_baseline:
            assert item.needs_baseline_at is not None
            baseline_sum = await self._async_get_baseline_sum(
                recorder, item.stat_id, item.needs_baseline_at
            )
            items_with_baselines.append((item, baseline_sum))

        rebuilt = await self.hass.async_add_executor_job(
            functools.partial(
                _rebuild_prepared_writes_with_baselines,
                items_with_baselines,
                force_write=force_write,
                precision=precision,
            )
        )
        resolved.update(rebuilt)
        return resolved

    def _write_prepared_stat(
        self, prepared: _PreparedStatWrite | None
    ) -> float | None:
        """Zapíše připravené řádky jedné statistiky do Recorderu na event loopu."""
        if prepared is None:
            return None
        if prepared.rows is None:
            _LOGGER.debug(
                "Statistika %s pro %s je beze změny (%d bodů), přeskakuji zápis do Recorderu.",
                _mask_stat_id(prepared.stat_id, self._ean),
                mask_ean(self._ean),
                prepared.row_count,
            )
            return prepared.final_sum

        metadata = self._build_metadata(
            prepared.stat_id,
            prepared.stat_name,
            unit_of_measurement=prepared.unit_of_measurement,
            unit_class=prepared.unit_class,
        )
        _LOGGER.debug(
            "Importuji %d bodů statistiky %s pro %s (konečná suma=%.4f)",
            len(prepared.rows),
            _mask_stat_id(prepared.stat_id, self._ean),
            mask_ean(self._ean),
            prepared.final_sum or 0.0,
        )
        async_add_external_statistics(self.hass, metadata, prepared.rows)
        return prepared.final_sum

    async def _async_fetch_pnd_portal_chunked(
        self,
        fetch_start: datetime,
        fetch_end: datetime,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Stáhne 15min profil z webového PND portálu v 30denních blocích."""
        if self._pnd_device_set_id is None or self._pnd_electrometer_id is None:
            discover = getattr(self._client, "discover_pnd_portal_ids", None)
            if not callable(discover):
                return [], None
            resolved = await discover(self._ean)
            if resolved is None:
                _LOGGER.warning(
                    "Pro odběrné místo %s se nepodařilo jednoznačně dohledat "
                    "identifikátory PND portálu (idDeviceSet / electrometerId); "
                    "záložní stažení přes webový PND portál přeskočeno.",
                    mask_ean(self._ean),
                )
                return [], None
            self._pnd_device_set_id, self._pnd_electrometer_id = resolved
            self._schedule_save_pnd_state()

        local_tz = (
            dt_util.get_default_time_zone()
            if hasattr(dt_util, "get_default_time_zone")
            else dt_util.now().tzinfo
        )
        all_entries: list[dict[str, Any]] = []
        chunk_start = fetch_start
        max_delta = timedelta(days=PND_PORTAL_MAX_INTERVAL_DAYS)

        while chunk_start < fetch_end:
            chunk_end = min(chunk_start + max_delta, fetch_end)
            local_start = dt_util.as_local(chunk_start).replace(tzinfo=None)
            local_end = dt_util.as_local(chunk_end).replace(tzinfo=None)
            try:
                if self._is_production:
                    primary_assembly = (
                        self._pnd_portal_production_assembly
                        or PND_PORTAL_ASSEMBLY_PRODUCTION
                    )
                    entries: list[dict[str, Any]] = []
                    primary_failed = False
                    try:
                        response = await self._client.get_pnd_portal_profile(
                            self._pnd_device_set_id,
                            self._pnd_electrometer_id,
                            local_start,
                            local_end,
                            production=True,
                            assembly_id=primary_assembly,
                        )
                        entries = await self.hass.async_add_executor_job(
                            functools.partial(
                                portal_profile_to_mepas_entries,
                                response,
                                local_tz,
                                production=True,
                            )
                        )
                    except CezApiError as err:
                        primary_failed = True
                        _LOGGER.debug(
                            "PND portál výroba (assembly=%s) selhalo pro %s .. %s (%s).",
                            primary_assembly,
                            local_start,
                            local_end,
                            _sanitize_pnd_error(err, self._ean, self._partner),
                        )
                    if (
                        self._pnd_portal_production_assembly is None
                        and (primary_failed or not entries)
                    ):
                        try:
                            alt_resp = await self._client.get_pnd_portal_profile(
                                self._pnd_device_set_id,
                                self._pnd_electrometer_id,
                                local_start,
                                local_end,
                                production=True,
                                assembly_id=PND_PORTAL_ASSEMBLY_PRODUCTION_ALT,
                            )
                            alt_entries = await self.hass.async_add_executor_job(
                                functools.partial(
                                    portal_profile_to_mepas_entries,
                                    alt_resp,
                                    local_tz,
                                    production=True,
                                )
                            )
                        except CezApiError as err:
                            alt_entries = []
                            _LOGGER.debug(
                                "PND portál výroba (assembly=%s) selhalo pro %s .. %s (%s).",
                                PND_PORTAL_ASSEMBLY_PRODUCTION_ALT,
                                local_start,
                                local_end,
                                _sanitize_pnd_error(err, self._ean, self._partner),
                            )
                        if alt_entries:
                            self._pnd_portal_production_assembly = (
                                PND_PORTAL_ASSEMBLY_PRODUCTION_ALT
                            )
                            entries = alt_entries
                    elif self._pnd_portal_production_assembly is None and entries:
                        self._pnd_portal_production_assembly = (
                            PND_PORTAL_ASSEMBLY_PRODUCTION
                        )
                    all_entries.extend(entries)
                else:
                    response = await self._client.get_pnd_portal_profile(
                        self._pnd_device_set_id,
                        self._pnd_electrometer_id,
                        local_start,
                        local_end,
                        production=False,
                        assembly_id=PND_PORTAL_ASSEMBLY_CONSUMPTION,
                    )
                    all_entries.extend(
                        await self.hass.async_add_executor_job(
                            functools.partial(
                                portal_profile_to_mepas_entries,
                                response,
                                local_tz,
                                production=False,
                            )
                        )
                    )
            except (asyncio.CancelledError, CezInvalidCredentialsError):
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "PND portál profil pro %s (%s .. %s) selhal (%s), přeskakuji.",
                    mask_ean(self._ean),
                    local_start,
                    local_end,
                    _sanitize_pnd_error(err, self._ean, self._partner),
                )
            chunk_start = chunk_end

        return all_entries, "kW"

    async def _async_update_pnd_statistics(
        self,
        signals_data: Any = None,
        *,
        force_fetch_start: datetime | None = None,
        force_fetch_end: datetime | None = None,
        force_write: bool = False,
    ) -> bool:
        if not self._enable_pnd:
            return False
        self._latest_pnd_batch = {}
        await self._async_load_pnd_state()
        statistic_id = self._statistic_id()
        recorder = self._get_recorder()
        if recorder is None:
            _LOGGER.debug(
                "Recorder není načtený - přeskakuji import hodinových statistik pro %s.",
                mask_ean(self._ean),
            )
            return False
        now = dt_util.utcnow()

        # Zjistíme, zda máme k dispozici plán HDO (nebo jde o jednotarifní OM
        # bez HDO) a zda už v databázi existují tarifní a nákladové statistiky.
        lookup = (
            ScheduleLookup(dict(self._hdo_history or {}))
            if self._enable_hdo
            else ScheduleLookup({})
        )
        is_single_tariff = (
            not self._is_production
            and (
                not self._enable_hdo
                or (
                    not self._hdo_signal
                    and isinstance(signals_data, dict)
                    and not (signals_data.get("signals") or [])
                )
            )
        )
        can_split_tariffs = (
            (not self._is_production)
            and (self._enable_hdo or self._enable_costs)
            and (bool(lookup) or is_single_tariff)
        )
        fallback_all_vt = (not lookup) and is_single_tariff

        vt_stat_id = self.statistic_id_for(STATISTIC_CONSUMPTION_VT)
        nt_stat_id = self.statistic_id_for(STATISTIC_CONSUMPTION_NT)
        cost_vt_stat_id = self.statistic_id_for(STATISTIC_COST_VT)
        cost_nt_stat_id = self.statistic_id_for(STATISTIC_COST_NT)
        cost_total_stat_id = self.statistic_id_for(STATISTIC_COST_TOTAL)
        prod_cost_stat_id = self.statistic_id_for(STATISTIC_PRODUCTION_COST)

        stat_ids_list: list[str] = [statistic_id]
        if self._is_production:
            if self.can_write_costs:
                stat_ids_list.append(prod_cost_stat_id)
        else:
            if self._enable_hdo or self._enable_costs:
                stat_ids_list.extend((vt_stat_id, nt_stat_id))
            if self.can_write_costs:
                stat_ids_list.extend((cost_vt_stat_id, cost_nt_stat_id, cost_total_stat_id))
        stat_ids_to_check = tuple(stat_ids_list)
        last_stats = await self._async_get_last_statistics_batch(
            recorder, stat_ids_to_check, {"start", "sum"}
        )
        has_existing_data = bool(last_stats.get(statistic_id))
        has_prod_cost_stats = (
            bool(last_stats.get(prod_cost_stat_id))
            if (self._is_production and self.can_write_costs)
            else False
        )
        has_vt_stats = bool(last_stats.get(vt_stat_id)) if not self._is_production else False
        has_nt_stats = bool(last_stats.get(nt_stat_id)) if not self._is_production else False
        has_cost_vt_stats = (
            bool(last_stats.get(cost_vt_stat_id))
            if (not self._is_production and self.can_write_costs)
            else False
        )
        has_cost_nt_stats = (
            bool(last_stats.get(cost_nt_stat_id))
            if (not self._is_production and self.can_write_costs)
            else False
        )
        has_cost_total_stats = (
            bool(last_stats.get(cost_total_stat_id))
            if (not self._is_production and self.can_write_costs)
            else False
        )
        has_all_cost_stats = (
            has_cost_vt_stats and has_cost_nt_stats and has_cost_total_stats
        )

        backfill_floor = (now - timedelta(days=365 * MAX_BACKFILL_YEARS)).replace(
            minute=0, second=0, microsecond=0
        )

        needs_tariff_backfill = can_split_tariffs and (not has_vt_stats or not has_nt_stats)
        needs_cost_backfill = (
            (self.can_write_costs and not has_prod_cost_stats)
            if self._is_production
            else (self.can_write_costs and can_split_tariffs and not has_all_cost_stats)
        )
        if has_existing_data:
            row = last_stats[statistic_id][0]
            # 'start' z get_last_statistics je epoch sekundy (float).
            last_known_start = datetime.fromtimestamp(row["start"], tz=timezone.utc)
            self.last_pnd_timestamp = last_known_start + timedelta(hours=1)
            # Kumulativní součet z DB hned po startu (a v cyklech, kdy
            # nepřijde nic nového) - entita "Celková dodávka do sítě"
            # nemá čekat na první nový hodinový bod (issue #30).
            if row.get("sum") is not None:
                self.pnd_total_kwh = float(row["sum"])
            if self.pnd_first_timestamp is None:
                self.pnd_first_timestamp = await self._async_find_first_statistic_start(
                    recorder, statistic_id, now
                )
                if self.pnd_first_timestamp is not None:
                    self._schedule_save_pnd_state()

            # Pokud už máme kompletní data až do dnešní lokální půlnoci a
            # žádná statistika nechybí, není nutné dotazovat MEPAS každou hodinu
            # (ČEZ publikuje celý včerejší den typicky jednou denně v noci).
            today_midnight_utc = (
                dt_util.now()
                .replace(hour=0, minute=0, second=0, microsecond=0)
                .astimezone(timezone.utc)
            )
            if (
                force_fetch_start is None
                and not needs_tariff_backfill
                and not needs_cost_backfill
                and self.last_pnd_timestamp >= today_midnight_utc
                and self._last_pnd_fetch is not None
                and (now - self._last_pnd_fetch)
                < timedelta(hours=PND_FRESH_POLL_INTERVAL_HOURS)
            ):
                _LOGGER.debug(
                    "Hodinová data pro %s jsou aktuální do %s (poslední dotaz %s), "
                    "přeskakuji zbytečný dotaz na MEPAS.",
                    mask_ean(self._ean),
                    self.last_pnd_timestamp.isoformat(),
                    self._last_pnd_fetch.isoformat(),
                )
                self._last_pnd_sync_ok = True
                return False
            # Vždy se ohlédneme aspoň PND_TRAILING_SAFETY_DAYS zpátky, ne
            # jen od posledního naimportovaného bodu dál - ČEZ občas
            # doplňuje historii nespolehlivě (den vrátí prázdno, další den
            # rovnou jen nejnovější bod bez zpětného doplnění mezery), bez
            # tohohle by taková díra ve statistikách zůstala navždy.
            fetch_start = min(
                last_known_start + timedelta(hours=1),
                now - timedelta(days=PND_TRAILING_SAFETY_DAYS),
            )
            # Díry STARŠÍ než přeimportovací okno (issue #40) - ČEZ data
            # občas doplní později než za PND_TRAILING_SAFETY_DAYS. Chyba
            # kontroly nesmí shodit běžný import.
            if force_fetch_start is None:
                try:
                    gap_start = await self._async_find_old_statistic_gap(
                        recorder, statistic_id, now, fetch_start
                    )
                except Exception as err:  # noqa: BLE001
                    gap_start = None
                    _LOGGER.debug("Kontrola děr ve statistice selhala (%s).", err)
                if gap_start is not None and gap_start < fetch_start:
                    fetch_start = gap_start

            # Upgrade stávající instalace: celková spotřeba už v DB je, ale
            # rozdělené statistiky VT/NT ještě neexistují -> natáhneme jednou
            # 15min historii zpětně od začátku dostupné historie, aby měly VT/NT
            # i náklady stejnou historii a 15min přesnost.
            if needs_tariff_backfill:
                tariff_backfill_start = (
                    max(self.pnd_first_timestamp, backfill_floor)
                    if self.pnd_first_timestamp is not None
                    else backfill_floor
                )
                if tariff_backfill_start < fetch_start:
                    fetch_start = tariff_backfill_start
                    _LOGGER.info(
                        "Statistiky VT/NT (%s, %s) zatím neexistují - spouštím "
                        "jednorázové zpětné doplnění 15min dat od %s.",
                        _mask_stat_id(vt_stat_id, self._ean),
                        _mask_stat_id(nt_stat_id, self._ean),
                        dt_util.as_local(fetch_start).isoformat(),
                    )
        else:
            self.pnd_first_timestamp = None
            fetch_start = backfill_floor
            _LOGGER.info(
                "Žádné dřívější statistiky pro %s - zkouším dohledat historii "
                "až %d let zpátky (kolik reálně existuje, závisí na tom, "
                "odkdy máš chytrý elektroměr).",
                _mask_stat_id(statistic_id, self._ean),
                MAX_BACKFILL_YEARS,
            )

        if force_fetch_start is not None:
            fetch_start = max(force_fetch_start, backfill_floor)

        # Zarovnat na začátek celé hodiny, aby u 15min dat nebyly oříznuté
        # první čtvrthodiny a celá hraniční hodina se zbytečně nezahodila.
        fetch_start = fetch_start.replace(minute=0, second=0, microsecond=0)
        fetch_end = min(force_fetch_end, now) if force_fetch_end is not None else now
        if fetch_start >= fetch_end:
            return False

        # Diagnostika pnd/status (issue #30) - až tady (po kontrole čerstvosti),
        # aby při přeskočeném dotazu na MEPAS zbytečně nespouštěla login_mepas().
        # Nikdy nesmí zablokovat/shodit reálný import dat.
        try:
            await self._async_log_pnd_status()
        except CezInvalidCredentialsError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Diagnostika pnd/status selhala (%s), pokračuji.", err)

        used_assembly_code = self._assembly_code
        chunk_errors: list[Exception] = []

        def _log_chunk_error(chunk_start: datetime, chunk_end: datetime, err: Exception) -> None:
            chunk_errors.append(err)
            _LOGGER.debug(
                "pnd/data (assemblyCode=%s) pro okno %s .. %s selhalo (%s), přeskakuji.",
                used_assembly_code,
                chunk_start,
                chunk_end,
                _sanitize_pnd_error(err, self._ean, self._partner),
            )

        raw_points, unit = await fetch_pnd_chunked(
            self._client,
            self._partner,
            self._ean,
            fetch_start,
            fetch_end,
            used_assembly_code,
            pnd_max_interval_days_for(used_assembly_code),
            on_chunk_error=_log_chunk_error,
            stop_on_forbidden=True,
            fatal_exceptions=(CezInvalidCredentialsError,),
        )

        mepas_forbidden = any(
            isinstance(err, CezMepasForbiddenError)
            or getattr(err, "status_code", None) == 403
            for err in chunk_errors
        )

        # Automatický fallback z 15min ("03") na hodinová data ("05"), pokud
        # pro dané odběrné místo 15min profil selhal na všech oknech.
        if (
            not raw_points
            and chunk_errors
            and not self._is_production
            and used_assembly_code == PND_ASSEMBLY_15MIN
            and (
                not mepas_forbidden
                or (
                    isinstance(self.pnd_status_info, dict)
                    and PND_ASSEMBLY_HOURLY
                    in (self.pnd_status_info.get("codes_found") or ())
                )
            )
        ):
            _LOGGER.warning(
                "Stažení 15min dat (assemblyCode=%s) pro %s selhalo (%s) - "
                "zkouším záložní hodinová data (assemblyCode=%s).",
                used_assembly_code,
                mask_ean(self._ean),
                _sanitize_pnd_error(chunk_errors[-1], self._ean, self._partner),
                PND_ASSEMBLY_HOURLY,
            )
            used_assembly_code = PND_ASSEMBLY_HOURLY
            chunk_errors.clear()
            raw_points, unit = await fetch_pnd_chunked(
                self._client,
                self._partner,
                self._ean,
                fetch_start,
                fetch_end,
                used_assembly_code,
                pnd_max_interval_days_for(used_assembly_code),
                on_chunk_error=_log_chunk_error,
                stop_on_forbidden=True,
                fatal_exceptions=(CezInvalidCredentialsError,),
            )
            mepas_forbidden = mepas_forbidden or any(
                isinstance(err, CezMepasForbiddenError)
                or getattr(err, "status_code", None) == 403
                for err in chunk_errors
            )

        if raw_points:
            self.pnd_data_source = "mepas"
        elif (
            chunk_errors
            and mepas_forbidden
            and callable(getattr(self._client, "get_pnd_portal_profile", None))
        ):
            log_fn = (
                _LOGGER.debug
                if self._mepas_403_fallback_logged
                else _LOGGER.warning
            )
            log_fn(
                "MEPAS pnd/data odmítl přístup HTTP 403 pro %s (%s) - "
                "zkouším záložní stažení přes webový PND portál (pnd.cezdistribuce.cz).",
                mask_ean(self._ean),
                _sanitize_pnd_error(chunk_errors[-1], self._ean, self._partner),
            )
            self._mepas_403_fallback_logged = True
            try:
                portal_points, portal_unit = await self._async_fetch_pnd_portal_chunked(
                    fetch_start, fetch_end
                )
            except CezInvalidCredentialsError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Záložní stažení přes webový PND portál pro %s selhalo (%s); "
                    "ostatní senzory zůstávají funkční.",
                    mask_ean(self._ean),
                    _sanitize_pnd_error(err, self._ean, self._partner),
                )
                portal_points, portal_unit = [], None
            if portal_points:
                raw_points = portal_points
                unit = portal_unit
                used_assembly_code = "pnd_portal"
                self.pnd_data_source = "pnd_portal"

        if force_fetch_end is None:
            self._last_pnd_fetch = now
            self._schedule_save_pnd_state()

        if not raw_points:
            if chunk_errors:
                # Všechna okna selhala (typicky opakovaný 403 z MEPAS/AWS
                # Gateway) - statistika "{DOMAIN}:<ean>_consumption/_production"
                # se tedy tenhle cyklus nevytvoří/neaktualizuje vůbec (viz
                # issue #24 - "Nemam eventu"). Bez tohoto varování to bylo
                # vidět jen v DEBUG logu, takže si toho uživatel běžně nevšiml.
                self._last_pnd_sync_ok = False
                _LOGGER.warning(
                    "Import hodinových dat (ean=%s, "
                    "assemblyCode=%s, %s) selhal pro všech %d stažených "
                    "oken - statistika '%s' se v tomto cyklu "
                    "nevytvoří/neaktualizuje. Poslední chyba: %s "
                    "(viz i pnd/status výše v logu - issue #30).",
                    mask_ean(self._ean),
                    used_assembly_code,
                    "výroba" if self._is_production else "spotřeba",
                    len(chunk_errors),
                    _mask_stat_id(statistic_id, self._ean),
                    _sanitize_pnd_error(chunk_errors[-1], self._ean, self._partner),
                )
                return False
            self._last_pnd_sync_ok = True
            return False

        # Bezpečnostní pojistka (issue #24): krok dat odvozujeme přímo
        # z časových značek odpovědi, ne jen z assemblyCode. Veškeré těžké
        # zpracování (parsování, rozpad VT/NT, výpočet nákladů, sestavení řádků)
        # běží synchronně v executoru, aby nikdy neblokovalo event loop HA.
        expected_interval = (
            15
            if used_assembly_code == "pnd_portal"
            else PND_INTERVAL_MINUTES_BY_ASSEMBLY.get(
                used_assembly_code, self._assembly_interval_minutes
            )
        )
        debug_enabled = _LOGGER.isEnabledFor(logging.DEBUG)
        currency = self._currency()
        price_schedule_snapshot = list(self._price_schedule)

        existing_stat_ids: set[str] = set()
        if has_existing_data:
            existing_stat_ids.add(statistic_id)
        if self._is_production:
            if has_prod_cost_stats:
                existing_stat_ids.add(prod_cost_stat_id)
        elif can_split_tariffs:
            if has_vt_stats:
                existing_stat_ids.add(vt_stat_id)
            if has_nt_stats:
                existing_stat_ids.add(nt_stat_id)
            if has_cost_vt_stats:
                existing_stat_ids.add(cost_vt_stat_id)
            if has_cost_nt_stats:
                existing_stat_ids.add(cost_nt_stat_id)
            if has_cost_total_stats:
                existing_stat_ids.add(cost_total_stat_id)

        all_target_stats_empty = not existing_stat_ids
        parsed = await self.hass.async_add_executor_job(
            functools.partial(
                _process_pnd_raw_batch,
                raw_points=raw_points,
                unit=unit,
                expected_interval=expected_interval,
                fetch_start=fetch_start,
                fetch_end=fetch_end,
                trim_trailing_zeros=(
                    force_fetch_end is None or fetch_end >= now - timedelta(hours=6)
                ),
                include_debug_summary=debug_enabled,
                ean=self._ean,
                is_production=self._is_production,
                can_split_tariffs=can_split_tariffs,
                fallback_all_vt=fallback_all_vt,
                can_write_costs=self.can_write_costs,
                currency=currency,
                price_vt=self._price_vt,
                price_nt=self._price_nt,
                price_production=self._price_production,
                price_schedule=price_schedule_snapshot,
                lookup=lookup,
                to_local=dt_util.as_local,
                statistic_id=statistic_id,
                prod_cost_stat_id=prod_cost_stat_id,
                vt_stat_id=vt_stat_id,
                nt_stat_id=nt_stat_id,
                cost_vt_stat_id=cost_vt_stat_id,
                cost_nt_stat_id=cost_nt_stat_id,
                cost_total_stat_id=cost_total_stat_id,
                all_target_stats_empty=all_target_stats_empty,
                force_write=force_write,
            )
        )

        if parsed.interval_minutes != expected_interval:
            _LOGGER.warning(
                "pnd/data pro %s (assemblyCode=%s): krok dat podle časových "
                "značek je %d min, ne předpokládaných %d min - používám "
                "odvozenou hodnotu (issue #24).",
                mask_ean(self._ean),
                used_assembly_code,
                parsed.interval_minutes,
                expected_interval,
            )

        if debug_enabled:
            if parsed.debug_summary_json is not None:
                _LOGGER.debug(
                    "pnd/data souhrn pro %s (assemblyCode=%s, okno %s .. %s): %s",
                    mask_ean(self._ean),
                    used_assembly_code,
                    fetch_start.isoformat(),
                    fetch_end.isoformat(),
                    parsed.debug_summary_json,
                )
            elif parsed.debug_summary_error is not None:
                _LOGGER.debug(
                    "Souhrn pnd/data se nepodařil (%s).", parsed.debug_summary_error
                )

        if parsed.trimmed:
            _LOGGER.debug(
                "Ořezán souvislý 'ocas' %d nulových (zatím neúplných) "
                "záznamů z konce pro %s.",
                parsed.trimmed,
                mask_ean(self._ean),
            )
        if not parsed.hourly_buckets:
            self._last_pnd_sync_ok = True
            return False

        assert parsed.oldest_hour_start is not None
        assert parsed.newest_hour_start is not None
        oldest_hour_start = parsed.oldest_hour_start
        newest_hour_start = parsed.newest_hour_start

        if parsed.ready_plan is not None:
            plan = parsed.ready_plan
        else:
            needs_prior_prod = (
                self._is_production
                and self.can_write_costs
                and not has_prod_cost_stats
                and has_existing_data
                and self.pnd_first_timestamp is not None
                and self.pnd_first_timestamp < oldest_hour_start
            )
            needs_older_total = (
                (not self._is_production)
                and can_split_tariffs
                and (not has_vt_stats or not has_nt_stats)
                and has_existing_data
                and self.pnd_first_timestamp is not None
                and self.pnd_first_timestamp < oldest_hour_start
            )
            needs_prior_vt_nt = (
                (not self._is_production)
                and can_split_tariffs
                and self.can_write_costs
                and not has_all_cost_stats
                and has_vt_stats
                and has_nt_stats
                and self.pnd_first_timestamp is not None
                and self.pnd_first_timestamp < oldest_hour_start
            )
            if (
                (needs_prior_prod or needs_older_total or needs_prior_vt_nt)
                and self.pnd_first_timestamp is not None
            ):
                prefetch_start = min(
                    oldest_hour_start, self.pnd_first_timestamp
                ) - timedelta(hours=1)
            else:
                prefetch_start = oldest_hour_start - timedelta(hours=1)

            # Jediný hromadný DB dotaz pro všechny existující statistiky v okně
            # namísto 3 sekvenčních dotazů na každou z 6 statistik (= 18 dotazů).
            raw_prefetched = await recorder.async_add_executor_job(
                statistics_during_period,
                self.hass,
                prefetch_start,
                None,
                existing_stat_ids,
                "hour",
                None,
                {"state", "sum"},
            )
            plan = await self.hass.async_add_executor_job(
                functools.partial(
                    _build_pnd_write_plan,
                    ean=self._ean,
                    is_production=self._is_production,
                    can_split_tariffs=can_split_tariffs,
                    fallback_all_vt=fallback_all_vt,
                    can_write_costs=self.can_write_costs,
                    currency=currency,
                    price_vt=self._price_vt,
                    price_nt=self._price_nt,
                    price_production=self._price_production,
                    price_schedule=price_schedule_snapshot,
                    lookup=lookup,
                    to_local=dt_util.as_local,
                    statistic_id=statistic_id,
                    prod_cost_stat_id=prod_cost_stat_id,
                    vt_stat_id=vt_stat_id,
                    nt_stat_id=nt_stat_id,
                    cost_vt_stat_id=cost_vt_stat_id,
                    cost_nt_stat_id=cost_nt_stat_id,
                    cost_total_stat_id=cost_total_stat_id,
                    has_existing_data=has_existing_data,
                    has_prod_cost_stats=has_prod_cost_stats,
                    has_vt_stats=has_vt_stats,
                    has_nt_stats=has_nt_stats,
                    has_cost_vt_stats=has_cost_vt_stats,
                    has_cost_nt_stats=has_cost_nt_stats,
                    has_cost_total_stats=has_cost_total_stats,
                    has_all_cost_stats=has_all_cost_stats,
                    pnd_first_timestamp=self.pnd_first_timestamp,
                    hourly_buckets=parsed.hourly_buckets,
                    oldest_hour_start=oldest_hour_start,
                    hourly_vt=parsed.hourly_vt,
                    hourly_nt=parsed.hourly_nt,
                    raw_prefetched=raw_prefetched,
                    force_write=force_write,
                )
            )

        all_prepared = [
            item
            for item in (plan.primary_write, *plan.tariff_writes, *plan.cost_writes)
            if item is not None
        ]
        resolved_by_id = await self._async_resolve_missing_baselines(
            recorder, all_prepared, force_write=force_write
        )

        # 'last_pnd_timestamp' (diagnostická entita) se aktualizuje AŽ PO
        # úspěšném zápisu, ne dřív - kdyby async_add_external_statistics
        # selhalo (výjimka), diagnostická entita nemá lhát, že máme data,
        # která ve skutečnosti neproběhla. Skutečný zdroj pravdy pro
        # fetch_start příštího běhu je vždy get_last_statistics().
        final_total = self._write_prepared_stat(resolved_by_id.get(statistic_id))
        new_last_ts = newest_hour_start + timedelta(hours=1)
        if self.last_pnd_timestamp is None or new_last_ts > self.last_pnd_timestamp:
            self.last_pnd_timestamp = new_last_ts
        if final_total is not None:
            self.pnd_total_kwh = final_total
        if self.pnd_first_timestamp is None or oldest_hour_start < self.pnd_first_timestamp:
            self.pnd_first_timestamp = oldest_hour_start
            self._schedule_save_pnd_state()

        self._latest_pnd_batch.update(plan.primary_batch)
        self._last_pnd_sync_ok = True

        if self._is_production:
            if plan.cost_writes:
                for item in plan.cost_writes:
                    self._write_prepared_stat(resolved_by_id.get(item.stat_id))
                self._latest_pnd_batch.update(plan.cost_batch)
            return True

        if not can_split_tariffs:
            _LOGGER.debug(
                "Přeskakuji zápis statistik VT/NT a nákladů pro %s - zatím "
                "chybí plán HDO z portálu.",
                mask_ean(self._ean),
            )
            return True

        if not plan.tariff_writes:
            return True

        for item in plan.tariff_writes:
            self._write_prepared_stat(resolved_by_id.get(item.stat_id))
        self._latest_pnd_batch.update(plan.tariff_batch)

        if plan.cost_writes:
            for item in plan.cost_writes:
                self._write_prepared_stat(resolved_by_id.get(item.stat_id))
            self._latest_pnd_batch.update(plan.cost_batch)
        return True

    async def async_recalculate_statistics(
        self,
        *,
        days: int = 30,
        recalculate_costs_only: bool = False,
        start_date: date | None = None,
        end_date: date | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Zpětně přepočítá statistiky VT/NT, náklady nebo kompenzaci za dodávku.

        Volá se ze služby `cez_distribuce.recalculate_statistics` (např. po změně
        cen, cenového kalendáře nebo HDO signálu). Podporuje relativní `days` i
        přesné kalendářové rozmezí `start_date`..`end_date` a bezpečný náhled
        `dry_run=True` bez zápisu do databáze Recorderu.
        """
        masked = mask_ean(self._ean)
        if not self._enable_pnd:
            return {
                "ean": masked,
                "status": "skipped",
                "reason": "pnd_disabled",
                "dry_run": dry_run,
            }
        recorder = self._get_recorder()
        if recorder is None:
            return {
                "ean": masked,
                "status": "skipped",
                "reason": "recorder_unavailable",
                "dry_run": dry_run,
            }

        async with self._pnd_lock:
            self._sync_currency_guard()
            now = dt_util.utcnow()
            if start_date is not None and end_date is not None:
                local_tz = _default_local_tz()
                start_local = datetime(
                    start_date.year, start_date.month, start_date.day, 0, 0, 0, tzinfo=local_tz
                )
                end_exclusive_day = end_date + timedelta(days=1)
                end_local = datetime(
                    end_exclusive_day.year,
                    end_exclusive_day.month,
                    end_exclusive_day.day,
                    0,
                    0,
                    0,
                    tzinfo=local_tz,
                )
                start_utc = start_local.astimezone(timezone.utc)
                end_utc: datetime | None = end_local.astimezone(timezone.utc)
            else:
                clamped_days = max(1, min(int(days), 365 * MAX_BACKFILL_YEARS))
                start_utc = (now - timedelta(days=clamped_days)).replace(
                    minute=0, second=0, microsecond=0
                )
                end_utc = None

            signals_data = (self.data or {}).get(DATA_SIGNALS)
            currency = self._currency()
            price_schedule_snapshot = list(self._price_schedule)
            base_summary: dict[str, Any] = {
                "ean": masked,
                "is_production": self._is_production,
                "dry_run": dry_run,
                "recalculate_costs_only": recalculate_costs_only,
                "start": start_utc.isoformat(),
                "end": end_utc.isoformat() if end_utc is not None else now.isoformat(),
                "currency": currency,
            }

            if self._is_production:
                if recalculate_costs_only:
                    if not self._enable_costs:
                        return {**base_summary, "status": "skipped", "reason": "costs_disabled"}
                    if self._currency_mismatch is not None:
                        return {
                            **base_summary,
                            "status": "skipped",
                            "reason": f"currency_mismatch:{self._currency_mismatch}",
                        }
                    prod_stat_id = self.statistic_id_for(STATISTIC_PRODUCTION)
                    prod_cost_id = self.statistic_id_for(STATISTIC_PRODUCTION_COST)
                    prefetch_start = start_utc - timedelta(hours=1)
                    raw_prefetched = await recorder.async_add_executor_job(
                        statistics_during_period,
                        self.hass,
                        prefetch_start,
                        None,
                        {prod_stat_id, prod_cost_id},
                        "hour",
                        None,
                        {"state", "sum"},
                    )
                    recalc_res = await self.hass.async_add_executor_job(
                        functools.partial(
                            _recalculate_production_costs_sync,
                            ean=self._ean,
                            prod_stat_id=prod_stat_id,
                            prod_cost_id=prod_cost_id,
                            raw_prefetched=raw_prefetched,
                            start_utc=start_utc,
                            end_utc=end_utc,
                            price_production=self._price_production,
                            price_schedule=price_schedule_snapshot,
                            currency=currency,
                            to_local=dt_util.as_local,
                            dry_run=dry_run,
                        )
                    )
                    if recalc_res is None:
                        _LOGGER.warning(
                            "Přepočet kompenzace pro %s: v zadaném období neexistují statistiky dodávky.",
                            masked,
                        )
                        return {
                            **base_summary,
                            "status": "skipped",
                            "reason": "no_source_statistics",
                            "hours": 0,
                        }
                    summary_fields, prod_costs, prepared_write = recalc_res
                    summary = {
                        **base_summary,
                        "status": "preview" if dry_run else "completed",
                        **summary_fields,
                    }
                    if dry_run:
                        return summary
                    if prepared_write is not None:
                        resolved = await self._async_resolve_missing_baselines(
                            recorder, [prepared_write]
                        )
                        self._write_prepared_stat(resolved.get(prepared_write.stat_id))
                    self._latest_pnd_batch = {
                        STATISTIC_PRODUCTION_COST: dict(prod_costs),
                    }
                    await self._async_update_monthly_consumption(signals_data)
                    if self.data is not None:
                        self.async_set_updated_data(self.data)
                    return summary

                if dry_run:
                    prod_stat_id = self.statistic_id_for(STATISTIC_PRODUCTION)
                    existing = await self._async_read_stat_rows(
                        recorder, prod_stat_id, start_utc, end_utc
                    )
                    return {
                        **base_summary,
                        "status": "preview",
                        "hours": len(existing),
                    }
                if not (self._partner and self._anlage):
                    _LOGGER.warning(
                        "Přepočet statistik pro %s nelze spustit - chybí metadata partner/anlage.",
                        masked,
                    )
                    return {**base_summary, "status": "skipped", "reason": "missing_metadata"}
                try:
                    await self._async_update_pnd_statistics(
                        signals_data,
                        force_fetch_start=start_utc,
                        force_fetch_end=end_utc,
                    )
                except CezInvalidCredentialsError as err:
                    raise ConfigEntryAuthFailed(str(err)) from err
                await self._async_update_monthly_consumption(signals_data)
                if self.data is not None:
                    self.async_set_updated_data(self.data)
                batch_summary = await self.hass.async_add_executor_job(
                    functools.partial(
                        _summarize_pnd_batch_sync,
                        dict(self._latest_pnd_batch),
                        start_utc,
                        end_utc,
                        is_production=True,
                    )
                )
                return {
                    **base_summary,
                    "status": (
                        "completed"
                        if (self._last_pnd_sync_ok or batch_summary["hours"] > 0)
                        else "failed"
                    ),
                    **batch_summary,
                }

            if recalculate_costs_only:
                if not self._enable_costs:
                    return {**base_summary, "status": "skipped", "reason": "costs_disabled"}
                if self._currency_mismatch is not None:
                    return {
                        **base_summary,
                        "status": "skipped",
                        "reason": f"currency_mismatch:{self._currency_mismatch}",
                    }
                vt_stat_id = self.statistic_id_for(STATISTIC_CONSUMPTION_VT)
                nt_stat_id = self.statistic_id_for(STATISTIC_CONSUMPTION_NT)
                cost_vt_id = self.statistic_id_for(STATISTIC_COST_VT)
                cost_nt_id = self.statistic_id_for(STATISTIC_COST_NT)
                cost_total_id = self.statistic_id_for(STATISTIC_COST_TOTAL)

                prefetch_start = start_utc - timedelta(hours=1)
                raw_prefetched = await recorder.async_add_executor_job(
                    statistics_during_period,
                    self.hass,
                    prefetch_start,
                    None,
                    {vt_stat_id, nt_stat_id, cost_vt_id, cost_nt_id, cost_total_id},
                    "hour",
                    None,
                    {"state", "sum"},
                )
                recalc_cons = await self.hass.async_add_executor_job(
                    functools.partial(
                        _recalculate_consumption_costs_sync,
                        ean=self._ean,
                        vt_stat_id=vt_stat_id,
                        nt_stat_id=nt_stat_id,
                        cost_vt_id=cost_vt_id,
                        cost_nt_id=cost_nt_id,
                        cost_total_id=cost_total_id,
                        raw_prefetched=raw_prefetched,
                        start_utc=start_utc,
                        end_utc=end_utc,
                        price_vt=self._price_vt,
                        price_nt=self._price_nt,
                        price_schedule=price_schedule_snapshot,
                        currency=currency,
                        to_local=dt_util.as_local,
                        dry_run=dry_run,
                    )
                )
                if recalc_cons is None:
                    _LOGGER.warning(
                        "Přepočet nákladů pro %s: v zadaném období neexistují "
                        "statistiky VT/NT.",
                        masked,
                    )
                    return {
                        **base_summary,
                        "status": "skipped",
                        "reason": "no_source_statistics",
                        "hours": 0,
                    }
                summary_fields, cost_batch, prepared_writes = recalc_cons
                summary = {
                    **base_summary,
                    "status": "preview" if dry_run else "completed",
                    **summary_fields,
                }
                if dry_run:
                    return summary
                resolved = await self._async_resolve_missing_baselines(
                    recorder, prepared_writes
                )
                for item in prepared_writes:
                    self._write_prepared_stat(resolved.get(item.stat_id))
                self._latest_pnd_batch = cost_batch
            else:
                if dry_run:
                    existing = await self._async_read_stat_rows(
                        recorder, self._statistic_id(), start_utc, end_utc
                    )
                    return {
                        **base_summary,
                        "status": "preview",
                        "hours": len(existing),
                    }
                if not (self._partner and self._anlage):
                    _LOGGER.warning(
                        "Přepočet statistik pro %s nelze spustit - chybí metadata partner/anlage.",
                        masked,
                    )
                    return {**base_summary, "status": "skipped", "reason": "missing_metadata"}
                try:
                    await self._async_update_pnd_statistics(
                        signals_data,
                        force_fetch_start=start_utc,
                        force_fetch_end=end_utc,
                    )
                except CezInvalidCredentialsError as err:
                    raise ConfigEntryAuthFailed(str(err)) from err
                await self._async_update_meter_estimate((self.data or {}).get(DATA_READINGS))
                batch_summary = await self.hass.async_add_executor_job(
                    functools.partial(
                        _summarize_pnd_batch_sync,
                        dict(self._latest_pnd_batch),
                        start_utc,
                        end_utc,
                        is_production=False,
                    )
                )
                summary = {
                    **base_summary,
                    "status": (
                        "completed"
                        if (self._last_pnd_sync_ok or batch_summary["hours"] > 0)
                        else "failed"
                    ),
                    **batch_summary,
                }

            await self._async_update_monthly_consumption(signals_data)
            if self.data is not None:
                self.async_set_updated_data(self.data)
            return summary

    async def _async_find_old_statistic_gap(
        self,
        recorder: Any,
        statistic_id: str,
        now: datetime,
        fetch_start: datetime,
    ) -> datetime | None:
        """Najde nejstarší díru ve statistice před `fetch_start` (issue #40).

        Díra = chybějící hodina nebo (jen u spotřeby) delší běh hodin
        s přesně 0 kWh. Projde se nejvýš PND_GAP_SCAN_DAYS dní zpátky a
        nejvýš jednou za PND_GAP_REPAIR_INTERVAL_HOURS - pokud ČEZ data
        pro díru opravdu nemá (výpadek, elektroměr bez dat), nemá se
        stahovat znovu každou hodinu.
        """
        if self._last_gap_scan is not None and now - self._last_gap_scan < timedelta(
            hours=PND_GAP_REPAIR_INTERVAL_HOURS
        ):
            return None
        self._last_gap_scan = now
        self._schedule_save_pnd_state()

        scan_start = now - timedelta(days=PND_GAP_SCAN_DAYS)
        if scan_start >= fetch_start:
            return None
        rows_by_id = await recorder.async_add_executor_job(
            statistics_during_period,
            self.hass,
            scan_start,
            fetch_start,
            {statistic_id},
            "hour",
            None,
            {"state"},
        )
        hours: list[tuple[datetime, float | None]] = []
        for row in (rows_by_id or {}).get(statistic_id) or []:
            start = _stat_row_start(row)
            if start is None:
                continue
            state = row.get("state")
            hours.append((start, float(state) if state is not None else None))
        if not hours:
            return None
        hours.sort(key=lambda item: item[0])

        gap_start, missing, zero_hours = find_statistic_gaps(
            hours, None if self._is_production else PND_GAP_ZERO_RUN_HOURS
        )
        # Chybějící hodiny na konci kontrolovaného úseku (mezi posledním
        # řádkem a hodinou, ve které leží fetch_start - ta se při běžném
        # importu už nepřepisuje).
        last_expected = fetch_start.replace(minute=0, second=0, microsecond=0)
        tail_start = hours[-1][0] + timedelta(hours=1)
        if tail_start <= last_expected:
            missing += int((last_expected - tail_start).total_seconds() // 3600) + 1
            if gap_start is None or tail_start < gap_start:
                gap_start = tail_start

        if gap_start is None:
            return None
        _LOGGER.info(
            "Statistika %s má díru starší než %d dní (od %s: %d chybějících "
            "hodin, %d hodin s nulovou spotřebou) - stahuji hodinová data "
            "znovu od tohoto okamžiku (issue #40).",
            _mask_stat_id(statistic_id, self._ean),
            PND_TRAILING_SAFETY_DAYS,
            dt_util.as_local(gap_start).isoformat(),
            missing,
            zero_hours,
        )
        return gap_start

    async def _async_update_meter_estimate(self, readings: Any) -> None:
        """Dopočítá odhad aktuálního stavu elektroměru (issue #40).

        Historie odečtů z portálu se aktualizuje jen při odečtu (u
        většiny odběrných míst jednou měsíčně), takže "Stav elektroměru
        VT/NT" může být i několik týdnů starý. Statistiky
        cez_distribuce:<ean>_consumption/_vt/_nt ale mají spotřebu až skoro do
        současnosti - součet hodinových hodnot od okamžiku odečtu do konce
        importovaných dat je spotřeba od odečtu. Rozdělení na VT/NT bere
        přednostně 15min-přesné statistiky VT/NT, se zálohou na
        _split_meter_estimate (issue #49)."""
        if not isinstance(readings, list) or not readings:
            self.meter_estimate = None
            return
        local_tz = (
            dt_util.get_default_time_zone()
            if hasattr(dt_util, "get_default_time_zone")
            else dt_util.DEFAULT_TIME_ZONE
        )
        baseline = reading_baseline(readings[0], local_tz)
        if baseline is None:
            _LOGGER.debug("Odhad stavu elektroměru: poslední odečet nemá datum/hodnoty.")
            self.meter_estimate = None
            return
        base_time, base_kwh = baseline

        if self.last_pnd_timestamp is None:
            self.meter_estimate = None
            return

        hours: list[tuple[datetime, float]] = []
        vt_hours: list[tuple[datetime, float]] = []
        nt_hours: list[tuple[datetime, float]] = []
        missing_hours = 0
        zero_hours = 0
        if base_time >= self.last_pnd_timestamp:
            # Odečet je novější než poslední hodinová data (ČEZ je
            # zveřejňuje zpětně, obvykle kolem 1:00 za celý předchozí den) -
            # nejlepší známý stav je prostě odečet sám.
            increment = 0.0
        else:
            # Přírůstek = součet hodinových hodnot ('state') od okamžiku
            # odečtu, ne rozdíl kumulativního 'sum' (issue #40) - díra ve
            # statistice se tak dá poznat a ukázat v atributech, místo aby
            # tiše snížila odhad.
            statistic_id = self._statistic_id()
            vt_stat_id = self.statistic_id_for(STATISTIC_CONSUMPTION_VT)
            nt_stat_id = self.statistic_id_for(STATISTIC_CONSUMPTION_NT)
            recorder = self._get_recorder()
            if recorder is None:
                self.meter_estimate = None
                return
            rows_by_id = await recorder.async_add_executor_job(
                statistics_during_period,
                self.hass,
                base_time,
                self.last_pnd_timestamp,
                {statistic_id, vt_stat_id, nt_stat_id},
                "hour",
                None,
                {"state"},
            )
            for row in (rows_by_id or {}).get(statistic_id) or []:
                start = _stat_row_start(row)
                state = row.get("state")
                if start is None or state is None:
                    continue
                hours.append((start, max(float(state), 0.0)))
            hours.sort(key=lambda item: item[0])

            for row in (rows_by_id or {}).get(vt_stat_id) or []:
                start = _stat_row_start(row)
                state = row.get("state")
                if start is not None and state is not None:
                    vt_hours.append((start, max(float(state), 0.0)))
            vt_hours.sort(key=lambda item: item[0])

            for row in (rows_by_id or {}).get(nt_stat_id) or []:
                start = _stat_row_start(row)
                state = row.get("state")
                if start is not None and state is not None:
                    nt_hours.append((start, max(float(state), 0.0)))
            nt_hours.sort(key=lambda item: item[0])

            if not hours or hours[0][0] > base_time:
                # Statistika okamžik odečtu nepokrývá (začíná až po něm,
                # např. elektroměr/backfill novější než odečet) - přírůstek
                # by byl podhodnocený bez možnosti to poznat.
                _LOGGER.debug(
                    "Odhad stavu elektroměru: statistika %s nezačíná v okamžiku "
                    "odečtu (%s) - nelze dopočítat.",
                    _mask_stat_id(statistic_id, self._ean),
                    base_time.isoformat(),
                )
                self.meter_estimate = None
                return
            increment = sum(kwh for _, kwh in hours)
            expected = int((self.last_pnd_timestamp - base_time).total_seconds() // 3600)
            _, gap_missing, zero_hours = find_statistic_gaps(
                hours, None if self._is_production else PND_GAP_ZERO_RUN_HOURS
            )
            missing_hours = max(expected - len(hours), gap_missing)
            if missing_hours or zero_hours:
                _LOGGER.debug(
                    "Odhad stavu elektroměru: ve statistice od odečtu chybí %d h "
                    "a %d h má podezřele nulovou spotřebu - odhad může být "
                    "podhodnocený (issue #40).",
                    missing_hours,
                    zero_hours,
                )

        self.meter_estimate = {
            "value": base_kwh + increment,
            "base_kwh": base_kwh,
            "base_time": base_time,
            "increment_kwh": increment,
            "data_until": self.last_pnd_timestamp,
            "missing_hours": missing_hours,
            "zero_hours": zero_hours,
            "tariffs": None,
        }

        try:
            self.meter_estimate["tariffs"] = self._split_meter_estimate(
                readings[0], hours, increment, vt_hours=vt_hours, nt_hours=nt_hours
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception(
                "Rozdělení odhadu stavu elektroměru na VT/NT selhalo "
                "(součtový odhad zůstává, issue #49)."
            )
        _LOGGER.debug(
            "Odhad stavu elektroměru: odečet %.3f kWh k %s + %.3f kWh "
            "z hodinových dat do %s = %.3f kWh.",
            base_kwh,
            base_time.isoformat(),
            increment,
            self.last_pnd_timestamp.isoformat(),
            base_kwh + increment,
        )

    async def _async_update_monthly_consumption(self, signals_data: Any = None) -> None:
        """Spočítá spotřebu / dodávku a náklady / kompenzaci za aktuální měsíc,
        minulý měsíc a poslední kompletní kalendářní den včetně pokrytí hodin.

        Všechny souhrny se počítají z jednoho dotazu na Recorder překrytého
        čerstvou dávkou (`_latest_pnd_batch`), takže entity mají přesná čísla
        okamžitě i při prvním importu bez čekání na vyprázdnění fronty Recorderu.
        """
        if self.last_pnd_timestamp is None:
            self.monthly_consumption = None
            self.last_day_consumption = None
            return

        now_local = dt_util.now()
        now_utc = now_local.astimezone(timezone.utc)
        month_start_local = now_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        month_start_utc = month_start_local.astimezone(timezone.utc)
        next_month_start_local = (month_start_local + timedelta(days=32)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        next_month_start_utc = next_month_start_local.astimezone(timezone.utc)
        prev_month_start_local = (month_start_local - timedelta(days=1)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        prev_month_start_utc = prev_month_start_local.astimezone(timezone.utc)
        end_utc = self.last_pnd_timestamp

        cur_expected_end = min(next_month_start_utc, now_utc)
        cur_expected_hours = max(
            0, int((cur_expected_end - month_start_utc).total_seconds() // 3600)
        )
        prev_expected_hours = max(
            0, int((month_start_utc - prev_month_start_utc).total_seconds() // 3600)
        )

        if self._is_production:
            stat_ids_by_key: dict[str, str] = {
                STATISTIC_PRODUCTION: self.statistic_id_for(STATISTIC_PRODUCTION),
            }
            if self.can_write_costs:
                stat_ids_by_key[STATISTIC_PRODUCTION_COST] = self.statistic_id_for(
                    STATISTIC_PRODUCTION_COST
                )
        else:
            stat_ids_by_key = {
                STATISTIC_CONSUMPTION: self.statistic_id_for(STATISTIC_CONSUMPTION),
                STATISTIC_CONSUMPTION_VT: self.statistic_id_for(STATISTIC_CONSUMPTION_VT),
                STATISTIC_CONSUMPTION_NT: self.statistic_id_for(STATISTIC_CONSUMPTION_NT),
            }
            if self.can_write_costs:
                stat_ids_by_key[STATISTIC_COST_TOTAL] = self.statistic_id_for(
                    STATISTIC_COST_TOTAL
                )
                stat_ids_by_key[STATISTIC_COST_VT] = self.statistic_id_for(
                    STATISTIC_COST_VT
                )
                stat_ids_by_key[STATISTIC_COST_NT] = self.statistic_id_for(
                    STATISTIC_COST_NT
                )
        series: dict[str, dict[datetime, float]] = {key: {} for key in stat_ids_by_key}

        if prev_month_start_utc < end_utc:
            recorder = self._get_recorder()
            if recorder is None:
                self.monthly_consumption = None
                self.last_day_consumption = None
                return
            rows_by_id = await recorder.async_add_executor_job(
                statistics_during_period,
                self.hass,
                prev_month_start_utc,
                end_utc,
                set(stat_ids_by_key.values()),
                "hour",
                None,
                {"state"},
            )
            for key, stat_id in stat_ids_by_key.items():
                target = series[key]
                for row in (rows_by_id or {}).get(stat_id) or []:
                    start = _stat_row_start(row)
                    state = row.get("state")
                    if start is None or state is None:
                        continue
                    if prev_month_start_utc <= start < end_utc:
                        target[start] = max(float(state), 0.0)

                for start, val in self._latest_pnd_batch.get(key, {}).items():
                    if prev_month_start_utc <= start < end_utc:
                        target[start] = max(float(val), 0.0)

        primary_key = STATISTIC_PRODUCTION if self._is_production else STATISTIC_CONSUMPTION
        lookup = (
            ScheduleLookup(self._hdo_history or {})
            if (not self._is_production and self._enable_hdo)
            else ScheduleLookup({})
        )
        is_single_tariff = (
            not self._is_production
            and (
                not self._enable_hdo
                or (
                    not self._hdo_signal
                    and isinstance(signals_data, dict)
                    and not (signals_data.get("signals") or [])
                )
            )
        )
        has_tariff_support = (
            not self._is_production
            and (
                bool(series.get(STATISTIC_CONSUMPTION_VT))
                or bool(series.get(STATISTIC_CONSUMPTION_NT))
                or bool(lookup)
                or is_single_tariff
            )
        )

        def _summarize(
            period_start_utc: datetime,
            period_end_utc: datetime,
            *,
            allow_empty_zero: bool,
        ) -> tuple[
            int,
            float | None,
            float | None,
            float | None,
            float | None,
            float | None,
            float | None,
        ]:
            total_map = {
                ts: val
                for ts, val in series[primary_key].items()
                if period_start_utc <= ts < period_end_utc
            }
            hours_count = len(total_map)
            if hours_count == 0:
                if not allow_empty_zero:
                    return 0, None, None, None, None, None, None
                if self._is_production:
                    c_zero = 0.0 if self.can_write_costs else None
                    return 0, 0.0, None, None, c_zero, None, None
                z = 0.0 if has_tariff_support else None
                c_zero = 0.0 if (has_tariff_support and self.can_write_costs) else None
                return 0, 0.0, z, z, c_zero, c_zero, c_zero

            total_kwh = round(sum(total_map.values()), 3)
            if self._is_production:
                cost_total: float | None = None
                if self.can_write_costs:
                    prod_cost_map = series.get(STATISTIC_PRODUCTION_COST, {})
                    if all(ts in prod_cost_map for ts in total_map):
                        cost_total = round(sum(prod_cost_map[ts] for ts in total_map), 2)
                    else:
                        comp = calculate_hourly_production_compensation(
                            total_map,
                            self._price_production,
                            price_schedule=self._price_schedule,
                            to_local=dt_util.as_local,
                        )
                        cost_total = round(sum(comp.values()), 2)
                return hours_count, total_kwh, None, None, cost_total, None, None

            vt_map = series[STATISTIC_CONSUMPTION_VT]
            nt_map = series[STATISTIC_CONSUMPTION_NT]
            cost_vt_map = series.get(STATISTIC_COST_VT, {})
            cost_nt_map = series.get(STATISTIC_COST_NT, {})
            cost_total_map = series.get(STATISTIC_COST_TOTAL, {})

            vt_kwh: float | None = None
            nt_kwh: float | None = None
            period_vt_hourly: dict[datetime, float] | None = None
            period_nt_hourly: dict[datetime, float] | None = None
            if all(ts in vt_map and ts in nt_map for ts in total_map):
                period_vt_hourly = {ts: vt_map[ts] for ts in total_map}
                period_nt_hourly = {ts: nt_map[ts] for ts in total_map}
                raw_nt = sum(period_nt_hourly.values())
                nt_kwh = min(round(raw_nt, 3), total_kwh)
                vt_kwh = round(max(total_kwh - nt_kwh, 0.0), 3)
            elif lookup:
                split = split_hourly_consumption(
                    sorted(total_map.items()), lookup, dt_util.as_local
                )
                if split is not None and split.hours > 0:
                    nt_kwh = min(round(split.nt_kwh, 3), total_kwh)
                    vt_kwh = round(max(total_kwh - nt_kwh, 0.0), 3)
            elif is_single_tariff:
                period_vt_hourly = dict(total_map)
                period_nt_hourly = {ts: 0.0 for ts in total_map}
                vt_kwh = total_kwh
                nt_kwh = 0.0

            cost_vt: float | None = None
            cost_nt: float | None = None
            cost_total = None
            if self.can_write_costs:
                if all(
                    ts in cost_vt_map and ts in cost_nt_map and ts in cost_total_map
                    for ts in total_map
                ):
                    cost_vt = round(sum(cost_vt_map[ts] for ts in total_map), 2)
                    cost_nt = round(sum(cost_nt_map[ts] for ts in total_map), 2)
                    cost_total = round(cost_vt + cost_nt, 2)
                elif (
                    period_vt_hourly is not None
                    and period_nt_hourly is not None
                ):
                    c_vt, c_nt, _ = calculate_hourly_costs(
                        period_vt_hourly,
                        period_nt_hourly,
                        self._price_vt,
                        self._price_nt,
                        price_schedule=self._price_schedule,
                        to_local=dt_util.as_local,
                    )
                    cost_vt = round(sum(c_vt.values()), 2)
                    cost_nt = round(sum(c_nt.values()), 2)
                    cost_total = round(cost_vt + cost_nt, 2)
                elif vt_kwh is not None and nt_kwh is not None:
                    eff_vt, eff_nt, _ = self.effective_prices_for(
                        dt_util.as_local(period_start_utc).date()
                    )
                    cost_vt = round(vt_kwh * eff_vt, 2)
                    cost_nt = round(nt_kwh * eff_nt, 2)
                    cost_total = round(cost_vt + cost_nt, 2)

            return hours_count, total_kwh, vt_kwh, nt_kwh, cost_total, cost_vt, cost_nt

        cur_h, cur_tot, cur_vt, cur_nt, cur_c_tot, cur_c_vt, cur_c_nt = _summarize(
            month_start_utc, end_utc, allow_empty_zero=True
        )
        prev_h, prev_tot, prev_vt, prev_nt, prev_c_tot, prev_c_vt, prev_c_nt = _summarize(
            prev_month_start_utc, min(month_start_utc, end_utc), allow_empty_zero=False
        )

        self.monthly_consumption = {
            "month": month_start_local.strftime("%Y-%m"),
            "month_start": month_start_local,
            "data_until": end_utc,
            "hours": cur_h,
            "expected_hours": cur_expected_hours,
            "complete": cur_h > 0 and cur_h >= cur_expected_hours,
            "total_kwh": cur_tot,
            "vt_kwh": cur_vt,
            "nt_kwh": cur_nt,
            "cost_total": cur_c_tot,
            "cost_vt": cur_c_vt,
            "cost_nt": cur_c_nt,
            "currency": self._currency(),
            "prev_month": prev_month_start_local.strftime("%Y-%m"),
            "prev_hours": prev_h,
            "prev_expected_hours": prev_expected_hours,
            "prev_complete": prev_h > 0 and prev_h >= prev_expected_hours,
            "prev_total_kwh": prev_tot,
            "prev_vt_kwh": prev_vt,
            "prev_nt_kwh": prev_nt,
            "prev_cost_total": prev_c_tot,
            "prev_cost_vt": prev_c_vt,
            "prev_cost_nt": prev_c_nt,
        }

        # Poslední uzavřený kalendářní den v lokální zóně HA (všechny jeho hodiny
        # jsou <= end_utc). Používá stejný už načtený `series` bez dalšího DB dotazu.
        local_tz = _default_local_tz()
        candidate_days = sorted(
            {dt_util.as_local(ts).date() for ts in series[primary_key]},
            reverse=True,
        )
        last_day_info: dict[str, Any] | None = None
        for day in candidate_days:
            day_start_local = datetime(
                day.year, day.month, day.day, 0, 0, 0, tzinfo=local_tz
            )
            next_day = day + timedelta(days=1)
            day_end_local = datetime(
                next_day.year, next_day.month, next_day.day, 0, 0, 0, tzinfo=local_tz
            )
            day_start_utc = day_start_local.astimezone(timezone.utc)
            day_end_utc = day_end_local.astimezone(timezone.utc)
            if day_end_utc <= end_utc:
                day_expected_hours = max(
                    0, int((day_end_utc - day_start_utc).total_seconds() // 3600)
                )
                d_h, d_tot, d_vt, d_nt, d_c_tot, d_c_vt, d_c_nt = _summarize(
                    day_start_utc, day_end_utc, allow_empty_zero=False
                )
                if d_h > 0 and d_tot is not None:
                    last_day_info = {
                        "date": day.isoformat(),
                        "day_start": day_start_local,
                        "data_until": day_end_utc,
                        "hours": d_h,
                        "expected_hours": day_expected_hours,
                        "complete": d_h >= day_expected_hours > 0,
                        "total_kwh": d_tot,
                        "vt_kwh": d_vt,
                        "nt_kwh": d_nt,
                        "cost_total": d_c_tot,
                        "cost_vt": d_c_vt,
                        "cost_nt": d_c_nt,
                        "currency": self._currency(),
                    }
                    break
        self.last_day_consumption = last_day_info
        _LOGGER.debug(
            "Měsíční %s (%s, %d/%d h do %s): celkem=%.3f kWh, VT=%s kWh, NT=%s kWh.",
            "dodávka" if self._is_production else "spotřeba",
            self.monthly_consumption["month"],
            cur_h,
            cur_expected_hours,
            end_utc.isoformat(),
            cur_tot or 0.0,
            f"{cur_vt:.3f}" if cur_vt is not None else "-",
            f"{cur_nt:.3f}" if cur_nt is not None else "-",
        )

    async def _async_update_hdo_history(self, signals_data: Any) -> None:
        """Zapamatuje si plány HDO z portálu po dnech (issue #49)."""
        if self._hdo_history is None:
            stored = await self._hdo_store.async_load()
            history = stored.get("schedules") if isinstance(stored, dict) else None
            self._hdo_history = (
                {str(k): str(v) for k, v in history.items()}
                if isinstance(history, dict)
                else {}
            )
            if isinstance(stored, dict) and stored.get("signal", "") != self._hdo_signal:
                # Uživatel přenastavil HDO signál - staré plány patří jinému
                # signálu a výsledek by zkreslily.
                _LOGGER.debug(
                    "Plán HDO v úložišti patří jinému signálu, začínám znovu."
                )
                self._hdo_history = {}

        fresh = extract_signal_schedules(signals_data, self._hdo_signal)
        today = dt_util.as_local(dt_util.utcnow()).date()
        if merge_schedule_history(self._hdo_history, fresh, today):
            self._hdo_store_dirty = True

            def _hdo_payload() -> dict[str, Any]:
                self._hdo_store_dirty = False
                return {"signal": self._hdo_signal, "schedules": dict(self._hdo_history or {})}

            self._hdo_store.async_delay_save(_hdo_payload, 60)
            _LOGGER.debug(
                "Plán HDO uložen: %d dní (%s .. %s).",
                len(self._hdo_history),
                min(self._hdo_history) if self._hdo_history else "-",
                max(self._hdo_history) if self._hdo_history else "-",
            )

    def _split_meter_estimate(
        self,
        reading: dict[str, Any],
        hours: list[tuple[datetime, float]],
        increment: float,
        *,
        vt_hours: list[tuple[datetime, float]] | None = None,
        nt_hours: list[tuple[datetime, float]] | None = None,
    ) -> dict[str, Any] | None:
        """Rozdělí odhad stavu elektroměru na VT a NT podle plánu HDO (issue #49).

        Pokud už v Recorderu existují 15min-přesné statistiky `consumption_vt`
        a `consumption_nt` pokrývající stejné hodiny od odečtu, použijí se přímo
        (aby odhad souhlasil s Energy panelem). Jinak se provede záložní
        hodinový rozpad podle plánu HDO.
        """
        base_vt, base_nt = reading_registers(reading)
        if base_vt is None or base_nt is None:
            # Jednotarifní sazba nebo odečet bez obou registrů.
            return None
        lookup = ScheduleLookup(self._hdo_history or {})
        if not lookup:
            _LOGGER.debug("Rozdělení na VT/NT: zatím žádný plán HDO.")
            return None

        result: dict[str, Any] = {
            "base_vt": base_vt,
            "base_nt": base_nt,
            "increment_vt": 0.0,
            "increment_nt": 0.0,
            "days_known": 0,
            "days_weekday": 0,
            "days_nearest": 0,
            "last_day": None,
        }
        if increment <= 0 or not hours:
            return result

        # Přednostně použít již uložené statistiky VT/NT (počítané z 15min dat).
        if vt_hours and nt_hours and len(vt_hours) == len(hours) and len(nt_hours) == len(hours):
            vt_map = dict(vt_hours)
            nt_map = dict(nt_hours)
            if all(ts in vt_map and ts in nt_map for ts, _ in hours):
                daily: dict[date, list[float]] = {}
                inc_vt = 0.0
                inc_nt = 0.0
                for ts, _ in hours:
                    vt = vt_map[ts]
                    nt = nt_map[ts]
                    inc_vt += vt
                    inc_nt += nt
                    day = daily.setdefault(dt_util.as_local(ts).date(), [0.0, 0.0])
                    day[0] += vt
                    day[1] += nt
                days_known, days_weekday, days_nearest = count_schedule_sources(
                    (ts for ts, _ in hours), lookup, dt_util.as_local
                )
                result["increment_vt"] = inc_vt
                result["increment_nt"] = inc_nt
                result["days_known"] = days_known
                result["days_weekday"] = days_weekday
                result["days_nearest"] = days_nearest
                if daily:
                    last_day = max(daily)
                    result["last_day"] = {
                        "date": last_day,
                        "vt": daily[last_day][0],
                        "nt": daily[last_day][1],
                    }
                return result

        split = split_hourly_consumption(hours, lookup, dt_util.as_local)
        if split is None or split.hours == 0:
            return None

        result["increment_vt"] = split.vt_kwh
        result["increment_nt"] = split.nt_kwh
        result["days_known"] = split.days_count(SOURCE_KNOWN)
        result["days_weekday"] = split.days_count(SOURCE_WEEKDAY)
        result["days_nearest"] = split.days_count(SOURCE_NEAREST)
        if split.daily:
            last_day = max(split.daily)
            vt, nt = split.daily[last_day]
            result["last_day"] = {"date": last_day, "vt": vt, "nt": nt}

        _LOGGER.debug(
            "Rozdělení na VT/NT: %d h, VT +%.3f kWh, NT +%.3f kWh (dny s plánem "
            "z portálu %d, podle dne v týdnu %d, nejbližší plán %d).",
            split.hours,
            result["increment_vt"],
            result["increment_nt"],
            result["days_known"],
            result["days_weekday"],
            result["days_nearest"],
        )
        return result

    async def _async_find_first_statistic_start(
        self, recorder: Any, statistic_id: str, now: datetime
    ) -> datetime | None:
        """Začátek nejstarší hodiny uložené ve statistice (nebo None).

        Recorder nemá "první řádek" dotaz, a hodinových řádků za až
        MAX_BACKFILL_YEARS let jsou desítky tisíc - proto dvoukrokově:
        nejdřív měsíční agregace (pár desítek řádků), pak hodinové řádky
        jen v nalezeném prvním měsíci. Volá se jednou po startu, výsledek
        se drží v 'pnd_first_timestamp'. Slouží jen jako informace pro
        atribut entity (od kdy platí kumulativní součet dodávky, issue
        #30) - selhání se zaloguje a nic dalšího neovlivní."""
        search_start = now - timedelta(days=365 * MAX_BACKFILL_YEARS + 31)
        try:
            monthly = await recorder.async_add_executor_job(
                statistics_during_period,
                self.hass,
                search_start,
                None,
                {statistic_id},
                "month",
                None,
                {"sum"},
            )
            month_rows = monthly.get(statistic_id) if monthly else None
            if not month_rows:
                return None
            month_start = _stat_row_start(month_rows[0])
            if month_start is None:
                return None
            hourly = await recorder.async_add_executor_job(
                statistics_during_period,
                self.hass,
                month_start,
                month_start + timedelta(days=32),
                {statistic_id},
                "hour",
                None,
                {"sum"},
            )
            hour_rows = hourly.get(statistic_id) if hourly else None
            if not hour_rows:
                return month_start
            return _stat_row_start(hour_rows[0]) or month_start
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Nepodařilo se zjistit začátek statistiky %s (%s) - atribut "
                "'od' u kumulativního součtu zůstane prázdný.",
                _mask_stat_id(statistic_id, self._ean),
                _sanitize_pnd_error(err, self._ean, self._partner),
            )
            return None

    async def _async_log_pnd_status(self) -> None:
        """Jednou za běh HA zaloguje syrovou odpověď pnd/status/{partner}
        (issue #30).

        Cíl: zjistit, jaké assemblyCode kódy ČEZ pro tohoto partnera/EAN
        vůbec nabízí, přímo v HA logu - bez nutnosti ručně spouštět
        scripts/test_pnd_consumption.py --status. Nevoláme to každou
        hodinu (partner/EAN se v rámci běhu HA nemění), jen jednou po
        startu, a NEBLOKUJE to skutečný import dat - volá se před ním,
        ale jakákoliv chyba se jen zaloguje a pokračuje se dál.

        Neznáme přesnou strukturu odpovědi (žádný zachycený vzorek), proto
        se nepokoušíme nic automaticky rozhodovat - jen co nejvíc
        informací do logu a na diagnostickou entitu, ať to jde vyhodnotit
        z reportů uživatelů (viz issue #30 diskuze)."""
        if self._pnd_status_checked:
            return
        self._pnd_status_checked = True

        try:
            status = await self._client.get_pnd_status(self._partner)
        except CezInvalidCredentialsError:
            raise
        except Exception as err:  # noqa: BLE001
            sanitized_err = _sanitize_pnd_error(err, self._ean, self._partner)
            _LOGGER.warning(
                "pnd/status pro EAN %s selhalo (%s) - nelze zjistit, jaké assemblyCode "
                "kódy ČEZ nabízí (issue #30).",
                mask_ean(self._ean),
                sanitized_err,
            )
            self.pnd_status_info = {"error": sanitized_err}
            return

        codes_found = _extract_assembly_codes(status)
        code_offered = self._assembly_code in codes_found if codes_found else None
        daily_offered = bool(codes_found) and PND_ASSEMBLY_DAILY_REGISTERS in codes_found
        measurement_types = _extract_measurement_types(status)
        self.pnd_status_info = {
            "assembly_code_used": self._assembly_code,
            "codes_found": codes_found,
            "assembly_code_offered": code_offered,
            "daily_registers_offered": daily_offered,
            "measurement_types": measurement_types,
        }

        top_keys = sorted(str(k) for k in status.keys()) if isinstance(status, dict) else []
        supply_point_list = (
            status.get("supplyPointList") if isinstance(status, dict) else None
        )
        supply_point_count = (
            len(supply_point_list) if isinstance(supply_point_list, list) else 0
        )
        _LOGGER.debug(
            "pnd/status (EAN=%s, %s): používaný assemblyCode=%s, nalezené kódy=%s, "
            "používaný kód nabízen=%s, top_keys=%s, supply_point_count=%d, "
            "measurement_types=%s.",
            mask_ean(self._ean),
            "výroba" if self._is_production else "spotřeba",
            self._assembly_code,
            codes_found if codes_found is not None else "nerozpoznáno ze schématu odpovědi",
            code_offered,
            top_keys,
            supply_point_count,
            measurement_types,
        )

        if codes_found and not code_offered:
            _LOGGER.warning(
                "ČEZ pro EAN %s v pnd/status NEnabízí "
                "assemblyCode %s, který integrace používá pro %s - dálkový "
                "odečet pro tuhle granularitu/registr zřejmě není na tomto "
                "účtu aktivovaný (issue #30). Nabízené kódy: %s.",
                mask_ean(self._ean),
                self._assembly_code,
                "výrobu" if self._is_production else "spotřebu",
                codes_found,
            )


def _extract_assembly_codes(raw: Any) -> list[str] | None:
    """Nejlepší odhad seznamu assemblyCode kódů z odpovědi pnd/status.

    Neznáme přesné schéma odpovědi (žádný zachycený vzorek) - hledáme
    proto obecně jakýkoliv klíč obsahující "assembly" (case-insensitive)
    kdekoliv ve vnořené struktuře. Vrací None, pokud se nic takového
    nenajde (to NEMUSÍ znamenat, že kódy nejsou nabízené - jen že odpověď
    má jiné schéma, než jsme čekali; proto se vždy loguje i syrová
    odpověď, viz _async_log_pnd_status)."""
    found: set[str] = set()

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if "assembly" in key.lower() and isinstance(value, (str, int)):
                    found.add(str(value))
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(raw)
    return sorted(found) if found else None


def _extract_measurement_types(raw: Any) -> list[str] | None:
    """Typ a kategorie měření z pnd/status (např. "C/C1") - issue #32:
    sestava 17 (denní registry) se zdá dostupná jen u některých typů."""
    found: set[str] = set()
    items = raw.get("supplyPointList") if isinstance(raw, dict) else None
    for item in items or []:
        if isinstance(item, dict) and (item.get("typMereni") or item.get("kategorieMereni")):
            found.add(f"{item.get('typMereni') or '?'}/{item.get('kategorieMereni') or '-'}")
    return sorted(found) or None


def _stat_row_start(row: dict[str, Any]) -> datetime | None:
    """'start' řádku statistiky jako tz-aware UTC datetime.

    statistics_during_period vrací 'start' v novějších verzích HA jako
    epoch sekundy (float), ve starších jako datetime - bereme obojí."""
    start = row.get("start")
    if isinstance(start, datetime):
        return start if start.tzinfo else start.replace(tzinfo=timezone.utc)
    if isinstance(start, (int, float)):
        return datetime.fromtimestamp(start, tz=timezone.utc)
    return None
