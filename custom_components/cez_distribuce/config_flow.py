"""Config flow pro ČEZ."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import AbortFlow
try:
    from homeassistant.config_entries import ConfigFlowResult
except ImportError:  # unit testy / starší stuby
    from homeassistant.data_entry_flow import FlowResult as ConfigFlowResult  # type: ignore[assignment]
from homeassistant.util import dt as dt_util

from homeassistant.helpers.selector import (
    DateSelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

try:
    from homeassistant.data_entry_flow import section as flow_section
except ImportError:
    flow_section = None  # type: ignore[assignment]

try:
    from homeassistant.helpers.aiohttp_client import async_create_clientsession
except ImportError:
    async_create_clientsession = None  # type: ignore[assignment]

try:
    from homeassistant.util.ssl import get_default_context
except ImportError:
    get_default_context = None  # type: ignore[assignment]

from .api import (
    CezAuthError,
    CezDistribuceApiClient,
    CezInvalidCredentialsError,
    CezPortalNoDataAccessError,
    CezPortalUnavailableError,
    CezUnexpectedLoginPageError,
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
    CONF_PRICE_VALID_FROM,
    CONF_PRICE_VT,
    CONF_USERNAME,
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
    OM_TYPE_CONSUMPTION,
    OM_TYPES_PRODUCTION,
    PORTAL_ENVIRONMENT_NAMES,
)
from .hdo_split import build_hdo_signal_options
from .pricing import (
    MAX_PRICE_PER_KWH,
    PriceScheduleError,
    format_price_schedule_markdown,
    normalize_price_schedule,
    update_price_schedule_from_options,
)

_LOGGER = logging.getLogger(__name__)

USERNAME_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.TEXT, autocomplete="username")
)
PASSWORD_SELECTOR = TextSelector(
    TextSelectorConfig(
        type=TextSelectorType.PASSWORD, autocomplete="current-password"
    )
)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): USERNAME_SELECTOR,
        vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
    }
)

_CONSUMPTION_FEATURE_DEFAULTS: tuple[tuple[str, bool], ...] = (
    (CONF_ENABLE_HDO, DEFAULT_ENABLE_HDO),
    (CONF_ENABLE_READINGS, DEFAULT_ENABLE_READINGS),
    (CONF_ENABLE_OUTAGES, DEFAULT_ENABLE_OUTAGES),
    (CONF_ENABLE_PND, DEFAULT_ENABLE_PND),
    (CONF_ENABLE_COSTS, DEFAULT_ENABLE_COSTS),
)
_PRODUCTION_FEATURE_DEFAULTS: tuple[tuple[str, bool], ...] = (
    (CONF_ENABLE_OUTAGES, DEFAULT_ENABLE_OUTAGES),
    (CONF_ENABLE_PND, DEFAULT_ENABLE_PND),
    (CONF_ENABLE_COSTS, DEFAULT_ENABLE_PRODUCTION_COSTS),
)
SECTION_FEATURES = "features"


def _hass_language(hass: Any) -> str:
    config = getattr(hass, "config", None)
    lang = getattr(config, "language", None) or "cs"
    return "cs" if str(lang).lower().startswith("cs") else "en"


def _hass_currency(hass: Any) -> str:
    config = getattr(hass, "config", None)
    currency = getattr(config, "currency", None) or "CZK"
    return str(currency).strip().upper() or "CZK"


def _date_field_validator() -> Any:
    """Kalendářový selektor data v HA UI."""
    return DateSelector()


def _entry_feature_enabled(
    entry: config_entries.ConfigEntry, key: str, default: bool = True
) -> bool:
    return bool(entry.options.get(key, entry.data.get(key, default)))


def _has_any_enabled_feature(
    values: Mapping[str, Any], is_production: bool, *, include_hdo: bool = True
) -> bool:
    if is_production:
        return any(bool(values.get(k, d)) for k, d in _PRODUCTION_FEATURE_DEFAULTS)
    keys = [
        (k, d)
        for k, d in _CONSUMPTION_FEATURE_DEFAULTS
        if include_hdo or k != CONF_ENABLE_HDO
    ]
    return any(bool(values.get(k, d)) for k, d in keys)


def _extract_feature_inputs(user_input: Mapping[str, Any]) -> Mapping[str, Any]:
    """Podporuje jak vnořenou sekci 'features' (HA 2024.4+), tak ploché klíče."""
    nested = user_input.get(SECTION_FEATURES)
    if isinstance(nested, Mapping):
        return nested
    return user_input


def _build_features_schema_fields(
    feature_defs: tuple[tuple[str, bool], ...],
    defaults: Mapping[str, Any],
    fallback_values: Mapping[str, bool] | None = None,
) -> dict[Any, Any]:
    feature_inputs = _extract_feature_inputs(defaults)
    inner: dict[Any, Any] = {}
    for key, default in feature_defs:
        fallback = (
            fallback_values[key]
            if fallback_values is not None and key in fallback_values
            else default
        )
        inner[vol.Required(key, default=bool(feature_inputs.get(key, fallback)))] = bool
    if flow_section is not None:
        return {
            vol.Required(SECTION_FEATURES): flow_section(
                vol.Schema(inner), {"collapsed": False}
            )
        }
    return inner


class CezDistribuceConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Průvodce nastavením integrace ČEZ."""

    VERSION = 1

    def __init__(self) -> None:
        self._username: str = ""
        self._password: str = ""
        self._supply_points: list[dict] = []
        self._selected_ean: str = ""
        self._selected_uid: str = ""
        self._selected_partner: str = ""
        self._selected_anlage: str = ""
        self._selected_title: str = ""
        self._selected_om_type: str = ""
        self._selected_environment: tuple[str, str] | None = None
        self._hdo_signals: list[str] = []
        self._signals_data: Any = None
        self._signals_loaded: bool = False
        self._signals_load_failed: bool = False

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Volba „Konfigurovat“ - ceny VT/NT (issue #44)."""
        return CezOptionsFlow()

    @classmethod
    @callback
    def async_supports_options_flow(cls, config_entry: config_entries.ConfigEntry) -> bool:
        """Možnosti integrace (funkce, u spotřeby i HDO a ceny) jsou dostupné pro všechna OM."""
        return True

    @staticmethod
    def _login_error_key(err: Exception) -> str:
        """Převede výjimku z přihlášení na klíč chyby formuláře."""
        if isinstance(err, CezInvalidCredentialsError):
            return "invalid_auth"
        if isinstance(err, CezPortalUnavailableError):
            _LOGGER.warning("%s", err)
            return "portal_unavailable"
        if isinstance(err, CezUnexpectedLoginPageError):
            return "portal_action_required"
        if isinstance(err, CezPortalNoDataAccessError):
            _LOGGER.warning("%s", err)
            return "portal_no_data_access"
        if not isinstance(err, CezAuthError):
            _LOGGER.exception("Neočekávaná chyba při přihlašování", exc_info=err)
        return "cannot_connect"

    def _create_client(
        self,
        *,
        username: str | None = None,
        password: str | None = None,
    ) -> CezDistribuceApiClient:
        """Vytvoří nového API klienta sdílejícího HA aiohttp connector (nebo SSL fallback)."""
        session_factory = (
            (lambda **kw: async_create_clientsession(self.hass, auto_cleanup=False, **kw))
            if callable(async_create_clientsession) and getattr(self, "hass", None) is not None
            else None
        )
        ssl_context = (
            get_default_context()
            if session_factory is None and get_default_context is not None
            else None
        )
        client_kwargs: dict[str, Any] = {
            "username": self._username if username is None else username,
            "password": self._password if password is None else password,
            "ssl_context": ssl_context,
        }
        if session_factory is not None:
            client_kwargs["session_factory"] = session_factory
        return CezDistribuceApiClient(**client_kwargs)

    async def _async_abort_if_selected_configured(self) -> None:
        """Nastaví unique_id podle EAN a okamžitě ukončí flow, pokud už existuje."""
        await self.async_set_unique_id(self._selected_ean)
        self._abort_if_unique_id_configured()

    async def _async_load_hdo_signals(self, client: CezDistribuceApiClient) -> None:
        """Načte HDO signály pro vybrané spotřební OM v rámci aktivní session."""
        self._signals_load_failed = False
        try:
            if self._selected_environment:
                await client.select_environment(*self._selected_environment)
            self._signals_data = await client.get_signals(self._selected_ean)
            options_loaded, _ = build_hdo_signal_options(
                self._signals_data,
                today=dt_util.now().date(),
                language=_hass_language(self.hass),
            )
            self._hdo_signals = list(options_loaded.keys())
            _LOGGER.debug(
                "Config flow: načteno HDO signálů=%d.",
                len(self._hdo_signals),
            )
        except Exception:
            self._signals_load_failed = True
            _LOGGER.exception("Nepodařilo se načíst HDO signály.")
        finally:
            self._signals_loaded = True

    # ------------------------------------------------------------------
    # Krok 1 – přihlašovací údaje
    # ------------------------------------------------------------------

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Zadání přihlašovacích údajů."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._username = user_input[CONF_USERNAME]
            self._password = user_input[CONF_PASSWORD]
            self._signals_data = None
            self._hdo_signals = []
            self._signals_loaded = False
            self._signals_load_failed = False

            try:
                async with self._create_client() as client:
                    _LOGGER.debug("Config flow: vytvářím klienta a přihlašuji se k ČEZ.")
                    await client.login()
                    _LOGGER.debug("Config flow: načítám odběrná místa.")
                    self._supply_points = await self._async_load_supply_points(client)
                    _LOGGER.debug(
                        "Config flow: načteno odběrných míst=%d.",
                        len(self._supply_points),
                    )
                    if len(self._supply_points) == 1:
                        self._select_point(self._supply_points[0])
                        await self._async_abort_if_selected_configured()
                        is_production = (
                            self._selected_om_type or OM_TYPE_CONSUMPTION
                        ) in OM_TYPES_PRODUCTION
                        if not is_production:
                            await self._async_load_hdo_signals(client)
            except AbortFlow:
                raise
            except Exception as err:  # noqa: BLE001
                errors["base"] = self._login_error_key(err)

            if not errors:
                if not self._supply_points:
                    errors["base"] = "no_supply_points"
                elif len(self._supply_points) == 1:
                    if self._signals_load_failed:
                        errors["base"] = "hdo_load_failed"
                    else:
                        return await self.async_step_select_hdo_signal()
                else:
                    return await self.async_step_select_supply_point()

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    # ------------------------------------------------------------------
    # Krok 2 – výběr odběrného místa (pokud je jich více)
    # ------------------------------------------------------------------

    async def async_step_select_supply_point(
        self,
        user_input: dict[str, Any] | None = None,
        *,
        errors: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Výběr odběrného místa."""
        form_errors = dict(errors or {})
        if user_input is not None:
            selected_ean = user_input[CONF_EAN]
            point = next(
                (p for p in self._supply_points if p.get("ean") == selected_ean), None
            )
            if point:
                self._select_point(point)
                await self._async_abort_if_selected_configured()
                self._signals_data = None
                self._hdo_signals = []
                self._signals_loaded = False
                self._signals_load_failed = False
                return await self.async_step_select_hdo_signal()

        show_environment = (
            len({p.get("_portal_environment") for p in self._supply_points}) > 1
        )
        options = {
            p["ean"]: self._supply_point_label(p, show_environment)
            for p in self._supply_points
            if "ean" in p
        }

        return self.async_show_form(
            step_id="select_supply_point",
            data_schema=vol.Schema({vol.Required(CONF_EAN): vol.In(options)}),
            errors=form_errors,
        )

    # ------------------------------------------------------------------
    # Krok 3 – výběr HDO signálu
    # ------------------------------------------------------------------

    async def async_step_select_hdo_signal(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Výběr kódu HDO signálu se spínacími časy, cen a funkcí integrace."""
        errors: dict[str, str] = {}

        is_production = (
            self._selected_om_type or OM_TYPE_CONSUMPTION
        ) in OM_TYPES_PRODUCTION

        # HDO/tarify se týkají jen běžné spotřeby ("S") - odběrné místo
        # výroby/mikrozdroje (FVE, typ "V"/"M"/"B") žádný spínací signál nemá,
        # pokračujeme rovnou na výběr funkcí (issue #24).
        if is_production:
            self._hdo_signals = []
            self._signals_data = None
            return await self.async_step_configure_features()

        if not self._signals_loaded and self._signals_data is None and not self._hdo_signals:
            try:
                async with self._create_client() as client:
                    await client.login()
                    await self._async_load_hdo_signals(client)
            except Exception:
                _LOGGER.exception("Nepodařilo se načíst HDO signály.")
                self._signals_loaded = True
                self._signals_load_failed = True

        if self._signals_load_failed and not self._hdo_signals:
            if len(self._supply_points) > 1:
                return await self.async_step_select_supply_point(
                    errors={"base": "hdo_load_failed"}
                )
            return self.async_show_form(
                step_id="user",
                data_schema=STEP_USER_DATA_SCHEMA,
                errors={"base": "hdo_load_failed"},
            )

        # Jednotarifní OM bez HDO signálů -> výběr funkcí a ceny VT
        if not self._hdo_signals:
            return await self.async_step_configure_features()

        options, signals_overview = build_hdo_signal_options(
            self._signals_data,
            today=dt_util.now().date(),
            language=_hass_language(self.hass),
            extra_codes=self._hdo_signals,
        )

        if user_input is not None:
            feature_inputs = _extract_feature_inputs(user_input)
            features = {
                k: bool(feature_inputs.get(k, d))
                for k, d in _CONSUMPTION_FEATURE_DEFAULTS
            }
            if not _has_any_enabled_feature(features, is_production=False):
                errors["base"] = "no_features_enabled"
            else:
                return await self._async_create_entry(
                    user_input[CONF_HDO_SIGNAL],
                    user_input[CONF_PRICE_VT],
                    user_input[CONF_PRICE_NT],
                    features=features,
                )

        _LOGGER.debug(
            "Config flow: zobrazuji výběr HDO signálu, možností=%d.",
            len(options),
        )
        defaults = user_input or {}
        return self.async_show_form(
            step_id="select_hdo_signal",
            data_schema=vol.Schema({
                vol.Required(
                    CONF_HDO_SIGNAL,
                    default=defaults.get(CONF_HDO_SIGNAL, self._hdo_signals[0]),
                ): vol.In(options),
                vol.Required(
                    CONF_PRICE_VT,
                    default=float(defaults.get(CONF_PRICE_VT, DEFAULT_PRICE_VT)),
                ): vol.All(vol.Coerce(float), vol.Range(min=0, max=MAX_PRICE_PER_KWH)),
                vol.Required(
                    CONF_PRICE_NT,
                    default=float(defaults.get(CONF_PRICE_NT, DEFAULT_PRICE_NT)),
                ): vol.All(vol.Coerce(float), vol.Range(min=0, max=MAX_PRICE_PER_KWH)),
                **_build_features_schema_fields(
                    _CONSUMPTION_FEATURE_DEFAULTS, defaults
                ),
            }),
            description_placeholders={
                "signal_count": str(len(options)),
                "signals_overview": signals_overview,
            },
            errors=errors,
        )

    async def async_step_configure_features(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Výběr aktivních funkcí pro jednotarifní nebo výrobní (FVE) odběrné místo."""
        errors: dict[str, str] = {}
        is_production = (
            self._selected_om_type or OM_TYPE_CONSUMPTION
        ) in OM_TYPES_PRODUCTION
        feature_defs = (
            _PRODUCTION_FEATURE_DEFAULTS
            if is_production
            else tuple(
                (k, d) for k, d in _CONSUMPTION_FEATURE_DEFAULTS if k != CONF_ENABLE_HDO
            )
        )

        if user_input is not None:
            feature_inputs = _extract_feature_inputs(user_input)
            features = {k: bool(feature_inputs.get(k, d)) for k, d in feature_defs}
            if not _has_any_enabled_feature(
                features, is_production=is_production, include_hdo=False
            ):
                errors["base"] = "no_features_enabled"
            else:
                if is_production:
                    price_prod = float(
                        user_input.get(CONF_PRICE_PRODUCTION, DEFAULT_PRICE_PRODUCTION)
                    )
                    return await self._async_create_entry(
                        "",
                        DEFAULT_PRICE_VT,
                        DEFAULT_PRICE_NT,
                        price_production=price_prod,
                        features=features,
                    )
                price_vt = float(user_input.get(CONF_PRICE_VT, DEFAULT_PRICE_VT))
                return await self._async_create_entry(
                    "", price_vt, price_vt, features=features
                )

        defaults = user_input or {}
        schema_fields: dict[Any, Any] = {}
        if is_production:
            schema_fields[
                vol.Optional(
                    CONF_PRICE_PRODUCTION,
                    default=float(
                        defaults.get(CONF_PRICE_PRODUCTION, DEFAULT_PRICE_PRODUCTION)
                    ),
                )
            ] = vol.All(vol.Coerce(float), vol.Range(min=0, max=MAX_PRICE_PER_KWH))
        else:
            schema_fields[
                vol.Required(
                    CONF_PRICE_VT,
                    default=float(defaults.get(CONF_PRICE_VT, DEFAULT_PRICE_VT)),
                )
            ] = vol.All(vol.Coerce(float), vol.Range(min=0, max=MAX_PRICE_PER_KWH))
        schema_fields.update(_build_features_schema_fields(feature_defs, defaults))

        return self.async_show_form(
            step_id="configure_features",
            data_schema=vol.Schema(schema_fields),
            errors=errors,
        )

    # ------------------------------------------------------------------
    # Reauth (změněné heslo) a reconfigure (údaje, prostředí portálu)
    # ------------------------------------------------------------------

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Spustí HA, když portál odmítne uložené heslo."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Zadání nového hesla ke stávajícímu účtu."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            async with self._create_client(
                username=entry.data[CONF_USERNAME],
                password=user_input[CONF_PASSWORD],
            ) as client:
                try:
                    await client.login()
                except Exception as err:  # noqa: BLE001
                    errors["base"] = self._login_error_key(err)
                else:
                    return self.async_update_reload_and_abort(
                        entry, data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD]}
                    )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR}),
            description_placeholders={"username": entry.data[CONF_USERNAME]},
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Změna přihlašovacích údajů a znovu dohledání prostředí portálu.

        Odběrné místo (EAN) se nemění - je na něm unique_id entry, entity
        i dlouhodobé statistiky. Jiné odběrné místo = nová integrace.
        """
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data_updates: dict[str, Any] = {
                CONF_USERNAME: user_input[CONF_USERNAME],
                CONF_PASSWORD: user_input[CONF_PASSWORD],
            }
            environment = None
            clear_environment = False
            clear_pnd_ids = False
            async with self._create_client(
                username=user_input[CONF_USERNAME],
                password=user_input[CONF_PASSWORD],
            ) as client:
                try:
                    await client.login()
                    points: list[dict[str, Any]] = []
                    matched_point: dict[str, Any] | None = None
                    if client.environment_options:
                        environment = await client.find_environment_for_supply_point(
                            entry.data.get("uid", ""), entry.data[CONF_EAN]
                        )
                        if environment is None:
                            errors["base"] = "supply_point_not_found"
                        else:
                            points = extract_supply_points(await client.get_supply_points())
                            matched_point = next(
                                (p for p in points if p.get("ean") == entry.data[CONF_EAN]),
                                None,
                            )
                    else:
                        clear_environment = bool(
                            CONF_PORTAL_ENVIRONMENT in entry.data
                            or CONF_PORTAL_PARTNER in entry.data
                        )
                        points = extract_supply_points(await client.get_supply_points())
                        matched_point = next(
                            (p for p in points if p.get("ean") == entry.data[CONF_EAN]),
                            None,
                        )
                        if matched_point is None:
                            errors["base"] = "supply_point_not_found"
                    if not errors:
                        # Portál může pro stejný EAN časem vrátit jiné UID
                        # (issue #43) - vytáhneme jednoznačné UID přímo z už
                        # staženého seznamu bez zbytečného druhého HTTP dotazu.
                        matching_uids = {
                            str(p.get("uid"))
                            for p in points
                            if p.get("ean") == entry.data[CONF_EAN] and p.get("uid")
                        }
                        new_uid = matching_uids.pop() if len(matching_uids) == 1 else None
                        if new_uid and new_uid != entry.data.get("uid"):
                            data_updates["uid"] = new_uid
                        new_partner = (
                            str(matched_point.get("partner") or "").strip()
                            if isinstance(matched_point, dict)
                            else ""
                        )
                        if new_partner and new_partner != entry.data.get(CONF_PARTNER):
                            data_updates[CONF_PARTNER] = new_partner
                            # Nový partner/účet -> vynutit znovu dohledání anlage
                            # a vyčistit případně uložená PND ID starého účtu.
                            data_updates[CONF_ANLAGE] = ""
                            clear_pnd_ids = True
                except Exception as err:  # noqa: BLE001
                    errors["base"] = self._login_error_key(err)
            if not errors:
                if environment:
                    data_updates[CONF_PORTAL_ENVIRONMENT] = environment[0]
                    data_updates[CONF_PORTAL_PARTNER] = environment[1]
                if clear_environment or clear_pnd_ids:
                    merged = {**entry.data, **data_updates}
                    if clear_environment:
                        merged.pop(CONF_PORTAL_ENVIRONMENT, None)
                        merged.pop(CONF_PORTAL_PARTNER, None)
                    if clear_pnd_ids:
                        merged.pop(CONF_PND_DEVICE_SET_ID, None)
                        merged.pop(CONF_PND_ELECTROMETER_ID, None)
                    return self.async_update_reload_and_abort(entry, data=merged)
                return self.async_update_reload_and_abort(entry, data_updates=data_updates)

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_USERNAME, default=entry.data.get(CONF_USERNAME, "")
                    ): USERNAME_SELECTOR,
                    vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
                }
            ),
            description_placeholders={"ean": entry.data.get(CONF_EAN, "")},
            errors=errors,
        )

    # ------------------------------------------------------------------
    # Pomocné metody
    # ------------------------------------------------------------------

    async def _async_load_supply_points(
        self, client: CezDistribuceApiClient
    ) -> list[dict]:
        """Načte odběrná místa ze všech prostředí portálu (issue #37).

        Účet bez výběru prostředí (běžný případ) má environment_options
        prázdné a načte se jen jednou. Jinak se postupně přepne do každé
        kombinace prostředí/partner a místa se označí, odkud pocházejí.
        """
        if len(client.environment_options) <= 1:
            points = [
                point
                for point in extract_supply_points(await client.get_supply_points())
                if str(point.get("ean") or "").strip()
            ]
            for point in points:
                point["_portal_environment"] = client.portal_environment
            return points

        points: list[dict] = []
        seen_eans: set[str] = set()
        for option in client.environment_options:
            environment = (option["environment_id"], option["partner_id"])
            try:
                await client.select_environment(*environment)
                found = extract_supply_points(await client.get_supply_points())
            except Exception:  # noqa: BLE001
                _LOGGER.warning(
                    "Config flow: nepodařilo se načíst odběrná místa v prostředí %s.",
                    environment[0],
                    exc_info=True,
                )
                continue
            _LOGGER.debug(
                "Config flow: prostředí %s, odběrných míst=%d.", environment[0], len(found)
            )
            for point in found:
                ean = str(point.get("ean") or "").strip()
                if not ean or ean in seen_eans:
                    continue
                seen_eans.add(ean)
                point["_portal_environment"] = environment
                points.append(point)
        return points

    def _supply_point_label(self, point: dict, show_environment: bool) -> str:
        details = [point["ean"], point.get("typText") or point.get("typ") or "?"]
        environment = point.get("_portal_environment")
        if show_environment and environment:
            language = _hass_language(self.hass)
            names = PORTAL_ENVIRONMENT_NAMES[language]
            details.append(names.get(environment[0], environment[0]))
        adresa = point.get("adresa")
        address = (
            adresa.get("adresaComplete")
            if isinstance(adresa, dict)
            else None
        ) or point["ean"]
        return f"{address} ({', '.join(details)})"

    def _select_point(self, point: dict) -> None:
        """Uloží vybrané odběrné místo."""
        self._selected_ean = point.get("ean", "")
        self._selected_uid = point.get("uid", "")
        self._selected_partner = point.get("partner", "")
        self._selected_environment = point.get("_portal_environment")
        self._selected_om_type = point.get("typ") or OM_TYPE_CONSUMPTION
        adresa = point.get("adresa") or {}
        base_title = (
            adresa.get("adresaComplete")
            if isinstance(adresa, dict)
            else None
        ) or f"ČEZ {self._selected_ean}"
        type_text = point.get("typText")
        self._selected_title = (
            f"{base_title} ({type_text})"
            if type_text and type_text != "Spotřeba"
            else base_title
        ).strip() or f"ČEZ {self._selected_ean}".strip() or "ČEZ"

    async def _async_create_entry(
        self,
        hdo_signal: str,
        price_vt: float,
        price_nt: float,
        price_production: float | None = None,
        features: Mapping[str, bool] | None = None,
    ) -> ConfigFlowResult:
        """Vytvoří config entry."""
        title = self._selected_title.strip() or f"ČEZ {self._selected_ean}".strip() or "ČEZ"
        _LOGGER.debug(
            "Config flow: vytvářím config entry (název vyplněn=%s, EAN uložen=%s).",
            bool(title),
            bool(self._selected_ean),
        )
        await self._async_abort_if_selected_configured()
        return self.async_create_entry(
            title=title,
            data={
                CONF_USERNAME: self._username,
                CONF_PASSWORD: self._password,
                CONF_EAN: self._selected_ean,
                "uid": self._selected_uid,
                CONF_PARTNER: self._selected_partner,
                CONF_ANLAGE: self._selected_anlage,
                **(
                    {
                        CONF_PORTAL_ENVIRONMENT: self._selected_environment[0],
                        CONF_PORTAL_PARTNER: self._selected_environment[1],
                    }
                    if self._selected_environment
                    else {}
                ),
                CONF_OM_TYPE: self._selected_om_type or OM_TYPE_CONSUMPTION,
                CONF_HDO_SIGNAL: hdo_signal,
                CONF_PRICE_VT: price_vt,
                CONF_PRICE_NT: price_nt,
                **(
                    {CONF_PRICE_PRODUCTION: price_production}
                    if price_production is not None
                    else {}
                ),
                **(dict(features) if features else {}),
            },
        )


