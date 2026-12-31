"""ČEZ integrace pro Home Assistant."""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from datetime import date, datetime
from typing import Any, Coroutine

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
)
try:
    from homeassistant.core import SupportsResponse
except ImportError:  # unit testy bez plného HA
    SupportsResponse = None  # type: ignore[assignment]

try:
    from homeassistant.exceptions import ServiceValidationError
except ImportError:  # unit testy bez plného HA
    ServiceValidationError = ValueError  # type: ignore[assignment,misc]

try:
    from homeassistant.helpers import config_validation as cv
except ImportError:  # unit testy bez plného HA
    cv = None  # type: ignore[assignment]

try:
    from homeassistant.helpers.service import async_register_admin_service
except ImportError:  # unit testy bez plného HA
    async_register_admin_service = None  # type: ignore[assignment]
try:
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
except ImportError:  # unit testy bez plného HA
    dr = None  # type: ignore[assignment]
    er = None  # type: ignore[assignment]

try:
    from homeassistant.helpers.aiohttp_client import async_create_clientsession
except ImportError:  # unit testy bez plného HA
    async_create_clientsession = None  # type: ignore[assignment]

try:
    from homeassistant.util.ssl import get_default_context
except ImportError:  # unit testy bez plného HA nebo starší prostředí
    get_default_context = None  # type: ignore[assignment]

from .api import (
    CezApiError,
    CezDistribuceApiClient,
    CezInvalidCredentialsError,
    extract_supply_points,
)
from .const import (
    CONF_ANLAGE,
    CONF_EAN,
    CONF_ENABLE_COSTS,
    CONF_ENABLE_HDO,
    CONF_ENABLE_OUTAGES,
    CONF_ENABLE_PND,
    CONF_ENABLE_READINGS,
    CONF_HDO_SIGNAL,
    CONF_OM_TYPE,
    CONF_PARTNER,
    CONF_PASSWORD,
    CONF_PND_DEVICE_SET_ID,
    CONF_PND_ELECTROMETER_ID,
    CONF_PORTAL_ENVIRONMENT,
    CONF_PORTAL_PARTNER,
    CONF_PRICE_NT,
    CONF_PRICE_PRODUCTION,
    CONF_PRICE_SCHEDULE,
    CONF_PRICE_VT,
    CONF_USERNAME,
    DEFAULT_ENABLE_COSTS,
    DEFAULT_ENABLE_HDO,
    DEFAULT_ENABLE_OUTAGES,
    DEFAULT_ENABLE_PND,
    DEFAULT_ENABLE_PRODUCTION_COSTS,
    DEFAULT_ENABLE_READINGS,
    DEFAULT_PRICE_NT,
    DEFAULT_PRICE_PRODUCTION,
    DEFAULT_PRICE_VT,
    DEVICE_SUBGROUPS,
    DOMAIN,
    MAX_BACKFILL_YEARS,
    OM_TYPE_CONSUMPTION,
    OM_TYPES_PRODUCTION,
    SERVICE_RECALCULATE_STATISTICS,
    mask_ean,
)
from .coordinator import CezDistribuceCoordinator, async_remove_storage_for_ean
from .pricing import PriceScheduleError, parse_iso_date

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]

CONFIG_SCHEMA = (
    cv.config_entry_only_config_schema(DOMAIN)
    if cv is not None and hasattr(cv, "config_entry_only_config_schema")
    else vol.Schema({})
)

_STR_VALIDATOR = cv.string if (cv is not None and hasattr(cv, "string")) else vol.Coerce(str)
_BOOL_VALIDATOR = cv.boolean if (cv is not None and hasattr(cv, "boolean")) else bool
_DATE_VALIDATOR = (
    vol.Any(cv.date, cv.string)
    if (cv is not None and hasattr(cv, "date") and hasattr(cv, "string") and hasattr(vol, "Any"))
    else object
)

