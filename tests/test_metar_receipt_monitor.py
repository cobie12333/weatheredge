import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from weatheredge import metar_receipt_monitor as monitor


class MetarReceiptMonitorTests(unittest.TestCase):
    def test_parse_utc_stamp(self):
        with patch.object(monitor, "datetime") as mocked:
            mocked.now.return_value = datetime(2026, 12, 30, 16, 0, tzinfo=timezone.utc)
            mocked.side_effect = lambda *a, **kw: datetime(*a, **kw)
            stamp = monitor.parse_utc_stamp(
                "METAR FACT 301400Z 32018KT CAVOK 26/14 Q1011="
            )
        self.assertEqual(stamp, datetime(2026, 12, 30, 14, 0, tzinfo=timezone.utc))

    def test_find_metars_in_awc_style_json(self):
        payload = [{
            "icaoId": "FACT",
            "rawOb": "METAR FACT 301400Z 32018KT CAVOK 26/14 Q1011=",
        }]
        reports = monitor.find_metars(payload)
        self.assertEqual(len(reports), 1)
        self.assertIn("301400Z", reports[0])

    def test_ignores_other_airports(self):
        payload = {"raw": "METAR FAPE 301400Z 00000KT CAVOK 20/10 Q1015="}
        self.assertEqual(monitor.find_metars(payload), [])


if __name__ == "__main__":
    unittest.main()
