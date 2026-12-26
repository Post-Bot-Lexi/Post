import unittest
from features import auto


from configured_installation import setUpModule

class AutoMetadataTests(unittest.TestCase):
    def test_season_parser_accepts_small_caps_and_leading_zero(self):
        self.assertEqual(auto._season_number("➥ 𝐒ᴇᴀsᴏɴ: 01"), 1)
        self.assertEqual(auto._season_number("Season: 1"), 1)
        self.assertEqual(auto._season_number("Season 06"), 6)

    def test_episode_parser_accepts_unicode_bold_and_small_caps(self):
        self.assertEqual(auto._episode_number("➥ 𝐄ᴘɪsᴏᴅᴇ: 395"), 395)
        self.assertEqual(auto._episode_number("Episode 0395"), 395)

    def test_quality_parser_prefers_quality_field_and_rejects_ambiguity(self):
        self.assertEqual(auto._quality("Audio: HD Audio\nQuality: 480p [SD]"), "480")
        self.assertEqual(auto._quality("Audio: HD Audio\nQuality: HD"), "720")
        self.assertEqual(auto._quality("Quality: 720p [HD]"), "720")
        self.assertEqual(auto._quality("Quality: 1080p [FHD]"), "1080")
        self.assertIsNone(auto._quality("Quality: 480p / 720p / 1080p"))
        self.assertIsNone(auto._quality("Quality: 720p\nQuality: 1080p"))

    def test_missing_season_is_not_a_source_validation_error(self):
        job = {
            "first_episode": 395,
            "last_episode": 396,
            "anime_name": "Naruto Shippuden",
            "parsed_details": {"season": "01"},
        }
        analysed = {
            "episode": 395,
            "quality": "480",
            "season": None,
            "anime_name": "Naruto Shippuden",
            "message": {"video": {"file_id": "video-file"}},
        }
        self.assertEqual(auto._validate_source_metadata(job, analysed), "")

    def test_season_mismatch_is_rejected_after_normalisation(self):
        job = {
            "first_episode": 395,
            "last_episode": 396,
            "anime_name": "Naruto Shippuden",
            "parsed_details": {"season": "01"},
        }
        analysed = {
            "episode": 396,
            "quality": "1080",
            "season": 6,
            "anime_name": "Naruto Shippuden",
            "message": {"video": {"file_id": "video-file"}},
        }
        self.assertIn("Season mismatch", auto._validate_source_metadata(job, analysed))

    def test_season_s01e395_shorthand_is_supported(self):
        self.assertEqual(auto._season_number("S01E395"), 1)
        self.assertEqual(auto._season_number("s06e002"), 6)

    def test_season_one_and_zero_one_are_equivalent(self):
        job = {
            "first_episode": 1,
            "last_episode": 2,
            "anime_name": "Naruto Shippuden",
            "parsed_details": {"season": "01"},
        }
        analysed = {
            "episode": 1,
            "quality": "480",
            "season": 1,
            "anime_name": "Naruto Shippuden",
            "message": {"video": {"file_id": "video-file"}},
        }
        self.assertEqual(auto._validate_source_metadata(job, analysed), "")


class AutoCaptionEntityTests(unittest.TestCase):
    def test_html_caption_formats_keep_bold_italic_monospace_and_expandable_quotes(self):
        source = "<blockquote expandable><b><i>Season 01</i></b> <code>Episode 395</code></blockquote>"
        text, entities = auto._html_to_entities(source)
        self.assertEqual(text, "Season 01 Episode 395")
        types = {entity["type"] for entity in entities}
        self.assertTrue({"expandable_blockquote", "bold", "italic", "code"}.issubset(types))

    def test_caption_artifacts_use_injected_caption_builder_and_episode_token(self):
        parsed = {"season": "01", "season_display": "01"}
        original = (
            auto._CAPTION_PARSE, auto._CAPTION_BUILD, auto._CAPTION_ESCAPE,
            auto._CAPTION_BUTTONS, auto._CAPTION_SEASON_BUILDER,
            auto._CAPTION_EPISODE_BUILDER,
        )
        try:
            auto.set_caption_engine(
                lambda raw: (parsed, None),
                lambda value: [
                    "<b>Details</b>",
                    "<b>Episode {0count} · {qualityD}</b>",
                    "<blockquote><b>Episode {0count}</b></blockquote>",
                ],
                lambda value: str(value),
                {"inline_keyboard": []},
                lambda parsed: "<b><i>Season: " + str(parsed["season_display"]) + "</i></b>",
                lambda token: "<b><i>Episode " + str(token) + "</i></b>",
            )
            job = {
                "parsed_details": parsed,
                "first_episode": 395,
                "first_episode_display": "395",
            }
            result = auto._caption_artifacts(job)
            self.assertIn("{395count}", result["change_caption"])
            self.assertIn("{395count}", result["anime_text"])
            self.assertIn("01", result["season_text"])
        finally:
            auto.set_caption_engine(*original)


if __name__ == "__main__":
    unittest.main()