SERVICE_RECALCULATE_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_EAN): _STR_VALIDATOR,
        vol.Optional("days"): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=365 * MAX_BACKFILL_YEARS)
        ),
        vol.Optional("start_date"): _DATE_VALIDATOR,
        vol.Optional("end_date"): _DATE_VALIDATOR,
        vol.Optional("recalculate_costs_only", default=False): _BOOL_VALIDATOR,
        vol.Optional("dry_run", default=False): _BOOL_VALIDATOR,
    }
)


def _validation_error(
    translation_key: str,
    fallback_message: str,
    placeholders: dict[str, str] | None = None,
) -> Exception:
    """Vytvoří přeložitelnou ServiceValidationError (s fallbackem pro unit testy)."""
    try:
        return ServiceValidationError(
            fallback_message,
            translation_domain=DOMAIN,
            translation_key=translation_key,
            translation_placeholders=placeholders,
        )
    except TypeError:
        return ServiceValidationError(fallback_message)


def get_coordinator(
    hass: HomeAssistant, entry: ConfigEntry
) -> CezDistribuceCoordinator | None:
    """Vrátí koordinátor z `entry.runtime_data` (se zálohou na `hass.data`)."""
    coord = getattr(entry, "runtime_data", None)
    if isinstance(coord, CezDistribuceCoordinator):
        return coord
    fallback = (hass.data.get(DOMAIN) or {}).get(entry.entry_id)
    return fallback if isinstance(fallback, CezDistribuceCoordinator) else None


def _all_loaded_coordinators(hass: HomeAssistant) -> list[CezDistribuceCoordinator]:
    """Vrátí všechny aktivní koordinátory z načtených config entries i případného hass.data."""
    coordinators: list[CezDistribuceCoordinator] = []
    seen_ids: set[int] = set()
    config_entries = getattr(hass, "config_entries", None)
    loaded_fn = (
        getattr(config_entries, "async_loaded_entries", None)
        if config_entries is not None
        else None
    )
    if callable(loaded_fn):
        for entry in loaded_fn(DOMAIN):
            coord = getattr(entry, "runtime_data", None)
            if isinstance(coord, CezDistribuceCoordinator) and id(coord) not in seen_ids:
                seen_ids.add(id(coord))
                coordinators.append(coord)
    for coord in (hass.data.get(DOMAIN) or {}).values():
        if isinstance(coord, CezDistribuceCoordinator) and id(coord) not in seen_ids:
            seen_ids.add(id(coord))
            coordinators.append(coord)
    return coordinators


def _parse_service_date(raw: Any, field_name: str) -> date:
    """Naparsuje datum z volání služby (date/datetime/ISO YYYY-MM-DD)."""
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    try:
        return parse_iso_date(raw)
    except PriceScheduleError as err:
        raise _validation_error(
            "invalid_date",
            f"Invalid value for '{field_name}': {err}",
            {"field": field_name},
        ) from err


def _make_session_factory(hass: HomeAssistant) -> Any:
    """Vrátí továrnu na aiohttp sessions sdílející HA connector (pokud běží v HA)."""
    if callable(async_create_clientsession):
        return lambda **kwargs: async_create_clientsession(
            hass, auto_cleanup=False, **kwargs
        )
    return None


