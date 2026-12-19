"""Regression tests for the defects found in the audit of PR #13 (one test class per defect)."""
import ast
import os
import unittest
from datetime import datetime, timezone

from tests._helpers import TempDB
from weatheredge import live_runner, solar_capture as sc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FETCHED = "2026-12-19T10:00:00Z"
COMBINED = "models=gfs_seamless%2Cecmwf_ifs025"


def _hours(n=6, base=20.0):
    return [{"valid_time": "2026-12-19T%02d:00:00Z" % (11 + h), "temp_c": base + h, "shortwave_radiation_wm2": 100.0 * h,
             "cloud_cover_pct": 10.0, "wind_speed_10m_kmh": 5.0, "wind_direction_10m_deg": 90.0} for h in range(n)]


def _response(models, n=6):
    """Open-Meteo shaped payload. One model => bare names; several => <var>_<model> names."""
    times = ["2026-12-19T%02d:00" % (11 + h) for h in range(n)]
    hourly = {"time": times}
    for m_i, m in enumerate(models):
        for var in sc.HOURLY_FIELDS:
            key = var if len(models) == 1 else "%s_%s" % (var, m)
            hourly[key] = [10.0 * (m_i + 1) + h for h in range(n)]
    return {"hourly": hourly}


class SchemaPresentWithoutCollectorTest(unittest.TestCase):
    def test_table_exists_in_fresh_database(self):
        """PR #13 created the table only inside the collector, so a fresh DB read crashed."""
        with TempDB() as db:
            con = db.get_connection(readonly=True)
            cols = [r[1] for r in con.execute("PRAGMA table_info(solar_forecast_multi)")]
            con.close()
        self.assertIn("shortwave_radiation_wm2", cols)


class SingleFetchMirrorTest(unittest.TestCase):
    def test_temperature_is_mirrored_without_altering_existing_rows(self):
        with TempDB() as db:
            con = db.get_connection()
            con.execute("""INSERT INTO forecast_history_multi (station_id, fetched_at, valid_time, lead_hours, model, temp_c, source, raw_payload)
                           VALUES ('FACT', ?, '2026-12-19T11:00:00Z', 1, 'gfs_seamless', 99.0, 'live_openmeteo', NULL)""", (FETCHED,))
            sc.store(con, "FACT", "gfs_seamless", _hours(), FETCHED)
            con.commit()
            rows = {r["valid_time"]: r["temp_c"] for r in con.execute(
                "SELECT valid_time, temp_c FROM forecast_history_multi WHERE station_id='FACT' AND model='gfs_seamless'")}
            con.close()
        self.assertEqual(rows["2026-12-19T11:00:00Z"], 99.0)       # earlier vintage never rewritten
        self.assertEqual(rows["2026-12-19T12:00:00Z"], 21.0)       # new ones mirrored
        self.assertEqual(len(rows), 6)


class MultiModelParseTest(unittest.TestCase):
    def test_suffixed_names_are_split_per_model(self):
        got = sc.parse_models(_response(["gfs_seamless", "ecmwf_ifs025"]), ("gfs_seamless", "ecmwf_ifs025"))
        self.assertEqual(got["gfs_seamless"][0]["temp_c"], 10.0)
        self.assertEqual(got["ecmwf_ifs025"][0]["temp_c"], 20.0)

    def test_single_model_bare_names(self):
        got = sc.parse_models(_response(["gfs_seamless"]), ("gfs_seamless",))
        self.assertEqual(len(got["gfs_seamless"]), 6)

    def test_model_without_data_is_omitted(self):
        got = sc.parse_models(_response(["gfs_seamless", "ecmwf_ifs025"]), ("gfs_seamless", "ecmwf_ifs025", "missing_model"))
        self.assertNotIn("missing_model", got)

    def test_url_lists_every_model(self):
        self.assertIn("models=gfs_seamless%2Cecmwf_ifs025", sc.build_url(-33.9, 18.6, ("gfs_seamless", "ecmwf_ifs025")))


