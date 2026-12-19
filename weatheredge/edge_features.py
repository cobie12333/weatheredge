"""Point-in-time feature construction for the edge-testing engine (standard library only).

THE RULE THIS MODULE ENFORCES: a feature for decision time T may use only
information that was available at T.
  * Observations: a METAR counts only once received (`receipt_time`; if absent,
    its `obs_time`). A report observed before T but received after T is excluded.
  * Forecasts: a vintage counts only if it was issued/fetched at or before T.
    Live rows use `fetched_at`. Backfilled "previous runs" rows store the
    backfill run time in `fetched_at` (not the issue time), so they are treated
    as available at `valid_time - lead_hours` instead.
  * Outcomes are never read here.

Decision points are expressed in the station's LOCAL time: (day_offset, hour).
"""
import math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .airports import AIRPORT_BY_ICAO
from .outcomes import parse_utc

# (day_offset relative to the market date, local hour). The label is what reports show.
DECISIONS = {
    "D-1_18h": (-1, 18),
    "D_06h": (0, 6),
    "D_10h": (0, 10),
    "D_13h": (0, 13),
}

LIVE_FORECAST_SOURCES = {"live", "live_openmeteo", "open_meteo"}

# Feature groups tested one at a time for incremental value.
FEATURE_GROUPS = {
    "obs_trend": ["trend_3h"],
    "nowcast_bias": ["fc_now_err"],
    "solar": ["rad_sum_day", "rad_peak"],
    "cloud": ["cloud_am", "cloud_pm"],
    "wind_forecast": ["wind_u_fc", "wind_v_fc"],
    "wind_observed": ["wind_u_obs", "wind_v_obs"],
    "humidity": ["dew_depr"],
    "model_disagreement": ["model_diff", "model_spread"],
    "forecast_revision": ["revision_12h"],
    "nearby_stations": ["nearby_gradient"],
}
ALL_FEATURES = sorted({f for fs in FEATURE_GROUPS.values() for f in fs})


