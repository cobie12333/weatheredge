"""Synthetic WeatherEdge data with a KNOWN planted signal, for testing the edge engine.

THIS IS NOT REAL WEATHER. It exists to answer two questions about the software:
  1. If a feature truly improves the forecast, does the engine detect it?
  2. If nothing helps, does the engine refrain from claiming that something does?

Truth for each day: actual_max = forecast_max + solar_effect * z(radiation) + noise.
Set solar_effect=0 AND obs_from_truth=False for the pure-noise control: with obs_from_truth=True the
METAR curve is drawn around the true max, so early-morning observations legitimately reveal the day's
forecast error (a real nowcast signal, which the engine should find).
"""
import math
import random
from datetime import date, datetime, timedelta, timezone

ICAO = "FACT"
TZ_OFFSET = 2  # Africa/Johannesburg, no DST
MODEL = "gfs_seamless"


def z(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def make(db, days=140, solar_effect=1.5, noise_sd=1.0, seed=1, start=date(2026, 1, 1),
         market_knows_solar=False, settled=True, with_market=True, write_second_model=True,
         obs_from_truth=True):
    """Fill a TempDB with `days` of data. Returns {date: truth} for assertions."""
    rnd = random.Random(seed)
    con = db.get_connection()
    truths = {}
    rad_all = []
    plans = []
    for i in range(days):
        d = start + timedelta(days=i)
        cloud = rnd.uniform(0, 100)
        rad_scale = 1.0 - 0.7 * cloud / 100.0
        plans.append((d, cloud, rad_scale))
        rad_all.append(rad_scale)
    mean_rs = sum(rad_all) / len(rad_all)
    sd_rs = math.sqrt(sum((x - mean_rs) ** 2 for x in rad_all) / len(rad_all))

    for d, cloud, rad_scale in plans:
        fc1 = 24 + 4 * math.sin(2 * math.pi * (d - start).days / 365) + rnd.gauss(0, 2.0)
        rev = rnd.gauss(0, 0.5)
        fc2 = fc1 + rev
        zs = (rad_scale - mean_rs) / sd_rs
        truth = fc2 + solar_effect * zs + rnd.gauss(0, noise_sd)
        truths[d] = truth
        local_midnight_utc = datetime(d.year, d.month, d.day, tzinfo=timezone.utc) - timedelta(hours=TZ_OFFSET)

        # ---- forecast vintages: V1 at D-1 12:00Z, V2 at D 00:00Z (the revised one)
        for fetched, fmax in ((local_midnight_utc - timedelta(hours=12), fc1), (local_midnight_utc - timedelta(hours=2), fc2)):
            for h in range(24):
                valid = local_midnight_utc + timedelta(hours=h)
                if valid < fetched:
                    continue
                lead = int((valid - fetched).total_seconds() // 3600)
                local_h = h
                temp = fmax - 8 + 8 * math.cos((local_h - 14) / 24 * 2 * math.pi) ** 1
                temp = min(temp, fmax) if local_h == 14 else temp
                rad = max(0.0, 900 * rad_scale * math.sin(math.pi * (local_h - 6) / 12)) if 6 <= local_h <= 18 else 0.0
                con.execute("""INSERT OR IGNORE INTO solar_forecast_multi
                    (station_id, fetched_at, valid_time, lead_hours, model, temp_c, shortwave_radiation_wm2,
                     cloud_cover_pct, wind_speed_10m_kmh, wind_direction_10m_deg, source)
                    VALUES (?,?,?,?,?,?,?,?,?,?, 'open_meteo')""",
                            (ICAO, z(fetched), z(valid), lead, MODEL, temp, rad, cloud, 10.0, 180.0))
                if write_second_model:
                    con.execute("""INSERT OR IGNORE INTO solar_forecast_multi
                        (station_id, fetched_at, valid_time, lead_hours, model, temp_c, shortwave_radiation_wm2,
                         cloud_cover_pct, wind_speed_10m_kmh, wind_direction_10m_deg, source)
                        VALUES (?,?,?,?,?,?,?,?,?,?, 'open_meteo')""",
                                (ICAO, z(fetched), z(valid), lead, "ecmwf_ifs025", temp + rnd.gauss(0, .6), rad, cloud, 10.0, 180.0))

        # ---- METARs, hourly at :00, whole degrees; received 3 minutes later
        obs_center = truth if obs_from_truth else fc2 + rnd.gauss(0, noise_sd)
        for h in range(24):
            t = local_midnight_utc + timedelta(hours=h)
            temp = round(obs_center - 8 + 8 * math.cos((h - 14) / 24 * 2 * math.pi))
            con.execute("""INSERT OR IGNORE INTO metar_multi
                (station_id, fetched_at, obs_time, receipt_time, temp_c, dewpoint_c, wind_dir_deg, wind_speed_kt, raw_metar)
                VALUES (?,?,?,?,?,?,?,?, 'SYNTH')""",
                        (ICAO, z(t + timedelta(minutes=3)), z(t), z(t + timedelta(minutes=3)), temp, temp - 6, 180, 8))

        con.execute("INSERT OR IGNORE INTO outcome_multi (station_id, logged_at, market_date, actual_max_c, source_url) VALUES (?,?,?,?,?)",
                    (ICAO, z(local_midnight_utc + timedelta(days=2)), d.isoformat(), float(round(truth)),
                     "https://settlement.example/" + d.isoformat() if settled else "provisional:synthetic"))

        if with_market:
            mu_mkt = fc2 + (solar_effect * zs if market_knows_solar else 0.0)
            _write_market(con, d, local_midnight_utc, mu_mkt, truth)
    con.commit()
    con.close()
    return truths


def _write_market(con, d, local_midnight_utc, mu_mkt, truth, sigma=1.6):
    """Snapshots at each decision time, buckets are whole degrees C, price = market's own probability."""
    snaps = [local_midnight_utc - timedelta(hours=6) - timedelta(minutes=10),   # D-1 18:00 local
             local_midnight_utc + timedelta(hours=6) - timedelta(minutes=10),
             local_midnight_utc + timedelta(hours=10) - timedelta(minutes=10),
             local_midnight_utc + timedelta(hours=13) - timedelta(minutes=10)]
    winner = round(truth)
    labels = [(f"{k}°C", k, k) for k in range(15, 35)] + [("14°C or below", None, 14), ("35°C or higher", 35, None)]
    for fetched in snaps:
        for label, lo, hi in labels:
            if lo is None:
                p = _norm_cdf((hi + .5 - mu_mkt) / sigma)
            elif hi is None:
                p = 1 - _norm_cdf((lo - .5 - mu_mkt) / sigma)
            else:
                p = _norm_cdf((lo + .5 - mu_mkt) / sigma) - _norm_cdf((lo - .5 - mu_mkt) / sigma)
            con.execute("""INSERT OR IGNORE INTO market_price_multi
                (station_id, market_date, fetched_at, bucket_label, yes_price_cents, no_price_cents, volume_usd, market_slug, raw_payload)
                VALUES (?,?,?,?,?,?,?,?, '{}')""",
                        (ICAO, d.isoformat(), z(fetched), label, 100 * p, 100 * (1 - p), 5000.0, "synthetic"))
    # final converged snapshot at end of the local day
    end = local_midnight_utc + timedelta(hours=23, minutes=50)
    for label, lo, hi in labels:
        hit = (lo is None and winner <= hi) or (hi is None and winner >= lo) or (lo is not None and hi is not None and winner == lo)
        con.execute("""INSERT OR IGNORE INTO market_price_multi
            (station_id, market_date, fetched_at, bucket_label, yes_price_cents, no_price_cents, volume_usd, market_slug, raw_payload)
            VALUES (?,?,?,?,?,?,?,?, '{}')""",
                    (ICAO, d.isoformat(), z(end), label, 99.0 if hit else 0.3, 1.0 if hit else 99.7, 5000.0, "synthetic"))
