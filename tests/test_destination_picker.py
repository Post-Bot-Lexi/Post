import unittest

from features import destination_picker as destination_picker


class DestinationPickerTests(unittest.TestCase):
    def test_keyboard_is_the_same_fixed_four_button_layout(self):
        state = {"request_id": 123}
        keyboard = destination_picker.keyboard(state)
        self.assertEqual(
            [[button["text"] for button in row] for row in keyboard["keyboard"]],
            [["CHANNEL", "GROUP"], ["CONFIRM"]],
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

    def test_failed_edit_deletes_stale_picker_and_creates_single_replacement(self):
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
        self.assertTrue(result["ok"])
        self.assertEqual(state["destination_prompt_id"], 88)
        self.assertEqual(state["progress_message_id"], 88)
        self.assertNotIn(77, state["bot_messages"])
        self.assertIn(("deleteMessage", {"chat_id": 123, "message_id": 77}), calls)
        self.assertEqual(sum(method == "sendMessage" for method, _ in calls), 2)
        self.assertEqual(sum(method == "editMessageText" for method, _ in calls), 1)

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
        self.assertEqual(keyboard_send["reply_markup"]["keyboard"][0][0]["text"], "CHANNEL")
        self.assertEqual(keyboard_send["text"], "<i>Select Option Below. 👇</i>")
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


if __name__ == "__main__":
    unittest.main()
