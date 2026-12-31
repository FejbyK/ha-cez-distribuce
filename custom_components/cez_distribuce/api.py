"""Async REST klient pro ČEZ Distribuce."""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime
import hashlib
import json
import logging
import re
import secrets
import time
import urllib.parse
import uuid
from typing import Any, Callable

import aiohttp
from bs4 import BeautifulSoup

if __package__:
    # Jako součást HA balíčku custom_components.cez_distribuce.
    # Podmínka přes __package__ místo try/except ImportError zajistí, že se
    # případná chyba importu .const v HA nezamaskuje zavádějícím
    # "No module named 'const'".
    from .const import (
        APP_BUILD_NUMBER,
        APP_VERSION,
        AWS_API_GATEWAY_STATIC_URL,
        MEPAS_CLIENT_ID,
        MEPAS_LOGIN_REDIRECT_URI,
        MEPAS_SCOPE,
        MEPAS_TOKEN_EXPIRY_MARGIN_SECONDS,
        MEPAS_TOKEN_URL,
        PND_PORTAL_ASSEMBLY_CONSUMPTION,
        PND_PORTAL_ASSEMBLY_PRODUCTION,
        PND_PORTAL_BASE_URL,
        PND_PORTAL_DASHBOARD_DATA_URL,
        PND_PORTAL_DATA_URL,
        PND_PORTAL_DEFINITION_URL,
        PND_PORTAL_LOGIN_URL,
    )
    from .pnd_processing import resolve_pnd_portal_identifiers
else:
    # Samostatně (diagnostické skripty ve scripts/) - const.py leží ve
    # stejné složce, nebo je natažen přes importlib.
    from const import (
        APP_BUILD_NUMBER,
        APP_VERSION,
        AWS_API_GATEWAY_STATIC_URL,
        MEPAS_CLIENT_ID,
        MEPAS_LOGIN_REDIRECT_URI,
        MEPAS_SCOPE,
        MEPAS_TOKEN_EXPIRY_MARGIN_SECONDS,
        MEPAS_TOKEN_URL,
        PND_PORTAL_ASSEMBLY_CONSUMPTION,
        PND_PORTAL_ASSEMBLY_PRODUCTION,
        PND_PORTAL_BASE_URL,
        PND_PORTAL_DASHBOARD_DATA_URL,
        PND_PORTAL_DATA_URL,
        PND_PORTAL_DEFINITION_URL,
        PND_PORTAL_LOGIN_URL,
    )
    from pnd_processing import resolve_pnd_portal_identifiers

_LOGGER = logging.getLogger(__name__)

# ČEZ přesunul centrální autentizaci (CAS/MEPAS) z cas.cez.cz na mepas.cez.cz.
# Starý host pro starý client_id vrací 403 "Aplikace není autorizovaná k použití
# přihlašování pomocí CASu", takže přihlašovací formulář ani pole 'execution'
# neexistují a přihlášení selže.
CAS_BASE_URL = "https://mepas.cez.cz/cas"
RESPONSE_TYPE = "code"
SCOPE = "openid"

# client_id převzat z tlačítka přihlášení na https://dip.cezdistribuce.cz/irj/portal
CEZ_DISTRIBUCE_CLIENT_ID = "emiCuDBbivwYxraX.dip.dip.ext.zak.prod.v1"
CEZ_DISTRIBUCE_BASE_URL = "https://dip.cezdistribuce.cz/irj/portal"

LOGIN_RETRIES = 2
TRANSIENT_HTTP_STATUSES = frozenset({429, 502, 503, 504})
DEFAULT_RETRY_DELAYS: tuple[float, ...] = (1.0, 2.0)
MEPAS_FRESH_TOKEN_403_SKIP_SECONDS = 30.0
STANDALONE_MAX_HEADER_SIZE = 65536
PND_PORTAL_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# Mezikroky po přihlášení (Angular aplikace /irj/portal/landing, issue #37).
# Účet s více prostředími (např. Domácnost + Podnikatel pod jedním e-mailem)
# musí po přihlášení vybrat prostředí a partnera; do té doby všechna datová
# API vrací HTTP 200 s prázdným text/html tělem.
LANDING_CHECK_PATH = "landing?path=check"
LANDING_ENVIRONMENTS_PATH = "landing?path=select-environment"
LANDING_MAX_STEPS = 3
# Pořadí, ve kterém se prostředí vybírá automaticky, když volající žádné
# nepředepsal (stávající config entries před issue #37).
_ENVIRONMENT_PRIORITY = ("D", "P", "S", "O", "PND")

# Bez explicitního timeoutu se aiohttp spoléhá na svůj default (300 s) - pokud
# portál na request nikdy neodpoví, celý config flow / update se na několik
# minut zasekne, aniž by to bylo v logu vidět jako chyba. Krátký timeout tohle
# převede na rychlé, viditelné selhání (odchytává ho volající přes
# `except Exception`).
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)


class CezAuthError(Exception):
    """Chyba přihlášení."""


class CezInvalidCredentialsError(CezAuthError):
    """Portál odmítl jméno/heslo - jediná chyba, která má spustit reauth."""

    is_invalid_credentials = True


class CezApiError(Exception):
    """Obecná chyba API."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class CezMepasForbiddenError(CezApiError):
    """MEPAS/AWS Gateway odmítl přístup (HTTP 403)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=403)


class CezUnexpectedLoginPageError(CezApiError):
    """Po odeslání přihlašovacích údajů nedoběhl řetěz přesměrování na portál.

    Typicky CAS/portál vložil mezikrok, se kterým integrace nepočítá - např.
    výběr účtu, když jeden e-mail má víc účtů (osobní + podnikatelský,
    issue #37). Struktura stránky je zalogovaná přes _describe_page().
    """


class CezPortalUnavailableError(CezApiError):
    """Portál místo API odpovědi vrátil svou obecnou úvodní HTML stránku.

    Stránka „Distribuční portál“ bez formulářů a bez textu o výběru účtu.
    Objevuje se přechodně (typicky v noci, údržba portálu - issue #37,
    komentář z 11. 11. 2026) a po čase sama zmizí. Nejde o mezikrok,
    který by uživatel musel v prohlížeči potvrdit.
    """


class CezSupplyPointUidRejectedError(CezApiError):
    """Portál odmítl UID odběrného místa (HTTP 400, ZDIP-360 „EAN neexistuje
    nebo nemáte oprávnění“) - issue #43.

    Portál může pro stejný EAN časem vrátit jiné UID; s uloženým starým
    UID pak dotazy na detail/odečty selhávají, i když přihlášení i
    odběrné místo jsou v pořádku."""


# Kód/text chyby portálu pro neplatné UID odběrného místa (issue #43).
_UID_REJECTED_MARKERS = ("ZDIP-360", "EAN neexistuje")


class CezPortalNoDataAccessError(CezApiError):
    """Přihlášení prošlo, ale portál pro účet nevrací data odběrných míst.

    Vyhledání odběrných míst vrací i po novém přihlášení HTTP 200 s prázdným
    text/html tělem, přestože landing check žádný mezikrok nevyžaduje
    (issue #41). Typicky účet ČEZ ID nemá v portálu ČEZ Distribuce přiřazené
    žádné odběrné místo - např. jde jen o účet Můj ČEZ (ČEZ Prodej), odběrné
    místo leží v jiné distribuční oblasti (PREdistribuce, EG.D), nebo ještě
    nebylo v portálu přidané.
    """


def extract_supply_points(data: Any) -> list[dict]:
    """Vytáhne seznam odběrných míst z odpovědi get_supply_points()."""
    blocks = (
        (data.get("vstelleBlocks") or {}).get("blocks", [])
        if isinstance(data, dict)
        else []
    )
    return [point for block in blocks for point in block.get("vstelles", [])]


# Klíčová slova, podle kterých v diagnostice odhadujeme, že mezikrok po
# přihlášení je výběr účtu/profilu (issue #37). Jen pro log - na chování
# to nemá vliv.
_ACCOUNT_SELECTION_HINTS = (
    "účet",
    "účtu",
    "profil",
    "podnikatel",
    "fyzická osoba",
    "právnická osoba",
    "vyberte",
    "zvolte",
    "account",
    "select",
)

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_DIGITS_RE = re.compile(r"\d")


def _mask_text(text: str) -> str:
    """Zamaskuje e-maily a číslice (EAN, IČ, čísla účtů) - log jde do issue."""
    return _DIGITS_RE.sub("#", _EMAIL_RE.sub("<email>", text))


def _safe_path(path: str) -> str:
    """Zamaskuje citlivé segmenty (partner ID, EAN, dlouhá čísla) v cestě URL."""
    safe = _SENSITIVE_PATH_RE.sub(r"\1<redacted>", path or "")
    return _LONG_NUMERIC_SEGMENT_RE.sub("/<redacted>", safe)


def _describe_page(url: str, status: int, html: str) -> dict[str, Any]:
    """Vrátí strukturu neočekávané stránky pro diagnostiku (bez osobních údajů).

    Hodnoty polí, query parametrů ani popisky voleb se nelogují (mohou
    obsahovat jména, IČ, tokeny); jen jejich názvy, typy a počty.
    """
    parsed = urllib.parse.urlparse(url)
    info: dict[str, Any] = {
        "status": status,
        "host": parsed.hostname,
        "path": _safe_path(parsed.path),
        "query_keys": sorted(urllib.parse.parse_qs(parsed.query).keys()),
    }
    soup = BeautifulSoup(html or "", "html.parser")
    info["title"] = _mask_text(soup.title.get_text(strip=True)) if soup.title else None
    info["heading_count"] = len(soup.find_all(["h1", "h2", "h3"]))
    forms = []
    for form in soup.find_all("form")[:5]:
        action = urllib.parse.urlparse(form.get("action") or "")
        fields = []
        for field in form.find_all(["input", "select", "button", "textarea"]):
            entry = {
                "tag": field.name,
                "type": field.get("type"),
                "name": field.get("name"),
            }
            if field.name == "select":
                entry["options"] = len(field.find_all("option"))
            fields.append(entry)
        radios: dict[str, int] = {}
        for f in fields:
            if f["type"] in ("radio", "checkbox") and f["name"]:
                radios[f["name"]] = radios.get(f["name"], 0) + 1
        forms.append(
            {
                "id": form.get("id"),
                "method": (form.get("method") or "get").lower(),
                "action_path": _safe_path(action.path) if action.path else None,
                "fields": fields[:30],
                "radio_groups": radios,
            }
        )
    info["forms"] = forms
    text = soup.get_text(" ", strip=True).lower()
    info["account_selection_hints"] = [h for h in _ACCOUNT_SELECTION_HINTS if h in text]
    return info


