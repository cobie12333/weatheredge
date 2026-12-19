import json
import os
import re
import subprocess
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer

from tests import synth
from tests._helpers import TempDB
from weatheredge import edge_engine as ee
from weatheredge import solar_capture as sc
from weatheredge import solar_dashboard as sd


class SolarDataRegressionTest(unittest.TestCase):
    def test_never_raises_before_first_capture(self):
        """PR #13 referenced an undefined name and queried a table only created by the collector."""
        with TempDB():
            out = sd.solar_data("FACT")
        self.assertEqual(out["points"], [])
        self.assertIn("message", out)

    def test_returns_future_points_ascending_with_latest_vintage(self):
        now = datetime(2026, 12, 19, 10, 20, tzinfo=timezone.utc)
        with TempDB() as db:
            con = db.get_connection()
            for fetched, temp in (("2026-12-19T04:00:00Z", 20.0), ("2026-12-19T10:00:00Z", 25.0)):
                pts = [{"valid_time": (datetime(2026, 12, 19, 12, tzinfo=timezone.utc) + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "temp_c": temp + h, "shortwave_radiation_wm2": 500.0, "cloud_cover_pct": 10.0,
                        "wind_speed_10m_kmh": 5.0, "wind_direction_10m_deg": 90.0} for h in range(3)]
                sc.store(con, "FACT", "gfs_seamless", pts, fetched)
            con.commit()
            con.close()
            out = sd.solar_data("FACT", 48, now=now)
        times = [p["valid_time"] for p in out["points"]]
        self.assertEqual(times, sorted(times))
        self.assertEqual(len(times), 3)
        self.assertEqual(out["points"][0]["temp"], 25.0)  # the 10:00 vintage wins over the 04:00 one

    def test_unknown_airport(self):
        self.assertEqual(sd.solar_data("XXXX"), {"error": "unknown airport"})

    def test_hours_clamped(self):
        with TempDB():
            self.assertEqual(sd.solar_data("FACT", 100000)["points"], [])


class ResearchDataTest(unittest.TestCase):
    def test_empty_database(self):
        with TempDB():
            d = sd.research_data("FACT", now=datetime(2026, 2, 10, 9, tzinfo=timezone.utc), report={})
        self.assertEqual(d["verdict"]["status"], "INSUFFICIENT_DATA")
        self.assertIsNone(d["prediction"]["max"])
        self.assertEqual(d["market"]["buckets"], [])

    def test_populated_has_every_section_and_labels_provenance(self):
        with TempDB() as db:
            synth.make(db, days=75, seed=2)
            con = db.get_connection(readonly=True)
            report = {"FACT": ee.evaluate_station(con, "FACT", decisions=["D_06h", "D_10h"])}
            con.close()
            now = datetime(2026, 3, 15, 9, 0, tzinfo=timezone.utc)  # 11:00 SAST, inside the synthetic data
            d = sd.research_data("FACT", now=now, report=report)
        self.assertTrue(d["observations"])
        self.assertTrue(d["forecast_primary"])
        self.assertGreaterEqual(len(d["model_comparison"]), 2)
        self.assertIsNotNone(d["model_spread"])
        self.assertIsNotNone(d["prediction"]["max"])
        self.assertTrue(d["market"]["buckets"])
        self.assertTrue(d["accuracy"])
        self.assertIn(d["verdict"]["status"], {"INSUFFICIENT_DATA", "NO_EDGE_DETECTED", "POTENTIAL_EDGE_RESEARCH_ONLY"})
        self.assertIsNotNone(d["report_age_hours"])
        self.assertIsNotNone(d["trend_3h"])

    def test_dashboard_does_not_use_data_after_now(self):
        with TempDB() as db:
            synth.make(db, days=40, seed=3)
            now = datetime(2026, 2, 5, 8, 0, tzinfo=timezone.utc)
            d = sd.research_data("FACT", now=now, report={})
        self.assertTrue(all(o["t"] <= "2026-02-05T08:00:00Z" for o in d["observations"]))
        self.assertTrue(all(p["fetched"] <= "2026-02-05T08:00:00Z" for p in d["forecast_primary"]))

    def test_stale_report_age_is_reported(self):
        rep = {"FACT": {"generated_at": "2026-02-01T00:00:00Z", "overall_verdict": {"status": "NO_EDGE_DETECTED", "max_scored_rows": 10, "note": "n"},
                        "decisions": {}}}
        with TempDB():
            d = sd.research_data("FACT", now=datetime(2026, 2, 10, tzinfo=timezone.utc), report=rep)
        self.assertGreater(d["report_age_hours"], 200)

    def test_corrupt_report_file_is_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "r.json")
            with open(path, "w") as fh:
                fh.write("{not json")
            self.assertIsNone(sd.load_report(path))
            self.assertIsNone(sd.load_report(os.path.join(td, "missing.json")))


class HttpTest(unittest.TestCase):
    def setUp(self):
        self._db = TempDB()
        self._db.__enter__()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), sd.Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self._db.__exit__(None, None, None)

    def _get(self, path):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def test_routes(self):
        code, body = self._get("/")
        self.assertEqual(code, 200)
        self.assertIn("OBSERVED", body)
        code, body = self._get("/api/airports")
        self.assertEqual(code, 200)
        self.assertEqual(len(json.loads(body)), 9)
        self.assertEqual(self._get("/api/solar?icao=FACT")[0], 200)
        self.assertEqual(self._get("/api/solar?icao=NOPE")[0], 400)
        self.assertEqual(self._get("/api/solar?hours=abc")[0], 400)
        self.assertEqual(self._get("/api/research?icao=FACT")[0], 200)
        self.assertEqual(self._get("/missing")[0], 404)

    def test_server_survives_a_failing_request(self):
        original = sd.research_data
        sd.research_data = lambda *a, **k: 1 / 0
        try:
            self.assertEqual(self._get("/api/research?icao=FACT")[0], 500)
        finally:
            sd.research_data = original
        self.assertEqual(self._get("/api/airports")[0], 200)


class PageScriptTest(unittest.TestCase):
    @unittest.skipUnless(subprocess.run(["which", "node"], capture_output=True).returncode == 0, "node not installed")
    def test_inline_javascript_parses(self):
        script = re.search(r"<script>(.*)</script>", sd.PAGE, re.S).group(1)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
            fh.write(script)
        try:
            res = subprocess.run(["node", "--check", fh.name], capture_output=True, text=True)
        finally:
            os.unlink(fh.name)
        self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
