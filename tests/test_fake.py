import unittest
from unittest.mock import patch

from features import fake


from configured_installation import setUpModule

class FakeWorkflowTests(unittest.TestCase):
    def setUp(self):
        fake._STATES.clear()
        self.uid = 12345
        self.sent = []

    def tearDown(self):
        fake._STATES.clear()

    def tg(self, method, payload):
        self.sent.append((method, dict(payload)))
        if method == "sendMessage":
            return {"ok": True, "result": {"message_id": 700 + len(self.sent)}}
        return {"ok": True, "result": {"message_id": 900}}

    def admin(self, uid):
        return uid == self.uid

    def admin_message(self, text="/fake_buttons"):
        return {
            "message_id": 10,
            "from": {"id": self.uid},
            "chat": {"id": self.uid, "type": "private"},
            "text": text,
        }

    def test_forwarded_channel_post_stores_original_ids_not_dm_copy_id(self):
        fake.handle_message(self.admin_message(), self.tg, self.admin, {self.uid})
        forwarded = self.admin_message("")
        forwarded.update({
            "message_id": 55,
            "forward_origin": {
                "type": "channel",
                "chat": {"id": -100987, "type": "channel", "title": "Source"},
                "message_id": 321,
            },
        })
        with patch.object(fake, "_schedule_confirmation") as schedule:
            self.assertTrue(fake.handle_message(forwarded, self.tg, self.admin, {self.uid}))
        self.assertEqual(fake._STATES[self.uid]["messages"], [
            {"chat_id": -100987, "message_id": 321}
        ])
        schedule.assert_called_once()

    def test_legacy_forward_metadata_is_supported(self):
        forwarded = self.admin_message("")
        forwarded.update({
            "forward_from_chat": {"id": -100456, "type": "channel"},
            "forward_from_message_id": 88,
        })
        self.assertEqual(fake._source_post(forwarded), {
            "chat_id": -100456, "message_id": 88
        })

    def test_accepted_forward_input_is_deleted_after_source_locator_is_saved(self):
        uid = 12345
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 900}}
        fake._STATES.clear()
        msg = {
            "chat": {"id": uid, "type": "private"}, "from": {"id": uid},
            "message_id": 77,
            "forward_origin": {"type": "channel", "chat": {"id": -100123, "type": "channel"}, "message_id": 9},
        }
        fake._STATES[uid] = {"token": "test", "messages": [], "panel_mid": 0, "timer": None, "cancelled": False}
        self.assertTrue(fake.handle_message(msg, fake_tg, lambda user_id: True, {uid}))
        self.assertIn(("deleteMessage", {"chat_id": uid, "message_id": 77}), calls)
        self.assertEqual(fake._STATES[uid]["messages"], [{"chat_id": -100123, "message_id": 9}])
        fake._cancel_state(fake_tg, uid, fake._STATES[uid])

    def test_done_edits_original_posts_with_exact_three_danger_buttons(self):
        fake.handle_message(self.admin_message(), self.tg, self.admin, {self.uid})
        state = fake._STATES[self.uid]
        state["messages"] = [
            {"chat_id": -1001, "message_id": 11},
            {"chat_id": -1002, "message_id": 22},
        ]
        cq = {
            "id": "callback-1",
            "from": {"id": self.uid},
            "message": {
                "message_id": 99,
                "chat": {"id": self.uid, "type": "private"},
            },
            "data": "fake:done:" + state["token"],
        }
        self.assertTrue(fake.handle_callback(cq, self.tg, self.admin, {self.uid}))
        edits = [(m, p) for m, p in self.sent if m == "editMessageReplyMarkup"]
        self.assertEqual([p["chat_id"] for _, p in edits], [-1001, -1002])
        self.assertEqual([p["message_id"] for _, p in edits], [11, 22])
        markup = edits[0][1]["reply_markup"]["inline_keyboard"]
        self.assertEqual([[b["text"] for b in row] for row in markup], [
            ["480p [SD]", "720p [HD]"], ["1080p [FHD]"]
        ])
        self.assertTrue(all(b["url"] == "https://t.me/Example" and b["style"] == "danger"
                            for row in markup for b in row))
        self.assertFalse(any(m == "copyMessage" for m, _ in self.sent))
        self.assertNotIn(self.uid, fake._STATES)

    def test_invalid_forward_gets_explanation_and_keeps_session_active(self):
        fake.handle_message(self.admin_message(), self.tg, self.admin, {self.uid})
        self.assertTrue(fake.handle_message(self.admin_message("not a forward"), self.tg,
                                             self.admin, {self.uid}))
        self.assertTrue(fake.has_active_state(self.uid))
        self.assertTrue(any(m == "sendMessage" and "Forward option" in p.get("text", "")
                            for m, p in self.sent))

    def test_new_command_cancels_active_fake_session(self):
        fake.handle_message(self.admin_message(), self.tg, self.admin, {self.uid})
        self.assertTrue(fake.has_active_state(self.uid))
        handled = fake.handle_message(self.admin_message("/post"), self.tg,
                                      self.admin, {self.uid})
        self.assertFalse(handled)
        self.assertFalse(fake.has_active_state(self.uid))


if __name__ == "__main__":
    unittest.main()
