"""Nativní diagnostika pro integraci ČEZ Distribuce."""
from __future__ import annotations

import re
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

try:
    from homeassistant.components.diagnostics import async_redact_data
except ImportError:  # unit testy bez plného HA
    def async_redact_data(data: Any, to_redact: set[str]) -> Any:
        if isinstance(data, dict):
            return {
                k: "**REDACTED**" if k in to_redact else async_redact_data(v, to_redact)
                for k, v in data.items()
            }
        if isinstance(data, list):
            return [async_redact_data(item, to_redact) for item in data]
        return data

from .const import (
    CONF_ANLAGE,
    CONF_EAN,
    CONF_PARTNER,
    CONF_PASSWORD,
    CONF_PND_DEVICE_SET_ID,
    CONF_PND_ELECTROMETER_ID,
    CONF_PORTAL_PARTNER,
    CONF_USERNAME,
    DOMAIN,
    mask_ean,
)

TO_REDACT: set[str] = {
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_EAN,
    "uid",
    CONF_PARTNER,
    CONF_ANLAGE,
    CONF_PND_DEVICE_SET_ID,
    CONF_PND_ELECTROMETER_ID,
    CONF_PORTAL_PARTNER,
    "partner",
    "pnd_status_partner",
    "electrometerId",
    "idDeviceSet",
    "access_token",
    "refresh_token",
    "id_token",
    "idToken",
    "accessToken",
    "refreshToken",
    "token",
    "title",
    "adresa",
    "adresaComplete",
}

_EAN_RE = re.compile(r"(?<!\d)\d{18}(?!\d)")


def _mask_eans_in_text(text: str) -> str:
    return _EAN_RE.sub(lambda m: mask_ean(m.group(0)), str(text or ""))


def _iso(value: Any) -> str | None:
    iso = getattr(value, "isoformat", None)
    return iso() if callable(iso) else None


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Vrátí anonymizovanou diagnostiku pro stažení v UI Home Assistantu."""
    coordinator = (hass.data.get(DOMAIN) or {}).get(entry.entry_id)
    raw_ean = str(getattr(entry, "data", {}).get(CONF_EAN, ""))
    masked_ean = mask_ean(raw_ean)

    config_obj = getattr(hass, "config", None)
    ha_info = {
        "version": getattr(config_obj, "version", "unknown"),
        "timezone": str(getattr(config_obj, "time_zone", "unknown")),
        "currency": str(getattr(config_obj, "currency", "unknown")),
        "language": str(getattr(config_obj, "language", "unknown")),
    }

    entry_info = {
        "entry_id": getattr(entry, "entry_id", None),
        "version": getattr(entry, "version", 1),
        "ean_masked": masked_ean,
        "data": async_redact_data(dict(getattr(entry, "data", {})), TO_REDACT),
        "options": async_redact_data(dict(getattr(entry, "options", {})), TO_REDACT),
    }

    coord_info: dict[str, Any] = {}
    if coordinator is not None:
        hdo_history = getattr(coordinator, "_hdo_history", None) or {}
        hdo_days = sorted(hdo_history.keys()) if isinstance(hdo_history, dict) else []
        pnd_status = (
            async_redact_data(dict(coordinator.pnd_status_info), TO_REDACT)
            if isinstance(coordinator.pnd_status_info, dict)
            else None
        )
        if isinstance(pnd_status, dict) and isinstance(pnd_status.get("error"), str):
            sanitized_error = _mask_eans_in_text(pnd_status["error"])
            for secret_partner in (
                getattr(entry, "data", {}).get(CONF_PARTNER),
                getattr(coordinator, "_partner", None),
            ):
                partner_str = str(secret_partner or "").strip()
                if partner_str:
                    sanitized_error = sanitized_error.replace(partner_str, "**REDACTED**")
            pnd_status["error"] = sanitized_error
        monthly = coordinator.monthly_consumption or {}
        last_day = coordinator.last_day_consumption or {}
        estimate = coordinator.meter_estimate or {}
        masked_stat_ids = {
            k: _mask_eans_in_text(v) for k, v in coordinator.statistic_ids.items()
        }
        coord_info = {
            "om_type": getattr(coordinator, "_om_type", None),
            "is_production": coordinator.is_production,
            "assembly_code": getattr(coordinator, "_assembly_code", None),
            "features": {
                "hdo": coordinator.enable_hdo,
                "readings": coordinator.enable_readings,
                "outages": coordinator.enable_outages,
                "pnd": coordinator.enable_pnd,
                "costs": coordinator.enable_costs,
            },
            "last_successful_update": _iso(coordinator.last_successful_update),
            "last_pnd_timestamp": _iso(coordinator.last_pnd_timestamp),
            "pnd_first_timestamp": _iso(coordinator.pnd_first_timestamp),
            "last_pnd_fetch": _iso(getattr(coordinator, "_last_pnd_fetch", None)),
            "last_gap_scan": _iso(getattr(coordinator, "_last_gap_scan", None)),
            "cache_miss_reason": coordinator.cache_miss_reason,
            "currency": coordinator.currency,
            "currency_mismatch": coordinator.currency_mismatch,
            "price_schedule_periods": len(coordinator.price_schedule),
            "statistic_ids": masked_stat_ids,
            "pnd_data_source": getattr(coordinator, "pnd_data_source", None),
            "pnd_portal_ids_cached": bool(
                getattr(coordinator, "_pnd_device_set_id", None) is not None
                and getattr(coordinator, "_pnd_electrometer_id", None) is not None
            ),
            "pnd_status_info": pnd_status,
            "hdo_history": {
                "days_stored": len(hdo_days),
                "first_day": hdo_days[0] if hdo_days else None,
                "last_day": hdo_days[-1] if hdo_days else None,
            },
            "monthly_summary": (
                {
                    "month": monthly.get("month"),
                    "hours": monthly.get("hours"),
                    "expected_hours": monthly.get("expected_hours"),
                    "complete": monthly.get("complete"),
                    "prev_month": monthly.get("prev_month"),
                    "prev_hours": monthly.get("prev_hours"),
                    "prev_expected_hours": monthly.get("prev_expected_hours"),
                    "prev_complete": monthly.get("prev_complete"),
                }
                if monthly
                else None
            ),
            "last_day_summary": (
                {
                    "date": last_day.get("date"),
                    "hours": last_day.get("hours"),
                    "expected_hours": last_day.get("expected_hours"),
                    "complete": last_day.get("complete"),
                }
                if last_day
                else None
            ),
            "meter_estimate_gaps": (
                {
                    "missing_hours": estimate.get("missing_hours", 0),
                    "zero_hours": estimate.get("zero_hours", 0),
                }
                if estimate
                else None
            ),
        }

    integration = await async_get_integration(hass, DOMAIN)

    return {
        "home_assistant": ha_info,
        "integration": {
            "domain": DOMAIN,
            "version": str(integration.version),
        },
        "entry": entry_info,
        "coordinator": coord_info,
    }
