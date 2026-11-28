import unittest
from unittest.mock import Mock, patch
import addadmin
import mtproto_admin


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

    def test_mtproto_right_lists_include_manage_ranks(self):
        self.assertIn("manage_ranks", mtproto_admin._CHANNEL_RIGHTS)
        self.assertIn("manage_ranks", mtproto_admin._GROUP_RIGHTS)

    def test_mtproto_receives_names_not_ids(self):
        state = {"chat_id": -100123, "user_ids": ["alpha_user", "beta_user"], "bot_ids": ["bot_user"]}
        with patch("mtproto_admin.promote_accounts", return_value=["@alpha_user promoted"]) as promote:
            addadmin._promote_all(55, Mock(), state)
            promote.assert_called_once_with(chat_id=-100123, target_names=["alpha_user", "beta_user", "bot_user"], bot_names={"bot_user"}, user_refs={})

    def test_confirmation_lists_username_labels(self):
        calls = []
        tg = lambda method, payload: calls.append((method, payload)) or ({"ok": False} if method == "getChat" else {"ok": True})
        addadmin._STATES[55] = {"step": "chat_picker", "user_ids": ["alpha_user", "beta_user"], "bot_ids": []}
        addadmin.handle_message(
            {"chat": {"id": 55, "type": "private"}, "from": {"id": 55}, "message_id": 1,
             "chat_shared": {"request_id": addadmin._CHANNEL_REQUEST_ID, "chat_id": -100123}},
            tg, lambda uid: True, {55}
        )
        prompt = next(payload["text"] for method, payload in calls if method == "sendMessage" and "Review before promoting" in payload["text"])
        self.assertIn("@alpha_user, @beta_user", prompt)
        self.assertNotIn("User IDs:", prompt)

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
