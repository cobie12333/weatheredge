#!/usr/bin/env python3
"""Run the WeatherEdge live collection loop."""

import os
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .airports import AIRPORTS
from .config.settings import BASE_DIR, MARKET_POLL_MINUTES_DAYTIME, MARKET_POLL_MINUTES_NIGHT, METAR_POLL_MINUTES
from .db import get_connection, log_collection_attempt, setup_logger
from . import edge_engine
from . import market_collector
from . import multi_metar_collector
from . import outcomes
from . import pws_discovery
from . import pws_multi_collector
from . import pws_rapid_collector
from . import solar_capture

logger = setup_logger("live_runner")
SOLAR_SLOT_SECONDS = 6 * 60 * 60
SOLAR_RETRY_SECONDS = 30 * 60
REPORT_DIR = os.path.join(BASE_DIR, "reports")
EDGE_REPORT_SECONDS = 24 * 60 * 60


def solar_capture_due(wall_time, last_slot, last_rows, last_attempt, mono):
    """(due, slot). Fixed UTC six-hour slots; a run that stored nothing is retried after 30 minutes."""
    slot = int(wall_time // SOLAR_SLOT_SECONDS)
    retry = last_rows == 0 and mono - last_attempt >= SOLAR_RETRY_SECONDS
    return (slot != last_slot or retry), slot


def _minutes_for_market(airport):
    hour = datetime.now(ZoneInfo(airport["tz"])).hour
    return MARKET_POLL_MINUTES_DAYTIME if 6 <= hour < 20 else MARKET_POLL_MINUTES_NIGHT


def _safe(name, fn, *args, **kwargs):
    """Run one collector; log and survive any exception so the loop keeps going."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        logger.exception("collector %s crashed", name)
        try:
            con = get_connection()
            try:
                log_collection_attempt(con, name, False, error_msg=f"crash: {type(exc).__name__}: {exc}"[:300])
            finally:
                con.close()
        except Exception:
            logger.exception("could not record failure of %s", name)
        return None


def run_forever():
    last_metar = 0.0
    last_market = {a["icao"]: 0.0 for a in AIRPORTS}
    last_market_close = {a["icao"]: 0.0 for a in AIRPORTS}
    last_edge_report = time.monotonic() - EDGE_REPORT_SECONDS + 15 * 60  # first report ~15 min after start
    last_pws = 0.0
    last_pws_rapid = 0.0
    last_pws_discovery = 0.0
    last_solar_slot = None  # UTC six-hour slot of the last completed solar/forecast capture
    last_solar_attempt = 0.0
    last_solar_rows = 1
    last_outcomes = 0.0

    while True:
        now = time.monotonic()

        if now - last_metar >= METAR_POLL_MINUTES * 60:
            logger.info("polling multi-airport METAR")
            _safe("multi_metar", multi_metar_collector.run)
            last_metar = now

        for airport in AIRPORTS:
            icao = airport["icao"]
            interval = _minutes_for_market(airport) * 60
            if now - last_market[icao] >= interval:
                logger.info("polling market %s", icao)
                _safe(f"market:{icao}", market_collector.run, icao=icao)
                last_market[icao] = now
            # market_collector only ever polls the CURRENT local date, so without this the final
            # (resolved) prices of a market are never captured after local midnight.
            if now - last_market_close[icao] >= 60 * 60:
                yesterday = datetime.now(ZoneInfo(airport["tz"])).date() - timedelta(days=1)
                _safe(f"market_close:{icao}", market_collector.run, target_date=yesterday, icao=icao)
                last_market_close[icao] = now

        if now - last_pws_discovery >= 6 * 60 * 60:
            logger.info("discovering nearby PWS")
            _safe("pws_discovery", pws_discovery.run)
            last_pws_discovery = now

        if now - last_pws >= 5 * 60:
            logger.info("polling live PWS")
            _safe("pws_multi", pws_multi_collector.run)
            last_pws = now

        if now - last_pws_rapid >= 15 * 60:
            logger.info("polling PWS rapid 24h history")
            _safe("pws_rapid", pws_rapid_collector.run)
            last_pws_rapid = now

        # Forecast vintages (temperature, solar, cloud, wind; every configured model) come from ONE
        # Open-Meteo request per airport. Capture is aligned to fixed UTC six-hour slots so a restart
        # does not shift the sampling phase relative to model runs; a run that stored nothing is
        # retried after 30 minutes (inserts are idempotent).
        due, slot = solar_capture_due(time.time(), last_solar_slot, last_solar_rows, last_solar_attempt, now)
        if due:
            logger.info("capturing forecast vintages (temperature + solar), slot=%s", slot)
            rows = _safe("solar_capture", solar_capture.run)
            last_solar_rows = 0 if rows is None else rows
            last_solar_attempt = now
            last_solar_slot = slot

        if now - last_edge_report >= EDGE_REPORT_SECONDS:
            logger.info("running edge evaluation report (read-only)")
            _safe("edge_report", edge_engine.run, stations=tuple(a["icao"] for a in AIRPORTS),
                  out=os.path.join(REPORT_DIR, "edge_report.json"),
                  markdown=os.path.join(REPORT_DIR, "edge_report.md"))
            last_edge_report = now

        if now - last_outcomes >= 60 * 60:
            logger.info("filling provisional outcomes")
            _safe("outcomes", outcomes.run)
            last_outcomes = now

        time.sleep(10)


if __name__ == "__main__":
    try:
        run_forever()
    except KeyboardInterrupt:
        logger.info("live runner stopped")
