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