_SCRIPT_STYLE_RE = re.compile(r"(?is)<(script|style)\b[^>]*>.*?</\1>")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_INVALID_CRED_MARKERS = ("nesprávné", "neplatné", "chybné", "incorrect")


def _is_login_form(html: str) -> bool:
    """True, pokud stránka je (znovu) CAS přihlašovací formulář."""
    soup = BeautifulSoup(html or "", "html.parser")
    return bool(
        soup.find("input", {"name": "execution"})
        and soup.find("input", {"type": "password"})
    )


def _visible_text_lower(html: str) -> str:
    """Vrátí viditelný text HTML bez obsahu <script>/<style> pro detekci chyb."""
    cleaned = _SCRIPT_STYLE_RE.sub(" ", html or "")
    try:
        soup = BeautifulSoup(cleaned, "html.parser")
        get_text = getattr(soup, "get_text", None)
        if callable(get_text):
            return str(get_text(" ", strip=True)).lower()
    except Exception:  # noqa: BLE001
        pass
    return _HTML_TAG_RE.sub(" ", cleaned).lower()


def _looks_like_invalid_credentials_html(html: str) -> bool:
    """True, pokud HTML je znovu login formulář nebo nese viditelnou chybu hesla."""
    if _is_login_form(html):
        return True
    visible = _visible_text_lower(html)
    return any(marker in visible for marker in _INVALID_CRED_MARKERS)


def _is_generic_portal_page(info: dict[str, Any]) -> bool:
    """True pro obecnou HTML stránku portálu bez formuláře a bez nápovědy
    k výběru účtu - přechodná nedostupnost API, ne mezikrok (issue #37)."""
    return (
        not info.get("forms")
        and not info.get("heading_count")
        and not info.get("account_selection_hints")
    )


def _log_unexpected_page(step: str, url: str, status: int, html: str) -> dict[str, Any]:
    """Zaloguje bezpečnou strukturu neočekávané stránky bez osobních údajů."""
    info = _describe_page(url, status, html)
    _LOGGER.warning(
        "ČEZ %s: neočekávaná stránka po přihlášení (možná výběr účtu, issue #37). "
        "Pošlete prosím tento řádek do issue: %s",
        step,
        json.dumps(info, ensure_ascii=False),
    )
    return info


class _InvalidJsonResponse(CezApiError):
    """Odpověď API nebyla validní JSON."""

    def __init__(
        self,
        url: str,
        status: int,
        content_type: str,
        preview: str,
        *,
        empty_body: bool = False,
        redact_body: bool = False,
    ) -> None:
        self.url = _safe_endpoint(url)
        self.status = status
        self.content_type = content_type
        preview_lower = preview.lower().lstrip()
        self._looks_like_portal_html = (
            "text/html" in content_type.lower()
            or preview_lower.startswith("<html")
            or preview_lower.startswith("<!doctype")
        )
        safe_preview = "<redacted>" if redact_body else _safe_error_preview(preview, 200)
        self.preview = safe_preview
        self.empty_body = empty_body
        detail = "" if redact_body else f": {safe_preview}"
        super().__init__(
            f"Neplatná JSON odpověď z {self.url} "
            f"(HTTP {status}, Content-Type: {content_type}){detail}"
        )

    @property
    def looks_like_portal_html(self) -> bool:
        """Vrací True, pokud ČEZ místo API dat vrátil HTML portál."""
        return self._looks_like_portal_html


def _response_diagnostics(
    resp: aiohttp.ClientResponse, body_chars: int
) -> dict[str, Any]:
    """Popíše nevalidní odpověď bez těla a tajných hlaviček."""

    def describe_url(url: str) -> dict[str, Any]:
        parsed = urllib.parse.urlparse(url)
        return {
            "host": parsed.hostname,
            "path": _safe_path(parsed.path),
            "query_keys": sorted(urllib.parse.parse_qs(parsed.query).keys()),
        }

    diagnostics: dict[str, Any] = {
        "status": resp.status,
        "url": describe_url(str(resp.url)),
        "content_type": resp.headers.get("Content-Type"),
        "content_length_header": resp.headers.get("Content-Length"),
        "body_chars": body_chars,
        "redirects": [
            {
                "status": previous.status,
                **describe_url(str(previous.url)),
            }
            for previous in resp.history
        ],
    }
    for header in ("Server", "Transfer-Encoding", "Cache-Control"):
        if value := resp.headers.get(header):
            diagnostics[header.lower().replace("-", "_")] = value
    return diagnostics


_SENSITIVE_PATH_RE = re.compile(r"(/pnd/(?:status|data)/)[^/]+")
_LONG_NUMERIC_SEGMENT_RE = re.compile(r"/\d{8,}(?=/|$)")


def _safe_endpoint(url: str) -> str:
    """Vrátí host, cestu a názvy query parametrů bez jejich hodnot a citlivých ID."""
    parsed = urllib.parse.urlparse(url)
    safe_path = _safe_path(parsed.path)
    query_keys = sorted(urllib.parse.parse_qs(parsed.query).keys())
    query = f"?keys={','.join(query_keys)}" if query_keys else ""
    return f"{parsed.hostname}{safe_path}{query}"


def _resolve_redirect_url(base_url: str, location: str) -> str:
    """Vyhodnotí hlavičku Location (relativní i absolutní, zachová cda://)."""
    loc = str(location or "").strip()
    if not loc:
        return ""
    if loc.startswith("cda://"):
        return loc
    return urllib.parse.urljoin(base_url, loc)


def _extract_portal_token(data: Any, context: str) -> str:
    """Bezpečně vytáhne portálový API token; při chybě zaloguje jen názvy klíčů."""
    if isinstance(data, str) and data.strip():
        return data.strip()
    if isinstance(data, dict):
        token = data.get("data") or data.get("token")
        if isinstance(token, str) and token.strip():
            return token.strip()
        keys_desc = sorted(str(k) for k in data.keys())
        raise CezAuthError(
            f"ČEZ {context} nevrátil platný API token (typ=dict, klíče={keys_desc})."
        )
    raise CezAuthError(
        f"ČEZ {context} nevrátil platný API token (typ={type(data).__name__})."
    )


def _safe_error_preview(text: str, limit: int = 200) -> str:
    """Zkrátí a zamaskuje úryvek chybové odpovědi pro bezpečné zalogování."""
    collapsed = " ".join(str(text or "").split())
    return _mask_text(collapsed[:limit])


