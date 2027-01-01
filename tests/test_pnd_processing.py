"""Unit tests for custom_components/cez_distribuce/pnd_processing.py and const.py helpers."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

_CEZ_DIR = Path(__file__).resolve().parent.parent / "custom_components" / "cez_distribuce"
if str(_CEZ_DIR) not in sys.path:
    sys.path.insert(0, str(_CEZ_DIR))


def _load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _CEZ_DIR / filename)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


const = _load_module("const", "const.py")
pnd = _load_module("cez_test_pnd_processing", "pnd_processing.py")
PRAGUE = ZoneInfo("Europe/Prague")


class TestPndProcessing(unittest.TestCase):
    """Tests for PND timestamp/unit conversion, tail trimming, gap detection, and Recorder rows."""

    def test_assembly_codes_and_intervals(self) -> None:
        self.assertEqual(const.pnd_assembly_code_for("S"), const.PND_ASSEMBLY_15MIN)
        self.assertEqual(const.pnd_assembly_code_for("V"), const.PND_ASSEMBLY_HOURLY_PRODUCTION)
        self.assertEqual(const.pnd_assembly_code_for("M"), const.PND_ASSEMBLY_HOURLY_PRODUCTION)
        self.assertEqual(const.pnd_assembly_code_for("B"), const.PND_ASSEMBLY_HOURLY_PRODUCTION)
        self.assertEqual(const.pnd_max_interval_days_for("03"), const.MAX_PND_15MIN_INTERVAL_DAYS)
        self.assertEqual(const.pnd_max_interval_days_for("05"), const.MAX_PND_INTERVAL_DAYS)
        self.assertEqual(const.pnd_max_interval_days_for("06"), const.MAX_PND_INTERVAL_DAYS)

    def test_infer_interval_minutes(self) -> None:
        raw_15 = [
            {"time": "2026-04-01T10:15:00.000Z", "value": 1.0},
            {"time": "2026-04-01T10:30:00.000Z", "value": 1.2},
            {"time": "2026-04-01T10:45:00.000Z", "value": 0.8},
        ]
        self.assertEqual(pnd.infer_interval_minutes(raw_15, fallback=60), 15)
        self.assertEqual(pnd.infer_interval_minutes(raw_15[:1], fallback=60), 60)

    def test_process_pnd_points_15min_kw_to_kwh_and_tail_trim(self) -> None:
        start = datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc)
        now = datetime(2026, 4, 1, 13, 0, tzinfo=timezone.utc)
        # "time" in ČEZ pnd/data is END of interval!
        # Hour 10:00..11:00 has four 15-min points of 2.0 kW -> 4 * (2.0 * 0.25) = 2.0 kWh
        # Hour 11:00..12:00 has four trailing 0.0 kW points -> trimmed as incomplete tail
        raw = [
            {"time": "2026-04-01T10:15:00.000Z", "value": 2.0},
            {"time": "2026-04-01T10:30:00.000Z", "value": 2.0},
            {"time": "2026-04-01T10:45:00.000Z", "value": 2.0},
            {"time": "2026-04-01T11:00:00.000Z", "value": 2.0},
            {"time": "2026-04-01T11:15:00.000Z", "value": 0.0},
            {"time": "2026-04-01T11:30:00.000Z", "value": 0.0},
            {"time": "2026-04-01T11:45:00.000Z", "value": 0.0},
            {"time": "2026-04-01T12:00:00.000Z", "value": 0.0},
        ]
        complete, hourly, trimmed = pnd.process_pnd_points(raw, "kW", 15, start, now)
        self.assertEqual(trimmed, 4)
        self.assertEqual(len(complete), 4)
        self.assertEqual(list(hourly.keys()), [start])
        self.assertAlmostEqual(hourly[start], 2.0, places=6)

    def test_build_statistic_rows_merges_and_shifts_subsequent(self) -> None:
        h0 = datetime(2026, 4, 1, 0, 0, tzinfo=timezone.utc)
        h1 = datetime(2026, 4, 1, 1, 0, tzinfo=timezone.utc)
        h2 = datetime(2026, 4, 1, 2, 0, tzinfo=timezone.utc)

        # Updating h1 from 1.0 -> 2.5 with baseline_sum=10.0 and subsequent h2 (state=3.0)
        rows, final_sum = pnd.build_statistic_rows(
            hourly_deltas={h1: 2.5},
            existing_in_window=[(h1, 1.0, 11.0)],
            baseline_sum=10.0,
            subsequent_rows=[(h2, 3.0, 14.0)],
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["start"], h1)
        self.assertAlmostEqual(rows[0]["state"], 2.5, places=4)
        self.assertAlmostEqual(rows[0]["sum"], 12.5, places=4)
        self.assertEqual(rows[1]["start"], h2)
        self.assertAlmostEqual(rows[1]["state"], 3.0, places=4)
        self.assertAlmostEqual(rows[1]["sum"], 15.5, places=4)
        self.assertAlmostEqual(final_sum, 15.5, places=4)
        self.assertNotIn(h0, [r["start"] for r in rows])

    def test_rows_differ_from_existing(self) -> None:
        h1 = datetime(2026, 4, 1, 1, 0, tzinfo=timezone.utc)
        h2 = datetime(2026, 4, 1, 2, 0, tzinfo=timezone.utc)
        rows = [
            {"start": h1, "state": 1.25, "sum": 11.25},
            {"start": h2, "state": 0.75, "sum": 12.0},
        ]
        existing_same = [(h1, 1.25, 11.25), (h2, 0.75, 12.0)]
        existing_diff_state = [(h1, 1.25, 11.25), (h2, 0.80, 12.0)]
        existing_diff_sum = [(h1, 1.25, 11.25), (h2, 0.75, 12.05)]
        existing_subset = [(h1, 1.25, 11.25)]

        self.assertFalse(pnd.rows_differ_from_existing(rows, existing_same))
        self.assertTrue(pnd.rows_differ_from_existing(rows, existing_diff_state))
        self.assertTrue(pnd.rows_differ_from_existing(rows, existing_diff_sum))
        self.assertTrue(pnd.rows_differ_from_existing(rows, existing_subset))
        self.assertFalse(pnd.rows_differ_from_existing([], []))

    def test_find_statistic_gaps(self) -> None:
        base = datetime(2026, 4, 1, 0, 0, tzinfo=timezone.utc)
        # Missing hour 2, and zero-run of 3 hours at 4,5,6
        hours = [
            (base + timedelta(hours=0), 1.0),
            (base + timedelta(hours=1), 1.0),
            (base + timedelta(hours=3), 1.0),
            (base + timedelta(hours=4), 0.0),
            (base + timedelta(hours=5), 0.0),
            (base + timedelta(hours=6), 0.0),
        ]
        gap_start, missing, zero_hours = pnd.find_statistic_gaps(hours, 3)
        self.assertEqual(gap_start, base + timedelta(hours=2))
        self.assertEqual(missing, 1)
        self.assertEqual(zero_hours, 3)

        # Production mode (zero_run_hours=None) ignores zeros
        _, missing_p, zero_p = pnd.find_statistic_gaps(hours, None)
        self.assertEqual(missing_p, 1)
        self.assertEqual(zero_p, 0)

    def test_reading_baseline(self) -> None:
        # Reading with time 00:00:00 means end of that day -> 2026-04-02 00:00 CEST == 2026-04-01 22:00 UTC
        reading = {
            "datumOdectu": "2026-04-01T00:00:00",
            "casOdectu": "00:00:00",
            "stavVt": "1234.5",
            "stavNt": "567.25",
        }
        baseline = pnd.reading_baseline(reading, PRAGUE)
        self.assertIsNotNone(baseline)
        assert baseline is not None
        base_time, total = baseline
        self.assertEqual(base_time, datetime(2026, 4, 1, 22, 0, tzinfo=timezone.utc))
        self.assertAlmostEqual(total, 1801.75, places=4)

        # Reading with explicit technician time 14:30 -> 2026-04-01 14:00 CEST == 2026-04-01 12:00 UTC
        reading_timed = {
            "datumOdectu": "2026-04-01T00:00:00",
            "casOdectu": "14:30:00",
            "stavVt": "100",
            "stavNt": "50",
        }
        baseline_timed = pnd.reading_baseline(reading_timed, PRAGUE)
        assert baseline_timed is not None
        self.assertEqual(baseline_timed[0], datetime(2026, 4, 1, 12, 0, tzinfo=timezone.utc))
        self.assertAlmostEqual(baseline_timed[1], 150.0, places=4)

    def test_parse_pnd_portal_number(self) -> None:
        self.assertEqual(pnd.parse_pnd_portal_number("6 419,457"), 6419.457)
        self.assertEqual(pnd.parse_pnd_portal_number("1\u00a0234,5"), 1234.5)
        self.assertEqual(pnd.parse_pnd_portal_number("2\u202f345,75"), 2345.75)
        self.assertEqual(pnd.parse_pnd_portal_number("0,602"), 0.602)
        self.assertIsNone(pnd.parse_pnd_portal_number("   "))
        self.assertIsNone(pnd.parse_pnd_portal_number(None))
        self.assertIsNone(pnd.parse_pnd_portal_number("není číslo"))
        self.assertIsNone(pnd.parse_pnd_portal_number("NaN"))
        self.assertIsNone(pnd.parse_pnd_portal_number("inf"))

    def test_parse_pnd_portal_timestamps_and_dst(self) -> None:
        end_of_day = pnd.parse_pnd_portal_timestamp("28.10.2026 24:00", PRAGUE)
        self.assertEqual(end_of_day, datetime(2026, 10, 28, 23, 0, tzinfo=timezone.utc))

        spring = pnd.parse_pnd_portal_timestamp("29.03.2026 03:00", PRAGUE)
        self.assertEqual(spring.astimezone(PRAGUE).utcoffset(), timedelta(hours=2))

        autumn = pnd.parse_pnd_portal_timestamp("25.10.2026 24:00", PRAGUE)
        self.assertEqual(autumn.astimezone(PRAGUE).utcoffset(), timedelta(hours=1))

        with self.assertRaises(ValueError):
            pnd.parse_pnd_portal_naive("28.10.2026 24:15")

        # Opakovaná podzimní hodina 02:00..02:45 -> 8 odlišných UTC razítek
        autumn_response = {
            "hasData": True,
            "columns": [
                {"id": "1000", "name": "Čas"},
                {"id": "2001", "name": "+A [kW]"},
            ],
            "values": [
                {"1000": {"v": "25.10.2026 02:00"}, "2001": {"v": "1,000", "s": 32}},
                {"1000": {"v": "25.10.2026 02:15"}, "2001": {"v": "1,100", "s": 32}},
                {"1000": {"v": "25.10.2026 02:30"}, "2001": {"v": "1,200", "s": 32}},
                {"1000": {"v": "25.10.2026 02:45"}, "2001": {"v": "1,300", "s": 32}},
                {"1000": {"v": "25.10.2026 02:00"}, "2001": {"v": "1,400", "s": 32}},
                {"1000": {"v": "25.10.2026 02:15"}, "2001": {"v": "1,500", "s": 32}},
                {"1000": {"v": "25.10.2026 02:30"}, "2001": {"v": "1,600", "s": 32}},
                {"1000": {"v": "25.10.2026 02:45"}, "2001": {"v": "1,700", "s": 32}},
            ],
        }
        entries = pnd.portal_profile_to_mepas_entries(autumn_response, PRAGUE)
        times = [e["time"] for e in entries]
        self.assertEqual(len(times), 8)
        self.assertEqual(len(set(times)), 8)
        self.assertEqual(times[0], "2026-10-25T00:00:00.000Z")
        self.assertEqual(times[4], "2026-10-25T01:00:00.000Z")

        # Dva po sobě jdoucí podzimní přechody musí správně resetovat fold
        multi_year = {
            "hasData": True,
            "columns": [
                {"id": "1000", "name": "Čas"},
                {"id": "2001", "name": "+A [kW]"},
            ],
            "values": [
                {"1000": {"v": "26.10.2025 02:45"}, "2001": {"v": "1,000", "s": 32}},
                {"1000": {"v": "26.10.2025 02:00"}, "2001": {"v": "1,100", "s": 32}},
                {"1000": {"v": "26.10.2025 03:00"}, "2001": {"v": "1,200", "s": 32}},
                {"1000": {"v": "27.10.2025 02:45"}, "2001": {"v": "1,300", "s": 32}},
                {"1000": {"v": "25.10.2026 02:45"}, "2001": {"v": "2,000", "s": 32}},
                {"1000": {"v": "25.10.2026 02:00"}, "2001": {"v": "2,100", "s": 32}},
                {"1000": {"v": "25.10.2026 02:15"}, "2001": {"v": "2,200", "s": 32}},
            ],
        }
        multi_entries = pnd.portal_profile_to_mepas_entries(multi_year, PRAGUE)
        multi_times = [e["time"] for e in multi_entries]
        self.assertEqual(len(multi_times), len(set(multi_times)))
        self.assertIn("2025-10-26T00:45:00.000Z", multi_times)
        self.assertIn("2025-10-26T01:00:00.000Z", multi_times)
        self.assertIn("2026-10-25T00:45:00.000Z", multi_times)
        self.assertIn("2026-10-25T01:00:00.000Z", multi_times)

    def test_portal_profile_consumption_production_and_missing_dst(self) -> None:
        response = {
            "hasData": True,
            "columns": [
                {"id": "1000", "name": "Čas"},
                {"id": "2001", "name": "+A [kW]"},
                {"id": "2002", "name": "-A [kW]"},
            ],
            "values": [
                {"1000": {"v": "25.10.2026 02:15"}, "2001": {"v": "2,000", "s": 32}, "2002": {"v": "0,400", "s": 32}},
                {"1000": {"v": "25.10.2026 02:30"}, "2001": {"v": "2,000", "s": 32}, "2002": {"v": "0,400", "s": 32}},
                {"1000": {"v": "25.10.2026 02:45"}, "2001": {"v": "2,000", "s": 32}, "2002": {"v": "0,400", "s": 32}},
                {"1000": {"v": "25.10.2026 02:00"}, "2001": {"v": "2,000", "s": 32}, "2002": {"v": "0,400", "s": 32}},
                # Chybějící interval (status 64) uprostřed podzimního přechodu
                {"1000": {"v": "25.10.2026 02:15"}, "2001": {"v": "", "s": 64}, "2002": {"v": "", "s": 64}},
                {"1000": {"v": "25.10.2026 02:30"}, "2001": {"v": "4,000", "s": 32}, "2002": {"v": "0,800", "s": 32}},
            ],
        }
        cons_entries = pnd.portal_profile_to_mepas_entries(response, PRAGUE, production=False)
        prod_entries = pnd.portal_profile_to_mepas_entries(response, PRAGUE, production=True)
        self.assertEqual(len(cons_entries), 5)
        self.assertEqual(cons_entries[-1]["time"], "2026-10-25T01:30:00.000Z")
        self.assertAlmostEqual(cons_entries[-1]["value"], 4.0)
        self.assertEqual(len(prod_entries), 5)
        self.assertAlmostEqual(prod_entries[-1]["value"], 0.8)

        # Plný průchod přes process_pnd_points (kW -> kWh)
        fetch_start = datetime(2026, 10, 24, 22, 0, tzinfo=timezone.utc)
        now = datetime(2026, 10, 26, 0, 0, tzinfo=timezone.utc)
        complete, hourly, trimmed = pnd.process_pnd_points(cons_entries, "kW", 15, fetch_start, now)
        self.assertEqual(trimmed, 0)
        self.assertEqual(len(complete), 4)
        self.assertEqual(len(hourly), 1)
        h_start = datetime(2026, 10, 25, 0, 0, tzinfo=timezone.utc)
        self.assertAlmostEqual(hourly[h_start], 2.0, places=4)

    def test_resolve_pnd_portal_identifiers(self) -> None:
        ean = "859182400123456789"
        other_ean = "859182400999999999"

        # 1. Jednoznačná shoda EAN v definition
        defn_unique = {
            "deviceSets": [{"value": 10, "label": "Sada 1"}],
            "electrometers": [
                {"value": "ELM-A", "label": f"Měřidlo {other_ean}"},
                {"value": "ELM-B", "label": f"Měřidlo {ean}"},
            ],
        }
        self.assertEqual(pnd.resolve_pnd_portal_identifiers(ean, defn_unique), (10, "ELM-B"))

        # 2. Nejednoznačné dva elektroměry se stejným EAN bez dashboardu -> None
        defn_dup = {
            "deviceSets": [{"value": 10, "label": "Sada 1"}],
            "electrometers": [
                {"value": "ELM-OLD", "label": f"Starý {ean}"},
                {"value": "ELM-NEW", "label": f"Nový {ean}"},
            ],
        }
        self.assertIsNone(pnd.resolve_pnd_portal_identifiers(ean, defn_dup))

        # 3. Rozlišení duplicit přes dashboard_data
        dash_disambig = [
            {"idDeviceSet": 42, "electrometerId": "ELM-NEW", "ean": ean},
        ]
        self.assertEqual(
            pnd.resolve_pnd_portal_identifiers(ean, defn_dup, dash_disambig),
            (42, "ELM-NEW"),
        )

        # 4. Jediný elektroměr bez EAN v popisku -> povolený fallback
        defn_single_no_ean = {
            "deviceSets": [{"value": 7, "label": "Default"}],
            "electrometers": [{"value": "ELM-ONLY", "label": "Hlavní elektroměr"}],
        }
        self.assertEqual(pnd.resolve_pnd_portal_identifiers(ean, defn_single_no_ean), (7, "ELM-ONLY"))

        # 5. Jediný elektroměr s JINÝM 18místným EAN v popisku -> odmítnuto
        defn_single_wrong_ean = {
            "deviceSets": [{"value": 7, "label": "Default"}],
            "electrometers": [{"value": "ELM-OTHER", "label": f"Měřidlo {other_ean}"}],
        }
        self.assertIsNone(pnd.resolve_pnd_portal_identifiers(ean, defn_single_wrong_ean))

        # 6. Výběr idDeviceSet podle EAN z více sad
        defn_multi_sets = {
            "deviceSets": [
                {"value": 1, "label": f"Sada {other_ean}"},
                {"value": 2, "label": f"Sada {ean}"},
            ],
            "electrometers": [{"value": "ELM-B", "label": f"Měřidlo {ean}"}],
        }
        self.assertEqual(pnd.resolve_pnd_portal_identifiers(ean, defn_multi_sets), (2, "ELM-B"))

    def test_fetch_pnd_chunked_stop_on_forbidden_and_preserve_trailing_zeros(self) -> None:
        import asyncio

        class _Err(Exception):
            def __init__(self, status_code: int) -> None:
                super().__init__(f"HTTP {status_code}")
                self.status_code = status_code

        class _FailClient:
            def __init__(self, status_code: int) -> None:
                self.status_code = status_code
                self.calls = 0

            async def get_pnd_data(self, **_kwargs):
                self.calls += 1
                raise _Err(self.status_code)

        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        end = datetime(2026, 10, 1, tzinfo=timezone.utc)  # > 3x 90d oken

        c_403 = _FailClient(403)
        res_403, _ = asyncio.run(
            pnd.fetch_pnd_chunked(
                c_403, "p", "e", start, end, "03", 90, stop_on_forbidden=True
            )
        )
        self.assertEqual(res_403, [])
        self.assertEqual(c_403.calls, 1)

        c_400 = _FailClient(400)
        res_400, _ = asyncio.run(
            pnd.fetch_pnd_chunked(
                c_400, "p", "e", start, end, "03", 90, stop_on_forbidden=True
            )
        )
        self.assertEqual(res_400, [])
        self.assertEqual(c_400.calls, 4)

        # trim_trailing_zeros=False zachová nulovou spotřebu v historickém okně
        h0 = datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc)
        now = datetime(2026, 4, 1, 12, 0, tzinfo=timezone.utc)
        raw = [
            {"time": "2026-04-01T10:15:00.000Z", "value": 2.0},
            {"time": "2026-04-01T10:30:00.000Z", "value": 2.0},
            {"time": "2026-04-01T10:45:00.000Z", "value": 2.0},
            {"time": "2026-04-01T11:00:00.000Z", "value": 2.0},
            {"time": "2026-04-01T11:15:00.000Z", "value": 0.0},
            {"time": "2026-04-01T11:30:00.000Z", "value": 0.0},
            {"time": "2026-04-01T11:45:00.000Z", "value": 0.0},
            {"time": "2026-04-01T12:00:00.000Z", "value": 0.0},
        ]
        _, hourly, trimmed = pnd.process_pnd_points(
            raw, "kW", 15, h0, now, trim_trailing_zeros=False
        )
        self.assertEqual(trimmed, 0)
        self.assertEqual(len(hourly), 2)
        self.assertAlmostEqual(hourly[h0 + timedelta(hours=1)], 0.0)

    def test_fetch_pnd_chunked_raises_on_fatal_and_invalid_credentials(self) -> None:
        import asyncio

        class _FatalErr(Exception):
            pass

        class _InvalidCredsErr(Exception):
            is_invalid_credentials = True

        class _FailClient:
            def __init__(self, exc: BaseException) -> None:
                self._exc = exc
                self.calls = 0

            async def get_pnd_data(self, **_kwargs):
                self.calls += 1
                raise self._exc

        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        end = datetime(2026, 10, 1, tzinfo=timezone.utc)

        c_fatal = _FailClient(_FatalErr("stop now"))
        with self.assertRaises(_FatalErr):
            asyncio.run(
                pnd.fetch_pnd_chunked(
                    c_fatal,
                    "p",
                    "e",
                    start,
                    end,
                    "03",
                    90,
                    fatal_exceptions=(_FatalErr,),
                )
            )
        self.assertEqual(c_fatal.calls, 1)

        c_creds = _FailClient(_InvalidCredsErr("bad pw"))
        with self.assertRaises(_InvalidCredsErr):
            asyncio.run(
                pnd.fetch_pnd_chunked(c_creds, "p", "e", start, end, "03", 90)
            )
        self.assertEqual(c_creds.calls, 1)

    def test_parse_pnd_entries_skips_non_finite_values(self) -> None:
        fetch_start = datetime(2026, 4, 1, 0, 0, tzinfo=timezone.utc)
        raw = [
            {"time": "2026-04-01T01:00:00.000Z", "value": "NaN"},
            {"time": "2026-04-01T02:00:00.000Z", "value": float("inf")},
            {"time": "2026-04-01T03:00:00.000Z", "value": float("-inf")},
            {"time": "2026-04-01T04:00:00.000Z", "value": 1.25},
        ]
        parsed = pnd.parse_pnd_entries(raw, "kWh", 60, fetch_start)
        self.assertEqual(
            parsed,
            [(datetime(2026, 4, 1, 3, 0, tzinfo=timezone.utc), 1.25)],
        )

    def test_infer_and_process_pnd_points_single_pass_and_summary(self) -> None:
        start = datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc)
        now = datetime(2026, 4, 1, 13, 0, tzinfo=timezone.utc)
        raw = [
            {"time": "2026-04-01T10:15:00.000Z", "value": 2.0, "status": "OK"},
            {"time": "2026-04-01T10:30:00.000Z", "value": 2.0, "status": "OK"},
            {"time": "2026-04-01T10:45:00.000Z", "value": 2.0, "status": "OK"},
            {"time": "2026-04-01T11:00:00.000Z", "value": 2.0, "status": "OK"},
            {"time": "2026-04-01T11:15:00.000Z", "value": "NaN"},
            {"time": "2026-04-01T11:30:00.000Z", "value": 0.0},
            {"time": "2026-04-01T11:45:00.000Z", "value": 0.0},
            {"time": "2026-04-01T12:00:00.000Z", "value": 0.0},
        ]
        # Verify timestamps are parsed at most once per entry in infer_and_process_pnd_points
        parse_calls = 0
        orig_parse = pnd._parse_pnd_utc_timestamp

        def _counting_parse(val):
            nonlocal parse_calls
            parse_calls += 1
            return orig_parse(val)

        pnd._parse_pnd_utc_timestamp = _counting_parse
        try:
            interval, complete, hourly, trimmed = pnd.infer_and_process_pnd_points(
                raw, "kW", 60, start, now
            )
        finally:
            pnd._parse_pnd_utc_timestamp = orig_parse

        self.assertEqual(parse_calls, len(raw))
        self.assertEqual(interval, 15)
        expected_interval = pnd.infer_interval_minutes(raw, fallback=60)
        exp_complete, exp_hourly, exp_trimmed = pnd.process_pnd_points(
            raw, "kW", expected_interval, start, now
        )
        self.assertEqual(interval, expected_interval)
        self.assertEqual(complete, exp_complete)
        self.assertEqual(hourly, exp_hourly)
        self.assertEqual(trimmed, exp_trimmed)

        # Verify parse_pnd_portal_timestamp_after parses naive datetime only once
        naive_calls = 0
        orig_naive = pnd.parse_pnd_portal_naive

        def _counting_naive(val):
            nonlocal naive_calls
            naive_calls += 1
            return orig_naive(val)

        pnd.parse_pnd_portal_naive = _counting_naive
        try:
            ts = pnd.parse_pnd_portal_timestamp_after(
                "25.10.2026 02:30", PRAGUE, None
            )
        finally:
            pnd.parse_pnd_portal_naive = orig_naive
        self.assertEqual(naive_calls, 1)
        self.assertEqual(ts, datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc))

        # Verify summarize_pnd_points fields
        summary = pnd.summarize_pnd_points(raw)
        self.assertEqual(summary["points"], len(raw))
        self.assertEqual(summary["first_time"], "2026-04-01T10:15:00.000Z")
        self.assertEqual(summary["last_time"], "2026-04-01T12:00:00.000Z")
        self.assertEqual(summary["last_nonzero_time"], "2026-04-01T11:15:00.000Z")
        self.assertEqual(summary["extra_fields"], {"status": 4})
        self.assertEqual(summary["status_values"], {"status=OK": 4})


if __name__ == "__main__":
    unittest.main()
