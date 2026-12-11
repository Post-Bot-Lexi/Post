import unittest
from unittest.mock import patch

from features import empty


class EmptyRangeTests(unittest.TestCase):
    def test_missing_source_details_keeps_prompt_without_resending(self):
        uid = 12345
        state = {"step": "first", "bot_messages": [77]}
        empty._STATES[uid] = state
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True}

        try:
            handled = empty.handle_message(
                {
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid},
                    "message_id": 88,
                    "text": "Forward with hidden source",
                },
                fake_tg,
                lambda user_id: True,
                {uid},
            )
            self.assertTrue(handled)
            self.assertIs(empty._STATES.get(uid), state)
            self.assertEqual(state["bot_messages"], [77])
            prompts = [payload for method, payload in calls if method == "sendMessage"]
            self.assertEqual(len(prompts), 1)
            self.assertIn("Could not understand the message link", prompts[0]["text"])
            self.assertEqual(
                [payload for method, payload in calls if method == "deleteMessage"],
                [{"chat_id": uid, "message_id": 88}],
            )
        finally:
            empty._STATES.pop(uid, None)

    def test_source_message_uses_forward_origin_ids(self):
        chat_id, message_id = empty._source_message({
            "forward_origin": {
                "type": "channel",
                "chat": {"id": -100123, "type": "channel"},
                "message_id": 42,
            }
        })
        self.assertEqual((chat_id, message_id), (-100123, 42))

    def test_public_message_link_resolves_username_to_chat_id(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"id": -100987654, "type": "channel"}}
        self.assertEqual(empty._source_message({"text": "https://t.me/example_channel/456"}, tg=fake_tg), (-100987654, 456))
        self.assertEqual(calls[0], ("getChat", {"chat_id": "@example_channel"}))

    def test_hidden_text_link_entity_is_resolved(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"id": -100987654, "type": "channel"}}
        msg = {
            "text": "Open this post",
            "entities": [{"type": "text_link", "offset": 0, "length": 15, "url": "https://t.me/example_channel/456"}],
        }
        self.assertEqual(empty._source_message(msg, tg=fake_tg), (-100987654, 456))

    def test_private_channel_message_link_resolves_without_getchat(self):
        def fail_if_called(method, payload):
            raise AssertionError("Private /c/ links should not need getChat")
        self.assertEqual(empty._source_message({"text": "https://t.me/c/123456789/321?single"}, tg=fail_if_called), (-100123456789, 321))

    def test_invite_link_is_not_treated_as_message_link(self):
        self.assertEqual(empty._source_message({"text": "https://t.me/+inviteCode"}), (None, None))

    def test_delete_is_one_message_per_api_call(self):
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True}

        self.assertTrue(empty._delete(fake_tg, -100123, 42)["ok"])
        self.assertEqual(calls, [("deleteMessage", {"chat_id": -100123, "message_id": 42})])

    def test_cleanup_transients_keeps_active_empty_range(self):
        uid = 12345
        state = {"step": "last", "first_message_id": 42, "bot_messages": [77]}
        empty._STATES[uid] = state
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True}

        try:
            empty.cleanup_transients(fake_tg, uid, preserve_state=True)
            self.assertIs(empty._STATES.get(uid), state)
            self.assertEqual(state["first_message_id"], 42)
            self.assertEqual(calls, [])
        finally:
            empty._STATES.pop(uid, None)

    def test_delete_permission_requires_admin_and_delete_right(self):
        for member in (
            {"status": "administrator", "can_delete_messages": False},
            {"status": "administrator"},
            {"status": "member"},
        ):
            def fake_tg(method, payload):
                if method == "getMe":
                    return {"ok": True, "result": {"id": 777}}
                return {"ok": True, "result": member}

            ok, reason = empty._check_delete_permission(fake_tg, -100123)
            self.assertFalse(ok)
            self.assertTrue("Delete Messages" in reason or "administrator" in reason)

    def test_missing_message_is_counted_as_resolved_not_failed(self):
        self.assertTrue(empty._is_already_absent({"ok": False, "description": "Bad Request: message to delete not found"}))
        self.assertFalse(empty._is_already_absent({"ok": False, "description": "Forbidden: not enough rights"}))

    def test_delete_waits_for_rate_limit_and_deletes_only_selected_ids(self):
        calls = []
        retry_once = {11: True}

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "getChat":
                return {"ok": True, "result": {"title": "Target"}}
            if method == "deleteMessage" and payload["message_id"] == 11 and retry_once[11]:
                retry_once[11] = False
                return {
                    "ok": False,
                    "error_code": 429,
                    "description": "Too Many Requests",
                    "parameters": {"retry_after": 2},
                }
            if method == "sendMessage":
                return {"ok": True, "result": {"message_id": 900}}
            return {"ok": True}

        with patch.object(empty.time, "sleep") as sleep:
            empty._run_delete(fake_tg, 445567, {}, -100123, 10, 12)

        attempted_ids = [
            payload["message_id"]
            for method, payload in calls
            if method == "deleteMessage"
        ]
        self.assertEqual(attempted_ids, [10, 11, 11, 12])
        sleep.assert_called_once_with(2)

    def test_invalid_range_never_calls_telegram(self):
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True}

        with self.assertRaises(ValueError):
            empty._run_delete(
                fake_tg, 445567, {}, -100123, 10,
                10 + empty._MAX_RANGE_MESSAGES,
            )
        self.assertEqual(calls, [])

    def test_failure_report_includes_telegram_reason_and_survives_panel_edit_error(self):
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "getChat":
                return {"ok": True, "result": {"title": "Target"}}
            if method == "deleteMessage" and payload["message_id"] == 2:
                return {"ok": False, "error_code": 400, "description": "Bad Request: message can't be deleted"}
            if method == "editMessageText":
                return {"ok": False, "description": "Bad Request: message can't be edited"}
            if method == "sendMessage":
                return {"ok": True, "result": {"message_id": 901}}
            return {"ok": True}

        empty._run_delete(
            fake_tg, 445567, {"processing_message_id": 88}, -100123, 1, 3,
        )

        delete_ids = [
            payload["message_id"]
            for method, payload in calls
            if method == "deleteMessage"
        ]
        self.assertEqual(delete_ids, [1, 2, 3])
        report = next(
            payload["text"]
            for method, payload in calls
            if method == "sendMessage" and payload.get("text", "").startswith("📊 Reports")
        )
        self.assertIn("Failed: 1", report)
        self.assertIn("Message 2: Bad Request: message can't be deleted", report)
        self.assertIn("older than 48 hours", report)

    def test_delete_report_separates_missing_from_deleted(self):
        uid = 445567
        state = {}
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "getChat":
                return {"ok": True, "result": {"title": "My Target Channel"}}
            if method == "deleteMessage" and payload["message_id"] == 2:
                return {"ok": False, "description": "Bad Request: message to delete not found"}
            if method == "deleteMessage":
                return {"ok": True}
            return {"ok": True, "result": {"message_id": 999}}
        empty._STATES[uid] = state
        try:
            empty._run_delete(fake_tg, uid, state, -100123, 1, 3)
            report = next(p["text"] for m, p in calls if m == "sendMessage")
            self.assertIn("Deleted: 2", report)
            self.assertIn("Already missing: 1", report)
            self.assertIn("Failed: 0", report)
        finally:
            empty._STATES.pop(uid, None)

    def test_delete_report_is_compact_and_uses_target_name(self):
        uid = 445566
        state = {}
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "getChat":
                return {"ok": True, "result": {"title": "My Target Channel"}}
            if method == "deleteMessage" and payload["message_id"] == 2:
                return {"ok": False, "description": "Bad Request: message to delete not found"}
            if method == "deleteMessage":
                return {"ok": True}
            return {"ok": True, "result": {"message_id": 999}}
        empty._STATES[uid] = state
        try:
            empty._run_delete(fake_tg, uid, state, -100123, 1, 3)
            report = next(p["text"] for m, p in calls if m == "sendMessage")
            self.assertIn("Target: My Target Channel", report)
            self.assertIn("Deleted: 2", report)
            self.assertIn("Already missing: 1", report)
            self.assertIn("Failed: 0", report)
            self.assertNotIn("Source:", report)
            self.assertNotIn("Range:", report)
            self.assertNotIn("Message 2:", report)
        finally:
            empty._STATES.pop(uid, None)



    def test_last_message_creates_confirmation_instead_of_deleting_immediately(self):
        uid = 12345
        state = {"step": "last", "source_chat_id": -100123, "first_message_id": 40, "bot_messages": []}
        empty._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "getMe":
                return {"ok": True, "result": {"id": 777}}
            if method == "getChatMember":
                return {"ok": True, "result": {"status": "administrator", "can_delete_messages": True}}
            if method == "sendMessage":
                return {"ok": True, "result": {"message_id": 88}}
            return {"ok": True}
        try:
            with patch.object(empty.threading, "Thread") as thread:
                handled = empty.handle_message(
                    {
                        "chat": {"id": uid, "type": "private"},
                        "from": {"id": uid},
                        "message_id": 90,
                        "forward_origin": {
                            "type": "channel",
                            "chat": {"id": -100123, "type": "channel"},
                            "message_id": 45,
                        },
                    },
                    fake_tg, lambda user_id: True, {uid},
                )
            self.assertTrue(handled)
            self.assertEqual(state["step"], "confirm")
            self.assertEqual(state["last_message_id"], 45)
            thread.assert_not_called()
            prompt = next(payload for method, payload in calls if method == "sendMessage")
            self.assertIn("Messages selected: 6", prompt["text"])
            buttons = prompt["reply_markup"]["keyboard"][0]
            self.assertEqual(buttons, ["CONFIRM DELETE", "CANCEL"])
        finally:
            empty._STATES.pop(uid, None)

    def test_confirmation_starts_delete_worker_only_after_admin_click(self):
        uid = 12345
        state = {
            "step": "confirm", "source_chat_id": -100123,
            "first_message_id": 40, "last_message_id": 45,
            "bot_messages": [88],
        }
        empty._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "getMe":
                return {"ok": True, "result": {"id": 777}}
            if method == "getChatMember":
                return {"ok": True, "result": {"status": "administrator", "can_delete_messages": True}}
            if method == "sendMessage":
                self.assertTrue(payload.get("_bypass_active_panel_router"))
                return {"ok": True, "result": {"message_id": 99}}
            return {"ok": True}
        cq = {
            "from": {"id": uid},
            "data": "empty:confirm",
            "message": {"chat": {"id": uid, "type": "private"}, "message_id": 88},
        }
        try:
            with patch.object(empty.threading, "Thread") as thread:
                self.assertTrue(empty.handle_callback(cq, fake_tg, lambda user_id: True, {uid}))
            self.assertEqual(state["step"], "deleting")
            self.assertEqual(state["processing_message_id"], 99)
            thread.assert_called_once()
            thread.return_value.start.assert_called_once()
        finally:
            empty._STATES.pop(uid, None)

    def test_other_command_cancels_selection_without_deleting_its_message(self):
        uid = 12345
        state = {"step": "first", "bot_messages": [77]}
        empty._STATES[uid] = state
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True}

        try:
            handled = empty.handle_message(
                {
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid},
                    "message_id": 88,
                    "text": "/post",
                },
                fake_tg, lambda user_id: True, {uid},
            )
            self.assertFalse(handled)
            self.assertNotIn(uid, empty._STATES)
            self.assertFalse(any(
                method == "deleteMessage" and payload.get("message_id") == 88
                for method, payload in calls
            ))
        finally:
            empty._STATES.pop(uid, None)

    def test_confirmation_rechecks_permission_before_deleting_source_messages(self):
        uid = 12345
        state = {
            "step": "confirm", "source_chat_id": -100123,
            "first_message_id": 40, "last_message_id": 45,
            "bot_messages": [88],
        }
        empty._STATES[uid] = state
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "getMe":
                return {"ok": True, "result": {"id": 777}}
            if method == "getChatMember":
                return {"ok": True, "result": {"status": "administrator", "can_delete_messages": False}}
            if method == "sendMessage":
                return {"ok": True, "result": {"message_id": 99}}
            return {"ok": True}

        cq = {
            "from": {"id": uid},
            "data": "empty:confirm",
            "message": {"chat": {"id": uid, "type": "private"}, "message_id": 88},
        }
        try:
            with patch.object(empty.threading, "Thread") as thread:
                self.assertTrue(empty.handle_callback(cq, fake_tg, lambda user_id: True, {uid}))
            thread.assert_not_called()
            self.assertEqual(state["step"], "confirm")
            self.assertFalse(any(
                method == "deleteMessage" and payload.get("chat_id") == -100123
                for method, payload in calls
            ))
            self.assertTrue(any("No source messages were deleted" in payload.get("text", "") for _, payload in calls))
        finally:
            empty._STATES.pop(uid, None)

    def test_empty_rejects_ranges_above_safe_limit(self):
        uid = 12345
        first_id = 10
        state = {
            "step": "last", "source_chat_id": -100123,
            "first_message_id": first_id, "bot_messages": [],
        }
        empty._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "getMe":
                return {"ok": True, "result": {"id": 777}}
            if method == "getChatMember":
                return {"ok": True, "result": {"status": "administrator", "can_delete_messages": True}}
            if method == "sendMessage":
                return {"ok": True, "result": {"message_id": 88}}
            return {"ok": True}
        try:
            with patch.object(empty.threading, "Thread") as thread:
                handled = empty.handle_message(
                    {
                        "chat": {"id": uid, "type": "private"},
                        "from": {"id": uid},
                        "message_id": 90,
                        "forward_origin": {
                            "type": "channel",
                            "chat": {"id": -100123, "type": "channel"},
                            "message_id": first_id + empty._MAX_RANGE_MESSAGES,
                        },
                    },
                    fake_tg, lambda user_id: True, {uid},
                )
            self.assertTrue(handled)
            self.assertEqual(state["step"], "last")
            self.assertNotIn("last_message_id", state)
            thread.assert_not_called()
            prompt = next(payload for method, payload in calls if method == "sendMessage")
            self.assertIn(str(empty._MAX_RANGE_MESSAGES), prompt["text"])
        finally:
            empty._STATES.pop(uid, None)


if __name__ == "__main__":
    unittest.main()
