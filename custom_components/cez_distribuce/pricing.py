"""Cenový kalendář s platností od data a ochranou měny pro ČEZ Distribuce.

Modul je záměrně bez závislosti na Home Assistantu, aby šel samostatně
testovat stejně jako `hdo_split.py` a `pnd_processing.py`.
"""
from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any, Iterable

MAX_PRICE_PER_KWH = 10000.0
# Výchozí počáteční datum pro zachování původních (historických) cen při
# prvním přidání datovaného cenového období v možnostech integrace.
BASELINE_VALID_FROM = "2000-01-01"


class PriceScheduleError(ValueError):
    """Neplatná položka nebo struktura cenového kalendáře."""


class PriceCurrencyMismatchError(PriceScheduleError):
    """Cenový kalendář obsahuje jinou měnu než aktuální měna Home Assistantu."""


def parse_iso_date(value: Any) -> date:
    """Bezpečně naparsuje datum (date/datetime/ISO string YYYY-MM-DD)."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        raise PriceScheduleError("Datum platnosti ceny musí být ve formátu RRRR-MM-DD.")
    raw = value.strip()
    try:
        return date.fromisoformat(raw)
    except ValueError as err:
        raise PriceScheduleError(
            f"Neplatné datum platnosti ceny '{raw}' (očekáván formát RRRR-MM-DD)."
        ) from err


def validate_price(value: Any) -> float:
    """Ověří, že cena je konečné nezáporné číslo v rozumném rozsahu."""
    try:
        num = float(value)
    except (TypeError, ValueError) as err:
        raise PriceScheduleError(f"Cena musí být číslo (zadáno {value!r}).") from err
    if not math.isfinite(num) or num < 0.0 or num > MAX_PRICE_PER_KWH:
        raise PriceScheduleError(
            f"Cena musí být mezi 0 a {MAX_PRICE_PER_KWH:g} (zadáno {num})."
        )
    return round(num, 6)


def normalize_price_schedule(raw_schedule: Any) -> list[dict[str, Any]]:
    """Znormalizuje a chronologicky seřadí uložený cenový kalendář.

    Nevalidní záznamy se tiše přeskočí, aby poškozená volba nerozbila start
    integrace; duplicitní `valid_from` vyhraje pozdější položka.
    """
    if not isinstance(raw_schedule, Iterable) or isinstance(raw_schedule, (str, bytes, dict)):
        return []
    by_date: dict[str, dict[str, Any]] = {}
    for item in raw_schedule:
        if not isinstance(item, dict):
            continue
        try:
            day_str = parse_iso_date(item.get("valid_from")).isoformat()
        except PriceScheduleError:
            continue
        currency = str(item.get("currency") or "").strip().upper()
        if not currency:
            continue
        entry: dict[str, Any] = {
            "valid_from": day_str,
            "currency": currency,
        }
        has_any_price = False
        for key in ("price_vt", "price_nt", "price_production"):
            if item.get(key) is not None and item.get(key) != "":
                try:
                    entry[key] = validate_price(item[key])
                    has_any_price = True
                except PriceScheduleError:
                    continue
        if has_any_price:
            by_date[day_str] = entry
    return [by_date[k] for k in sorted(by_date)]


def schedule_currency_mismatch(raw_schedule: Any, ha_currency: str) -> str | None:
    """Vrátí uloženou měnu kalendáře, pokud se liší od `ha_currency`, jinak None."""
    target = str(ha_currency or "").strip().upper()
    if not target:
        return None
    for entry in normalize_price_schedule(raw_schedule):
        stored = str(entry.get("currency") or "").strip().upper()
        if stored and stored != target:
            return stored
    return None


def merge_price_period(
    schedule: Iterable[dict[str, Any]],
    *,
    valid_from: Any,
    currency: str,
    price_vt: Any = None,
    price_nt: Any = None,
    price_production: Any = None,
    allow_currency_reset: bool = False,
) -> list[dict[str, Any]]:
    """Přidá nebo nahradí jedno cenové období podle `valid_from`."""
    norm_currency = str(currency or "").strip().upper()
    if not norm_currency:
        raise PriceScheduleError("Měna Home Assistantu není nastavena.")

    day_str = parse_iso_date(valid_from).isoformat()
    existing = normalize_price_schedule(schedule)
    mismatch = schedule_currency_mismatch(existing, norm_currency)
    if mismatch is not None:
        if not allow_currency_reset:
            raise PriceCurrencyMismatchError(
                f"Uložená měna cenového kalendáře ({mismatch}) se liší od měny HA ({norm_currency})."
            )
        existing = []

    period: dict[str, Any] = {
        "valid_from": day_str,
        "currency": norm_currency,
    }
    if price_vt is not None:
        period["price_vt"] = validate_price(price_vt)
    if price_nt is not None:
        period["price_nt"] = validate_price(price_nt)
    if price_production is not None:
        period["price_production"] = validate_price(price_production)
    if len(period) <= 2:
        raise PriceScheduleError("Cenové období musí obsahovat alespoň jednu cenu.")

    merged = [item for item in existing if item["valid_from"] != day_str]
    merged.append(period)
    merged.sort(key=lambda item: item["valid_from"])
    return merged


def update_price_schedule_from_options(
    existing_schedule: Any,
    *,
    currency: str,
    valid_from: Any = None,
    is_production: bool = False,
    new_vt: float | None = None,
    new_nt: float | None = None,
    new_production: float | None = None,
    prev_vt: float | None = None,
    prev_nt: float | None = None,
    prev_production: float | None = None,
) -> list[dict[str, Any]]:
    """Aktualizuje cenový kalendář po uložení formuláře `Konfigurovat`.

    - Pokud uživatel zadá `valid_from`, přidá/nahradí období od tohoto data.
      Pokud předtím žádný kalendář neexistoval a ceny se změnily, automaticky
      zachová předchozí ceny od `BASELINE_VALID_FROM`, aby se historie před
      `valid_from` nepřepočítala novým ceníkem.
    - Pokud `valid_from` zůstane prázdné a kalendář už existuje:
      - při neshodě měny kalendář resetuje na novou měnu od `BASELINE_VALID_FROM`,
      - při změně ceny upraví poslední (nejnovější) období kalendáře.
    - Pokud `valid_from` je prázdné a kalendář neexistoval, vrací prázdný seznam
      (jednoduchý režim s jednou aktuální cenou, plně zpětně kompatibilní).
    """
    norm_currency = str(currency or "CZK").strip().upper() or "CZK"
    normalized = normalize_price_schedule(existing_schedule)
    has_valid_from = valid_from is not None and str(valid_from).strip() != ""

    if has_valid_from:
        target_day = parse_iso_date(valid_from).isoformat()
        mismatch = schedule_currency_mismatch(normalized, norm_currency)
        base = [] if mismatch is not None else list(normalized)
        if not base and target_day > BASELINE_VALID_FROM:
            if is_production and prev_production is not None and prev_production != new_production:
                base = merge_price_period(
                    [],
                    valid_from=BASELINE_VALID_FROM,
                    currency=norm_currency,
                    price_production=prev_production,
                )
            elif (
                not is_production
                and prev_vt is not None
                and prev_nt is not None
                and (prev_vt != new_vt or prev_nt != new_nt)
            ):
                base = merge_price_period(
                    [],
                    valid_from=BASELINE_VALID_FROM,
                    currency=norm_currency,
                    price_vt=prev_vt,
                    price_nt=prev_nt,
                )
        return merge_price_period(
            base,
            valid_from=target_day,
            currency=norm_currency,
            price_vt=None if is_production else new_vt,
            price_nt=None if is_production else new_nt,
            price_production=new_production if is_production else None,
            allow_currency_reset=True,
        )

    if not normalized:
        return []

    # Existující kalendář bez nového data platnosti.
    if schedule_currency_mismatch(normalized, norm_currency) is not None:
        return merge_price_period(
            [],
            valid_from=BASELINE_VALID_FROM,
            currency=norm_currency,
            price_vt=None if is_production else new_vt,
            price_nt=None if is_production else new_nt,
            price_production=new_production if is_production else None,
            allow_currency_reset=True,
        )

    latest = normalized[-1]
    changed = (
        (is_production and latest.get("price_production") != new_production)
        or (
            not is_production
            and (latest.get("price_vt") != new_vt or latest.get("price_nt") != new_nt)
        )
    )
    if not changed:
        return normalized

    return merge_price_period(
        normalized,
        valid_from=latest["valid_from"],
        currency=norm_currency,
        price_vt=None if is_production else new_vt,
        price_nt=None if is_production else new_nt,
        price_production=new_production if is_production else None,
    )


def resolve_prices_for_date(
    schedule: Iterable[dict[str, Any]] | None,
    target_day: date | datetime,
    *,
    fallback_vt: float = 0.0,
    fallback_nt: float = 0.0,
    fallback_production: float = 0.0,
) -> tuple[float, float, float]:
    """Vrátí `(price_vt, price_nt, price_production)` platné k lokálnímu datu."""
    f_vt = max(float(fallback_vt), 0.0)
    f_nt = max(float(fallback_nt), 0.0)
    f_prod = max(float(fallback_production), 0.0)
    if not schedule:
        return f_vt, f_nt, f_prod

    day_str = (
        target_day.date().isoformat()
        if isinstance(target_day, datetime)
        else target_day.isoformat()
    )
    chosen: dict[str, Any] | None = None
    for entry in schedule:
        valid_from = entry.get("valid_from")
        if isinstance(valid_from, str) and valid_from <= day_str:
            if chosen is None or valid_from >= chosen["valid_from"]:
                chosen = entry

    if chosen is None:
        return f_vt, f_nt, f_prod

    p_vt = float(chosen["price_vt"]) if chosen.get("price_vt") is not None else f_vt
    p_nt = float(chosen["price_nt"]) if chosen.get("price_nt") is not None else f_nt
    p_prod = (
        float(chosen["price_production"])
        if chosen.get("price_production") is not None
        else f_prod
    )
    return max(p_vt, 0.0), max(p_nt, 0.0), max(p_prod, 0.0)


def format_price_schedule_markdown(
    raw_schedule: Any,
    *,
    is_production: bool = False,
    is_single_tariff: bool = False,
    language: str = "cs",
) -> str:
    """Sestaví stručný Markdown přehled uloženého cenového kalendáře pro UI."""
    schedule = normalize_price_schedule(raw_schedule)
    if not schedule:
        return ""
    is_cs = str(language or "cs").lower().startswith("cs")
    header = "**Cenový kalendář:**" if is_cs else "**Price schedule:**"
    from_lbl = "od" if is_cs else "from"
    feedin_lbl = "dodávka" if is_cs else "feed-in"
    lines = [header]
    for entry in schedule:
        cur = entry.get("currency", "CZK")
        day = entry["valid_from"]
        if is_production:
            val = entry.get("price_production")
            if val is None:
                continue
            lines.append(f"- {from_lbl} **{day}**: {feedin_lbl} `{val:g} {cur}/kWh`")
        elif is_single_tariff:
            val = entry.get("price_vt")
            if val is None:
                continue
            lines.append(f"- {from_lbl} **{day}**: `{val:g} {cur}/kWh`")
        else:
            vt = entry.get("price_vt")
            nt = entry.get("price_nt")
            if vt is None and nt is None:
                continue
            vt_s = f"{vt:g}" if vt is not None else "-"
            nt_s = f"{nt:g}" if nt is not None else "-"
            lines.append(f"- {from_lbl} **{day}**: VT `{vt_s}`, NT `{nt_s} {cur}/kWh`")
    return "\n".join(lines) if len(lines) > 1 else ""
