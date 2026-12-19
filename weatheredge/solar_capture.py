#!/usr/bin/env python3
"""Capture solar-heating forecast features for WeatherEdge.

Open-Meteo hourly shortwave_radiation is an hourly mean in W/m². These are
model forecasts, not local pyranometer measurements. Forecast vintages are
stored before outcomes are known so later evaluation can avoid look-ahead.
"""
import argparse
import json
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from .airports import AIRPORTS
from .config.settings import USER_AGENT
from .db import get_connection, log_collection_attempt, setup_logger, utc_now_iso

logger = setup_logger("solar_capture")
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
DEFAULT_MODEL = "gfs_seamless"
DEFAULT_DAYS = 3
HOURLY_FIELDS = ("temperature_2m", "shortwave_radiation", "cloud_cover", "wind_speed_10m", "wind_direction_10m")


def ensure_schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS solar_forecast_multi (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        station_id TEXT NOT NULL, fetched_at TEXT NOT NULL, valid_time TEXT NOT NULL,
        lead_hours INTEGER NOT NULL, model TEXT NOT NULL, temp_c REAL,
        shortwave_radiation_wm2 REAL, cloud_cover_pct REAL,
        wind_speed_10m_kmh REAL, wind_direction_10m_deg REAL,
        source TEXT NOT NULL DEFAULT 'open_meteo',
        UNIQUE(station_id, valid_time, lead_hours, model, source))""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_solar_forecast_station_time ON solar_forecast_multi(station_id, valid_time, fetched_at)")
    con.commit()


def build_url(lat, lon, model=DEFAULT_MODEL, days=DEFAULT_DAYS):
    params = {"latitude": lat, "longitude": lon, "hourly": ",".join(HOURLY_FIELDS),
              "models": model, "forecast_days": int(days), "timezone": "UTC"}
    return OPEN_METEO_URL + "?" + urllib.parse.urlencode(params)


def fetch_json(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_hourly(data):
    """Return hourly forecast dictionaries, skipping invalid timestamps."""
    hourly = (data or {}).get("hourly") or {}
    times = hourly.get("time") or []
    fields = {"temp_c": "temperature_2m", "shortwave_radiation_wm2": "shortwave_radiation",
              "cloud_cover_pct": "cloud_cover", "wind_speed_10m_kmh": "wind_speed_10m",
              "wind_direction_10m_deg": "wind_direction_10m"}
    out = []
    for index, value in enumerate(times):
        try:
            dt = datetime.strptime(value, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        point = {"valid_time": dt.strftime("%Y-%m-%dT%H:%M:%SZ")}
        for key, source_key in fields.items():
            values = hourly.get(source_key) or []
            raw = values[index] if index < len(values) else None
            try:
                point[key] = None if raw is None else float(raw)
            except (TypeError, ValueError):
                point[key] = None
        if any(point[k] is not None for k in fields):
            out.append(point)
    return out


def store(con, station_id, model, points, fetched_at):
    fetched = datetime.strptime(fetched_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    written = 0
    for point in points:
        valid = datetime.strptime(point["valid_time"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        lead = int((valid - fetched).total_seconds() // 3600)
        if lead < 0:
            continue
        cur = con.execute("""INSERT OR IGNORE INTO solar_forecast_multi
            (station_id, fetched_at, valid_time, lead_hours, model, temp_c,
             shortwave_radiation_wm2, cloud_cover_pct, wind_speed_10m_kmh,
             wind_direction_10m_deg, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open_meteo')""",
            (station_id, fetched_at, point["valid_time"], lead, model, point["temp_c"],
             point["shortwave_radiation_wm2"], point["cloud_cover_pct"],
             point["wind_speed_10m_kmh"], point["wind_direction_10m_deg"]))
        written += int(cur.rowcount > 0)
    return written


def run(model=DEFAULT_MODEL, days=DEFAULT_DAYS, airports=None):
    con = get_connection()
    ensure_schema(con)
    total = 0
    try:
        for airport in airports or AIRPORTS:
            name = "solar_forecast:{}:{}".format(airport["icao"], model)
            try:
                data = fetch_json(build_url(airport["lat"], airport["lon"], model, days))
                points = parse_hourly(data)
                if not points:
                    raise ValueError("Open-Meteo response contained no hourly solar/weather values")
                n = store(con, airport["icao"], model, points, utc_now_iso())
                con.commit()
                total += n
                log_collection_attempt(con, name, True, rows_written=n)
            except Exception as exc:
                con.rollback()
                logger.error("%s failed: %s", name, exc)
                log_collection_attempt(con, name, False, error_msg=str(exc)[:300])
        return total
    finally:
        con.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS)
    args = parser.parse_args(argv)
    print("solar forecast rows written:", run(args.model, args.days))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
