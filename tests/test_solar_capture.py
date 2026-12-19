import unittest
from datetime import datetime, timedelta, timezone

from tests._helpers import TempDB
from weatheredge import solar_capture as sc


class SolarCaptureTest(unittest.TestCase):
    def test_parse_hourly_fields_and_nulls(self):
        data = {"hourly": {
            "time": ["2026-12-19T10:00", "2026-12-19T11:00"],
            "temperature_2m": [27.0, 28.0], "shortwave_radiation": [650.0, 720.0],
            "cloud_cover": [20, None], "wind_speed_10m": [12.0, 14.0],
            "wind_direction_10m": [180, 190]}}
        points = sc.parse_hourly(data)
        self.assertEqual(len(points), 2)
        self.assertEqual(points[0]["shortwave_radiation_wm2"], 650.0)
        self.assertIsNone(points[1]["cloud_cover_pct"])

    def test_parse_empty(self):
        self.assertEqual(sc.parse_hourly({}), [])

    def test_store_discards_past_and_is_idempotent(self):
        now = datetime(2026, 12, 19, 10, tzinfo=timezone.utc)
        fetched = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        points = [
            {"valid_time": (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "temp_c": 20, "shortwave_radiation_wm2": 0, "cloud_cover_pct": 0,
             "wind_speed_10m_kmh": 1, "wind_direction_10m_deg": 90},
            {"valid_time": (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "temp_c": 21, "shortwave_radiation_wm2": 500, "cloud_cover_pct": 30,
             "wind_speed_10m_kmh": 5, "wind_direction_10m_deg": 120}]
        with TempDB() as db:
            con = db.get_connection()
            sc.ensure_schema(con)
            self.assertEqual(sc.store(con, "FACT", "gfs_seamless", points, fetched), 1)
            self.assertEqual(sc.store(con, "FACT", "gfs_seamless", points, fetched), 0)
            row = con.execute("SELECT shortwave_radiation_wm2, lead_hours FROM solar_forecast_multi").fetchone()
            self.assertEqual(row[0], 500)
            self.assertEqual(row[1], 1)


if __name__ == "__main__":
    unittest.main()