class CezOptionsFlow(config_entries.OptionsFlowWithReload):
    """Změna cen VT/NT, výkupní ceny, cenového kalendáře, HDO signálu a funkcí.

    Hodnoty se ukládají do entry.options; koordinátor i senzory je čtou
    přednostně odtud, se zálohou na entry.data (hodnoty zadané při přidání).
    OptionsFlowWithReload po uložení integraci sám znovu načte."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        errors: dict[str, str] = {}
        lang = _hass_language(self.hass)
        currency = _hass_currency(self.hass)
        is_production = (
            entry.data.get(CONF_OM_TYPE) or OM_TYPE_CONSUMPTION
        ) in OM_TYPES_PRODUCTION
        current_hdo = entry.options.get(
            CONF_HDO_SIGNAL, entry.data.get(CONF_HDO_SIGNAL, "")
        )
        current_schedule = normalize_price_schedule(
            entry.options.get(CONF_PRICE_SCHEDULE, entry.data.get(CONF_PRICE_SCHEDULE))
        )
        current_vt = float(
            entry.options.get(CONF_PRICE_VT, entry.data.get(CONF_PRICE_VT, DEFAULT_PRICE_VT))
        )
        current_nt = float(
            entry.options.get(CONF_PRICE_NT, entry.data.get(CONF_PRICE_NT, DEFAULT_PRICE_NT))
        )
        current_prod_price = float(
            entry.options.get(
                CONF_PRICE_PRODUCTION,
                entry.data.get(CONF_PRICE_PRODUCTION, DEFAULT_PRICE_PRODUCTION),
            )
        )

        coordinator = getattr(entry, "runtime_data", None) or (
            self.hass.data.get(DOMAIN) or {}
        ).get(entry.entry_id)
        signals_data = (
            (coordinator.data or {}).get(DATA_SIGNALS)
            if (coordinator is not None and not is_production)
            else None
        )
        signal_options, raw_overview = (
            build_hdo_signal_options(
                signals_data,
                today=dt_util.now().date(),
                language=lang,
                extra_codes=(current_hdo,) if current_hdo else (),
            )
            if not is_production
            else ({}, "")
        )
        is_single_tariff = (not is_production) and (not signal_options) and (not current_hdo)
        active_feature_defs = (
            _PRODUCTION_FEATURE_DEFAULTS
            if is_production
            else (
                tuple(
                    (k, d)
                    for k, d in _CONSUMPTION_FEATURE_DEFAULTS
                    if k != CONF_ENABLE_HDO
                )
                if is_single_tariff
                else _CONSUMPTION_FEATURE_DEFAULTS
            )
        )
        current_features = {
            k: _entry_feature_enabled(entry, k, d)
            for k, d in active_feature_defs
        }

        if user_input is not None:
            feature_inputs = _extract_feature_inputs(user_input)
            resolved_features = {
                k: bool(feature_inputs.get(k, current_features[k]))
                for k in current_features
            }
            raw_valid_from = user_input.get(CONF_PRICE_VALID_FROM)
            if not _has_any_enabled_feature(
                resolved_features,
                is_production=is_production,
                include_hdo=not is_single_tariff,
            ):
                errors["base"] = "no_features_enabled"
            elif is_production:
                new_prod = float(
                    user_input.get(CONF_PRICE_PRODUCTION, current_prod_price)
                )
                try:
                    new_schedule = update_price_schedule_from_options(
                        current_schedule,
                        currency=currency,
                        valid_from=raw_valid_from,
                        is_production=True,
                        new_production=new_prod,
                        prev_production=current_prod_price,
                    )
                except PriceScheduleError:
                    errors[CONF_PRICE_VALID_FROM] = "invalid_price_date"
                else:
                    options_data: dict[str, Any] = {
                        CONF_PRICE_PRODUCTION: new_prod,
                        **resolved_features,
                    }
                    if new_schedule:
                        options_data[CONF_PRICE_SCHEDULE] = new_schedule
                    return self.async_create_entry(data=options_data)
            else:
                new_vt = float(user_input[CONF_PRICE_VT])
                new_nt = (
                    new_vt
                    if is_single_tariff
                    else float(user_input.get(CONF_PRICE_NT, current_nt))
                )
                try:
                    new_schedule = update_price_schedule_from_options(
                        current_schedule,
                        currency=currency,
                        valid_from=raw_valid_from,
                        is_production=False,
                        new_vt=new_vt,
                        new_nt=new_nt,
                        prev_vt=current_vt,
                        prev_nt=current_nt,
                    )
                except PriceScheduleError:
                    errors[CONF_PRICE_VALID_FROM] = "invalid_price_date"
                else:
                    options_data = {
                        CONF_PRICE_VT: new_vt,
                        CONF_PRICE_NT: new_nt,
                        **resolved_features,
                    }
                    if new_schedule:
                        options_data[CONF_PRICE_SCHEDULE] = new_schedule
                    if CONF_HDO_SIGNAL in user_input:
                        options_data[CONF_HDO_SIGNAL] = user_input[CONF_HDO_SIGNAL]
                    elif current_hdo:
                        options_data[CONF_HDO_SIGNAL] = current_hdo
                    return self.async_create_entry(data=options_data)

        defaults = user_input or {}
        schema_fields: dict[Any, Any] = {}
        signals_overview = f"\n\n{raw_overview}" if raw_overview else ""
        raw_price_overview = format_price_schedule_markdown(
            current_schedule,
            is_production=is_production,
            is_single_tariff=is_single_tariff,
            language=lang,
        )
        price_schedule_overview = f"\n\n{raw_price_overview}" if raw_price_overview else ""

        def _valid_from_key() -> Any:
            suggested = defaults.get(CONF_PRICE_VALID_FROM)
            if suggested:
                try:
                    return vol.Optional(
                        CONF_PRICE_VALID_FROM,
                        description={"suggested_value": suggested},
                    )
                except TypeError:
                    return vol.Optional(CONF_PRICE_VALID_FROM)
            return vol.Optional(CONF_PRICE_VALID_FROM)

        if is_production:
            schema_fields[
                vol.Optional(
                    CONF_PRICE_PRODUCTION,
                    default=float(
                        defaults.get(CONF_PRICE_PRODUCTION, current_prod_price)
                    ),
                )
            ] = vol.All(vol.Coerce(float), vol.Range(min=0, max=MAX_PRICE_PER_KWH))
            schema_fields[_valid_from_key()] = _date_field_validator()
            schema_fields.update(
                _build_features_schema_fields(
                    active_feature_defs, defaults, current_features
                )
            )
            return self.async_show_form(
                step_id="init",
                data_schema=vol.Schema(schema_fields),
                description_placeholders={
                    "signals_overview": "",
                    "price_schedule_overview": price_schedule_overview,
                },
                errors=errors,
            )

        if signal_options:
            first_signal = next(iter(signal_options))
            schema_fields[
                vol.Required(
                    CONF_HDO_SIGNAL,
                    default=defaults.get(CONF_HDO_SIGNAL, current_hdo or first_signal),
                )
            ] = vol.In(signal_options)
        schema_fields[
            vol.Required(
                CONF_PRICE_VT, default=float(defaults.get(CONF_PRICE_VT, current_vt))
            )
        ] = vol.All(vol.Coerce(float), vol.Range(min=0, max=MAX_PRICE_PER_KWH))
        if not is_single_tariff:
            schema_fields[
                vol.Required(
                    CONF_PRICE_NT, default=float(defaults.get(CONF_PRICE_NT, current_nt))
                )
            ] = vol.All(vol.Coerce(float), vol.Range(min=0, max=MAX_PRICE_PER_KWH))
        schema_fields[_valid_from_key()] = _date_field_validator()
        schema_fields.update(
            _build_features_schema_fields(
                active_feature_defs, defaults, current_features
            )
        )

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(schema_fields),
            description_placeholders={
                "signals_overview": signals_overview,
                "price_schedule_overview": price_schedule_overview,
            },
            errors=errors,
        )
