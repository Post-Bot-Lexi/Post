import unittest
from unittest.mock import patch

import bot


class InlineKeyboardEditTests(unittest.TestCase):
    def test_replaces_keyboard_in_place_without_delete_or_resend(self):
        rows = [[{"text": "Next", "callback_data": "next"}]]
        with (
            patch.object(bot, "_panel_uid_for_chat", return_value=123),
            patch.object(bot, "_active_panel_for_chat", return_value=None),
            patch.object(bot, "kb", return_value={"inline_keyboard": rows}),
            patch.object(bot, "tg", return_value={"ok": True}) as tg,
        ):
            result = bot.edit(123, 456, "Next page", rows)

        self.assertTrue(result["ok"])
        self.assertEqual(tg.call_count, 1)
        self.assertEqual(tg.call_args.args[0], "editMessageText")
        self.assertEqual(tg.call_args.args[1]["reply_markup"], {"inline_keyboard": rows})

    def test_keyboard_free_page_removes_old_inline_buttons(self):
        with (
            patch.object(bot, "_panel_uid_for_chat", return_value=123),
            patch.object(bot, "_active_panel_for_chat", return_value=None),
            patch.object(bot, "tg", return_value={"ok": True}) as tg,
        ):
            result = bot.edit(123, 456, "No buttons")

        self.assertTrue(result["ok"])
        self.assertEqual(
            tg.call_args.args[1]["reply_markup"],
            {"inline_keyboard": []},
        )


if __name__ == "__main__":
    unittest.main()
