import unittest
from unittest.mock import Mock, patch
from features import addadmin
from core import mtproto_admin


class AddAdminTests(unittest.TestCase):
    def tearDown(self):
        addadmin._STATES.clear()

    def test_username_parse_deduplicates_and_accepts_at_prefix(self):
        names, unresolved = addadmin._parse_recipients("@sample_user, Sample_User\n@another_name")
        self.assertEqual(names, ["sample_user", "another_name"])
        self.assertEqual(unresolved, [])

    def test_numeric_ids_rejected(self):
        with self.assertRaises(ValueError):
            addadmin._parse_recipients("123456789")

    def test_batch_limit_25(self):
        entries = [f"user_{i:02d}" for i in range(25)]
        names, _ = addadmin._parse_recipients("\n".join(entries))
        self.assertEqual(len(names), 25)
        with self.assertRaises(ValueError):
            addadmin._parse_recipients("\n".join(entries + ["user_26"]))

    def test_mtproto_right_lists_include_welcome_message_permission(self):
        self.assertIn("manage_welcome_messages", mtproto_admin._CHANNEL_RIGHTS)
        self.assertIn("manage_welcome_messages", mtproto_admin._GROUP_RIGHTS)

    def test_rank_permission_only_when_delegable_in_groups(self):
        select = mtproto_admin._requested_rights
        supported = {"manage_ranks"}
        self.assertNotIn("manage_ranks", select(True, True, None, supported))
        self.assertNotIn("manage_ranks", select(False, True, None, set()))
        self.assertNotIn("manage_ranks", select(False, False, None, supported))
        self.assertIn("manage_ranks", select(False, True, None, supported))
        self.assertIn("add_admins", select(True, False, None, set()))

    def test_mtproto_receives_names_not_ids(self):
        state = {"chat_id": -100123, "user_ids": ["alpha_user", "beta_user"], "bot_ids": ["bot_user"]}
        with patch("core.mtproto_admin.promote_accounts", return_value=["@alpha_user promoted"]) as promote:
            addadmin._promote_all(55, Mock(), state)
            promote.assert_called_once_with(chat_id=-100123, target_names=["alpha_user", "beta_user", "bot_user"], bot_names={"bot_user"}, user_refs={})

    def test_confirmation_lists_username_labels(self):
        calls = []
        tg = lambda method, payload: calls.append((method, payload)) or (
            {"ok": False} if method == "getChat" else {"ok": True}
        )
        addadmin._STATES[55] = {"step": "chat_picker", "user_ids": ["alpha_user", "beta_user"], "bot_ids": []}
        addadmin.handle_message(
            {"chat": {"id": 55, "type": "private"}, "from": {"id": 55}, "message_id": 1,
             "chat_shared": {"request_id": addadmin._CHANNEL_REQUEST_ID, "chat_id": -100123}},
            tg, lambda uid: True, {55}
        )
        self.assertEqual(addadmin._STATES[55]["step"], "chat_picker")
        addadmin.handle_message(
            {"chat": {"id": 55, "type": "private"}, "from": {"id": 55}, "message_id": 2,
             "text": "Confirm"},
            tg, lambda uid: True, {55}
        )
        prompt = next(
            payload["text"] for method, payload in calls
            if method == "sendMessage" and "Review before promoting" in payload["text"]
        )
        self.assertIn("@alpha_user, @beta_user", prompt)
        self.assertIn("Selected chat (-100123)", prompt)
        self.assertNotIn("User IDs:", prompt)

    def test_multiple_chat_destinations_can_be_selected_before_confirmation(self):
        calls = []

        def tg(method, payload):
            calls.append((method, payload))
            if method == "getChat":
                chat_id = payload["chat_id"]
                title = "News" if chat_id == -100123 else "Community"
                chat_type = "channel" if chat_id == -100123 else "supergroup"
                return {"ok": True, "result": {"id": chat_id, "title": title, "type": chat_type}}
            return {"ok": True}

        addadmin._STATES[56] = {
            "step": "chat_picker",
            "user_ids": ["alpha_user"],
            "bot_ids": [],
            "chat_targets": [],
        }
        for message_id, request_id, chat_id in (
            (10, addadmin._CHANNEL_REQUEST_ID, -100123),
            (11, addadmin._GROUP_REQUEST_ID, -100456),
            (12, addadmin._CHANNEL_REQUEST_ID, -100123),
        ):
            addadmin.handle_message(
                {
                    "chat": {"id": 56, "type": "private"},
                    "from": {"id": 56},
                    "message_id": message_id,
                    "chat_shared": {"request_id": request_id, "chat_id": chat_id},
                },
                tg, lambda uid: True, {56},
            )
        self.assertEqual(len(addadmin._STATES[56]["chat_targets"]), 2)

        addadmin.handle_message(
            {"chat": {"id": 56, "type": "private"}, "from": {"id": 56},
             "message_id": 13, "text": "Confirm"},
            tg, lambda uid: True, {56},
        )

        self.assertEqual(addadmin._STATES[56]["step"], "confirm")
        confirmation = next(
            payload["text"] for method, payload in calls
            if method == "sendMessage" and "Review before promoting" in payload["text"]
        )
        self.assertIn("News (channel)", confirmation)
        self.assertIn("Community (supergroup)", confirmation)

    def test_promotions_run_for_each_selected_destination(self):
        state = {
            "user_ids": ["alpha_user"],
            "bot_ids": [],
            "chat_targets": [
                {"chat_id": -100123, "chat_title": "News"},
                {"chat_id": -100456, "chat_title": "Community"},
            ],
        }
        with patch("core.mtproto_admin.promote_accounts", side_effect=[
            ["@alpha_user promoted"], ["@alpha_user already an administrator"],
        ]) as promote:
            results = addadmin._promote_all(57, Mock(), state)

        self.assertEqual([call.kwargs["chat_id"] for call in promote.call_args_list], [-100123, -100456])
        self.assertIn("News:", results[0])
        self.assertIn("@alpha_user promoted", results[0])
        self.assertIn("Community:", results[1])
        self.assertIn("@alpha_user already an administrator", results[1])

    def test_confirmation_runs_mtproto(self):
        calls = []
        tg = lambda method, payload: calls.append((method, payload)) or {"ok": True}
        addadmin._STATES[55] = {"step": "confirm", "chat_id": -100123, "user_ids": ["alpha_user"]}
        with patch.object(addadmin, "_promote_all", return_value=["@alpha_user: promoted via MTProto"]):
            handled = addadmin.handle_message(
                {"chat": {"id": 55, "type": "private"}, "from": {"id": 55}, "message_id": 2, "text": "Confirm"},
                tg, lambda uid: True, {55}
            )
        self.assertTrue(handled)
        self.assertTrue(any("promoted via MTProto" in payload.get("text", "") for method, payload in calls))


if __name__ == "__main__":
    unittest.main()
