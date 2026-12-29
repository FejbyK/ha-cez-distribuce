"""Konstanty pro ČEZ integraci."""

DOMAIN = "cez_distribuce"

# Konfigurační klíče
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_EAN = "ean"
CONF_HDO_SIGNAL = "hdo_signal"
CONF_PRICE_VT = "price_vt"
CONF_PRICE_NT = "price_nt"
CONF_PRICE_PRODUCTION = "price_production"
CONF_PRICE_VALID_FROM = "price_valid_from"
CONF_PRICE_SCHEDULE = "price_schedule"
DEFAULT_PRICE_VT = 3.30
DEFAULT_PRICE_NT = 2.60
DEFAULT_PRICE_PRODUCTION = 0.0

# Přepínače volitelných funkcí integrace (zpětně kompatibilní výchozí hodnota True;
# u výroby/FVE jsou náklady/kompenzace ve výchozím stavu vypnuté, aby se u stávajících
# instalací bez zadané výkupní ceny nevytvářely prázdné/nulové statistiky).
CONF_ENABLE_HDO = "enable_hdo"
CONF_ENABLE_READINGS = "enable_readings"
CONF_ENABLE_OUTAGES = "enable_outages"
CONF_ENABLE_PND = "enable_pnd"
CONF_ENABLE_COSTS = "enable_costs"

DEFAULT_ENABLE_HDO = True
DEFAULT_ENABLE_READINGS = True
DEFAULT_ENABLE_OUTAGES = True
DEFAULT_ENABLE_PND = True
DEFAULT_ENABLE_COSTS = True
DEFAULT_ENABLE_PRODUCTION_COSTS = False

# Logické podskupiny zařízení v HA (propojené přes via_device na hlavní
# elektroměr, aby 25+ entit nebylo v jednom nepřehledném seznamu).
DEVICE_GROUP_HDO = "hdo"
DEVICE_GROUP_CONSUMPTION = "consumption"
DEVICE_GROUP_COSTS = "costs"
DEVICE_SUBGROUPS = (
    DEVICE_GROUP_HDO,
    DEVICE_GROUP_CONSUMPTION,
    DEVICE_GROUP_COSTS,
)

# Typ odběrného místa (pole "typ" v odpovědi get_supply_points, viz enum
# "typyOM"). Běžná spotřeba je "S" - integrace se historicky chovala, jako
# by žádný jiný typ neexistoval. Výroba/mikrozdroj (FVE apod.) má vlastní
# odběrné místo (jiný EAN) typu "V" (Výroba), "M" (Mikrozdroj) nebo "B"
# (Výrobna bez licence) - HDO signály a cenové tarify se ho
# netýkají, jde o dodávku (přetok) aktivní energie DO sítě, ne odběr z ní
# (viz README a issue #24). Chybějící/neznámý "typ" (staré config entries
# založené před touto verzí) se bere jako běžná spotřeba, aby se chování
# stávajících instalací nezměnilo.
CONF_OM_TYPE = "om_type"
OM_TYPE_CONSUMPTION = "S"
OM_TYPES_PRODUCTION = {"V", "M", "B"}

# Nové konfigurační klíče (hodinová/15min spotřeba přes MEPAS/AWS gateway).
# "partner" je dostupný zdarma ze stejné odpovědi jako "ean"/"uid"
# (get_supply_points), "anlage" vyžaduje jedno volání get_supply_point_detail
# navíc - obojí se ukládá do config entry při nastavení, aby se nemuselo
# dohledávat při každém startu.
CONF_PARTNER = "partner"
CONF_ANLAGE = "anlage"
CONF_PND_DEVICE_SET_ID = "pnd_device_set_id"
CONF_PND_ELECTROMETER_ID = "pnd_electrometer_id"

# Prostředí portálu (Domácnost/Podnikatel...) a partner, pod kterým je
# odběrné místo vidět - jen u účtů, které po přihlášení musí prostředí
# vybrat (issue #37). Chybí-li, klient vybere výchozí prostředí sám.
CONF_PORTAL_ENVIRONMENT = "portal_environment"
CONF_PORTAL_PARTNER = "portal_partner"

# Názvy prostředí portálu dle landing aplikace (funkce environmentName).
# Popisky voleb v config flow jsou dynamické (EAN), takže je nejde přeložit
# přes translations/*.json - jazyk se vybírá podle hass.config.language.
PORTAL_ENVIRONMENT_NAMES = {
    "cs": {
        "D": "Domácnost",
        "P": "Podnikatel",
        "O": "Obchodník",
        "S": "Spolupracující partner",
        "A": "Anonymní uživatel",
        "PND": "Portál naměřených dat",
    },
    "en": {
        "D": "Household",
        "P": "Business",
        "O": "Trader",
        "S": "Cooperating partner",
        "A": "Anonymous user",
        "PND": "Measured data portal",
    },
}

