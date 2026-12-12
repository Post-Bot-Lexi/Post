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
