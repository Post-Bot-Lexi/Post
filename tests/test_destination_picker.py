import unittest

from features import destination_picker as destination_picker


class DestinationPickerTests(unittest.TestCase):
    def test_keyboard_has_two_chat_types_and_optional_confirm(self):
        state = {"request_id": 123}
        keyboard = destination_picker.keyboard(state)
        self.assertEqual(
            [[button["text"] for button in row] for row in keyboard["keyboard"]],
            [["Cʜᴀɴɴᴇʟ", "Gʀᴏᴜᴘ"], ["ᴄᴏɴғɪʀᴍ"]],
        )
        self.assertFalse(keyboard["one_time_keyboard"])
        self.assertEqual(
            keyboard["keyboard"][0][0]["request_chat"]["user_administrator_rights"],
            {"can_manage_chat": True},
        )
        self.assertEqual(
            keyboard["keyboard"][0][1]["request_chat"]["user_administrator_rights"],
            {"can_manage_chat": True},
        )
        self.assertEqual(destination_picker.selected_kind(state, 123), "channel")
        self.assertEqual(destination_picker.selected_kind(state, 124), "group")

    def test_request_ids_remain_stable_across_keyboard_refreshes(self):
        state = {}
        first = destination_picker.keyboard(state)
        second = destination_picker.keyboard(state)
        self.assertEqual(first, second)

    def test_failed_edit_preserves_original_message(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "editMessageText":
                return {"ok": False, "description": "message can't be edited"}
            if method == "sendMessage":
                return {"ok": True, "result": {"message_id": 88}}
            return {"ok": True}
        state = {"destination_prompt_id": 77, "progress_message_id": 77, "bot_messages": [77]}
        result = destination_picker.show(fake_tg, 123, state, "Added target", [], "destination_prompt_id", "bot_messages")
        self.assertFalse(result["ok"])
        self.assertEqual(state["progress_message_id"], 77)
        self.assertEqual(state["bot_messages"], [77])
        self.assertEqual([method for method, _ in calls], ["editMessageText"])

    def test_picker_panel_is_separate_from_keyboard_anchor_and_editable(self):
        calls = []
        state = {}
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "sendMessage":
                return {"ok": True, "result": {"message_id": 100 + len(calls)}}
            if method == "editMessageText":
                return {"ok": True, "result": {"message_id": payload["message_id"]}}
            return {"ok": True}
        destination_picker.show(fake_tg, 123, state, "Initial", [], "destination_prompt_id", "bot_messages")
        panel_send = next(p for m, p in calls if m == "sendMessage" and p.get("parse_mode") == "HTML")
        keyboard_send = next(p for m, p in calls if m == "sendMessage" and "reply_markup" in p)
        self.assertNotIn("reply_markup", panel_send)
        self.assertEqual(keyboard_send["reply_markup"]["keyboard"][0][0]["text"], "Cʜᴀɴɴᴇʟ")
        self.assertEqual(keyboard_send["text"], "<i>Select a option below.👇</i>")
        self.assertEqual(keyboard_send["parse_mode"], "HTML")
        self.assertEqual(len(state["bot_messages"]), 2)
        calls.clear()
        destination_picker.show(fake_tg, 123, state, "Added destination", [{"title": "Target"}], "destination_prompt_id", "bot_messages")
        self.assertEqual([m for m, _ in calls], ["editMessageText"])
        self.assertEqual(calls[0][1]["message_id"], state["destination_prompt_id"])
        self.assertIn("Target", calls[0][1]["text"])

    def test_prompt_lists_destinations_without_exposing_chat_ids(self):
        rendered = destination_picker.prompt_text(
            "Select a destination",
            [{"id": -100123, "title": "My Channel"}],
        )
        self.assertIn("My Channel", rendered)
        self.assertNotIn("-100123", rendered)
        self.assertIn("DESTINATION SELECTION", rendered)
        self.assertNotIn("Select and verify", rendered)


class UniversalPickerTests(unittest.TestCase):
    def test_chat_ids_and_links_require_access_and_normalize(self):
        for value in ("-1001234567890", "1234567890", "1001234567890",
                      "https://t.me/c/1234567890/14/123?single", "t.me/NewsChat/23"):
            with self.subTest(value=value):
                calls = []

                def tg(method, payload):
                    calls.append((method, payload))
                    if method == "getChat":
                        return {"ok": True, "result": {"id": -1001234567890, "title": "News", "type": "supergroup"}}
                    return {"ok": True, "result": {"status": "administrator", "can_manage_chat": True}}

                state = {}
                result = destination_picker.selection(tg, 99, state, {"text": value})
                self.assertEqual([m for m, _ in calls], ["getChat", "getChatMember"])
                self.assertEqual(calls[0][1]["chat_id"], "@NewsChat" if "NewsChat" in value else -1001234567890)
                self.assertEqual(result["chat_id"], -1001234567890)
                self.assertEqual(result["request_id"], state["request_ids"]["group"])

    def test_private_chat_and_unmanaged_group_fail_closed(self):
        for kind in ("private", "group", "supergroup", "channel"):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                def tg(method, payload):
                    return {"ok": True, "result": {"id": -10042, "type": kind, "status": "member"}}
                destination_picker.selection(tg, 42, {}, {"text": "t.me/SampleChat"})

    def test_exact_opening_order_and_two_chat_options(self):
        from features import addadmin
        for markup in (destination_picker.keyboard({}, confirm=False), addadmin._chat_picker()):
            choices = [b for row in markup["keyboard"] for b in row if b.get("request_chat")]
            self.assertEqual([b["text"] for b in choices], ["Cʜᴀɴɴᴇʟ", "Gʀᴏᴜᴘ"])
            self.assertEqual([b["request_chat"]["chat_is_channel"] for b in choices], [True, False])
            self.assertNotIn("request_users", str(markup))
            self.assertTrue(all(b["request_chat"]["user_administrator_rights"]["can_manage_chat"] for b in choices))

    def test_dismiss_fallback_uses_only_rejected_text_and_cleans_anchor(self):
        calls = []

        def tg(method, payload):
            calls.append((method, payload))
            if payload.get("text") == "\u2063":
                return {"ok": False, "error_code": 400, "description": "Bad Request: message text is empty"}
            return {"ok": True, "result": {"message_id": 909}}

        state = {"destination_keyboard_message_id": 808, "bot_messages": [707, 808]}
        self.assertTrue(destination_picker.dismiss(tg, 1, state))
        self.assertEqual([p["text"] for m, p in calls if m == "sendMessage"], ["\u2063", "..."])
        self.assertEqual([p["message_id"] for m, p in calls if m == "deleteMessage"], [909, 808])
        self.assertEqual(state["bot_messages"], [707])

    def test_no_anchor_after_failed_first_message_or_retry_on_unknown_close(self):
        from unittest.mock import Mock
        tg = Mock(return_value={"ok": False, "description": "Read timed out"})
        self.assertFalse(destination_picker.show(tg, 7, {})["ok"])
        tg.assert_called_once()
        tg.reset_mock()
        self.assertFalse(destination_picker.dismiss(tg, 7))
        tg.assert_called_once()


if __name__ == "__main__":
    unittest.main()
