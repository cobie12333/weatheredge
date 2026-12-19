import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone

from tests import synth
from tests._helpers import TempDB
from weatheredge import edge_engine as ee
from weatheredge import edge_features as ef

def _station(db, **kw):
    synth.make(db, **kw)
    con = db.get_connection(readonly=True)
    return con


class LeakageTest(unittest.TestCase):
    """Features at decision time T must not change when data from after T is added."""

    def _features(self, con, label="D_06h", d=date(2026, 2, 10)):
        f = ef.build_features(con, "FACT", d, label, "gfs_seamless")
        return {k: v for k, v in f.items()}

    def test_future_forecast_and_metar_do_not_change_features(self):
        with TempDB() as db:
            synth.make(db, days=45, seed=3)
            con = db.get_connection(readonly=True)
            before = self._features(con)
            con.close()
            d = date(2026, 2, 10)
            T = ef.decision_time_utc("Africa/Johannesburg", d, "D_06h")
            w = db.get_connection()
            late = (T + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
            # a hugely different forecast vintage fetched AFTER T
            for h in range(24):
                valid = datetime(2026, 2, 10, tzinfo=timezone.utc) + timedelta(hours=h - 2)
                w.execute("""INSERT OR IGNORE INTO solar_forecast_multi
                    (station_id, fetched_at, valid_time, lead_hours, model, temp_c, shortwave_radiation_wm2,
                     cloud_cover_pct, wind_speed_10m_kmh, wind_direction_10m_deg, source)
                    VALUES ('FACT', ?, ?, 99, 'gfs_seamless', 60, 5000, 100, 90, 10, 'open_meteo')""",
                          (late, valid.strftime("%Y-%m-%dT%H:%M:%SZ")))
            # a METAR OBSERVED before T but RECEIVED after T, and one observed after T
            before_t = (T - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            w.execute("""INSERT INTO metar_multi (station_id, fetched_at, obs_time, receipt_time, temp_c, raw_metar)
                         VALUES ('FACT', ?, ?, ?, 55, 'LATE')""", (late, before_t, late))
            w.execute("""INSERT INTO metar_multi (station_id, fetched_at, obs_time, receipt_time, temp_c, raw_metar)
                         VALUES ('FACT', ?, ?, ?, 55, 'FUTURE')""", (late, late, late))
            w.commit()
            w.close()
            con = db.get_connection(readonly=True)
            after = self._features(con)
            con.close()
            self.assertEqual(before, after)

    def test_backfilled_forecast_is_available_at_issue_time_not_backfill_time(self):
        """backfill_openmeteo stores fetched_at = the day the backfill RAN; availability must be valid - lead."""
        with TempDB() as db:
            d = date(2026, 3, 5)
            T = ef.decision_time_utc("Africa/Johannesburg", d, "D_10h")
            lo, hi = ef.local_day_bounds_utc("Africa/Johannesburg", d)
            w = db.get_connection()
            for h in range(24):
                valid = (lo + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")
                # lead 24h => issued the day before, long before T; fetched_at is months later
                w.execute("INSERT INTO forecast_history (fetched_at, valid_time, lead_hours, model, temp_c, source) VALUES (?,?,?,?,?, 'backfill')",
                          ("2026-12-01T00:00:00Z", valid, 24, "gfs_seamless", 20.0 + h * 0.1))
                # lead 1h => issued only an hour before valid time, i.e. mostly AFTER T for afternoon hours
                w.execute("INSERT INTO forecast_history (fetched_at, valid_time, lead_hours, model, temp_c, source) VALUES (?,?,?,?,?, 'backfill')",
                          ("2026-12-01T00:00:00Z", valid, 1, "gfs_seamless", 99.0))
            w.commit()
            f = ef.load_forecasts(w, "FACT", lo, hi, T)["gfs_seamless"]
            w.close()
            for valid, row in f.items():
                self.assertLessEqual(row["avail"], T)
            # afternoon hours (valid - 1h > T) must come from the 24h-lead vintage, never the 99.0 one
            late_hours = [v for v in f if v - timedelta(hours=1) > T]
            self.assertTrue(late_hours)
            self.assertTrue(all(f[v]["temp"] < 50 for v in late_hours))


class WalkForwardTest(unittest.TestCase):
    def test_training_rows_respect_embargo(self):
        rows = []
        for i in range(80):
            d = date(2026, 1, 1) + timedelta(days=i)
            rows.append({"date": d, "y": 20.0, "settled": True, "base": 19.0, "T": None, "feats": {"x": float(i)}})
        seen = []
        original = ee.fit_residual_model

        def spy(train, feats, lam=ee.RIDGE_LAMBDA):
            seen.append(max(r["date"] for r in train))
            return original(train, feats, lam)

        ee.fit_residual_model = spy
        try:
            preds = ee.walk_forward(rows, ["x"])
        finally:
            ee.fit_residual_model = original
        self.assertTrue(preds)
        # every fit happened at some test row; its training data must end >= embargo days before that row
        fit_rows = [p["date"] for p in preds]
        for latest_train in seen:
            self.assertTrue(any(latest_train <= d - timedelta(days=ee.EMBARGO_DAYS) for d in fit_rows))
        self.assertTrue(all(p["date"] > rows[ee.MIN_TRAIN - 1]["date"] for p in preds))

    def test_future_outcome_cannot_influence_earlier_prediction(self):
        rows = []
        for i in range(70):
            d = date(2026, 1, 1) + timedelta(days=i)
            rows.append({"date": d, "y": 20.0 + (i % 3), "settled": True, "base": 19.0, "T": None, "feats": {"x": float(i % 5)}})
        a = ee.walk_forward(rows, ["x"])
        rows2 = [dict(r) for r in rows]
        rows2[-1]["y"] = 500.0  # corrupt the LAST outcome
        b = ee.walk_forward(rows2, ["x"])
        self.assertEqual([p["pred"] for p in a[:-1]], [p["pred"] for p in b[:-1]])


class PlantedSignalTest(unittest.TestCase):
    def _report(self, **kw):
        with TempDB() as db:
            synth.make(db, **kw)
            con = db.get_connection(readonly=True)
            try:
                return ee.evaluate_station(con, "FACT", decisions=["D_06h"])
            finally:
                con.close()

    def test_real_signal_is_detected_and_irrelevant_groups_are_not(self):
        r = self._report(days=170, solar_effect=2.5, noise_sd=0.8, seed=11)
        d = r["decisions"]["D_06h"]
        self.assertIn("solar", d["groups_with_evidence"])  # radiation drives the truth in the synthetic world
        for g in ("wind_forecast", "wind_observed", "humidity", "nearby_stations"):
            self.assertNotIn(g, d["groups_with_evidence"], g)
        self.assertGreater(d["scored_rows"], ee.ev.MIN_N_FOR_VERDICT)

    def test_pure_noise_produces_no_claims(self):
        for seed in (1, 2, 3, 4, 5):
            r = self._report(days=170, solar_effect=0.0, noise_sd=1.0, seed=seed, obs_from_truth=False)
            self.assertEqual(r["decisions"]["D_06h"]["groups_with_evidence"], [], f"false positive with seed {seed}")

    def test_small_sample_refuses_verdicts(self):
        r = self._report(days=22, solar_effect=3.0, seed=2)
        d = r["decisions"]["D_06h"]
        self.assertEqual(d["groups_with_evidence"], [])
        self.assertEqual(r["overall_verdict"]["status"], "INSUFFICIENT_DATA")
        for g in d["groups"].values():
            self.assertEqual(g["status"], "insufficient_data")


class MarketTest(unittest.TestCase):
    def _market(self, **kw):
        with TempDB() as db:
            synth.make(db, **kw)
            con = db.get_connection(readonly=True)
            try:
                r = ee.evaluate_station(con, "FACT", decisions=["D_06h"])
                return r["market"]["D_06h"], r
            finally:
                con.close()

    def test_efficient_market_is_not_reported_as_edge(self):
        m, r = self._market(days=200, solar_effect=2.0, noise_sd=0.8, seed=5, market_knows_solar=True)
        for name, res in m.items():
            self.assertNotEqual(res["verdict"], "potential_edge", name)
        self.assertNotEqual(r["overall_verdict"]["status"], "POTENTIAL_EDGE_RESEARCH_ONLY")

    def test_market_verdict_requires_enough_settled_days(self):
        m, _ = self._market(days=60, solar_effect=2.0, seed=5)
        for res in m.values():
            self.assertEqual(res["verdict"], "insufficient_data")

    def test_mispriced_market_can_be_detected(self):
        """Market ignores a strong solar effect the model learns: the engine should see positive net P&L."""
        m, _ = self._market(days=260, solar_effect=3.0, noise_sd=0.7, seed=9, market_knows_solar=False)
        best = max(m.values(), key=lambda x: x.get("mean_pnl_per_day") or -9)
        self.assertGreater(best["evaluated_days"], ee.MIN_MARKET_DAYS)
        self.assertGreater(best["mean_pnl_per_day"], 0)

    def test_provisional_outcome_never_settles_a_market(self):
        with TempDB() as db:
            con = db.get_connection()
            # one snapshot whose prices have NOT converged, so only an outcome could settle it
            for label, y in (("20°C", 30.0), ("21°C", 30.0), ("22°C", 40.0)):
                con.execute("""INSERT INTO market_price_multi (station_id, market_date, fetched_at, bucket_label,
                               yes_price_cents, no_price_cents, volume_usd, raw_payload) VALUES
                               ('FACT','2026-02-01','2026-02-01T20:00:00Z',?,?,?,1000,'{}')""", (label, y, 100 - y))
            con.commit()
            prov = {"y": 21.0, "settled": False}
            real = {"y": 21.0, "settled": True}
            self.assertEqual(ee.market_resolution(con, "FACT", "2026-02-01", prov), (None, None))
            self.assertEqual(ee.market_resolution(con, "FACT", "2026-02-01", real), ("21°C", "settled_outcome"))
            con.close()


class BucketTest(unittest.TestCase):
    def test_parse_variants(self):
        self.assertEqual(ee.parse_bucket("24°C", "FACT"), ("eq", 24.0, 24.0, "C"))
        self.assertEqual(ee.parse_bucket("19°C or below", "FACT"), ("le", 19.0, 19.0, "C"))
        self.assertEqual(ee.parse_bucket("30°C or higher", "FACT"), ("ge", 30.0, 30.0, "C"))
        self.assertEqual(ee.parse_bucket("86-87°F", "KATL"), ("range", 86.0, 87.0, "F"))
        self.assertEqual(ee.parse_bucket("70", "KATL")[3], "F")
        self.assertIsNone(ee.parse_bucket("gibberish", "FACT"))

    def test_probabilities_partition_to_one(self):
        labels = [f"{k}°C" for k in range(10, 40)] + ["9°C or below", "40°C or higher"]
        total = sum(ee.bucket_probability(ee.parse_bucket(l, "FACT"), 24.3, 2.0) for l in labels)
        self.assertAlmostEqual(total, 1.0, places=6)

    def test_fahrenheit_range(self):
        # 30 C = 86 F; bucket 86-87F rounds [85.5, 87.5) -> with sigma 1F about 0.68 mass
        p = ee.bucket_probability(ee.parse_bucket("86-87°F", "KATL"), 30.0 + 0.5 * 5 / 9, 1.0 * 5 / 9)
        self.assertGreater(p, 0.6)
        self.assertLess(p, 0.75)


class HourlyErrorAndReportTest(unittest.TestCase):
    def test_hourly_error_by_lead(self):
        with TempDB() as db:
            synth.make(db, days=30, seed=4, with_market=False)
            con = db.get_connection(readonly=True)
            h = ee.hourly_error_by_lead(con, "FACT", "gfs_seamless", days=3650, now=datetime(2026, 3, 1, tzinfo=timezone.utc))
            con.close()
        self.assertGreater(h["n_pairs"], 100)
        self.assertTrue(h["by_lead"])
        self.assertTrue(h["by_local_hour"])

    def test_cli_writes_valid_json_and_markdown(self):
        with TempDB() as db:
            synth.make(db, days=90, seed=6)
            out = tempfile.mkdtemp()
            code = ee.main(["--db", db.DB_PATH, "--stations", "FACT", "--out", os.path.join(out, "r.json"),
                            "--markdown", os.path.join(out, "r.md")])
            self.assertEqual(code, 0)
            with open(os.path.join(out, "r.json")) as fh:
                data = json.load(fh)
            self.assertIn("FACT", data)
            self.assertIn("overall_verdict", data["FACT"])
            with open(os.path.join(out, "r.md")) as fh:
                md = fh.read()
            self.assertIn("Edge report: FACT", md)
            self.assertFalse(os.path.exists(os.path.join(out, "r.json.tmp")))

    def test_empty_database_reports_insufficient_data(self):
        with TempDB() as db:
            con = db.get_connection(readonly=True)
            r = ee.evaluate_station(con, "FACT")
            con.close()
        self.assertEqual(r["overall_verdict"]["status"], "INSUFFICIENT_DATA")
        self.assertEqual(r["n_outcomes"], 0)


if __name__ == "__main__":
    unittest.main()
