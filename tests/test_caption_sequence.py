import ast
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
BOT = ROOT / "bot.py"

from configured_installation import setUpModule

class CaptionSequenceRegression(unittest.TestCase):
    def test_bot_source_compiles(self):
        ast.parse(BOT.read_text(encoding="utf-8"))

    def test_episode_counter_is_after_second_format_in_delivery(self):
        source = BOT.read_text(encoding="utf-8")
        tree = ast.parse(source)
        delivery = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_caption_deliver")
        statements = delivery.body
        second_format_block = next(i for i, n in enumerate(statements) if isinstance(n, ast.For))
        loop = statements[second_format_block]
        loop_source = ast.get_source_segment(source, loop)
        self.assertIn("if index == 2:", loop_source)
        self.assertIn("_caption_build_episode_message()", loop_source)
        episode_block = loop_source.index("if index == 2:")
        episode_send = loop_source.index("_caption_build_episode_message()")
        self.assertLess(episode_block, episode_send)
        episode_builder = next(
            n for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "_caption_build_episode_message"
        )
        builder_source = ast.get_source_segment(source, episode_builder)
        self.assertIn("Episode ", builder_source)
        self.assertIn("count_token", builder_source)

if __name__ == "__main__":
    unittest.main()


class AdaptiveCaptionDelivery(unittest.TestCase):
    def test_styled_details_send_in_order_using_original_photo(self):
        from unittest.mock import patch
        import bot
        parsed, error = bot._caption_parse_input("‣ A & B\nᴇᴘɪꜱᴏᴅᴇꜱ — １２\n𝐒ᴇᴀsᴏɴ ┃ ０２\n━━━\nPlot <3")
        self.assertIsNone(error)
        with patch.object(bot, "_caption_tg_retry", return_value={"ok":True,"result":{"message_id":19}}) as tg:
            ok, notice = bot._caption_deliver(1, parsed, {"type":"photo","file_id":"original"})
            self.assertTrue(ok, notice)
            calls = [call.args for call in tg.call_args_list]
            self.assertEqual([method for method, _ in calls],
                             ["sendMessage","sendPhoto","pinChatMessage","sendPhoto","sendMessage","sendPhoto"])
            self.assertTrue(all(p["photo"] == "original" for m,p in calls if m == "sendPhoto"))
            self.assertIn("A &amp; B", calls[1][1]["caption"])
            self.assertIn("Plot &lt;3", calls[1][1]["caption"])
            self.assertIn("02", calls[0][1]["text"])

    def test_oversize_details_do_not_leave_orphan_heading(self):
        from unittest.mock import patch
        import bot
        parsed, _ = bot._caption_parse_input("Example\nSeason 3\nEpisodes: 12\nGenre: " + "x"*1050)
        with patch.object(bot, "_caption_tg_retry") as tg:
            self.assertFalse(bot._caption_deliver(1, parsed, {"type":"photo","file_id":"original"})[0])
            tg.assert_not_called()
