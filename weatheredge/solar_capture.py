#!/usr/bin/env python3
"""Capture solar-heating forecast features for WeatherEdge.

Open-Meteo hourly shortwave_radiation is a mean over the PRECEDING hour in W/m²
(so summing hourly values gives Wh/m²). These are gridded model forecasts, not
local pyranometer measurements. Forecast vintages are stored before outcomes are
known so later evaluation can avoid look-ahead.

One request per airport fetches every configured model. The 2 m temperature
series is also mirrored into `forecast_history_multi` (same fetch time), so the
live loop makes a single Open-Meteo call per airport instead of two. If a
multi-model request fails (for example one model name is rejected), each model
is retried on its own so one bad model cannot stop the others.

NOT YET VERIFIED LIVE: the sandbox that wrote this could not reach Open-Meteo.
Parsing is tested against fixtures shaped like the documented single-model and
multi-model responses. Check the first rows written on your machine.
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
DEFAULT_MODELS = ("gfs_seamless", "ecmwf_ifs025")
DEFAULT_MODEL = DEFAULT_MODELS[0]  # kept for callers of the original API
DEFAULT_DAYS = 3
HOURLY_FIELDS = ("temperature_2m", "shortwave_radiation", "cloud_cover", "wind_speed_10m", "wind_direction_10m")
POINT_FIELDS = {"temp_c": "temperature_2m", "shortwave_radiation_wm2": "shortwave_radiation",
                "cloud_cover_pct": "cloud_cover", "wind_speed_10m_kmh": "wind_speed_10m",
                "wind_direction_10m_deg": "wind_direction_10m"}
MIRROR_SOURCE = "live_openmeteo"  # same label forecast_capture uses, so the two never disagree


def ensure_schema(con):
    """Idempotent. The table is also in schema.sql; this keeps old callers working."""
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
    """`model` may be one name or a comma-separated list / tuple of names."""
    if not isinstance(model, str):
        model = ",".join(model)
    params = {"latitude": lat, "longitude": lon, "hourly": ",".join(HOURLY_FIELDS),
              "models": model, "forecast_days": int(days), "timezone": "UTC"}
    return OPEN_METEO_URL + "?" + urllib.parse.urlencode(params)


def fetch_json(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _series(hourly, variable, model, multi):
    """Single-model responses use bare names; multi-model responses suffix them with _<model>."""
    if multi:
        return hourly.get("{}_{}".format(variable, model)) or []
    bare = hourly.get(variable)
    if bare is None and model:
        bare = hourly.get("{}_{}".format(variable, model))
    return bare or []


def parse_hourly(data, model=None, multi=False):
    """Return hourly forecast dictionaries for one model, skipping invalid timestamps."""
    hourly = (data or {}).get("hourly") or {}
    times = hourly.get("time") or []
    series = {key: _series(hourly, source_key, model, multi) for key, source_key in POINT_FIELDS.items()}
    out = []
    for index, value in enumerate(times):
        try:
            dt = datetime.strptime(value, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        point = {"valid_time": dt.strftime("%Y-%m-%dT%H:%M:%SZ")}
        for key, values in series.items():
            raw = values[index] if index < len(values) else None
            try:
                point[key] = None if raw is None else float(raw)
            except (TypeError, ValueError):
                point[key] = None
        if any(point[k] is not None for k in POINT_FIELDS):
            out.append(point)
    return out


def parse_models(data, models):
    """{model: points} from one response. Models with no usable data are omitted."""
    multi = len(models) > 1
    result = {}
    for model in models:
        points = parse_hourly(data, model, multi=multi)
        if points:
            result[model] = points
    return result


def _lead_hours(valid_time, fetched_at):
    fetched = datetime.strptime(fetched_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    valid = datetime.strptime(valid_time, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return int((valid - fetched).total_seconds() // 3600)


def store(con, station_id, model, points, fetched_at, mirror_temperature=True):
    """Insert forecast points with lead >= 0 (already-observed hours are not forecasts).

    Returns the number of new solar_forecast_multi rows. Re-running with the same
    fetch time writes nothing new. Temperature is mirrored to forecast_history_multi
    with INSERT OR IGNORE, so rows written earlier by forecast_capture are never altered.
    """
    written = 0
    for point in points:
        lead = _lead_hours(point["valid_time"], fetched_at)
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
        if mirror_temperature and point["temp_c"] is not None:
            con.execute("""INSERT OR IGNORE INTO forecast_history_multi
                (station_id, fetched_at, valid_time, lead_hours, model, temp_c, source, raw_payload)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL)""",
                (station_id, fetched_at, point["valid_time"], lead, model, point["temp_c"], MIRROR_SOURCE))
    return written


def _fetch_models(airport, models, days, fetch):
    """One multi-model request; on any failure retry each model alone. Returns {model: points}."""
    try:
        data = fetch(build_url(airport["lat"], airport["lon"], models, days))
        got = parse_models(data, models)
        if got:
            return got, None
        raise ValueError("Open-Meteo response contained no hourly values for {}".format(",".join(models)))
    except Exception as exc:
        if len(models) == 1:
            raise
        logger.warning("%s multi-model request failed (%s); retrying models one by one", airport["icao"], exc)
    got = {}
    errors = []
    for model in models:
        try:
            data = fetch(build_url(airport["lat"], airport["lon"], model, days))
            points = parse_models(data, (model,)).get(model)
            if points:
                got[model] = points
            else:
                errors.append("{}: no hourly values".format(model))
        except Exception as exc:
            errors.append("{}: {}".format(model, exc))
    if not got:
        raise ValueError("; ".join(errors) or "no model returned data")
    return got, "; ".join(errors) or None


def run(models=DEFAULT_MODELS, days=DEFAULT_DAYS, airports=None, fetch=fetch_json):
    if isinstance(models, str):
        models = tuple(m.strip() for m in models.split(",") if m.strip())
    con = get_connection()
    ensure_schema(con)
    total = 0
    try:
        for airport in airports or AIRPORTS:
            name = "solar_forecast:{}:{}".format(airport["icao"], ",".join(models))
            try:
                got, partial_error = _fetch_models(airport, tuple(models), days, fetch)
                fetched_at = utc_now_iso()
                n = 0
                for model, points in got.items():
                    n += store(con, airport["icao"], model, points, fetched_at)
                con.commit()
                total += n
                log_collection_attempt(con, name, True, rows_written=n,
                                       error_msg=("partial: " + partial_error)[:300] if partial_error else None)
            except Exception as exc:  # one airport failing must not stop the rest
                con.rollback()
                logger.error("%s failed: %s", name, exc)
                log_collection_attempt(con, name, False, error_msg=str(exc)[:300])
        return total
    finally:
        con.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--models", "--model", dest="models", default=",".join(DEFAULT_MODELS),
                        help="comma-separated Open-Meteo model names")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS)
    args = parser.parse_args(argv)
    print("solar forecast rows written:", run(args.models, args.days))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
