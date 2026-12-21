import unittest

from features import auto


class AutoMetadataTests(unittest.TestCase):
    def test_unicode_bold_small_caps_episode_quality(self):
        message = {"caption": "‣ Naruto Shippuden\n➥ 𝐒ᴇᴀsᴏɴ: 01\n➥ 𝐄ᴘɪsᴏᴅᴇ: 395\n➥ 𝐐ᴜᴀʟɪᴛʏ: 720p"}
        parsed = auto.parse_episode_metadata(message)
        self.assertEqual(parsed["season"], 1)
        self.assertEqual(parsed["episode"], 395)
        self.assertEqual(parsed["quality"], 720)
        self.assertEqual(parsed["anime"].casefold(), "naruto shippuden")

    def test_season_missing_on_either_endpoint_is_allowed(self):
        first = {"text": "Naruto Shippuden\nEpisode: 1"}
        last = {"text": "Naruto Shippuden\nSeason: 01\nEpisode: 12"}
        self.assertEqual(auto.validate_range(first, last)["season"], 1)

    def test_leading_zero_season_is_equivalent(self):
        first = {"text": "Naruto\nSeason: 1\nEpisode: 1"}
        last = {"text": "Naruto\nSeason: 01\nEpisode: 12"}
        self.assertEqual(auto.validate_range(first, last)["episode_count"], 12)

    def test_real_season_mismatch_is_rejected(self):
        first = {"text": "Naruto\nSeason: 1\nEpisode: 1"}
        last = {"text": "Naruto\nSeason: 6\nEpisode: 12"}
        with self.assertRaisesRegex(ValueError, "Season"):
            auto.validate_range(first, last)

    def test_episode_range_must_be_ascending(self):
        first = {"text": "Naruto\nEpisode: 12"}
        last = {"text": "Naruto\nEpisode: 1"}
        with self.assertRaisesRegex(ValueError, "chhota"):
            auto.validate_range(first, last)

    def test_quality_scanner_reports_missing_quality_without_guessing(self):
        messages = [
            {"message_id": 11, "caption": "Naruto\nEpisode: 1\nQuality: 480p"},
            {"message_id": 12, "caption": "Naruto\nEpisode: 1\nQuality: 720p"},
            {"message_id": 13, "caption": "Naruto\nEpisode: 2\nQuality: 480p"},
            {"message_id": 14, "caption": "Naruto\nEpisode: 2\nQuality: 720p"},
            {"message_id": 15, "caption": "Naruto\nEpisode: 2\nQuality: 1080p"},
        ]
        result = auto.scan_episode_messages(messages, 1, 2)
        self.assertEqual(result["missing"], {1: [1080]})
        self.assertEqual(result["episodes"][2], {480: 13, 720: 14, 1080: 15})

    def test_duplicate_episode_quality_is_rejected(self):
        messages = [
            {"message_id": 11, "caption": "Naruto\nEpisode: 1\nQuality: 480p"},
            {"message_id": 12, "caption": "Naruto\nEpisode: 1\nQuality: 480p"},
        ]
        with self.assertRaisesRegex(ValueError, "duplicate"):
            auto.scan_episode_messages(messages, 1, 1)

    def test_cancel_clears_only_transient_state(self):
        auto.start(12345)
        self.assertTrue(auto.cancel(12345))
        self.assertFalse(auto.cancel(12345))


if __name__ == "__main__":
    unittest.main()
