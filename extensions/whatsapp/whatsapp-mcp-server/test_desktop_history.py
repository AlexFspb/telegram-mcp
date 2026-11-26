import unittest

from desktop_history import _latest_anchor


class DesktopHistoryTests(unittest.TestCase):
    def test_latest_valid_received_key(self):
        prefix = "false_1234@g.us_"
        records = {
            prefix + "IMAGE1111_sender@lid": (1, 1000),
            prefix + "GROUP1234": (2, 1200),
            prefix + "DELETED111": (3, None),
            prefix + "FUTURE1111": (4, 9999),
            prefix + "invalid": (5, 1201),
        }
        self.assertEqual(
            _latest_anchor(prefix, records, now=1205),
            {"id": "GROUP1234", "timestamp": 1200},
        )
