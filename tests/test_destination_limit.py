import unittest
from unittest.mock import patch

import bot


class DestinationLimitTests(unittest.TestCase):
    def test_destination_add_allows_25_selectable_destinations(self):
        draft = {"id": "test", "created_by": 1}
        with patch.object(bot, "_resolve_post_target", side_effect=lambda target, kind: target):
            for number in range(25):
                ok, message = bot._destination_add(draft, "channel", str(-100000-number), title=f"Channel {number}")
                self.assertTrue(ok, message)
            self.assertEqual(len(bot._destination_targets(draft)), 26)  # fixed destination + 25 selected
            ok, message = bot._destination_add(draft, "channel", "-199999", title="Overflow")
            self.assertFalse(ok)
            self.assertIn("25", message)


if __name__ == "__main__":
    unittest.main()
