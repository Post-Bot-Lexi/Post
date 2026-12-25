import unittest

import bot


class FontMenuTests(unittest.TestCase):
    def test_font_catalogue_is_exactly_one_page_of_26(self):
        self.assertEqual(len(bot.FONT_STYLES), 26)
        self.assertEqual(len(bot._font_page_styles(1)), 26)
        self.assertEqual(len(bot._font_page_styles(2)), 26)
        self.assertEqual(bot.FONT_TOTAL_PAGES, 1)

    def test_font_ids_and_rendered_styles_are_unique(self):
        ids = [style_id for style_id, _ in bot.FONT_STYLES]
        self.assertEqual(len(ids), len(set(ids)))
        rendered = [bot.font_convert("Post", style_id) for style_id in ids]
        self.assertEqual(len(rendered), len(set(rendered)))

    def test_font_picker_has_26_styles_and_no_pagination_controls(self):
        rows = bot._font_keyboard(1)
        self.assertEqual(sum(len(row) for row in rows[:-1]), 26)
        self.assertTrue(all(len(row) == 2 for row in rows[:13]))
        self.assertEqual(len(rows), 14)
        self.assertEqual(rows[-1][0]["callback_data"], "root")
        self.assertFalse(any(str(button.get("callback_data", "")).startswith("font_page:")
                             for row in rows for button in row))

    def test_bold_label_is_plain_bold_while_conversion_stays_bold_underlined(self):
        self.assertEqual(bot._font_button_label("𝗕𝗼𝗹𝗱 — Bold", "26"), "Bold")
        converted = bot.font_convert("Bold", "26")
        self.assertNotEqual(converted, "Bold")
        self.assertTrue(any(ord(char) == 0x0332 for char in converted))

    def test_root_menu_is_shared_by_start_and_admin_entry_points(self):
        admin_rows = bot.root_menu_rows(True)
        callbacks = [button["callback_data"] for row in admin_rows for button in row]
        self.assertNotIn("admin_feature:scan", callbacks)
        self.assertNotIn("admin_feature:export", callbacks)
        self.assertIn("admin_feature:auto", callbacks)
        self.assertNotIn("admin_feature:drafts", callbacks)
        self.assertEqual(bot.root_menu_rows(False), [
            [bot.btn("FONT", "font"), bot.btn("POST", "post")]
        ])

    def test_font_button_uses_the_style_name_not_hello_sample(self):
        label = bot._font_button_label("𝐇𝐞𝐥𝐥𝐨 — Serif Bold", "1")
        self.assertEqual(label, bot.font_convert("Serif Bold", "1"))
        self.assertNotIn("Hello", label)

    def test_global_action_button_colors(self):
        self.assertEqual(bot.btn("Back")["style"], "primary")
        self.assertEqual(bot.btn("Go Back")["style"], "primary")
        self.assertEqual(bot.btn("Proceed")["style"], "success")
        self.assertEqual(bot.btn("Success")["style"], "success")
        self.assertEqual(bot.btn("Cancel")["style"], "danger")
        self.assertEqual(bot.btn("Delete Draft")["style"], "danger")
        self.assertEqual(bot.btn("Remove User")["style"], "danger")

    def test_raw_inline_keyboards_receive_the_same_action_colors(self):
        keyboard = bot.kb([
            [{"text": "Back", "callback_data": "back"}],
            [{"text": "Proceed", "callback_data": "proceed"}],
            [{"text": "Delete", "callback_data": "delete"}],
        ])["inline_keyboard"]
        self.assertEqual(keyboard[0][0]["style"], "primary")
        self.assertEqual(keyboard[1][0]["style"], "success")
        self.assertEqual(keyboard[2][0]["style"], "danger")


if __name__ == "__main__":
    unittest.main()