# Interval aktualizace dat (v sekundách)
UPDATE_INTERVAL_SECONDS = 3600  # 1 hodina

# Klíče koordinátoru
DATA_READINGS = "readings"
DATA_SIGNALS = "signals"
DATA_OUTAGES = "outages"
DATA_SUPPLY_POINTS = "supply_points"

# Stavy HDO
HDO_STATE_VT = "VT"
HDO_STATE_NT = "NT"
HDO_STATE_UNKNOWN = "Neznámý"

# Přípony externích dlouhodobých statistik (cez_distribuce:<ean>_<suffix>)
STATISTIC_CONSUMPTION = "consumption"
STATISTIC_CONSUMPTION_VT = "consumption_vt"
STATISTIC_CONSUMPTION_NT = "consumption_nt"
STATISTIC_COST_VT = "cost_vt"
STATISTIC_COST_NT = "cost_nt"
STATISTIC_COST_TOTAL = "cost_total"
STATISTIC_PRODUCTION = "production"
STATISTIC_PRODUCTION_COST = "production_cost"

# Služby Home Assistantu
SERVICE_RECALCULATE_STATISTICS = "recalculate_statistics"


def mask_ean(ean: str) -> str:
    """Zamaskuje EAN pro bezpečné diagnostické výpisy (např. 8591********6789)."""
    clean = str(ean or "").strip()
    if len(clean) >= 8:
        return f"{clean[:4]}{'*' * (len(clean) - 8)}{clean[-4:]}"
    return "********"

# --- MEPAS / AWS Gateway (appka "Proud") - hodinová/15min spotřeba --------
#
# Appka Proud pro tohle NEPOUŽÍVÁ portálové /irj/portal API vůbec - má
# samostatné OAuth2 + PKCE přihlášení proti stejnému CAS serveru
# (mepas.cez.cz), ale s jiným client_id, a data čte přes AWS API Gateway
# (prodng.cezdis-cloudapps.net). Hodnoty ověřeny zachyceným síťovým
# provozem appky (MITM), ne jen odvozeny z dekompilace.

MEPAS_TOKEN_URL = "https://mepas.cez.cz/cas/oidc/accessToken"
MEPAS_CLIENT_ID = "9T07rTQVB5ITpkeX.dip.proud.padm.ext.zak.prod.v1"
MEPAS_SCOPE = "openid"
MEPAS_LOGIN_REDIRECT_URI = "cda://validation/"
# Proaktivní obnova MEPAS tokenu o tolik sekund dříve, než vyprší jeho platnost.
MEPAS_TOKEN_EXPIRY_MARGIN_SECONDS = 60

AWS_API_GATEWAY_STATIC_URL = "https://prodng.cezdis-cloudapps.net"

# appversion/buildnumber odpovídají appce Proud v době zachycení provozu.
# ČEZ je podle všeho nekontroluje striktně (appka verzuje sama sebe), ale
# posíláme je pro jistotu shodně s appkou.
APP_VERSION = "2.4.7"
APP_BUILD_NUMBER = "447"

# assemblyCode "03" = 15minutový PRŮMĚRNÝ VÝKON v kW (ne energie) - VÝCHOZÍ
# VOLBA pro spotřebu. Přepočet na kWh za interval: hodnota_kW * (15/60) =
# hodnota_kW / 4. Ověřeno křížovou kontrolou vůči "05" - součet čtyř 15min
# hodnot děleno 4 dá přesně stejné číslo jako hodinový záznam z "05".
# 15minutové rozlišení výrazně zpřesňuje rozpad spotřeby na VT/NT v hodinách,
# kde se přepíná HDO (např. NT od 22:35 se zátěží spínanou až v NT), než se
# výsledky agregují do hodinových dlouhodobých statistik HA.
#
# assemblyCode "05" = hodinová data přímo v kWh (energie za hodinu, žádný
# přepočet netřeba) - používá se jako automatický fallback, pokud "03" pro
# dané odběrné místo selže.
#
# Real-time dotahování po 15 minutách jsme záměrně NEIMPLEMENTOVALI -
# elektroměr sám odesílá data na server ČEZ nárazově (v dávkách po
# hodinách, řádově podobně jako u vodoměru), ne plynule, takže by "živá"
# entita stejně ukazovala jen zastaralé/trhavé hodnoty bez skutečného
# přínosu.
PND_ASSEMBLY_HOURLY = "05"
PND_ASSEMBLY_15MIN = "03"