class FaultToleranceTest(unittest.TestCase):
    AIRPORTS = [{"icao": "FACT", "lat": -33.9, "lon": 18.6}, {"icao": "EGLC", "lat": 51.5, "lon": 0.05}]

    def _run(self, fetch):
        with TempDB() as db:
            total = sc.run(models=("gfs_seamless", "ecmwf_ifs025"), airports=self.AIRPORTS, fetch=fetch)
            con = db.get_connection(readonly=True)
            stored = {(r["station_id"], r["model"]) for r in con.execute("SELECT DISTINCT station_id, model FROM solar_forecast_multi")}
            log = [dict(r) for r in con.execute("SELECT * FROM collection_log")]
            con.close()
        return total, stored, log

    def test_one_airport_failing_does_not_stop_the_others(self):
        def fetch(url):
            if "latitude=51.5" in url:
                raise OSError("network down")
            return _response(["gfs_seamless", "ecmwf_ifs025"] if COMBINED in url else ["gfs_seamless"])
        # Freeze time so every returned hour lies in the future.
        orig = sc.utc_now_iso
        sc.utc_now_iso = lambda: FETCHED
        try:
            total, stored, log = self._run(fetch)
        finally:
            sc.utc_now_iso = orig
        self.assertGreater(total, 0)
        self.assertEqual({s for s, _ in stored}, {"FACT"})
        self.assertTrue(any(not r["success"] for r in log))

    def test_one_bad_model_name_does_not_lose_the_good_model(self):
        def fetch(url):
            if COMBINED in url:
                raise OSError("HTTP 400: unknown model")      # the combined request is rejected
            if "ecmwf_ifs025" in url:
                raise OSError("HTTP 400: unknown model")
            return _response(["gfs_seamless"])
        orig = sc.utc_now_iso
        sc.utc_now_iso = lambda: FETCHED
        try:
            _, stored, log = self._run(fetch)
        finally:
            sc.utc_now_iso = orig
        self.assertIn(("FACT", "gfs_seamless"), stored)
        self.assertNotIn(("FACT", "ecmwf_ifs025"), stored)
        self.assertTrue(any("partial" in (r["error_msg"] or "") for r in log))


class SolarScheduleTest(unittest.TestCase):
    def test_aligned_to_fixed_utc_slots(self):
        t = datetime(2026, 12, 19, 7, 59, tzinfo=timezone.utc).timestamp()
        due, slot = live_runner.solar_capture_due(t, None, 1, 0.0, 0.0)
        self.assertTrue(due)
        due2, slot2 = live_runner.solar_capture_due(t + 60, slot, 1, 0.0, 60.0)
        self.assertFalse(due2)
        due3, slot3 = live_runner.solar_capture_due(t + 120, slot, 1, 0.0, 120.0)
        self.assertEqual(slot3, slot)                       # still the 06:00-12:00 slot
        # crossing 12:00 UTC starts a new slot regardless of when the process started
        t12 = datetime(2026, 12, 19, 12, 0, 1, tzinfo=timezone.utc).timestamp()
        self.assertTrue(live_runner.solar_capture_due(t12, slot, 1, 0.0, 0.0)[0])

    def test_empty_capture_is_retried_after_thirty_minutes_only(self):
        t = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc).timestamp()
        slot = int(t // live_runner.SOLAR_SLOT_SECONDS)
        self.assertFalse(live_runner.solar_capture_due(t, slot, 0, 100.0, 100.0 + 600)[0])
        self.assertTrue(live_runner.solar_capture_due(t, slot, 0, 100.0, 100.0 + 1801)[0])


class GoLiveBannerTest(unittest.TestCase):
    def test_no_literal_backslash_in_shutdown_message(self):
        """PR #13 printed a literal backslash-n because of a doubled escape."""
        with open(os.path.join(ROOT, "weatheredge", "go_live.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("\\\\nStopping", src)
        ast.parse(src)


class NoLiveTradingTest(unittest.TestCase):
    def test_no_order_placement_code_in_package(self):
        """Research-only guard: nothing in the package may reference order-placing endpoints or private keys."""
        needles = ("create_order", "post_order", "place_order", "private_key", "PRIVATE_KEY", "/order")
        offenders = []
        pkg = os.path.join(ROOT, "weatheredge")
        for dirpath, _, files in os.walk(pkg):
            for name in files:
                if name.endswith(".py"):
                    with open(os.path.join(dirpath, name), encoding="utf-8") as fh:
                        text = fh.read()
                    offenders += [(name, n) for n in needles if n in text]
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
