"""Compare first-seen METAR latency across independent public feeds.

This collector measures *our* first receipt time, not the provider's internal
publication timestamp. It never places orders and never treats PWS as METAR.
"""
import json
import re
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from .config.settings import HTTP_TIMEOUT_SECONDS, USER_AGENT
from .db import get_connection, log_collection_attempt, setup_logger, utc_now_iso

logger = setup_logger("metar_receipt_monitor")
ICAO = "FACT"
AWC_URL = "https://aviationweather.gov/api/data/metar?ids=FACT&format=json&hours=3"
SAWS_URL = "https://aviation.weathersa.co.za/utility/actuals/recent_actuals.php"
METAR_RE = re.compile(r"\b(?:METAR|SPECI)\s+FACT\s+\d{6}Z\s+[^=\r\n]*=?")

def parse_utc_stamp(raw):
    """Parse DDHHMMZ from a METAR using current UTC month/year as context."""
    match = re.search(r"\bFACT\s+(\d{2})(\d{2})(\d{2})Z", raw or "")
    if not match:
        return None
    now = datetime.now(timezone.utc)
    day, hour, minute = map(int, match.groups())
    # Try adjacent months to handle reports around a month boundary.
    for offset in (0, -1, 1):
        month_index = now.month - 1 + offset
        year = now.year + month_index // 12
        month = month_index % 12 + 1
        try:
            return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)
        except ValueError:
            continue
    return None

def find_metars(payload):
    """Extract raw FACT METAR strings from common JSON/list/dict payloads."""
    found = set()
    def walk(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if isinstance(item, str) and key.lower() in {"rawob", "raw", "metar", "message", "report"}:
                    for match in METAR_RE.findall(item):
                        found.add(match.strip())
                else:
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, str):
            for match in METAR_RE.findall(value):
                found.add(match.strip())
    walk(payload)
    return sorted(found)

def _request_awc():
    req = urllib.request.Request(AWC_URL, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as response:
        return json.loads(response.read().decode("utf-8"))

def _request_saws():
    body = urllib.parse.urlencode({
        "action": "fetch", "icaos[]": ICAO, "type": "metar",
        "yyggggtime": "0", "includesigmet": "false",
    }).encode("utf-8")
    req = urllib.request.Request(
        SAWS_URL, data=body,
        headers={"User-Agent": USER_AGENT, "Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as response:
        raw = response.read().decode("utf-8", errors="replace")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw

def run():
    con = get_connection()
    total = 0
    errors = []
    try:
        feeds = (("aviationweather.gov", _request_awc), ("saws_awc", _request_saws))
        for source, fetch in feeds:
            fetched_at = datetime.now(timezone.utc)
            try:
                payload = fetch()
                reports = find_metars(payload)
                if not reports:
                    raise ValueError("No FACT METAR found in response; response format may have changed")
                for raw in reports:
                    observed_at = parse_utc_stamp(raw)
                    if observed_at is None:
                        continue
                    latency = (fetched_at - observed_at).total_seconds()
                    cur = con.execute(
                        """INSERT OR IGNORE INTO metar_feed_receipt
                           (station_id, source, raw_metar, obs_time, first_seen_at,
                            latency_seconds)
                           VALUES (?, ?, ?, ?, ?, ?)""",
                        (ICAO, source, raw, observed_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                         fetched_at.strftime("%Y-%m-%dT%H:%M:%SZ"), latency),
                    )
                    total += max(cur.rowcount, 0)
                con.commit()
                logger.info("%s returned %s FACT report(s)", source, len(reports))
            except Exception as exc:
                errors.append("%s: %s" % (source, exc))
                logger.warning("%s feed failed: %s", source, exc)
        log_collection_attempt(con, "metar_receipt_monitor", not errors, rows_written=total,
                               error_msg="; ".join(errors)[:300] or None)
        return total
    finally:
        con.close()

if __name__ == "__main__":
    run()
