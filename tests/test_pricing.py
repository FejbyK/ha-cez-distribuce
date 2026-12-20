"""Unit tests for custom_components/cez_distribuce/pricing.py and dated cost calculations."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

_CEZ_DIR = Path(__file__).resolve().parent.parent / "custom_components" / "cez_distribuce"


def _load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _CEZ_DIR / filename)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


pricing = _load_module("cez_test_pricing", "pricing.py")
hdo_split = _load_module("cez_test_hdo_split_pricing", "hdo_split.py")
PRAGUE = ZoneInfo("Europe/Prague")


class TestPricing(unittest.TestCase):
    """Tests for price schedule normalization, merging, currency checks, and resolution."""

    def test_merge_and_resolve_prices_across_dates(self) -> None:
        sched = pricing.merge_price_period(
            [],
            valid_from="2026-01-01",
            currency="czk",
            price_vt=5.0,
            price_nt=2.5,
        )
        sched = pricing.merge_price_period(
            sched,
            valid_from="2026-07-01",
            currency="CZK",
            price_vt=4.2,
            price_nt=2.1,
        )
        self.assertEqual([p["valid_from"] for p in sched], ["2026-01-01", "2026-07-01"])
        self.assertEqual(
            pricing.resolve_prices_for_date(sched, date(2026, 6, 30)),
            (5.0, 2.5, 0.0),
        )
        self.assertEqual(
            pricing.resolve_prices_for_date(sched, date(2026, 7, 1)),
            (4.2, 2.1, 0.0),
        )
        # Fallback before earliest configured period
        self.assertEqual(
            pricing.resolve_prices_for_date(
                sched, date(2025, 12, 31), fallback_vt=6.0, fallback_nt=3.0
            ),
            (6.0, 3.0, 0.0),
        )

    def test_currency_mismatch_and_reset(self) -> None:
        sched = pricing.merge_price_period(
            [],
            valid_from="2026-01-01",
            currency="CZK",
            price_vt=5.0,
            price_nt=2.5,
        )
        self.assertIsNone(pricing.schedule_currency_mismatch(sched, "CZK"))
        self.assertEqual(pricing.schedule_currency_mismatch(sched, "EUR"), "CZK")
        with self.assertRaises(pricing.PriceCurrencyMismatchError):
            pricing.merge_price_period(
                sched, valid_from="2026-02-01", currency="EUR", price_vt=0.2, price_nt=0.1
            )
        reset = pricing.merge_price_period(
            sched,
            valid_from="2026-02-01",
            currency="EUR",
            price_vt=0.2,
            price_nt=0.1,
            allow_currency_reset=True,
        )
        self.assertEqual(len(reset), 1)
        self.assertEqual(reset[0]["currency"], "EUR")

    def test_update_schedule_seeds_baseline_on_first_dated_change(self) -> None:
        sched = pricing.update_price_schedule_from_options(
            [],
            currency="CZK",
            valid_from="2027-01-01",
            is_production=False,
            new_vt=4.0,
            new_nt=2.0,
            prev_vt=5.0,
            prev_nt=2.5,
        )
        self.assertEqual(len(sched), 2)
        self.assertEqual(sched[0]["valid_from"], pricing.BASELINE_VALID_FROM)
        self.assertEqual(sched[0]["price_vt"], 5.0)
        self.assertEqual(sched[1]["valid_from"], "2027-01-01")
        self.assertEqual(sched[1]["price_vt"], 4.0)

        # Updating without valid_from edits the latest period in place
        updated = pricing.update_price_schedule_from_options(
            sched,
            currency="CZK",
            valid_from="",
            is_production=False,
            new_vt=4.1,
            new_nt=2.1,
            prev_vt=4.0,
            prev_nt=2.0,
        )
        self.assertEqual(len(updated), 2)
        self.assertEqual(updated[1]["price_vt"], 4.1)

    def test_invalid_date_and_price_rejected(self) -> None:
        with self.assertRaises(pricing.PriceScheduleError):
            pricing.parse_iso_date("31.02.2026")
        with self.assertRaises(pricing.PriceScheduleError):
            pricing.validate_price(-1.0)
        with self.assertRaises(pricing.PriceScheduleError):
            pricing.validate_price(float("inf"))

    def test_calculate_hourly_costs_and_production_compensation_with_schedule(self) -> None:
        h_dec = datetime(2026, 12, 31, 21, 0, tzinfo=timezone.utc)  # 22:00 Prague (Dec 31)
        h_jan = datetime(2026, 12, 31, 23, 0, tzinfo=timezone.utc)  # 00:00 Prague (Jan 1)
        schedule = [
            {
                "valid_from": "2026-01-01",
                "currency": "CZK",
                "price_vt": 6.0,
                "price_nt": 3.0,
                "price_production": 1.5,
            },
            {
                "valid_from": "2027-01-01",
                "currency": "CZK",
                "price_vt": 4.0,
                "price_nt": 2.0,
                "price_production": 2.0,
            },
        ]
        c_vt, c_nt, c_tot = hdo_split.calculate_hourly_costs(
            {h_dec: 2.0, h_jan: 2.0},
            {h_dec: 1.0, h_jan: 1.0},
            price_vt=9.9,
            price_nt=9.9,
            price_schedule=schedule,
            to_local=lambda dt: dt.astimezone(PRAGUE),
        )
        self.assertAlmostEqual(c_vt[h_dec], 12.0, places=4)
        self.assertAlmostEqual(c_nt[h_dec], 3.0, places=4)
        self.assertAlmostEqual(c_tot[h_dec], 15.0, places=4)
        self.assertAlmostEqual(c_vt[h_jan], 8.0, places=4)
        self.assertAlmostEqual(c_nt[h_jan], 2.0, places=4)
        self.assertAlmostEqual(c_tot[h_jan], 10.0, places=4)

        comp = hdo_split.calculate_hourly_production_compensation(
            {h_dec: 4.0, h_jan: 4.0},
            price_production=0.5,
            price_schedule=schedule,
            to_local=lambda dt: dt.astimezone(PRAGUE),
        )
        self.assertAlmostEqual(comp[h_dec], 6.0, places=4)
        self.assertAlmostEqual(comp[h_jan], 8.0, places=4)

    def test_format_price_schedule_markdown(self) -> None:
        sched = [
            {"valid_from": "2026-01-01", "currency": "CZK", "price_vt": 5.0, "price_nt": 2.5},
        ]
        md_cs = pricing.format_price_schedule_markdown(sched, language="cs")
        self.assertIn("Cenový kalendář", md_cs)
        self.assertIn("2026-01-01", md_cs)
        self.assertIn("VT `5`", md_cs)
        md_single = pricing.format_price_schedule_markdown(
            sched, is_single_tariff=True, language="en"
        )
        self.assertIn("Price schedule", md_single)
        self.assertNotIn("NT", md_single)


if __name__ == "__main__":
    unittest.main()