def iso_z(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_day_bounds_utc(tz_name, local_date):
    tz = ZoneInfo(tz_name)
    start = datetime(local_date.year, local_date.month, local_date.day, tzinfo=tz)
    nxt = local_date + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def decision_time_utc(tz_name, local_date, decision):
    """UTC instant of a decision point for the market date `local_date`."""
    offset, hour = DECISIONS[decision] if isinstance(decision, str) else decision
    d = local_date + timedelta(days=offset)
    return datetime(d.year, d.month, d.day, hour, tzinfo=ZoneInfo(tz_name)).astimezone(timezone.utc)


def wind_uv(speed, direction_deg):
    """Components of the wind vector (direction is where the wind blows FROM): east u, north v."""
    if speed is None or direction_deg is None:
        return None, None
    r = math.radians(direction_deg)
    return -speed * math.sin(r), -speed * math.cos(r)


# ------------------------------------------------------------------ loading
def _forecast_available_at(source, fetched, valid, lead_hours):
    if source in LIVE_FORECAST_SOURCES or lead_hours is None:
        return fetched
    return valid - timedelta(hours=lead_hours)


def load_forecasts(con, icao, lo, hi, available_by):
    """Latest forecast knowledge available by `available_by` for valid times in [lo, hi).

    Returns {model: {valid_dt: row}} where row has: avail (datetime), temp, rad, cloud, wspd, wdir.
    For each (model, valid_time) the vintage with the latest availability <= available_by wins.
    """
    lo_s, hi_s = iso_z(lo), iso_z(hi)
    out = {}

    def offer(model, valid, avail, temp, rad, cloud, wspd, wdir):
        if avail is None or valid is None or avail > available_by:
            return
        cur = out.setdefault(model, {}).get(valid)
        richness = sum(v is not None for v in (rad, cloud, wspd, wdir))
        if cur is None or avail > cur["avail"] or (avail == cur["avail"] and richness > cur["richness"]):
            out[model][valid] = {"avail": avail, "temp": temp, "rad": rad, "cloud": cloud,
                                 "wspd": wspd, "wdir": wdir, "richness": richness}

    for r in con.execute(
        """SELECT model, valid_time, fetched_at, temp_c, shortwave_radiation_wm2, cloud_cover_pct,
                  wind_speed_10m_kmh, wind_direction_10m_deg
           FROM solar_forecast_multi WHERE station_id=? AND valid_time>=? AND valid_time<?""",
        (icao, lo_s, hi_s),
    ):
        offer(r["model"], parse_utc(r["valid_time"]), parse_utc(r["fetched_at"]),
              r["temp_c"], r["shortwave_radiation_wm2"], r["cloud_cover_pct"],
              r["wind_speed_10m_kmh"], r["wind_direction_10m_deg"])

    for r in con.execute(
        """SELECT model, valid_time, fetched_at, lead_hours, source, temp_c
           FROM forecast_history_multi WHERE station_id=? AND valid_time>=? AND valid_time<?""",
        (icao, lo_s, hi_s),
    ):
        valid = parse_utc(r["valid_time"])
        avail = _forecast_available_at(r["source"], parse_utc(r["fetched_at"]), valid, r["lead_hours"])
        offer(r["model"], valid, avail, r["temp_c"], None, None, None, None)

    if icao == "FACT":  # legacy FACT-only backfill table
        for r in con.execute(
            """SELECT model, valid_time, fetched_at, lead_hours, source, temp_c
               FROM forecast_history WHERE valid_time>=? AND valid_time<?""",
            (lo_s, hi_s),
        ):
            valid = parse_utc(r["valid_time"])
            avail = _forecast_available_at(r["source"], parse_utc(r["fetched_at"]), valid, r["lead_hours"])
            offer(r["model"], valid, avail, r["temp_c"], None, None, None, None)
    return out


def load_observations(con, icao, lo, hi, available_by):
    """METARs with obs_time in [lo, hi) that had been RECEIVED by `available_by`, oldest first."""
    rows = []
    for r in con.execute(
        """SELECT obs_time, receipt_time, temp_c, dewpoint_c, wind_dir_deg, wind_speed_kt
           FROM metar_multi WHERE station_id=? AND obs_time>=? AND obs_time<?
           ORDER BY obs_time""",
        (icao, iso_z(lo), iso_z(hi)),
    ):
        obs = parse_utc(r["obs_time"])
        if obs is None or r["temp_c"] is None:
            continue
        avail = parse_utc(r["receipt_time"]) or obs
        if avail > available_by:
            continue
        rows.append({"t": obs, "temp": float(r["temp_c"]), "dew": r["dewpoint_c"],
                     "wdir": r["wind_dir_deg"], "wspd": r["wind_speed_kt"]})
    return rows


def load_nearby(con, icao, lo, hi, available_by):
    """Valid nearby-station temperatures fetched by `available_by`: [(obs_time, temp)]."""
    out = []
    for r in con.execute(
        """SELECT obs_time, fetched_at, temp_c FROM pws_obs_multi
           WHERE airport_icao=? AND is_valid=1 AND temp_c IS NOT NULL AND obs_time>=? AND obs_time<?""",
        (icao, iso_z(lo), iso_z(hi)),
    ):
        t, fetched = parse_utc(r["obs_time"]), parse_utc(r["fetched_at"])
        if t is not None and fetched is not None and fetched <= available_by:
            out.append((t, float(r["temp_c"])))
    return out


# ----------------------------------------------------------------- features
def _mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def _day_max(by_valid, day_lo, day_hi):
    temps = [v["temp"] for t, v in by_valid.items() if day_lo <= t < day_hi and v["temp"] is not None]
    return max(temps) if temps else None


def _local_hour_values(by_valid, tz, day_lo, day_hi, key, h0, h1):
    return [v[key] for t, v in by_valid.items()
            if day_lo <= t < day_hi and h0 <= t.astimezone(tz).hour < h1 and v[key] is not None]


def build_features(con, icao, local_date, decision, primary_model, min_day_hours=18, at=None):
    """Features for one (station, market date, decision point). Never reads outcomes.

    `at` overrides the decision instant (used for live "what do we know right now" predictions).
    Returns None if there is no usable baseline. Otherwise a dict with `T`, `base`,
    `n_models`, and every name in ALL_FEATURES (None when unavailable).
    """
    airport = AIRPORT_BY_ICAO[icao]
    tz = ZoneInfo(airport["tz"])
    T = at if at is not None else decision_time_utc(airport["tz"], local_date, decision)
    day_lo, day_hi = local_day_bounds_utc(airport["tz"], local_date)

    fc = load_forecasts(con, icao, day_lo, day_hi, T)
    prim = fc.get(primary_model, {})
    # Need most of the local day covered by forecast knowledge, or the daily max is unreliable.
    if len({t for t in prim if prim[t]["temp"] is not None}) < min_day_hours:
        return None
    fc_max = _day_max(prim, day_lo, day_hi)
    obs_today = load_observations(con, icao, max(day_lo, T - timedelta(hours=30)), min(day_hi, T + timedelta(seconds=1)), T)
    obs_so_far = [o["temp"] for o in obs_today if day_lo <= o["t"] <= T]
    base = max([fc_max] + obs_so_far)  # an observed temperature is a hard floor for the day's max

    feats = {name: None for name in ALL_FEATURES}
    feats.update({"T": T, "base": base, "fc_max": fc_max, "n_models": len(fc),
                  "obs_max_so_far": max(obs_so_far) if obs_so_far else None})

    # ---- observations (recent window, independent of the market day)
    recent = load_observations(con, icao, T - timedelta(hours=6), T + timedelta(seconds=1), T)
    now_obs = recent[-1] if recent and (T - recent[-1]["t"]) <= timedelta(hours=2) else None
    if now_obs:
        if now_obs["dew"] is not None:
            feats["dew_depr"] = now_obs["temp"] - float(now_obs["dew"])
        u, v = wind_uv(now_obs["wspd"], now_obs["wdir"])
        feats["wind_u_obs"], feats["wind_v_obs"] = u, v
        ref = [o for o in recent if abs((o["t"] - (now_obs["t"] - timedelta(hours=3))).total_seconds()) <= 40 * 60]
        if ref:
            feats["trend_3h"] = (now_obs["temp"] - ref[0]["temp"]) / 3.0
        # how far today's observed temperature already departs from the forecast for the same hour
        hour = now_obs["t"].replace(minute=0, second=0, microsecond=0)
        if now_obs["t"].minute >= 30:
            hour += timedelta(hours=1)  # nearest forecast hour; forecast temperature is instantaneous
        near = prim.get(hour)
        if near is not None and near["temp"] is not None:
            feats["fc_now_err"] = now_obs["temp"] - near["temp"]

    # ---- forecast-derived (latest knowledge at T)
    rad = _local_hour_values(prim, tz, day_lo, day_hi, "rad", 0, 24)
    if len(rad) >= min_day_hours:
        feats["rad_sum_day"] = sum(rad) / 1000.0  # kWh/m² for the local day
        feats["rad_peak"] = max(rad)
    cl_am = _local_hour_values(prim, tz, day_lo, day_hi, "cloud", 6, 12)
    cl_pm = _local_hour_values(prim, tz, day_lo, day_hi, "cloud", 12, 18)
    feats["cloud_am"], feats["cloud_pm"] = _mean(cl_am), _mean(cl_pm)
    ws = _mean(_local_hour_values(prim, tz, day_lo, day_hi, "wspd", 11, 18))
    pairs = [(v["wspd"], v["wdir"]) for t, v in prim.items()
             if day_lo <= t < day_hi and 11 <= t.astimezone(tz).hour < 18 and v["wspd"] is not None and v["wdir"] is not None]
    if pairs:
        uv = [wind_uv(s, d) for s, d in pairs]
        feats["wind_u_fc"] = _mean([x[0] for x in uv])
        feats["wind_v_fc"] = _mean([x[1] for x in uv])
    feats["_wspd_fc"] = ws

    # ---- model disagreement
    maxes = {m: _day_max(rows, day_lo, day_hi) for m, rows in fc.items()}
    maxes = {m: v for m, v in maxes.items() if v is not None}
    if len(maxes) >= 2 and primary_model in maxes:
        others = [v for m, v in maxes.items() if m != primary_model]
        feats["model_diff"] = _mean(others) - maxes[primary_model]
        feats["model_spread"] = max(maxes.values()) - min(maxes.values())

    # ---- forecast revision: how the primary model's daily max moved over the last 12 hours
    prev = load_forecasts(con, icao, day_lo, day_hi, T - timedelta(hours=12)).get(primary_model, {})
    if len({t for t in prev if prev[t]["temp"] is not None}) >= min_day_hours:
        prev_max = _day_max(prev, day_lo, day_hi)
        if prev_max is not None:
            feats["revision_12h"] = fc_max - prev_max

    # ---- nearby stations vs the airport (only meaningful when PWS collection is enabled)
    if now_obs:
        near_pws = [t for (ot, t) in load_nearby(con, icao, T - timedelta(hours=1), T + timedelta(seconds=1), T)]
        if near_pws:
            feats["nearby_gradient"] = _mean(near_pws) - now_obs["temp"]
    return feats
