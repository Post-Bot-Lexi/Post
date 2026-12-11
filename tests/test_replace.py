import unittest

from features import replace


class ReplacePermissionTests(unittest.TestCase):
    def test_group_message_is_rejected_before_replacement_content_is_requested(self):
        calls = []
        def fake_tg(method, payload):
            calls.append(method)
            return {"ok": True, "result": {"type": "supergroup"}}
        allowed, reason = replace._source_edit_permission(fake_tg, -100123)
        self.assertFalse(allowed)
        self.assertIn("channel posts", reason)
        self.assertEqual(calls, ["getChat"])

    def test_channel_requires_edit_messages_permission(self):
        responses = {
            "getChat": {"ok": True, "result": {"type": "channel"}},
            "getMe": {"ok": True, "result": {"id": 123}},
            "getChatMember": {"ok": True, "result": {"status": "administrator", "can_edit_messages": False}},
        }
        calls = []
        def fake_tg(method, payload):
            calls.append(method)
            return responses[method]
        allowed, reason = replace._source_edit_permission(fake_tg, -100123)
        self.assertFalse(allowed)
        self.assertIn("Edit Messages", reason)
        self.assertEqual(calls, ["getChat", "getMe", "getChatMember"])

    def test_channel_admin_with_edit_permission_is_allowed(self):
        responses = {
            "getChat": {"ok": True, "result": {"type": "channel"}},
            "getMe": {"ok": True, "result": {"id": 123}},
            "getChatMember": {"ok": True, "result": {"status": "administrator", "can_edit_messages": True}},
        }
        allowed, reason = replace._source_edit_permission(lambda method, payload: responses[method], -100123)
        self.assertTrue(allowed)
        self.assertEqual(reason, "")


if __name__ == "__main__":
    unittest.main()