# Aktivní volba pro spotřebu: 15min profil pro přesný rozpad VT/NT podle HDO
# (s automatickým fallbackem na PND_ASSEMBLY_HOURLY v coordinator.py).
PND_ASSEMBLY_CODE = PND_ASSEMBLY_15MIN

# Dodávka do sítě (výroba/mikrozdroj, typ V/M/B) - MEPAS gateway pro ni
# nabízí samostatnou, SUDOU sadu assemblyCode, zjevně jako protějšek
# liché sady u spotřeby výše (issue #24, ověřeno živě na reálném účtu
# s mikrozdrojem, pnd/status vrátil pro spotřebu 01/03/05/07/09/11 a pro
# dodávku na stejném partnerovi 02/04/06/08/10/12). "06" vrací přímo
# hodinovou energii v kWh (jednotka "kWh", 48 záznamů za 48h okno) -
# stejný vzor jako "05" u spotřeby, a číselně sedí na "02" (15minutový
# výkon v kW) po přepočtu na kWh - křížová kontrola stejná jako u "03"
# vs "05". Použití "05" pro výrobní EAN vrací HTTP 400 (odtud issue #24
# "Nemam eventu" pro mikrozdrojový OM).
PND_ASSEMBLY_HOURLY_PRODUCTION = "06"

# Issue #30: historie odečtů z portálu (get_readings, stavVt/stavNt)
# vrací i pro výrobní/mikrozdrojový EAN registry ODBĚRU (+E VT/NT) téhož
# elektroměru - hodnoty do kWh shodné se spotřebním EAN (tři nezávislé
# účty). Registr dodávky (-E) portál v odečtech nemá; je vidět jen na
# Portálu naměřených dat jako denní stav registru. Entita "Celková
# dodávka do sítě" se proto počítá jako kumulativní součet hodinové
# dodávky z "06" (viz coordinator.pnd_total_kwh). Který ze zbývajících
# sudých kódů (02/04/08/10/12) vrací přímo stav registru -E, zatím
# ověřené není - scripts/test_pnd_consumption.py umí zadat víc kódů
# najednou (--assembly 02,04,08,10,12), aby to šlo z reálného účtu
# rychle zjistit.

# Issue #40/#32: sestava 17 = denní stavy registrů elektroměru (celkem,
# VT, NT - to, co ukazuje web Portálu naměřených dat). Podle reportu
# z #32 ji pnd/status nabízí jen části odběrných míst (u jiných vrací
# HTTP 400) a schéma odpovědi zatím neznáme - integrace ji proto zatím
# jen jednorázově stáhne a zaloguje (coordinator._async_probe_assembly_code),
# když ji pnd/status nabízí.
PND_ASSEMBLY_DAILY_REGISTERS = "17"

# Kódy, jejichž význam známe (hodinová energie, 15min výkon) - ostatní
# kódy, které pnd/status nabídne, integrace jednou po startu "osahá"
# vzorkem a zaloguje (issue #32 - hledáme denní registry VT/NT u
# odběrných míst s měřením typu C, kde sestava 17 není; u spotřeby
# zbývají 01/07/09/11, u výroby 04/08/10/12).
PND_KNOWN_ASSEMBLY_CODES = (
    PND_ASSEMBLY_HOURLY,
    PND_ASSEMBLY_15MIN,
    PND_ASSEMBLY_HOURLY_PRODUCTION,
    "02",  # 15min výkon dodávky (issue #24)
)

# Mapování na skutečný krok dat v minutách - používá ho i
# pnd_processing.infer_interval_minutes() jako fallback, kdyby se krok
# nepodařilo odvodit z dat samotných.
PND_INTERVAL_MINUTES_BY_ASSEMBLY = {
    PND_ASSEMBLY_HOURLY: 60,
    PND_ASSEMBLY_15MIN: 15,
    PND_ASSEMBLY_HOURLY_PRODUCTION: 60,
    "02": 15,
}
PND_INTERVAL_MINUTES = PND_INTERVAL_MINUTES_BY_ASSEMBLY[PND_ASSEMBLY_CODE]


def pnd_assembly_code_for(om_type: str) -> str:
    """Vrátí správný assemblyCode pro pnd/data podle typu odběrného místa.

    Spotřeba (typ "S") a dodávka do sítě (typ "V"/"M"/"B") mají u MEPAS
    gateway oddělené číselné řady - viz komentář u
    PND_ASSEMBLY_HOURLY_PRODUCTION (issue #24)."""
    return (
        PND_ASSEMBLY_HOURLY_PRODUCTION
        if om_type in OM_TYPES_PRODUCTION
        else PND_ASSEMBLY_CODE
    )