def _make_pkce_pair() -> tuple[str, str]:
    """Vygeneruje (code_verifier, code_challenge) dle RFC 7636 (S256)."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode("ascii")
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _decode_jwt_claims(token: str) -> dict[str, Any]:
    """Bezpečně dekóduje payload JWT bez ověření podpisu (jen pro čtení `exp`)."""
    parts = str(token or "").split(".")
    if len(parts) < 2 or not parts[1]:
        return {}
    payload = parts[1]
    padded = payload + "=" * (-len(payload) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        parsed = json.loads(decoded.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


class CezDistribuceApiClient:
    """Async klient pro ČEZ Distribuce REST API."""

    def __init__(
        self,
        username: str,
        password: str,
        base_url: str = CEZ_DISTRIBUCE_BASE_URL,
        client_id: str = CEZ_DISTRIBUCE_CLIENT_ID,
        portal_environment: tuple[str, str] | None = None,
        ssl_context: Any = None,
        retry_delays: tuple[float, ...] = DEFAULT_RETRY_DELAYS,
        session_factory: Callable[..., aiohttp.ClientSession] | None = None,
    ) -> None:
        self._username = username
        self._password = password
        self._base_url = base_url
        self._client_id = client_id
        self._ssl_context = ssl_context
        self._retry_delays = tuple(retry_delays)
        self._session_factory = session_factory

        # Výběr prostředí portálu (environmentId, partnerId), issue #37.
        # Předvolba z config entry; při každém (re)loginu se vybere znovu.
        self._portal_environment = portal_environment
        # Všechny dostupné kombinace prostředí/partner z posledního loginu,
        # prázdné, pokud portál výběr nevyžadoval.
        self.environment_options: list[dict[str, str]] = []
        # True, když předvolené prostředí při posledním loginu portál
        # nenabídl a vybralo se výchozí - volající má prostředí dohledat.
        self.preferred_environment_missing = False

        redirect_url = f"{base_url}/common-api?path=/common/header"
        self._portal_host = urllib.parse.urlparse(base_url).hostname
        # Doslova URL tlačítka "Přihlásit" na anonymní stránce portálu
        # (dip.cezdistribuce.cz/irj/portal), včetně cesty /oidc/oidcAuthorize
        # a pořadí parametrů. Návrat vede přes common/header, který portál
        # používá po přihlášení v prohlížeči.
        self._authorize_url = (
            f"{CAS_BASE_URL}/oidc/oidcAuthorize"
            f"?response_type={RESPONSE_TYPE}"
            f"&redirect_uri={urllib.parse.quote(redirect_url, safe='')}"
            f"&client_id={client_id}"
            f"&scope={SCOPE}"
        )

        # Oddělené cookie jary a znovupoužité sessions (keep-alive spojení
        # bez opakovaných TCP/TLS handshaků při každém dotazu a při backfillu).
        self._auth_cookie_jar = aiohttp.CookieJar()
        self._anon_cookie_jar = aiohttp.CookieJar()
        self._auth_cookies = self._auth_cookie_jar
        self._anon_cookies = self._anon_cookie_jar
        self._auth_session: aiohttp.ClientSession | None = None
        self._anon_session: aiohttp.ClientSession | None = None
        self._mepas_session: aiohttp.ClientSession | None = None

        # Samostatná CAS SSO session pro fallback přes webový PND portál
        # (cookies z dip.cezdistribuce.cz na pnd.cezdistribuce.cz neplatí).
        self._pnd_portal_host = urllib.parse.urlparse(PND_PORTAL_BASE_URL).hostname
        self._pnd_portal_cookie_jar = aiohttp.CookieJar()
        self._pnd_portal_session: aiohttp.ClientSession | None = None
        self._pnd_portal_logged_in = False
        self._pnd_portal_login_lock = asyncio.Lock()
        self._pnd_portal_generation = 0
        self._pnd_portal_login_seq = 0
        self._pnd_portal_last_invalid_err: CezInvalidCredentialsError | None = None

        # Tokeny pro ČEZ API
        self._api_token: str | None = None
        self._anon_api_token: str | None = None

        # Zámky a generační čítače proti souběžnému re-loginu při paralelních
        # požadavcích (např. get_readings + get_signals přes asyncio.gather).
        self._login_lock = asyncio.Lock()
        self._auth_generation = 0
        self._auth_login_seq = 0
        self._auth_last_invalid_err: CezInvalidCredentialsError | None = None
        self._anon_login_lock = asyncio.Lock()
        self._anon_generation = 0
        self._mepas_login_lock = asyncio.Lock()
        self._mepas_generation = 0
        self._mepas_login_seq = 0
        self._mepas_last_invalid_err: CezInvalidCredentialsError | None = None

        # MEPAS/AWS Gateway (appka Proud) - hodinová/15min spotřeba.
        # Token má krátkou platnost (JWT s 'exp' / 'expires_in'); hlídáme ji
        # proaktivně i s fallbackem na re-login při HTTP 401/403.
        self._mepas_access_token: str | None = None
        self._mepas_token_expires_at: float | None = None
        self._mepas_token_obtained_at: float | None = None
        self._mepas_installation_id = uuid.uuid4().hex[:16]

    def _make_connector(self) -> Any:
        """Vytvoří TCPConnector se sdíleným SSL kontextem (jen mimo HA session_factory)."""
        if self._ssl_context is not None and hasattr(aiohttp, "TCPConnector"):
            return aiohttp.TCPConnector(ssl=self._ssl_context)
        return None

    def _create_session(self, **kwargs: Any) -> aiohttp.ClientSession:
        """Vytvoří aiohttp session přes HA `session_factory` nebo standalone fallback."""
        if self._session_factory is not None:
            return self._session_factory(**kwargs)
        if (connector := self._make_connector()) is not None:
            kwargs["connector"] = connector
        return aiohttp.ClientSession(**kwargs)

    def _get_auth_session(self) -> aiohttp.ClientSession:
        """Znovupoužitá session pro autentizovaný portál (velké hlavičky CAS/SAP)."""
        if self._auth_session is None or self._auth_session.closed:
            kwargs: dict[str, Any] = {
                "cookie_jar": self._auth_cookie_jar,
                "timeout": REQUEST_TIMEOUT,
            }
            if self._session_factory is None:
                kwargs["max_line_size"] = STANDALONE_MAX_HEADER_SIZE
                kwargs["max_field_size"] = STANDALONE_MAX_HEADER_SIZE
            self._auth_session = self._create_session(**kwargs)
        return self._auth_session

    def _get_anon_session(self) -> aiohttp.ClientSession:
        """Znovupoužitá session pro anonymní portálové dotazy."""
        if self._anon_session is None or self._anon_session.closed:
            self._anon_session = self._create_session(
                cookie_jar=self._anon_cookie_jar,
                timeout=REQUEST_TIMEOUT,
            )
        return self._anon_session

    def _get_mepas_session(self) -> aiohttp.ClientSession:
        """Znovupoužitá session pro MEPAS / AWS Gateway (keep-alive přes více oken)."""
        if self._mepas_session is None or self._mepas_session.closed:
            self._mepas_session = self._create_session(
                cookie_jar=aiohttp.DummyCookieJar(),
                timeout=REQUEST_TIMEOUT,
            )
        return self._mepas_session

    async def _sleep_retry(self, retry_index: int) -> None:
        """Krátká prodleva mezi opakovanými pokusy při dočasné chybě sítě/HTTP."""
        if not self._retry_delays:
            return
        delay = self._retry_delays[min(retry_index, len(self._retry_delays) - 1)]
        if delay > 0:
            await asyncio.sleep(delay)

    def _get_pnd_portal_session(self) -> aiohttp.ClientSession:
        """Znovupoužitá session pro webový PND portál (pnd.cezdistribuce.cz)."""
        if self._pnd_portal_session is None or self._pnd_portal_session.closed:
            kwargs: dict[str, Any] = {
                "cookie_jar": self._pnd_portal_cookie_jar,
                "timeout": REQUEST_TIMEOUT,
            }
            if self._session_factory is None:
                kwargs["max_line_size"] = STANDALONE_MAX_HEADER_SIZE
                kwargs["max_field_size"] = STANDALONE_MAX_HEADER_SIZE
            self._pnd_portal_session = self._create_session(**kwargs)
        return self._pnd_portal_session

    async def _release_session(self, session: Any) -> None:
        """Uvolní HTTP session bez uzavření sdíleného HA connectoru.

        Session vytvořené přes HA `async_create_clientsession(..., auto_cleanup=False)`
        sdílejí globální TCPConnector Home Assistantu; volání `session.close()` by
        ho zavřelo pro celý HA a vyvolalo varování frame helperu. Proto se u nich
        volá výhradně `session.detach()` a `await session.close()` jen pro standalone
        `aiohttp.ClientSession`.
        """
        if session is None or getattr(session, "closed", False):
            return
        if self._session_factory is not None:
            detach = getattr(session, "detach", None)
            if callable(detach):
                detach()
                return
        await session.close()

    async def async_close(self) -> None:
        """Bezpečně uvolní všechny interní HTTP sessions klienta."""
        for attr in (
            "_auth_session",
            "_anon_session",
            "_mepas_session",
            "_pnd_portal_session",
        ):
            session = getattr(self, attr)
            await self._release_session(session)
            setattr(self, attr, None)

    async def __aenter__(self) -> CezDistribuceApiClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.async_close()

    # ------------------------------------------------------------------
    # Přihlášení (portál)
    # ------------------------------------------------------------------

    async def login(self) -> None:
        """Přihlásí se přes CAS OAuth a načte tokeny.

        Pořadí kroků kopíruje prohlížeč (ověřeno diagnostickým skriptem
        scripts/test_mepas_login.py s CEZ_FLOW=browser, issue #24):
          1) GET oidcAuthorize -> CAS přesměruje na login formulář
          2) POST přihlašovacích údajů -> callback -> portál dostane kód
          3) GET /token/get (autentizovaný API token)

        Anonymní token (pro odstávky) se načítá až líně při prvním anonymním
        dotazu, aby zbytečně neprodlužoval přihlášení ani config flow.
        """
        _LOGGER.debug("Přihlašuji se do ČEZ Distribuce...")

        # Vyčistit jar z předchozího přihlášení – jinak CAS při druhém a dalším
        # přihlášení v témže procesu rozpozná platnou session, přeskočí
        # přihlašovací formulář a přesměruje rovnou na portál, čímž zmizí
        # pole 'execution' a login selže (viz issue #21).
        self._auth_cookie_jar.clear()
        self._api_token = None

        auth_session = self._get_auth_session()

        # Krok 1 – GET authorize (jako prohlížeč). Bez SSO session nás
        # CAS přesměruje na /cas/login?service=... s formulářem; resp.url
        # je pak ta login URL, na kterou míří POST v kroku 2.
        _LOGGER.debug("CAS authorize požadavek: endpoint=%s", _safe_endpoint(self._authorize_url))
        async with auth_session.get(self._authorize_url) as resp:
            auth_get_status = resp.status
            login_url = str(resp.url)
            html = await resp.text()
            _LOGGER.debug(
                "CAS authorize odpověď: HTTP=%d endpoint=%s content_type=%s redirects=%d",
                auth_get_status,
                _safe_endpoint(login_url),
                resp.headers.get("Content-Type", "neznámý"),
                len(resp.history),
            )
        if auth_get_status >= 400:
            raise CezApiError(
                f"CAS authorize vrátil HTTP {auth_get_status} na {_safe_endpoint(login_url)}",
                status_code=auth_get_status,
            )
        if "/cas/login" not in login_url:
            raise CezAuthError(
                f"CAS authorize: neočekávané přesměrování na {_safe_endpoint(login_url)!r}"
            )

        soup = BeautifulSoup(html, "html.parser")
        execution_input = soup.find("input", {"name": "execution"})
        if not execution_input:
            raise CezAuthError("Nepodařilo se najít execution token na přihlašovací stránce.")
        execution = execution_input.get("value", "")

        # Krok 2 – POST přihlašovacích údajů. Řetěz přesměrování končí
        # na portálu /irj/portal?code=... - tím je kód doručen a session
        # založená. Landing iView SAP portálu ale ne-browserovému
        # User-Agentu vrací 404 ("Could not open iView. The iView is not
        # compatible with your browser..."); to je kosmetické, cookies
        # jsou nastavené a /token/get níž funguje (issue #24).
        _LOGGER.debug("Odesílám přihlašovací formulář CAS na endpoint=%s", _safe_endpoint(login_url))
        async with auth_session.post(
            login_url,
            data={
                "username": self._username,
                "password": self._password,
                "execution": execution,
                "_eventId": "submit",
                "geolocation": "",
            },
        ) as resp:
            landed_on_portal = resp.url.host == self._portal_host
            landed_with_code = landed_on_portal and "code" in resp.url.query
            _LOGGER.debug(
                "Login POST skončil: HTTP %s, host=%s, path=%s, code=%s, redirectů=%d",
                resp.status,
                resp.url.host,
                _safe_path(resp.url.path),
                landed_with_code,
                len(resp.history),
            )
            if resp.status == 404 and landed_with_code:
                _LOGGER.debug(
                    "Portál vrátil 404 z landing iView, kód doručen - pokračuji"
                )
            else:
                html = await resp.text()
                if not landed_on_portal and _looks_like_invalid_credentials_html(html):
                    # CAS vrátil znovu přihlašovací formulář nebo chybovou
                    # hlášku = přihlašovací údaje neprošly.
                    raise CezInvalidCredentialsError("Nesprávné přihlašovací údaje.")
                if resp.status not in (200, 302):
                    _log_unexpected_page("login POST", str(resp.url), resp.status, html)
                    raise CezAuthError(f"Přihlášení selhalo, HTTP {resp.status}")
                if not landed_on_portal:
                    # Řetěz přesměrování zůstal na CAS (mepas.cez.cz) -
                    # CAS chce po uživateli ještě něco (výběr účtu,
                    # souhlas, změna hesla...). Bez toho /token/get
                    # vrátí HTML portálu a chyba by byla matoucí.
                    info = _log_unexpected_page(
                        "login POST", str(resp.url), resp.status, html
                    )
                    raise CezUnexpectedLoginPageError(
                        "Po přihlášení CAS nepřesměroval na portál "
                        f"(zůstal na {info['host']}{info['path']}). "
                        "Pravděpodobně je vyžadován mezikrok, např. výběr účtu."
                    )

        # Krok 3 – načíst API token (autentizovaný)
        token_url = f"{self._base_url}/rest-auth-api?path=/token/get"
        async with auth_session.get(token_url) as resp:
            try:
                data = await self._read_json_response(resp, token_url, redact_body=True)
            except _InvalidJsonResponse as err:
                if err.looks_like_portal_html:
                    html = await resp.text()
                    page = _describe_page(str(resp.url), resp.status, html)
                    if _is_generic_portal_page(page):
                        # Obecná stránka portálu bez formuláře = API je
                        # dočasně nedostupné (noční údržba), ne výběr
                        # účtu. Nežádat uživatele o hlášení do issue.
                        _LOGGER.debug(
                            "ČEZ token/get vrátil obecnou stránku portálu: %s",
                            json.dumps(page, ensure_ascii=False),
                        )
                        raise CezPortalUnavailableError(
                            "Portál ČEZ Distribuce je dočasně nedostupný "
                            "(místo API tokenu vrátil úvodní stránku, "
                            "pravděpodobně údržba). Zkusím to znovu později."
                        ) from err
                    _log_unexpected_page("token/get", str(resp.url), resp.status, html)
                    raise CezUnexpectedLoginPageError(
                        "Portál po přihlášení nevydal API token (vrátil HTML). "
                        "Pravděpodobně je vyžadován mezikrok, např. výběr účtu."
                    ) from err
                raise
            self._api_token = _extract_portal_token(data, "token/get")

        # Krok 3b – mezikroky landing stránky (výběr prostředí, issue #37)
        await self._complete_landing_checks(auth_session)
        self._auth_cookies = self._auth_cookie_jar
        self._auth_generation += 1

        _LOGGER.debug("Přihlášení OK, token načten.")

    async def _ensure_auth_login(self, *, failed_generation: int | None = None) -> None:
        """Zajistí platné přihlášení k portálu bezpečně vůči souběžným požadavkům."""
        seq_before = self._auth_login_seq
        async with self._login_lock:
            if failed_generation is None and self._api_token:
                return
            if failed_generation is not None and self._auth_generation != failed_generation:
                return
            if (
                self._auth_login_seq != seq_before
                and self._auth_last_invalid_err is not None
            ):
                raise self._auth_last_invalid_err
            try:
                await self.login()
            except CezInvalidCredentialsError as err:
                self._auth_last_invalid_err = err
                self._auth_login_seq += 1
                raise
            self._auth_last_invalid_err = None
            self._auth_login_seq += 1

    async def _ensure_auth_relogin(self, failed_generation: int) -> None:
        """Provede re-login nejvýše jednou pro danou generaci tokenu."""
        await self._ensure_auth_login(failed_generation=failed_generation)

    async def _ensure_anon_token(self, *, failed_generation: int | None = None) -> None:
        """Líně načte (nebo obnoví) anonymní token pro veřejné portálové dotazy."""
        async with self._anon_login_lock:
            if failed_generation is None and self._anon_api_token:
                return
            if failed_generation is not None and self._anon_generation != failed_generation:
                return
            self._anon_cookie_jar.clear()
            anon_session = self._get_anon_session()
            token_url = f"{self._base_url}/anonymous/rest-auth-api?path=/token/get"
            async with anon_session.get(token_url) as resp:
                data = await self._read_json_response(resp, token_url, redact_body=True)
                self._anon_api_token = _extract_portal_token(data, "anonymous/token/get")
            self._anon_cookies = self._anon_cookie_jar
            self._anon_generation += 1

    # ------------------------------------------------------------------
    # Landing mezikroky (výběr prostředí, issue #37)
    # ------------------------------------------------------------------

    async def _landing_request(
        self, session: aiohttp.ClientSession, method: str, path: str
    ) -> Any:
        """Zavolá landing API a rozbalí obálku {statusCode, data} jako frontend."""
        url = f"{self._base_url}/{path}"
        headers = {"X-Request-Token": self._api_token} if self._api_token else {}
        async with session.request(method, url, headers=headers) as resp:
            if method == "POST" and resp.status < 400 and not (await resp.text()).strip():
                # Akce bez návratové hodnoty - výsledek ověří následný check.
                return None
            raw = await self._read_json_response(resp, url)
        if isinstance(raw, dict) and "statusCode" in raw:
            if raw["statusCode"] != 200:
                raise CezApiError(
                    f"Landing {_safe_endpoint(url)} vrátil statusCode={raw['statusCode']}"
                )
            return raw.get("data")
        return raw

    async def _complete_landing_checks(self, session: aiohttp.ClientSession) -> None:
        """Projde kontroly po přihlášení stejně jako landing stránka portálu.

        Účtům bez mezikroků vrátí check anyCheckNeeded=false a nic se neděje.
        Pokud samotný check selže, jen to zalogujeme - u účtů, kterým výběr
        nechybí, to přihlášení rozbít nesmí.
        """
        self.environment_options = []
        self.preferred_environment_missing = False
        selected = False
        for _ in range(LANDING_MAX_STEPS):
            try:
                check = await self._landing_request(session, "GET", LANDING_CHECK_PATH)
            except (CezApiError, aiohttp.ClientError, TimeoutError) as err:
                if selected:
                    raise CezUnexpectedLoginPageError(
                        f"Po výběru prostředí portálu selhala kontrola stavu: {err}"
                    ) from err
                _LOGGER.debug("Landing check se nepodařil, pokračuji bez něj: %r", err)
                return
            if not isinstance(check, dict):
                _LOGGER.debug("Landing check vrátil neočekávaný typ %s.", type(check).__name__)
                return
            _LOGGER.debug(
                "Landing check: anyCheckNeeded=%s environmentSelect=%s "
                "accessConditions=%s spopContract=%s redirectUrl=%s keys=%s",
                check.get("anyCheckNeeded"),
                check.get("environmentSelect"),
                check.get("accessConditions"),
                check.get("spopContract"),
                _safe_endpoint(str(check["redirectUrl"])) if check.get("redirectUrl") else None,
                sorted(check.keys()),
            )
            if check.get("anyCheckNeeded") is False:
                if self._portal_environment and not selected:
                    await self._reapply_preferred_environment(session)
                return
            if check.get("environmentSelect"):
                await self._select_environment_during_login(session)
                selected = True
                continue
            if check.get("accessConditions") or check.get("spopContract"):
                raise CezUnexpectedLoginPageError(
                    "Portál ČEZ Distribuce vyžaduje potvrzení podmínek používání "
                    "nebo smlouvy. Přihlaste se jednou na dip.cezdistribuce.cz "
                    "v prohlížeči a potvrďte je."
                )
            return
        raise CezUnexpectedLoginPageError(
            "Portál ČEZ Distribuce stále vyžaduje výběr prostředí ani po "
            f"{LANDING_MAX_STEPS} pokusech; data by se nenačetla."
        )

    async def _reapply_preferred_environment(self, session: aiohttp.ClientSession) -> None:
        """Prosadí uložené prostředí, i když ho portál nevyžaduje.

        Pokud si portál pamatuje poslední výběr pro celého uživatele (ne jen
        pro session), dvě entries pod jedním účtem by si jinak prostředí
        navzájem přepínaly. Chyba se jen loguje - účtům s jedním prostředím
        nesmí rozbít přihlášení.
        """
        env_id, partner_id = self._portal_environment
        try:
            await self._post_select_environment(session, env_id, partner_id)
        except (CezApiError, aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("Opětovný výběr prostředí %s se nepodařil: %r", env_id, err)
        else:
            _LOGGER.debug("Opětovně vybráno uložené prostředí portálu %s.", env_id)

    async def _post_select_environment(
        self, session: aiohttp.ClientSession, env_id: str, partner_id: str
    ) -> None:
        await self._landing_request(
            session,
            "POST",
            f"{LANDING_ENVIRONMENTS_PATH}/{urllib.parse.quote(env_id)}"
            f"/{urllib.parse.quote(partner_id)}",
        )

    async def _select_environment_during_login(self, session: aiohttp.ClientSession) -> None:
        """Načte nabídku prostředí a vybere předvolené (nebo výchozí)."""
        data = await self._landing_request(session, "GET", LANDING_ENVIRONMENTS_PATH)
        environments = (data or {}).get("environments", []) if isinstance(data, dict) else []
        options: list[dict[str, str]] = []
        selected_by_portal: dict[str, str] = {}
        for env in environments:
            env_id = env.get("environmentId")
            if not env_id:
                continue
            if env.get("selectedPartnerId"):
                selected_by_portal[env_id] = str(env["selectedPartnerId"])
            for partner in env.get("partners") or []:
                partner_id = partner.get("partnerId")
                if partner_id:
                    options.append(
                        {
                            "environment_id": env_id,
                            "partner_id": str(partner_id),
                            "partner_name": partner.get("partnerName") or "",
                        }
                    )
        self.environment_options = options
        _LOGGER.debug(
            "Výběr prostředí: dostupná prostředí=%s, kombinací prostředí/partner=%d.",
            sorted({o["environment_id"] for o in options}),
            len(options),
        )
        if not options:
            raise CezUnexpectedLoginPageError(
                "Portál vyžaduje výběr prostředí, ale nenabídl žádného partnera."
            )

        choice = self._choose_environment(options, selected_by_portal)
        env_id, partner_id = choice["environment_id"], choice["partner_id"]
        _LOGGER.debug("Vybírám prostředí portálu %s.", env_id)
        await self._post_select_environment(session, env_id, partner_id)
        self._portal_environment = (env_id, partner_id)

    def _choose_environment(
        self, options: list[dict[str, str]], selected_by_portal: dict[str, str]
    ) -> dict[str, str]:
        """Předvolba z config entry, jinak prostředí dle _ENVIRONMENT_PRIORITY."""
        if self._portal_environment:
            env_id, partner_id = self._portal_environment
            for option in options:
                if option["environment_id"] == env_id and option["partner_id"] == partner_id:
                    return option
            _LOGGER.warning(
                "Uložené prostředí portálu %s už není dostupné, vybírám výchozí.", env_id
            )
            self.preferred_environment_missing = True

        def rank(option: dict[str, str]) -> tuple[int, int]:
            env_id = option["environment_id"]
            env_rank = (
                _ENVIRONMENT_PRIORITY.index(env_id)
                if env_id in _ENVIRONMENT_PRIORITY
                else len(_ENVIRONMENT_PRIORITY)
            )
            # Partner, kterého má portál u prostředí předvybraného, má přednost.
            partner_rank = 0 if selected_by_portal.get(env_id) == option["partner_id"] else 1
            return env_rank, partner_rank

        return min(options, key=rank)

    @property
    def portal_environment(self) -> tuple[str, str] | None:
        """Aktuálně vybrané (environmentId, partnerId), pokud portál výběr vyžaduje."""
        return self._portal_environment

    async def select_environment(self, environment_id: str, partner_id: str) -> None:
        """Přepne prostředí portálu v rámci existující session (config flow)."""
        if (environment_id, partner_id) == self._portal_environment:
            return
        session = self._get_auth_session()
        await self._post_select_environment(session, environment_id, partner_id)
        self._portal_environment = (environment_id, partner_id)
        self.preferred_environment_missing = False

    async def find_environment_for_supply_point(
        self, uid: str, ean: str
    ) -> tuple[str, str] | None:
        """Najde prostředí portálu, ve kterém je vidět dané odběrné místo.

        Začne aktuálně vybraným prostředím (nejčastější případ, nic se
        nepřepíná). Pokud se nenajde nikde, vrátí None a klient zůstane
        v původně vybraném prostředí.
        """
        original = self._portal_environment
        candidates = [
            (o["environment_id"], o["partner_id"]) for o in self.environment_options
        ]
        if original in candidates:
            candidates.remove(original)
            candidates.insert(0, original)
        for environment in candidates:
            try:
                await self.select_environment(*environment)
                points = extract_supply_points(await self.get_supply_points())
            except CezApiError as err:
                _LOGGER.debug("Prostředí %s nejde prohledat: %s", environment[0], err)
                continue
            if any(
                (uid and p.get("uid") == uid) or (ean and p.get("ean") == ean)
                for p in points
            ):
                _LOGGER.debug("Odběrné místo nalezeno v prostředí %s.", environment[0])
                return environment
        if original and original != self._portal_environment:
            await self.select_environment(*original)
        return None

    # ------------------------------------------------------------------
    # Přihlášení (MEPAS/AWS Gateway - appka Proud, hodinová data)
    # ------------------------------------------------------------------

    async def login_mepas(self) -> None:
        """Získá OIDC accessToken pro AWS Gateway (/pnd/data, /pnd/status).

        Na rozdíl od portálového login() NEJDE o znovupoužití stejné CAS
        session - appka Proud dělá pro MEPAS úplně samostatné, plnohodnotné
        přihlášení vlastním OAuth2/PKCE tokem:

          1) GET /cas/oidc/authorize (bez cookies) -> redirect na /cas/login
          2) GET/POST /cas/login (standardní CAS login formulář)
          3) redirect s 'ticket' -> .../oauth2.0/callbackAuthorize
          4) redirect zpět na /cas/oidc/authorize (teď už s TGC cookie)
          5) redirect na cda://validation/?code=...
          6) výměna code za accessToken na /cas/oidc/accessToken

        Ověřeno zachyceným provozem reálné appky (mitmproxy) - nejde o
        odhad z dekompilace, endpoint i pořadí kroků jsou potvrzené.
        """
        _LOGGER.debug("Přihlašuji se do MEPAS (AWS Gateway)...")

        verifier, challenge = _make_pkce_pair()
        state = secrets.token_hex(32)

        authorize_url = (
            f"{CAS_BASE_URL}/oidc/authorize"
            f"?client_id={MEPAS_CLIENT_ID}"
            f"&response_type=code"
            f"&state={state}"
            f"&code_challenge_method=S256"
            f"&code_challenge={challenge}"
            f"&redirect_uri={urllib.parse.quote(MEPAS_LOGIN_REDIRECT_URI, safe='')}"
            f"&scope={MEPAS_SCOPE}"
        )

        s = self._create_session(
            cookie_jar=aiohttp.CookieJar(),
            timeout=REQUEST_TIMEOUT,
        )
        try:
            async with s.get(authorize_url, allow_redirects=False) as resp:
                if resp.status not in (301, 302, 303, 307, 308):
                    raise CezAuthError(
                        f"MEPAS authorize neočekávaný HTTP {resp.status}"
                    )
                login_url = _resolve_redirect_url(
                    str(getattr(resp, "url", "") or authorize_url),
                    resp.headers.get("Location", ""),
                )

            if "/cas/login" not in login_url:
                raise CezAuthError(
                    f"MEPAS: neočekávaný redirect na {_safe_endpoint(login_url)!r}"
                )

            async with s.get(login_url) as resp:
                login_get_status = getattr(resp, "status", 200)
                html = await resp.text()
            if isinstance(login_get_status, int) and login_get_status >= 400:
                raise CezApiError(
                    f"MEPAS login GET vrátil HTTP {login_get_status} na {_safe_endpoint(login_url)}",
                    status_code=login_get_status,
                )
            soup = BeautifulSoup(html, "html.parser")
            execution_input = soup.find("input", {"name": "execution"})
            if not execution_input:
                raise CezAuthError("MEPAS login: execution token nenalezen.")
            execution = execution_input.get("value", "")

            async with s.post(
                login_url,
                data={
                    "username": self._username,
                    "password": self._password,
                    "execution": execution,
                    "_eventId": "submit",
                    "geolocation": "",
                },
                allow_redirects=False,
            ) as resp:
                if resp.status not in (301, 302, 303, 307, 308):
                    text = await resp.text()
                    if _looks_like_invalid_credentials_html(text):
                        raise CezInvalidCredentialsError("Nesprávné přihlašovací údaje.")
                    _log_unexpected_page("MEPAS login POST", str(resp.url), resp.status, text)
                    raise CezAuthError(f"MEPAS přihlášení selhalo, HTTP {resp.status}.")
                next_url = _resolve_redirect_url(
                    str(getattr(resp, "url", "") or login_url),
                    resp.headers.get("Location", ""),
                )

            # Následuj řetěz přesměrování (ticket -> zpět na oidc/authorize),
            # dokud nedostaneme přesměrování na cda://validation/?code=...
            for _ in range(5):
                if next_url.startswith("cda://"):
                    break
                if not next_url:
                    raise CezAuthError("MEPAS: chybí hlavička Location v přesměrování.")
                async with s.get(next_url, allow_redirects=False) as resp:
                    if resp.status not in (301, 302, 303, 307, 308):
                        text = await resp.text()
                        if _looks_like_invalid_credentials_html(text):
                            raise CezInvalidCredentialsError("Nesprávné přihlašovací údaje.")
                        raise CezAuthError(f"MEPAS: neočekávaný krok, HTTP {resp.status}.")
                    next_url = _resolve_redirect_url(
                        str(getattr(resp, "url", "") or next_url),
                        resp.headers.get("Location", ""),
                    )

            if not next_url.startswith("cda://"):
                raise CezAuthError(
                    "MEPAS: nedošli jsme k přesměrování s kódem. "
                    f"Poslední endpoint: {_safe_endpoint(next_url)!r}"
                )

            parsed = urllib.parse.urlparse(next_url)
            query = urllib.parse.parse_qs(parsed.query)
            returned_state = query.get("state", [None])[0]
            if not returned_state or not secrets.compare_digest(returned_state, state):
                raise CezAuthError(
                    "MEPAS: parametr 'state' v přesměrování chybí nebo nesouhlasí."
                )
            code = query.get("code", [None])[0]
            if not code:
                raise CezAuthError("V přesměrování nebyl nalezen 'code'.")

            body = urllib.parse.urlencode(
                {
                    "scope": MEPAS_SCOPE,
                    "client_id": MEPAS_CLIENT_ID,
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": verifier,
                    "redirect_uri": MEPAS_LOGIN_REDIRECT_URI,
                }
            )
            async with s.post(
                MEPAS_TOKEN_URL,
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            ) as resp:
                data = await self._read_json_response(
                    resp, MEPAS_TOKEN_URL, redact_body=True
                )
        finally:
            await self._release_session(s)

        token_body = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else (data if isinstance(data, dict) else {})
        self._mepas_access_token = (
            token_body.get("accessToken")
            or token_body.get("access_token")
        )
        if not self._mepas_access_token:
            top_keys = sorted(str(k) for k in data.keys()) if isinstance(data, dict) else []
            body_keys = (
                sorted(str(k) for k in token_body.keys())
                if isinstance(token_body, dict)
                else []
            )
            keys_desc = body_keys if body_keys and body_keys != top_keys else top_keys
            raise CezAuthError(
                f"MEPAS token exchange nevrátil accessToken "
                f"(typ={type(data).__name__}, klíče={keys_desc})."
            )

        expires_in = token_body.get("expiresIn") or token_body.get("expires_in")
        exp_claim = _decode_jwt_claims(self._mepas_access_token).get("exp")
        if expires_in is not None:
            try:
                self._mepas_token_expires_at = time.time() + float(expires_in)
            except (TypeError, ValueError):
                self._mepas_token_expires_at = (
                    float(exp_claim) if isinstance(exp_claim, (int, float)) else None
                )
        elif isinstance(exp_claim, (int, float)):
            self._mepas_token_expires_at = float(exp_claim)
        else:
            self._mepas_token_expires_at = None

        self._mepas_generation += 1
        self._mepas_token_obtained_at = time.monotonic()
        _LOGGER.debug(
            "MEPAS přihlášení OK (platnost sledována=%s).",
            self._mepas_token_expires_at is not None,
        )

    def _mepas_token_valid(self) -> bool:
        """True, pokud máme MEPAS access token a ještě nevypršel (včetně rezervy)."""
        if not self._mepas_access_token:
            return False
        if self._mepas_token_expires_at is None:
            return True
        return time.time() < self._mepas_token_expires_at - MEPAS_TOKEN_EXPIRY_MARGIN_SECONDS

    async def _ensure_mepas_token(self, *, failed_generation: int | None = None) -> None:
        """Získá nebo obnoví MEPAS token bezpečně vůči souběžným požadavkům."""
        seq_before = self._mepas_login_seq
        async with self._mepas_login_lock:
            if failed_generation is None and self._mepas_token_valid():
                return
            if failed_generation is not None and self._mepas_generation != failed_generation:
                return
            if (
                self._mepas_login_seq != seq_before
                and self._mepas_last_invalid_err is not None
            ):
                raise self._mepas_last_invalid_err
            self._mepas_access_token = None
            self._mepas_token_expires_at = None
            self._mepas_token_obtained_at = None
            try:
                await self.login_mepas()
            except CezInvalidCredentialsError as err:
                self._mepas_last_invalid_err = err
                self._mepas_login_seq += 1
                raise
            if self._mepas_access_token and self._mepas_token_obtained_at is None:
                self._mepas_token_obtained_at = time.monotonic()
            self._mepas_last_invalid_err = None
            self._mepas_login_seq += 1

    def _mepas_headers(self, *, is_post: bool = False) -> dict[str, str]:
        headers = {
            "authorization": self._mepas_access_token or "",
            "appversion": APP_VERSION,
            "buildnumber": APP_BUILD_NUMBER,
            "installationid": self._mepas_installation_id,
        }
        if is_post:
            # Appka posílá u POST/PUT navíc apicalluid (viz dekompilovaný
            # interceptor - generateUUIDwithoutHash(32)); server to podle
            # všeho jen loguje pro trasování, ale posíláme to shodně.
            headers["apicalluid"] = "".join(
                secrets.choice(
                    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
                )
                for _ in range(32)
            )
            headers["Content-Type"] = "application/json"
        return headers

    async def _mepas_request(
        self, method: str, path: str, json_body: dict | None = None
    ) -> Any:
        """GET/POST na AWS Gateway s obnovou tokenu a retry při dočasných chybách."""
        url = f"{AWS_API_GATEWAY_STATIC_URL}/{path}"

        last_status: int | None = None
        last_body: str = ""
        auth_attempt = 0
        transient_attempt = 0

        while auth_attempt < LOGIN_RETRIES:
            if not self._mepas_token_valid():
                await self._ensure_mepas_token()

            token_gen = self._mepas_generation
            headers = self._mepas_headers(is_post=(method == "POST"))
            s = self._get_mepas_session()
            try:
                if method == "GET":
                    async with s.get(url, headers=headers) as resp:
                        text = await resp.text()
                        status = resp.status
                else:
                    async with s.post(url, headers=headers, json=json_body or {}) as resp:
                        text = await resp.text()
                        status = resp.status
            except (TimeoutError, aiohttp.ClientError) as err:
                if transient_attempt < len(self._retry_delays):
                    _LOGGER.debug(
                        "MEPAS požadavek %s selhal (%s), opakuji (%d/%d).",
                        _safe_endpoint(url),
                        err,
                        transient_attempt + 1,
                        len(self._retry_delays),
                    )
                    await self._sleep_retry(transient_attempt)
                    transient_attempt += 1
                    continue
                raise

            if status in TRANSIENT_HTTP_STATUSES:
                if transient_attempt < len(self._retry_delays):
                    _LOGGER.debug(
                        "MEPAS vrátil dočasný HTTP %s pro %s, opakuji (%d/%d).",
                        status,
                        _safe_endpoint(url),
                        transient_attempt + 1,
                        len(self._retry_delays),
                    )
                    await self._sleep_retry(transient_attempt)
                    transient_attempt += 1
                    continue
                raise CezApiError(
                    f"HTTP {status} pro {_safe_endpoint(url)}: {_safe_error_preview(text, 200)}",
                    status_code=status,
                )

            if status in (401, 403):
                # DŮLEŽITÉ: uchováváme tělo odpovědi, protože 403 nemusí
                # znamenat jen expirovaný token - AWS Gateway/appka Proud ho
                # vrací i pro platný token, když daný partner/EAN vůbec
                # nemá povolený/aktivovaný dálkový odečet (AMM) - to se bez
                # zalogování těla odpovědi nedá odlišit od skutečně
                # expirovaného tokenu (viz issue #24).
                last_status, last_body = status, text
                auth_attempt += 1
                token_is_fresh = (
                    self._mepas_token_obtained_at is not None
                    and (time.monotonic() - self._mepas_token_obtained_at)
                    < MEPAS_FRESH_TOKEN_403_SKIP_SECONDS
                )
                if status == 403 and token_is_fresh:
                    # Čerstvý token vrátil 403 -> nedostatečná oprávnění na AWS Gateway,
                    # nemá smysl ihned znovu volat login_mepas() ani token mazat.
                    _LOGGER.debug(
                        "MEPAS vrátil HTTP 403 s čerstvým tokenem pro %s; "
                        "přeskakuji zbytečný re-login: %s",
                        _safe_endpoint(url),
                        _safe_error_preview(text, 200),
                    )
                    break
                _LOGGER.debug(
                    "MEPAS token zřejmě expiroval nebo přístup zamítnut (HTTP %s), "
                    "obnovuji... (pokus %d): %s",
                    status,
                    auth_attempt,
                    _safe_error_preview(text, 200),
                )
                if auth_attempt < LOGIN_RETRIES:
                    await self._ensure_mepas_token(failed_generation=token_gen)
                    continue
                if status == 401:
                    self._mepas_access_token = None
                    self._mepas_token_expires_at = None
                    self._mepas_token_obtained_at = None
                break

            if status >= 400:
                raise CezApiError(
                    f"HTTP {status} pro {_safe_endpoint(url)}: {_safe_error_preview(text, 200)}",
                    status_code=status,
                )

            try:
                return json.loads(text)
            except json.JSONDecodeError as err:
                raise CezApiError(
                    f"Neplatná JSON odpověď z {_safe_endpoint(url)}: {_safe_error_preview(text, 200)!r}"
                ) from err

        detail = (
            f" Poslední odpověď HTTP {last_status}: {_safe_error_preview(last_body, 200)!r}"
            if last_status
            else ""
        )
        if last_status == 403:
            raise CezMepasForbiddenError(
                f"Nepodařilo se získat data z: {_safe_endpoint(url)} "
                f"(MEPAS/AWS Gateway odmítl přístup HTTP 403).{detail}"
            )
        raise CezApiError(
            f"Nepodařilo se získat data z: {_safe_endpoint(url)} (MEPAS auth selhává opakovaně).{detail}",
            status_code=last_status,
        )

    # ------------------------------------------------------------------
    # Interní GET / POST s retry a obnovou tokenu (portál)
    # ------------------------------------------------------------------

    async def _auth_get(self, path: str) -> Any:
        return await self._request_with_retry(authenticated=True, method="GET", path=path)

    async def _auth_post(self, path: str, json: dict | None = None) -> Any:
        return await self._request_with_retry(authenticated=True, method="POST", path=path, json=json)

    async def _anon_post(self, path: str, json: dict | None = None) -> Any:
        return await self._request_with_retry(authenticated=False, method="POST", path=path, json=json)

    async def _read_json_response(
        self,
        resp: aiohttp.ClientResponse,
        url: str,
        *,
        redact_body: bool = False,
    ) -> Any:
        """Načte JSON odpověď a převede nevalidní tělo na čitelnou API chybu."""
        text = await resp.text()
        safe_url = _safe_endpoint(url)
        _LOGGER.debug(
            "ČEZ API odpověď: endpoint=%s HTTP=%d content_type=%s body_chars=%d redirects=%d",
            _safe_endpoint(str(resp.url)),
            resp.status,
            resp.headers.get("Content-Type", "neznámý"),
            len(text),
            len(resp.history),
        )
        if resp.status == 400 and any(m in text for m in _UID_REJECTED_MARKERS):
            detail = "" if redact_body else f": {_safe_error_preview(text, 200)}"
            raise CezSupplyPointUidRejectedError(
                f"HTTP 400 pro {safe_url}: portál nezná UID odběrného "
                f"místa (ZDIP-360){detail}"
            )
        if resp.status >= 400:
            detail = "" if redact_body else f": {_safe_error_preview(text, 200) or 'prázdná odpověď'}"
            raise CezApiError(
                f"HTTP {resp.status} pro {safe_url}{detail}",
                status_code=resp.status,
            )
        content_type = resp.headers.get("Content-Type", "neznámý")
        if not text.strip():
            self._log_invalid_json_response(resp, text)
            raise _InvalidJsonResponse(
                url,
                resp.status,
                content_type,
                "prázdná odpověď",
                empty_body=True,
                redact_body=redact_body,
            )
        try:
            return json.loads(text)
        except json.JSONDecodeError as err:
            preview = text[:200].replace("\n", " ")
            self._log_invalid_json_response(resp, text)
            raise _InvalidJsonResponse(
                url,
                resp.status,
                content_type,
                preview,
                redact_body=redact_body,
            ) from err

    @staticmethod
    def _log_invalid_json_response(resp: aiohttp.ClientResponse, text: str) -> None:
        """Zaloguje bezpečnou strukturu neočekávané odpovědi pouze na DEBUG."""
        diagnostics = _response_diagnostics(resp, len(text))
        if "text/html" in (resp.headers.get("Content-Type") or "").lower():
            page = _describe_page(str(resp.url), resp.status, text)
            page.pop("title", None)
            for form in page["forms"]:
                form.pop("id", None)
                form.pop("action_path", None)
            diagnostics["html_structure"] = page
        _LOGGER.debug(
            "ČEZ API vrátil neplatnou JSON odpověď: %s",
            json.dumps(diagnostics, ensure_ascii=False),
        )

    async def _request_with_retry(
        self,
        authenticated: bool,
        method: str,
        path: str,
        json: dict | None = None,
    ) -> Any:
        url = f"{self._base_url}/{path}"
        auth_attempt = 0
        transient_attempt = 0
        while auth_attempt < LOGIN_RETRIES:
            _LOGGER.debug(
                "ČEZ API požadavek: %s endpoint=%s pokus=%d/%d",
                method,
                _safe_endpoint(url),
                auth_attempt + 1,
                LOGIN_RETRIES,
            )
            if authenticated and not self._api_token:
                await self._ensure_auth_login()
            elif not authenticated and not self._anon_api_token:
                await self._ensure_anon_token()

            headers = {}
            if authenticated and self._api_token:
                headers["X-Request-Token"] = self._api_token
            elif not authenticated and self._anon_api_token:
                headers["X-Request-Token"] = self._anon_api_token
            req_gen = self._auth_generation if authenticated else self._anon_generation

            s = self._get_auth_session() if authenticated else self._get_anon_session()

            try:
                if method == "GET":
                    async with s.get(url, headers=headers) as resp:
                        raw = await self._read_json_response(resp, url)
                else:
                    async with s.post(url, headers=headers, json=json or {}) as resp:
                        raw = await self._read_json_response(resp, url)
            except _InvalidJsonResponse as err:
                if err.looks_like_portal_html and auth_attempt < LOGIN_RETRIES - 1:
                    _LOGGER.debug(
                        "ČEZ vrátil HTML portál místo JSONu, obnovuji přihlášení... (pokus %d)",
                        auth_attempt + 1,
                    )
                    if authenticated:
                        await self._ensure_auth_relogin(req_gen)
                    else:
                        await self._ensure_anon_token(failed_generation=req_gen)
                    auth_attempt += 1
                    continue
                raise
            except (TimeoutError, aiohttp.ClientError) as err:
                if transient_attempt < len(self._retry_delays):
                    _LOGGER.debug(
                        "ČEZ API požadavek %s selhal (%s), opakuji (%d/%d).",
                        _safe_endpoint(url),
                        err,
                        transient_attempt + 1,
                        len(self._retry_delays),
                    )
                    await self._sleep_retry(transient_attempt)
                    transient_attempt += 1
                    continue
                raise
            except CezApiError as err:
                if (
                    err.status_code in TRANSIENT_HTTP_STATUSES
                    and transient_attempt < len(self._retry_delays)
                ):
                    _LOGGER.debug(
                        "ČEZ API vrátil dočasný HTTP %s pro %s, opakuji (%d/%d).",
                        err.status_code,
                        _safe_endpoint(url),
                        transient_attempt + 1,
                        len(self._retry_delays),
                    )
                    await self._sleep_retry(transient_attempt)
                    transient_attempt += 1
                    continue
                raise

            # Zpracování odpovědi
            if isinstance(raw, dict) and "statusCode" in raw:
                status_code = raw["statusCode"]
                if status_code == 401:
                    if auth_attempt < LOGIN_RETRIES - 1:
                        _LOGGER.debug(
                            "Token expiroval, obnova... (pokus %d)", auth_attempt + 1
                        )
                        if authenticated:
                            await self._ensure_auth_relogin(req_gen)
                        else:
                            await self._ensure_anon_token(failed_generation=req_gen)
                        auth_attempt += 1
                        continue
                    raise CezApiError(
                        f"Nepodařilo se získat data z: {_safe_endpoint(url)} (statusCode=401)",
                        status_code=401,
                    )
                if status_code == 200:
                    return raw.get("data", raw)
                if (
                    status_code in TRANSIENT_HTTP_STATUSES
                    and transient_attempt < len(self._retry_delays)
                ):
                    _LOGGER.debug(
                        "ČEZ API vrátil dočasný statusCode=%s pro %s, opakuji (%d/%d).",
                        status_code,
                        _safe_endpoint(url),
                        transient_attempt + 1,
                        len(self._retry_delays),
                    )
                    await self._sleep_retry(transient_attempt)
                    transient_attempt += 1
                    continue
                raise CezApiError(
                    f"Nepodařilo se získat data z: {_safe_endpoint(url)} (statusCode={status_code})",
                    status_code=status_code if isinstance(status_code, int) else None,
                )
            else:
                return raw.get("data", raw) if isinstance(raw, dict) and "data" in raw else raw

        raise CezApiError(f"Nepodařilo se získat data z: {_safe_endpoint(url)}")

    # ------------------------------------------------------------------
    # Veřejné metody API
    # ------------------------------------------------------------------

    async def get_supply_points(self) -> dict:
        """Vrátí seznam odběrných míst."""
        try:
            return await self._auth_post(
                "vyhledani-om?path=/vyhledaniom/zakladniInfo/50/PREHLED_OM_CELEK",
                json={"nekontrolovatPrislusnostOM": False},
            )
        except _InvalidJsonResponse as err:
            # _request_with_retry už jednou znovu přihlásil; prázdné HTML
            # i potom = portál účtu data nevydá (issue #41).
            if err.looks_like_portal_html and err.empty_body:
                raise CezPortalNoDataAccessError(
                    "Přihlášení proběhlo, ale portál ČEZ Distribuce pro tento účet "
                    "nevrací žádná odběrná místa (prázdná odpověď)."
                ) from err
            raise

    async def resolve_supply_point_uid(self, ean: str) -> str | None:
        """Aktuální UID odběrného místa podle EAN v právě vybraném prostředí
        portálu (issue #43). Vrací None, pokud EAN chybí nebo shoda není
        jednoznačná (víc různých UID pro stejný EAN)."""
        uids = {
            str(p.get("uid"))
            for p in extract_supply_points(await self.get_supply_points())
            if ean and p.get("ean") == ean and p.get("uid")
        }
        if len(uids) != 1:
            _LOGGER.debug(
                "Dohledání UID podle EAN: nalezeno %d kandidátů, nepoužívám.",
                len(uids),
            )
            return None
        return uids.pop()

    async def get_supply_point_detail(self, uid: str) -> dict:
        """Vrátí detail odběrného místa."""
        return await self._auth_get(f"prehled-om?path=supply-point-detail/{uid}")

    async def get_readings(self, uid: str) -> dict:
        """Vrátí historii odečtů (VT, NT)."""
        return await self._auth_post(
            f"prehled-om?path=supply-point-detail/meter-reading-history/{uid}/false",
            json={},
        )

    async def get_signals(self, ean: str) -> dict:
        """Vrátí HDO signály (stav VT/NT, časy spínání)."""
        return await self._auth_get(f"prehled-om?path=supply-point-detail/signals/{ean}")

    async def get_outages(self, ean: str) -> dict:
        """Vrátí plánované odstávky pro daný EAN."""
        return await self._anon_post(
            "anonymous/vyhledani-odstavek?path=shutdown-search",
            json={"eans": [ean]},
        )

    # ------------------------------------------------------------------
    # Veřejné metody API (MEPAS/AWS Gateway - hodinová/15min spotřeba)
    # ------------------------------------------------------------------

    async def get_pnd_status(self, partner: str) -> Any:
        """Seznam dostupných measurement/assembly kódů pro partnera."""
        return await self._mepas_request("GET", f"pnd/status/{partner}")

    async def get_pnd_data(
        self,
        partner: str,
        ean: str,
        date_from: str,
        date_to: str,
        assembly_code: str,
    ) -> Any:
        """Časová řada spotřeby/výkonu z /pnd/data/{partner}.

        date_from/date_to jako ISO8601 s 'Z' (např. '2026-08-01T00:00:00.000Z').
        Rozsah date_to - date_from nesmí přesáhnout MAX_PND_INTERVAL_DAYS,
        jinak ČEZ vrátí HTTP 400.
        """
        return await self._mepas_request(
            "POST",
            f"pnd/data/{partner}",
            json_body={
                "assemblyCode": assembly_code,
                "ean": ean,
                "from": date_from,
                "to": date_to,
            },
        )

    # ------------------------------------------------------------------
    # Webový PND portál (pnd.cezdistribuce.cz) - fallback při MEPAS 403
    # ------------------------------------------------------------------

    async def login_pnd_portal(self) -> None:
        """Přihlásí samostatnou CAS SSO session k webovému PND portálu."""
        _LOGGER.debug("Přihlašuji se do webového PND portálu (pnd.cezdistribuce.cz)...")
        if hasattr(self._pnd_portal_cookie_jar, "clear"):
            self._pnd_portal_cookie_jar.clear()
        self._pnd_portal_logged_in = False

        s = self._get_pnd_portal_session()
        pnd_headers = {"User-Agent": PND_PORTAL_USER_AGENT}
        async with s.get(
            PND_PORTAL_LOGIN_URL, headers=pnd_headers, allow_redirects=True
        ) as resp:
            status = resp.status
            final_url = str(resp.url)
            html = await resp.text()

        parsed_initial = urllib.parse.urlparse(final_url)
        soup = BeautifulSoup(html, "html.parser")
        form = soup.find("form", id="fm1") or soup.find("form")
        execution_input = (
            form.find("input", {"name": "execution"}) if form is not None else None
        )
        if form is None or execution_input is None:
            if (
                parsed_initial.hostname == self._pnd_portal_host
                and "/cezpnd2" in parsed_initial.path
                and status < 400
            ):
                self._pnd_portal_logged_in = True
                self._pnd_portal_generation += 1
                _LOGGER.debug("PND portál session je již přihlášená.")
                return
            _log_unexpected_page("PND portal login GET", final_url, status, html)
            raise CezAuthError("PND portál: přihlašovací formulář CAS nebyl nalezen.")

        form_data: dict[str, str] = {}
        for input_elem in form.find_all("input"):
            input_type = str(input_elem.get("type") or "").strip().lower()
            if input_type in ("submit", "button", "reset", "checkbox", "radio", "image"):
                continue
            name = input_elem.get("name")
            if name:
                form_data[str(name)] = str(input_elem.get("value", ""))
        form_data["username"] = self._username
        form_data["password"] = self._password
        form_data["_eventId"] = "submit"
        form_data.setdefault("geolocation", "")

        action_url = urllib.parse.urljoin(final_url, form.get("action") or final_url)
        async with s.post(
            action_url,
            data=form_data,
            headers={"Referer": final_url, "User-Agent": PND_PORTAL_USER_AGENT},
            allow_redirects=True,
        ) as resp:
            post_status = resp.status
            post_url = str(resp.url)
            post_html = await resp.text()

        parsed_post = urllib.parse.urlparse(post_url)
        if (
            parsed_post.hostname != self._pnd_portal_host
            and _looks_like_invalid_credentials_html(post_html)
        ):
            raise CezInvalidCredentialsError("Nesprávné přihlašovací údaje.")
        if (
            post_status >= 400
            or parsed_post.hostname != self._pnd_portal_host
            or "/cezpnd2" not in parsed_post.path
        ):
            _log_unexpected_page("PND portal login POST", post_url, post_status, post_html)
            raise CezAuthError(
                f"Přihlášení do PND portálu selhalo (HTTP {post_status}, "
                f"endpoint={_safe_endpoint(post_url)})."
            )

        self._pnd_portal_logged_in = True
        self._pnd_portal_generation += 1
        _LOGGER.debug("Přihlášení do webového PND portálu OK.")

    async def _ensure_pnd_portal_login(
        self, *, failed_generation: int | None = None
    ) -> None:
        """Zajistí platné přihlášení do PND portálu bezpečně vůči souběžným voláním."""
        seq_before = self._pnd_portal_login_seq
        async with self._pnd_portal_login_lock:
            if failed_generation is None and self._pnd_portal_logged_in:
                return
            if (
                failed_generation is not None
                and self._pnd_portal_generation != failed_generation
            ):
                return
            if (
                self._pnd_portal_login_seq != seq_before
                and self._pnd_portal_last_invalid_err is not None
            ):
                raise self._pnd_portal_last_invalid_err
            try:
                await self.login_pnd_portal()
            except CezInvalidCredentialsError as err:
                self._pnd_portal_last_invalid_err = err
                self._pnd_portal_login_seq += 1
                raise
            self._pnd_portal_last_invalid_err = None
            self._pnd_portal_login_seq += 1

    async def _pnd_portal_request(
        self,
        method: str,
        url: str,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        """GET/POST na webový PND portál s obnovou session a transient retry."""
        auth_attempt = 0
        transient_attempt = 0
        last_status: int | None = None

        while auth_attempt < LOGIN_RETRIES:
            if not self._pnd_portal_logged_in:
                await self._ensure_pnd_portal_login()

            req_gen = self._pnd_portal_generation
            s = self._get_pnd_portal_session()
            pnd_headers = {"User-Agent": PND_PORTAL_USER_AGENT}
            try:
                if method == "GET":
                    async with s.get(
                        url, headers=pnd_headers, allow_redirects=True
                    ) as resp:
                        text = await resp.text()
                        status = resp.status
                        final_url = str(resp.url)
                        content_type = resp.headers.get("Content-Type", "")
                else:
                    async with s.post(
                        url,
                        json=json_body or {},
                        headers=pnd_headers,
                        allow_redirects=True,
                    ) as resp:
                        text = await resp.text()
                        status = resp.status
                        final_url = str(resp.url)
                        content_type = resp.headers.get("Content-Type", "")
            except (TimeoutError, aiohttp.ClientError) as err:
                if transient_attempt < len(self._retry_delays):
                    _LOGGER.debug(
                        "PND portál požadavek %s selhal (%s), opakuji (%d/%d).",
                        _safe_endpoint(url),
                        err,
                        transient_attempt + 1,
                        len(self._retry_delays),
                    )
                    await self._sleep_retry(transient_attempt)
                    transient_attempt += 1
                    continue
                raise

            last_status = status
            if status in TRANSIENT_HTTP_STATUSES:
                if transient_attempt < len(self._retry_delays):
                    _LOGGER.debug(
                        "PND portál vrátil dočasný HTTP %s pro %s, opakuji (%d/%d).",
                        status,
                        _safe_endpoint(url),
                        transient_attempt + 1,
                        len(self._retry_delays),
                    )
                    await self._sleep_retry(transient_attempt)
                    transient_attempt += 1
                    continue
                raise CezApiError(
                    f"HTTP {status} pro {_safe_endpoint(url)}: {_safe_error_preview(text, 200)}",
                    status_code=status,
                )

            final_host = urllib.parse.urlparse(final_url).hostname
            if status in (401, 403) or final_host != self._pnd_portal_host:
                if auth_attempt < LOGIN_RETRIES - 1:
                    _LOGGER.debug(
                        "PND portál session vypršela (HTTP %s, host=%s), přihlašuji znovu.",
                        status,
                        final_host,
                    )
                    await self._ensure_pnd_portal_login(failed_generation=req_gen)
                    auth_attempt += 1
                    continue
                raise CezApiError(
                    f"PND portál odmítl přístup (HTTP {status}) pro {_safe_endpoint(url)}.",
                    status_code=status,
                )

            if status >= 400:
                raise CezApiError(
                    f"HTTP {status} pro {_safe_endpoint(url)}: {_safe_error_preview(text, 200)}",
                    status_code=status,
                )

            stripped = text.lstrip().lower()
            looks_like_html = (
                "text/html" in content_type.lower()
                or stripped.startswith("<html")
                or stripped.startswith("<!doctype")
            )
            if looks_like_html:
                if auth_attempt < LOGIN_RETRIES - 1:
                    _LOGGER.debug(
                        "PND portál vrátil HTML místo JSON pro %s, přihlašuji znovu.",
                        _safe_endpoint(url),
                    )
                    await self._ensure_pnd_portal_login(failed_generation=req_gen)
                    auth_attempt += 1
                    continue
                raise CezApiError(
                    f"Neplatná HTML odpověď z PND portálu ({_safe_endpoint(url)}).",
                    status_code=status,
                )

            try:
                return json.loads(text)
            except json.JSONDecodeError as err:
                if auth_attempt < LOGIN_RETRIES - 1:
                    _LOGGER.debug(
                        "PND portál vrátil neplatný JSON pro %s, přihlašuji znovu.",
                        _safe_endpoint(url),
                    )
                    await self._ensure_pnd_portal_login(failed_generation=req_gen)
                    auth_attempt += 1
                    continue
                raise CezApiError(
                    f"Neplatná JSON odpověď z PND portálu ({_safe_endpoint(url)}): {_safe_error_preview(text, 200)!r}",
                    status_code=status,
                ) from err

        raise CezApiError(
            f"Nepodařilo se získat data z PND portálu: {_safe_endpoint(url)}.",
            status_code=last_status,
        )

    async def get_pnd_portal_definition(self) -> dict[str, Any]:
        """Vrátí dostupné sady zařízení a elektroměry z PND window/definition."""
        data = await self._pnd_portal_request("GET", PND_PORTAL_DEFINITION_URL)
        return data if isinstance(data, dict) else {}

    async def get_pnd_portal_dashboard_data(self) -> Any:
        """Vrátí metadata dashboardu PND (idDeviceSet, electrometerId, ean)."""
        return await self._pnd_portal_request("GET", PND_PORTAL_DASHBOARD_DATA_URL)

    async def discover_pnd_portal_ids(self, ean: str) -> tuple[str | int, str] | None:
        """Jednoznačně dohledá (idDeviceSet, electrometerId) pro zadaný EAN."""
        definition = await self.get_pnd_portal_definition()
        resolved = resolve_pnd_portal_identifiers(ean, definition)
        if resolved is not None:
            return resolved
        dashboard_data: Any = None
        try:
            dashboard_data = await self.get_pnd_portal_dashboard_data()
        except (CezApiError, aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("PND dashboard/view/data selhalo (%s).", err)
            return None
        return resolve_pnd_portal_identifiers(ean, definition, dashboard_data)

    async def get_pnd_portal_profile(
        self,
        device_set_id: int | str,
        electrometer_id: int | str,
        date_from: datetime,
        date_to: datetime,
        *,
        production: bool = False,
        assembly_id: int | None = None,
    ) -> dict[str, Any]:
        """Stáhne 15min +A/-A profil přes JSON tabulku webového PND portálu."""
        resolved_assembly = (
            assembly_id
            if assembly_id is not None
            else (
                PND_PORTAL_ASSEMBLY_PRODUCTION
                if production
                else PND_PORTAL_ASSEMBLY_CONSUMPTION
            )
        )
        ds_str = str(device_set_id).strip()
        body = {
            "format": "table",
            "idAssembly": resolved_assembly,
            "idDeviceSet": int(ds_str) if ds_str.isdigit() else device_set_id,
            "intervalFrom": date_from.strftime("%d.%m.%Y %H:%M"),
            "intervalTo": date_to.strftime("%d.%m.%Y %H:%M"),
            "compareFrom": None,
            "opmId": None,
            "electrometerId": str(electrometer_id).strip(),
        }
        data = await self._pnd_portal_request("POST", PND_PORTAL_DATA_URL, json_body=body)
        return data if isinstance(data, dict) else {}
