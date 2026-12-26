import unittest

from features.caption_details import parse


class SeasonDetails(unittest.TestCase):
    def test_decorated_mixed_fields(self):
        text = ("> ‣ Mashle: Magic and Muscles\n༺━━━━━━━━━━━━━━༻\n"
                "✨ ʟᴀɴɢᴜᴀɢᴇ - ʜɪɴᴅɪ\n🍿 ᴇᴘɪꜱᴏᴅᴇꜱ - １２\n"
                "➥ 𝐒ᴇᴀsᴏɴ: ۰۲ Complete\n━━━\nSeason 3 is coming soon.")
        result, error = parse(text)
        self.assertIsNone(error)
        self.assertEqual(result["title"], "Mashle: Magic and Muscles")
        self.assertEqual(result["season"], "02")
        self.assertEqual(result["episodes"], "12")
        self.assertEqual(result["synopsis"], "Season 3 is coming soon.")
        self.assertIn("🍿 ᴇᴘɪꜱᴏᴅᴇꜱ - １２", result["fields"])

    def test_flexible_layouts(self):
        for season, episodes in (("S²", "EP 12"), ("Season No. #2","Episodes: 01–12"),
                ("𝕊𝕖𝕒𝕤𝕠𝕟 ┃ ②", "Ｔｏｔａｌ ＥＰＳ：１２"),
                ("S e a s o n ➜ 2", "𝐄𝐩𝐢𝐬𝐨𝐝𝐞𝐬 → 12 [38]"),
                ("S\u200beason:\n2", "E̲p̲s̲: १२")):
            with self.subTest(season=season):
                details, error = parse(f"Title'-\n‣ Hunter x Hunter\n{episodes}\n{season}")
                self.assertIsNone(error)
                self.assertEqual((details["title"], details["season"], details["episodes"]),
                                 ("Hunter x Hunter", "2", "12"))

    def test_missing_or_conflicting_input(self):
        for sample in ("Series\nEpisode 12", "Series\nSeason 2\nYear 2020",
                       "Show\nSeason: 3\nSeason: 2\nEpisode: 5",
                       "Series\nSeason: 2\nEpisode: 2\nEpisode: 4",
                       "Show\nSeason: 2\nMovie: 1\nEpisode: 1"):
            self.assertIsNone(parse(sample)[0])

    def test_single_line_details(self):
        parsed, error = parse("Anime: One Piece\nSeason: IV | Episodes: 12")
        self.assertIsNone(error)
        self.assertEqual((parsed["title"], parsed["season"], parsed["episodes"]), ("One Piece", "4", "12"))

    def test_movie_without_count(self):
        result, error = parse("Example\n𝐌ᴏᴠɪᴇ — A & B\n𝐃ᴜʀᴀᴛɪᴏɴ: 1h 30m")
        self.assertIsNone(error)
        self.assertTrue(result["is_movie"])
        self.assertEqual(result["season"], "A & B")
        self.assertEqual(result["episodes"], "01")
