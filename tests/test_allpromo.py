import threading
import unittest
from unittest.mock import patch

from features import allpromo


class AllPromoParsingTests(unittest.TestCase):
    def test_accepts_signed_and_unsigned_ids_and_deduplicates_without_limit(self):
        values = ",".join(str(value) for value in range(1, 1501))
        parsed = allpromo._parse_chat_ids("-926, 926, -100123, " + values)
        self.assertEqual(parsed[:3], [-926, 926, -100123])
        self.assertEqual(len(parsed), 1502)
        self.assertEqual(len(set(parsed)), len(parsed))

    def test_rejects_empty_zero_and_non_numeric_tokens(self):
        for value in ("", "1,,2", "abc,2", "0"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    allpromo._parse_chat_ids(value)


class AllPromoCopyTests(unittest.TestCase):
    def test_copy_payload_preserves_original_inline_keyboard_labels_and_styles(self):
        keyboard = {"inline_keyboard": [[
            {"text": "ᴅᴏᴡɴʟᴏᴀᴅ", "url": "https://example.com", "style": "success"},
            {"text": "Open", "callback_data": "open"},
        ]]}
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 99}}
        status, error = allpromo._copy_one(fake_tg, 12345, 77, -100456, keyboard, threading.Event())
        self.assertEqual((status, error), ("ok", ""))
        self.assertEqual(calls[0][0], "copyMessage")
        copied_keyboard = calls[0][1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(
            [[{key: value for key, value in button.items() if key != "_preserve_button_content"} for button in row]
             for row in copied_keyboard],
            keyboard["inline_keyboard"],
        )
        self.assertTrue(all(button["text"] in {"ᴅᴏᴡɴʟᴏᴀᴅ", "Open"} for row in copied_keyboard for button in row))

    def test_copy_one_retries_only_explicit_flood_wait(self):
        calls = []
        def fake_tg(method, payload):
            calls.append(method)
            if len(calls) == 1:
                return {"ok": False, "error_code": 429, "parameters": {"retry_after": 0}}
            return {"ok": True, "result": {"message_id": 101}}
        with patch.object(threading.Event, "wait", return_value=False):
            status, error = allpromo._copy_one(fake_tg, 12345, 77, -100456, None, threading.Event())
        self.assertEqual(status, "ok")
        self.assertEqual(calls, ["copyMessage", "copyMessage"])

    def test_one_source_message_is_copied_exactly_once_to_each_selected_chat(self):
        uid = 54321
        calls = []
        state = {"step": "sending", "cancel_event": threading.Event(), "bot_messages": []}
        allpromo._STATES[uid] = state

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": 900 + len(calls)}}
            return {"ok": True}

        try:
            with patch.object(allpromo, "_panel"):
                allpromo._run_delivery(fake_tg, uid, state, 77, [-1001, -1002, 926], None)
            copies = [payload for method, payload in calls if method == "copyMessage"]
            self.assertEqual([payload["chat_id"] for payload in copies], [-1001, -1002, 926])
            self.assertTrue(all(payload["from_chat_id"] == uid and payload["message_id"] == 77 for payload in copies))
            self.assertEqual(len(copies), 3)
            self.assertEqual(state["step"], "finished")
        finally:
            allpromo._STATES.pop(uid, None)

    def test_panel_and_prompts_use_required_italic_and_heading_markup(self):
        self.assertEqual(
            allpromo._panel_text("Line one\\nLine two"),
            "<b><u>ALL PROMO</u></b>\\n\\n<i>Line one&amp;#10;Line two</i>".replace("&amp;#10;", "\\n"),
        )

    def test_copy_one_does_not_retry_ambiguous_or_permanent_failures(self):
        calls = []
        def fake_tg(method, payload):
            calls.append(method)
            return {"ok": False, "error_code": 400, "description": "Bad Request"}
        status, error = allpromo._copy_one(fake_tg, 12345, 77, -100456, None, threading.Event())
        self.assertEqual(status, "failed")
        self.assertEqual(calls, ["copyMessage"])


if __name__ == "__main__":
    unittest.main()