def _async_create_background_task(
    hass: HomeAssistant,
    coro: Coroutine[Any, Any, Any],
    name: str,
    *,
    entry: ConfigEntry | None = None,
    coordinator: CezDistribuceCoordinator | None = None,
) -> Any:
    """Spustí úlohu na pozadí tak, aby neblokovala start Home Assistantu."""
    entry_create_bg = (
        getattr(entry, "async_create_background_task", None)
        if entry is not None
        else None
    )
    if callable(entry_create_bg):
        task = entry_create_bg(hass, coro, name)
    else:
        create_bg = getattr(hass, "async_create_background_task", None)
        if callable(create_bg):
            task = create_bg(coro, name)
        else:
            task = hass.async_create_task(coro, name=name)
    if coordinator is not None and hasattr(coordinator, "track_background_task"):
        coordinator.track_background_task(task)
    return task


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Zaregistruje doménové služby ČEZ při startu Home Assistantu."""
    _async_register_services(hass)
    return True


def _async_register_services(hass: HomeAssistant) -> None:
    """Zaregistruje administrátorské doménové služby ČEZ (pokud ještě nejsou registrované)."""
    if hass.services.has_service(DOMAIN, SERVICE_RECALCULATE_STATISTICS):
        return

    async def _handle_recalculate(call: ServiceCall) -> dict[str, Any] | None:
        target_ean = (call.data.get(CONF_EAN) or "").strip()
        raw_days = call.data.get("days")
        raw_start = call.data.get("start_date")
        raw_end = call.data.get("end_date")
        if isinstance(raw_start, str) and not raw_start.strip():
            raw_start = None
        if isinstance(raw_end, str) and not raw_end.strip():
            raw_end = None
        recalculate_costs_only = bool(call.data.get("recalculate_costs_only", False))
        dry_run = bool(call.data.get("dry_run", False))

        start_date: date | None = None
        end_date: date | None = None
        if raw_start is not None or raw_end is not None:
            if raw_start is None or raw_end is None:
                raise _validation_error(
                    "missing_date_pair",
                    "Both 'start_date' and 'end_date' must be provided together.",
                )
            if raw_days is not None:
                raise _validation_error(
                    "days_with_dates",
                    "Do not combine 'days' with 'start_date' / 'end_date'.",
                )
            start_date = _parse_service_date(raw_start, "start_date")
            end_date = _parse_service_date(raw_end, "end_date")
            if end_date < start_date:
                raise _validation_error(
                    "end_before_start",
                    "'end_date' must not be earlier than 'start_date'.",
                )
            if (end_date - start_date).days + 1 > 365 * MAX_BACKFILL_YEARS:
                raise _validation_error(
                    "date_range_too_large",
                    f"Recalculation range cannot exceed {365 * MAX_BACKFILL_YEARS} days.",
                    {"max_days": str(365 * MAX_BACKFILL_YEARS)},
                )
            days = max(1, (end_date - start_date).days + 1)
        else:
            days = int(raw_days) if raw_days is not None else 30

        coordinators = _all_loaded_coordinators(hass)
        matched = 0
        results: list[dict[str, Any]] = []
        for coordinator in coordinators:
            if target_ean and coordinator.ean != target_ean:
                continue
            if (
                not target_ean
                and recalculate_costs_only
                and coordinator.is_production
                and not coordinator.enable_costs
            ):
                continue
            matched += 1
            call_kwargs: dict[str, Any] = {
                "days": days,
                "recalculate_costs_only": recalculate_costs_only,
            }
            if start_date is not None or end_date is not None or dry_run:
                call_kwargs["start_date"] = start_date
                call_kwargs["end_date"] = end_date
                call_kwargs["dry_run"] = dry_run
            try:
                res = await coordinator.async_recalculate_statistics(**call_kwargs)
            except ConfigEntryAuthFailed as err:
                await coordinator.async_handle_auth_failed(err)
                raise HomeAssistantError(str(err)) from err
            if isinstance(res, dict):
                results.append(res)
        if target_ean and matched == 0:
            _LOGGER.warning(
                "Služba %s.%s: nebylo nalezeno žádné odběrné místo s EAN '%s'.",
                DOMAIN,
                SERVICE_RECALCULATE_STATISTICS,
                mask_ean(target_ean),
            )
        if not getattr(call, "return_response", True):
            return None
        return {
            "dry_run": dry_run,
            "matched": matched,
            "results": results,
        }

    supports_response = (
        SupportsResponse.OPTIONAL if SupportsResponse is not None else None
    )
    if callable(async_register_admin_service):
        reg_kwargs: dict[str, Any] = {"schema": SERVICE_RECALCULATE_SCHEMA}
        if supports_response is not None:
            reg_kwargs["supports_response"] = supports_response
        async_register_admin_service(
            hass,
            DOMAIN,
            SERVICE_RECALCULATE_STATISTICS,
            _handle_recalculate,
            **reg_kwargs,
        )
        return

    register_fn = hass.services.async_register
    reg_kwargs = {"schema": SERVICE_RECALCULATE_SCHEMA}
    if supports_response is not None:
        try:
            params = inspect.signature(register_fn).parameters
            if "supports_response" in params:
                reg_kwargs["supports_response"] = supports_response
        except (TypeError, ValueError):
            pass
    register_fn(
        DOMAIN,
        SERVICE_RECALCULATE_STATISTICS,
        _handle_recalculate,
        **reg_kwargs,
    )


async def _async_enrich_partner_and_anlage(
    hass: HomeAssistant,
    entry: ConfigEntry,
    client: CezDistribuceApiClient,
    coordinator: CezDistribuceCoordinator,
    uid: str,
) -> None:
    """Na pozadí doplní metadata pro volitelná hodinová data."""
    partner = entry.data.get(CONF_PARTNER, "")
    anlage = entry.data.get(CONF_ANLAGE, "")

    if partner and anlage:
        return
    # První refresh mohl UID obnovit (issue #43).
    uid = coordinator.uid or uid
    ean = entry.data.get(CONF_EAN, "")

    try:
        if not partner:
            # Podle UID, se zálohou podle EAN - uložené UID může být
            # zastaralé (issue #43).
            points = extract_supply_points(await client.get_supply_points())
            match = next((p for p in points if uid and p.get("uid") == uid), None)
            if match is None:
                match = next((p for p in points if p.get("ean") == ean), None)
            if match is not None:
                partner = match.get("partner", "")

        if not anlage:
            _LOGGER.debug("Dohledávám technické číslo odběrného místa na pozadí.")
            # Výroba/mikrozdroj odečty nestahuje, takže tohle je u ní
            # jediné místo, kde se zastaralé UID projeví - proto i tady
            # obnova UID (issue #43, review).
            detail = await coordinator.async_call_with_uid_recovery(
                client.get_supply_point_detail
            )
            if isinstance(detail, dict):
                anlage = (
                    (detail.get("anlage_Dist") or {}).get("cislo")
                    or detail.get("anlage", "")
                )

        updated_data = dict(entry.data)
        if partner:
            updated_data[CONF_PARTNER] = partner
        if anlage:
            updated_data[CONF_ANLAGE] = anlage
        if updated_data != entry.data:
            hass.config_entries.async_update_entry(entry, data=updated_data)
        if partner and anlage:
            coordinator.set_partner_and_anlage(partner, anlage)
            _LOGGER.info(
                "Doplnil jsem metadata pro hodinová data; aktivuji jejich načítání."
            )
            await coordinator.async_refresh()
        else:
            _LOGGER.debug(
                "Metadata pro hodinová data zatím nejsou kompletní "
                "(partner=%s, anlage=%s).",
                bool(partner),
                bool(anlage),
            )
    except asyncio.CancelledError:
        raise
    except CezInvalidCredentialsError as err:
        _LOGGER.warning(
            "Přihlášení do ČEZ při doplňování metadat selhalo (%s); spouštím re-autorizaci.",
            err,
        )
        await coordinator.async_handle_auth_failed(err, entry=entry)
    except Exception:  # noqa: BLE001
        _LOGGER.exception(
            "Nepodařilo se doplnit metadata pro hodinová data; "
            "ostatní senzory zůstávají funkční."
        )


async def _async_ensure_portal_environment(
    hass: HomeAssistant,
    entry: ConfigEntry,
    client: CezDistribuceApiClient,
    uid: str,
    ean: str,
) -> None:
    """Zajistí, že je vybrané prostředí portálu s odběrným místem entry (issue #37).

    Týká se jen účtů, které po přihlášení vybírají prostředí. Entries
    založené před touto verzí prostředí uložené nemají a výchozí volba
    (Domácnost) nemusí obsahovat jejich EAN; stejně tak když uložené
    prostředí z portálu zmizelo.
    """
    if not client.environment_options:
        return
    if entry.data.get(CONF_PORTAL_ENVIRONMENT) and not client.preferred_environment_missing:
        return

    _LOGGER.info("Dohledávám prostředí portálu ČEZ s odběrným místem této integrace.")
    try:
        environment = await client.find_environment_for_supply_point(uid, ean)
    except (CezApiError, aiohttp.ClientError, TimeoutError) as err:
        raise ConfigEntryNotReady(
            f"Nepodařilo se dohledat prostředí portálu ČEZ: {err}"
        ) from err
    if environment is None:
        raise ConfigEntryError(
            "Odběrné místo této integrace není vidět v žádném prostředí portálu "
            "ČEZ Distribuce. Překonfigurujte integraci, nebo ji přidejte znovu."
        )
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_PORTAL_ENVIRONMENT: environment[0],
            CONF_PORTAL_PARTNER: environment[1],
        },
    )
    _LOGGER.info("Prostředí portálu ČEZ uloženo do konfigurace (%s).", environment[0])


def _ensure_main_device(hass: HomeAssistant, entry: ConfigEntry, ean: str) -> None:
    """Zajistí existenci hlavního zařízení (elektroměru) před načtením podzařízení."""
    if dr is None or not hasattr(dr, "async_get"):
        return
    try:
        dev_reg = dr.async_get(hass)
        if dev_reg is None or not hasattr(dev_reg, "async_get_or_create"):
            return
        dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, ean)},
            name=entry.title,
            manufacturer="ČEZ",
            model="Elektroměr",
        )
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Registrace hlavního zařízení ČEZ přeskočena.", exc_info=True)


def _cleanup_empty_subdevices(hass: HomeAssistant, ean: str) -> None:
    """Odebere podzařízení (HDO / Spotřeba / Ceny), která už nemají žádné entity."""
    if dr is None or er is None or not hasattr(dr, "async_get") or not hasattr(er, "async_get"):
        return
    try:
        dev_reg = dr.async_get(hass)
        ent_reg = er.async_get(hass)
        if dev_reg is None or ent_reg is None:
            return
        for group in DEVICE_SUBGROUPS:
            device = dev_reg.async_get_device(identifiers={(DOMAIN, f"{ean}_{group}")})
            if device is None:
                continue
            if not er.async_entries_for_device(
                ent_reg, device.id, include_disabled_entities=True
            ):
                _LOGGER.info("Odstraňuji prázdné podzařízení %s.", group)
                dev_reg.async_remove_device(device.id)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Úklid prázdných podzařízení ČEZ přeskočen.", exc_info=True)


async def _async_background_startup(
    hass: HomeAssistant,
    entry: ConfigEntry,
    client: CezDistribuceApiClient,
    coordinator: CezDistribuceCoordinator,
    uid: str,
    ean: str,
    partner: str,
    anlage: str,
) -> None:
    """Provede přihlášení k portálu a první aktualizaci na pozadí po startu z cache."""
    t0 = time.monotonic()
    # Pokud starší cache ještě neměla pnd_snapshot, naplníme senzory z Recorderu
    # ještě před pomalým síťovým přihlášením k portálu.
    if (
        coordinator.enable_pnd
        and partner
        and anlage
        and coordinator.last_pnd_timestamp is None
        and coordinator.data is not None
    ):
        try:
            await coordinator._async_hydrate_pnd_from_recorder(dict(coordinator.data))
            if coordinator.last_pnd_timestamp is not None:
                coordinator.async_set_updated_data(coordinator.data)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Hydratace PND z Recorderu na pozadí selhala.", exc_info=True)
    needs_portal_login = coordinator.needs_portal_auth or (
        coordinator.enable_pnd and (not partner or not anlage)
    )
    if needs_portal_login:
        try:
            ensure_login = getattr(client, "_ensure_auth_login", None)
            if callable(ensure_login):
                await ensure_login()
            else:
                await client.login()
        except asyncio.CancelledError:
            raise
        except CezInvalidCredentialsError as err:
            _LOGGER.warning("Přihlášení do ČEZ selhalo (%s); spouštím re-autorizaci.", err)
            await coordinator.async_handle_auth_failed(err, entry=entry)
            return
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Portál ČEZ je při startu nedostupný (%s); ponechávám uložená data "
                "z cache a zkusím znovu v příštím cyklu.",
                err,
            )
            return

    t_login = time.monotonic()
    if needs_portal_login:
        try:
            await _async_ensure_portal_environment(hass, entry, client, uid, ean)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Dohledání prostředí portálu ČEZ na pozadí selhalo: %s", err)
            return

    t_env = time.monotonic()
    try:
        await coordinator.async_refresh()
        if getattr(coordinator, "last_update_success", True) is False:
            return
        await coordinator.async_save_portal_cache_now()
        if coordinator.enable_pnd and (not partner or not anlage):
            await _async_enrich_partner_and_anlage(hass, entry, client, coordinator, uid)
    except asyncio.CancelledError:
        raise
    except ConfigEntryAuthFailed as err:
        _LOGGER.warning("Přihlášení do ČEZ selhalo (%s); spouštím re-autorizaci.", err)
        await coordinator.async_handle_auth_failed(err, entry=entry)
        return
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Úvodní aktualizace ČEZ na pozadí selhala.")
        return

    t_done = time.monotonic()
    _LOGGER.debug(
        "Start ČEZ na pozadí dokončen za %.2f s (login=%.2f s, prostředí=%.2f s, refresh+PND=%.2f s).",
        t_done - t0,
        t_login - t0,
        t_env - t_login,
        t_done - t_env,
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Nastaví integraci z config entry."""
    t_start = time.monotonic()
    username = entry.data[CONF_USERNAME]
    password = entry.data[CONF_PASSWORD]
    ean = entry.data[CONF_EAN]
    uid = entry.data.get("uid", "")
    if not (entry.title or "").strip():
        hass.config_entries.async_update_entry(
            entry, title=f"ČEZ {ean}".strip() or "ČEZ"
        )
        _LOGGER.warning(
            "Config entry neměl název; nastavil jsem bezpečný náhradní název."
        )
    # Chybí u config entries založených před přidáním rozlišení OM typu -
    # bere se jako běžná spotřeba, aby se chování neměnilo (viz const.py).
    om_type = entry.data.get(CONF_OM_TYPE) or OM_TYPE_CONSUMPTION

    _LOGGER.debug(
        "Nastavuji ČEZ config entry (EAN uložen=%s, UID uložen=%s).",
        bool(ean),
        bool(uid),
    )
    portal_environment = (
        (entry.data[CONF_PORTAL_ENVIRONMENT], entry.data[CONF_PORTAL_PARTNER])
        if entry.data.get(CONF_PORTAL_ENVIRONMENT) and entry.data.get(CONF_PORTAL_PARTNER)
        else None
    )
    session_factory = _make_session_factory(hass)
    ssl_context = (
        get_default_context()
        if session_factory is None and get_default_context is not None
        else None
    )
    client_kwargs: dict[str, Any] = {
        "username": username,
        "password": password,
        "portal_environment": portal_environment,
        "ssl_context": ssl_context,
    }
    if session_factory is not None:
        client_kwargs["session_factory"] = session_factory
    client = CezDistribuceApiClient(**client_kwargs)

    partner = entry.data.get(CONF_PARTNER, "")
    anlage = entry.data.get(CONF_ANLAGE, "")
    hdo_signal = entry.options.get(
        CONF_HDO_SIGNAL, entry.data.get(CONF_HDO_SIGNAL, "")
    )
    price_vt = float(
        entry.options.get(CONF_PRICE_VT, entry.data.get(CONF_PRICE_VT, DEFAULT_PRICE_VT))
    )
    price_nt = float(
        entry.options.get(CONF_PRICE_NT, entry.data.get(CONF_PRICE_NT, DEFAULT_PRICE_NT))
    )
    price_production = float(
        entry.options.get(
            CONF_PRICE_PRODUCTION,
            entry.data.get(CONF_PRICE_PRODUCTION, DEFAULT_PRICE_PRODUCTION),
        )
    )
    price_schedule = entry.options.get(
        CONF_PRICE_SCHEDULE, entry.data.get(CONF_PRICE_SCHEDULE)
    )

    is_production = om_type in OM_TYPES_PRODUCTION

    def _flag(key: str, default: bool) -> bool:
        return bool(entry.options.get(key, entry.data.get(key, default)))

    enable_hdo = _flag(CONF_ENABLE_HDO, DEFAULT_ENABLE_HDO)
    enable_readings = _flag(CONF_ENABLE_READINGS, DEFAULT_ENABLE_READINGS)
    enable_outages = _flag(CONF_ENABLE_OUTAGES, DEFAULT_ENABLE_OUTAGES)
    enable_pnd = _flag(CONF_ENABLE_PND, DEFAULT_ENABLE_PND)
    enable_costs = _flag(
        CONF_ENABLE_COSTS,
        DEFAULT_ENABLE_PRODUCTION_COSTS if is_production else DEFAULT_ENABLE_COSTS,
    )

    def _store_new_uid(new_uid: str) -> None:
        # Portál pro stejný EAN vrátil jiné UID (issue #43) - coordinator
        # ho volá až po úspěšném načtení odečtů s novým UID.
        hass.config_entries.async_update_entry(entry, data={**entry.data, "uid": new_uid})

    coordinator = CezDistribuceCoordinator(
        hass,
        client,
        ean=ean,
        uid=uid,
        partner=partner,
        anlage=anlage,
        om_type=om_type,
        hdo_signal=hdo_signal,
        price_vt=price_vt,
        price_nt=price_nt,
        price_production=price_production,
        price_schedule=price_schedule,
        on_uid_changed=_store_new_uid,
        on_auth_failed=lambda: (
            entry.async_start_reauth(hass)
            if callable(getattr(entry, "async_start_reauth", None))
            else None
        ),
        defer_initial_pnd_sync=bool(enable_pnd and partner and anlage),
        enable_hdo=enable_hdo,
        enable_readings=enable_readings,
        enable_outages=enable_outages,
        enable_pnd=enable_pnd,
        enable_costs=enable_costs,
        pnd_device_set_id=entry.data.get(CONF_PND_DEVICE_SET_ID),
        pnd_electrometer_id=entry.data.get(CONF_PND_ELECTROMETER_ID),
        config_entry=entry,
    )

    # Rychlá cesta při restartu HA: pokud existuje lokální cache portálových dat,
    # naplníme entity ihned z disku + Recorderu (< 0,5 s) a přihlášení i čerstvé
    # stažení dat z ČEZ provedeme na pozadí bez blokování startu HA.
    if await coordinator.async_hydrate_from_cache():
        t_cache = time.monotonic()
        entry.runtime_data = coordinator
        _async_register_services(hass)
        _ensure_main_device(hass, entry, ean)
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        _cleanup_empty_subdevices(hass, ean)
        t_platforms = time.monotonic()
        entry.async_on_unload(client.async_close)
        _async_create_background_task(
            hass,
            _async_background_startup(
                hass, entry, client, coordinator, uid, ean, partner, anlage
            ),
            name=f"{DOMAIN} background startup {mask_ean(ean)}",
            entry=entry,
            coordinator=coordinator,
        )
        _LOGGER.info(
            "Start ČEZ (EAN %s) z cache dokončen za %.2f s (cache=%.2f s, platformy=%.2f s); "
            "přihlášení a aktualizace běží na pozadí.",
            mask_ean(ean),
            time.monotonic() - t_start,
            t_cache - t_start,
            t_platforms - t_cache,
        )
        return True

    # První spuštění (bez cache): synchronní přihlášení a načtení portálových dat,
    # aby se spolehlivě rozpoznal typ tarifu (jednotarif vs. HDO) a ověřilo heslo.
    needs_portal_login = coordinator.needs_portal_auth or (
        enable_pnd and (not partner or not anlage)
    )
    if needs_portal_login:
        try:
            await client.login()
        except CezInvalidCredentialsError as err:
            await client.async_close()
            raise ConfigEntryAuthFailed(str(err)) from err
        except Exception as err:
            # Síť, timeout, změna přihlašovacího toku nebo mezikrok portálu
            # (podmínky, smlouva) - HA to zkusí znovu s rostoucím odstupem.
            await client.async_close()
            raise ConfigEntryNotReady(f"Přihlášení do ČEZ selhalo: {err}") from err

    entry.async_on_unload(client.async_close)
    if needs_portal_login:
        try:
            await _async_ensure_portal_environment(hass, entry, client, uid, ean)
        except Exception:
            await client.async_close()
            raise
    t_login = time.monotonic()
    t_env = t_login
    _LOGGER.debug(
        "Přihlášení config entry dokončeno za %.2f s; pokračuji načtením dat.",
        t_login - t_start,
    )

    await coordinator.async_config_entry_first_refresh()
    t_refresh = time.monotonic()
    _LOGGER.debug(
        "První načtení dat config entry dokončeno za %.2f s.",
        t_refresh - t_login,
    )

    entry.runtime_data = coordinator
    _async_register_services(hass)

    _ensure_main_device(hass, entry, ean)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _cleanup_empty_subdevices(hass, ean)
    t_platforms = time.monotonic()
    _LOGGER.debug("Platformy ČEZ byly načteny.")
    if enable_pnd and partner and anlage:
        _async_create_background_task(
            hass,
            coordinator.async_sync_pnd_in_background(),
            name=f"{DOMAIN} initial pnd sync {mask_ean(ean)}",
            entry=entry,
            coordinator=coordinator,
        )
        _LOGGER.debug("Synchronizace hodinových dat (MEPAS) běží na pozadí.")
    else:
        if enable_pnd:
            _async_create_background_task(
                hass,
                _async_enrich_partner_and_anlage(hass, entry, client, coordinator, uid),
                name=f"{DOMAIN} enrich supply point metadata",
                entry=entry,
                coordinator=coordinator,
            )
            _LOGGER.debug("Dohledání metadat hodinových dat běží na pozadí.")
        _async_create_background_task(
            hass,
            coordinator.async_save_portal_cache_now(),
            name=f"{DOMAIN} save portal cache {mask_ean(ean)}",
            entry=entry,
            coordinator=coordinator,
        )
    _LOGGER.info(
        "Start ČEZ (EAN %s) bez cache (%s) dokončen za %.2f s "
        "(login+prostředí=%.2f s, refresh=%.2f s, platformy=%.2f s).",
        mask_ean(ean),
        coordinator.cache_miss_reason or "neznámý důvod",
        time.monotonic() - t_start,
        t_env - t_start,
        t_refresh - t_env,
        t_platforms - t_refresh,
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Odstraní integraci a bezpečně ukončí úlohy na pozadí, Store i HTTP sessions."""
    coordinator = get_coordinator(hass, entry)
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        if coordinator is not None:
            if hasattr(coordinator, "async_shutdown"):
                await coordinator.async_shutdown()
            if hasattr(coordinator, "async_cancel_background_tasks"):
                await coordinator.async_cancel_background_tasks()
            if hasattr(coordinator, "async_flush_stores"):
                await coordinator.async_flush_stores()
            if hasattr(coordinator, "async_close_client"):
                await coordinator.async_close_client()
        (hass.data.get(DOMAIN) or {}).pop(entry.entry_id, None)
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Uklidí uložená data a oznámení při smazání config entry."""
    ean = entry.data.get(CONF_EAN, "")
    entry_id = getattr(entry, "entry_id", None)
    if ean or entry_id:
        await async_remove_storage_for_ean(hass, ean, entry_id=entry_id)