def pnd_max_interval_days_for(assembly_code: str) -> int:
    """Maximální rozsah jednoho požadavku pnd/data podle granularity.

    Pro hodinová data projde až 366 dní (tvrdý limit API); pro 15minutová
    data používáme 90 dní (~8 640 záznamů), aby odpověď zůstala rychlá a
    pod limity gateway/timeoutu."""
    if PND_INTERVAL_MINUTES_BY_ASSEMBLY.get(assembly_code, 60) < 60:
        return MAX_PND_15MIN_INTERVAL_DAYS
    return MAX_PND_INTERVAL_DAYS


# DŮLEŽITÉ: časové razítko "time" v odpovědi pnd/data označuje KONEC
# intervalu, ne začátek (ověřeno křížovou kontrolou). Při importu do HA
# statistik je nutné odečíst PND_INTERVAL_MINUTES, aby "start" pole
# odpovídalo skutečnému začátku intervalu.

# API vrací HTTP 400 "Byl překročen přípustný interval volaných dat" nad
# tímto rozsahem jednoho požadavku (ověřeno: 366 dní projde, 367 ne -
# zaokrouhleno na rok i s přestupným). Delší backfill je nutné rozdělit
# do více požadavků po sobě.
MAX_PND_INTERVAL_DAYS = 366
MAX_PND_15MIN_INTERVAL_DAYS = 90
MAX_BACKFILL_YEARS = 3

DATA_PND_LAST_IMPORTED = "pnd_last_imported"

# Bezpečnostní "ohlédnutí zpátky" při KAŽDÉ aktualizaci, ne jen posun
# dopředu od posledního naimportovaného bodu. Důvod: ČEZ občas doplňuje
# historii nespolehlivě (jeden den vrátí prázdno, další den rovnou jen
# nejnovější bod, ne zpětně doplněnou mezeru) - bez tohohle by taková
# díra zůstala v HA statistikách navždy, protože bychom se tam po
# postupu dopředu už nikdy nevrátili zkontrolovat.
PND_TRAILING_SAFETY_DAYS = 5

# Kontrola děr ve statistice STARŠÍCH než PND_TRAILING_SAFETY_DAYS (issue
# #40): ČEZ někdy doplní data (typicky kolem změny sazby) později než za
# 5 dní, takže je běžné přeimportovací okno už nespraví a odhad stavu
# elektroměru pak ty hodiny postrádá. Jednou za PND_GAP_REPAIR_INTERVAL_HOURS
# se proto projde statistika za posledních PND_GAP_SCAN_DAYS dní a od
# nejstarší díry se data stáhnou znovu.
PND_GAP_SCAN_DAYS = 62
PND_GAP_REPAIR_INTERVAL_HOURS = 24
# Kolik po sobě jdoucích hodin s přesně 0 kWh se u SPOTŘEBY bere jako
# podezřelá díra (jednotlivá nulová hodina může být reálná). U výroby se
# nuly nekontrolují vůbec - v noci jsou normální.
PND_GAP_ZERO_RUN_HOURS = 3

# Jak často se dotazovat MEPAS/pnd/data, pokud už máme kompletní data až do
# dnešní lokální půlnoci (ČEZ běžně publikuje celý včerejší den najednou
# v noci). Dokud včerejšek chybí, dotazuje se každou hodinu.
PND_FRESH_POLL_INTERVAL_HOURS = 4

# --- Webový Portál naměřených dat (PND) - fallback při MEPAS HTTP 403 -----
# Část účtů s průběhovým měřením (typicky v EDC / skupině sdílení) dostává
# z AWS Gateway/MEPAS chybu HTTP 403 FORBIDDEN, přestože na pnd.cezdistribuce.cz
# své 15min profily normálně vidí. Fallback používá samostatnou CAS SSO session.
PND_PORTAL_BASE_URL = "https://pnd.cezdistribuce.cz/cezpnd2"
PND_PORTAL_LOGIN_URL = f"{PND_PORTAL_BASE_URL}/external/dashboard/view"
PND_PORTAL_DEFINITION_URL = f"{PND_PORTAL_BASE_URL}/external/dashboard/window/definition"
PND_PORTAL_DASHBOARD_DATA_URL = f"{PND_PORTAL_BASE_URL}/external/dashboard/view/data"
PND_PORTAL_DATA_URL = f"{PND_PORTAL_BASE_URL}/external/data"
PND_PORTAL_ASSEMBLY_CONSUMPTION = -1001  # 15min profil spotřeby (+A), kW
PND_PORTAL_ASSEMBLY_PRODUCTION = -1002  # 15min profil dodávky (-A), kW
PND_PORTAL_ASSEMBLY_PRODUCTION_ALT = -1003  # záložní kandidát pro dodávku (-A)
PND_PORTAL_MAX_INTERVAL_DAYS = 30
PND_PORTAL_STATUS_MISSING = 64
