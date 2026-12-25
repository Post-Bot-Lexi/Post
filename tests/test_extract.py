import threading
import unittest
from unittest.mock import patch

from features import extract


from configured_installation import setUpModule

class ExtractTests(unittest.TestCase):
    def tearDown(self):
        extract._STATES.clear()
        extract._WORKERS.clear()

    def test_parse_public_and_private_links(self):
        self.assertEqual(extract._parse_link("https://t.me/example_channel/42"),
                         {"chat_id": "@example_channel", "message_id": 42})
        self.assertEqual(extract._parse_link("https://t.me/c/123456789/77"),
                         {"chat_id": -100123456789, "message_id": 77})

    def test_extract_starts_with_fixed_destination_and_no_picker(self):
        uid = 100
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "getMe":
                return {"ok": True, "result": {"id": 999}}
            if method == "getChatMember":
                return {"ok": True, "result": {"status": "administrator", "can_post_messages": True}}
            return {"ok": True, "result": {"message_id": 92}}
        handled = extract.handle_message(
            {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
             "message_id": 91, "text": "/extract"},
            fake_tg, lambda user_id: True, {uid},
        )
        self.assertTrue(handled)
        state = extract._STATES[uid]
        self.assertEqual(state["step"], "skip")
        self.assertEqual(state["destination_ids"], [-1001111111117])
        self.assertEqual(state["destinations"][0]["id"], -1001111111117)
        self.assertFalse(any(payload.get("reply_markup", {}).get("keyboard")
                             for method, payload in calls if method == "sendMessage"))

    def test_forwarded_messages_are_delivered_to_selected_destination(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 900 + payload["message_id"]}}
            return {"ok": True}
        state = {"cancel_event": threading.Event(), "bot_messages": [], "progress_message_id": 0}
        with patch.object(extract.time, "sleep"):
            extract._run_extract(fake_tg, 99, state, -100123, 7, 7, 0, 1, -100555)
        forward = next(payload for method, payload in calls if method == "forwardMessage")
        self.assertEqual(forward["chat_id"], -100555)
        self.assertEqual(forward["from_chat_id"], -100123)

    def test_deleted_ids_do_not_consume_skip_count_and_forward_tag_is_used(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "forwardMessage" and payload["message_id"] == 2:
                return {"ok": False, "description": "Bad Request: message to forward not found"}
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 1000 + payload["message_id"]}}
            return {"ok": True}

        state = {"cancel_event": threading.Event(), "bot_messages": [], "progress_message_id": 0}
        with patch.object(extract.time, "sleep"):
            extract._run_extract(fake_tg, 99, state, -100123, 1, 5, 1, 2)

        forwarded = [p["message_id"] for m, p in calls if m == "forwardMessage"]
        deleted = [p["message_id"] for m, p in calls if m == "deleteMessage"]
        self.assertEqual(forwarded, [1, 2, 3, 4, 5])
        self.assertEqual(deleted, [1004])
        self.assertEqual([p["message_id"] for m, p in calls if m == "forwardMessage" and p["message_id"] not in {1, 2, 3, 4}], [5])
        self.assertTrue(all(m == "forwardMessage" or m == "deleteMessage" or m == "sendMessage" for m, _ in calls))
        self.assertFalse(any(m == "copyMessage" for m, _ in calls))

    def test_zero_skip_keeps_every_existing_forwarded_message(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 2000 + payload["message_id"]}}
            return {"ok": True}
        state = {"cancel_event": threading.Event(), "bot_messages": [], "progress_message_id": 0}
        with patch.object(extract.time, "sleep"):
            extract._run_extract(fake_tg, 99, state, -100123, 7, 9, 0, 2)
        self.assertEqual([p["message_id"] for m, p in calls if m == "forwardMessage"], [7, 8, 9])
        self.assertFalse(any(m == "deleteMessage" for m, _ in calls))

    def test_skip_and_forward_batches_repeat(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 3000 + payload["message_id"]}}
            return {"ok": True}
        state = {"cancel_event": threading.Event(), "bot_messages": [], "progress_message_id": 0}
        with patch.object(extract.time, "sleep"):
            extract._run_extract(fake_tg, 99, state, -100123, 1, 10, 2, 3)
        deleted = [p["message_id"] for m, p in calls if m == "deleteMessage"]
        self.assertEqual(deleted, [3004, 3005, 3009, 3010])
        forwarded = [p["message_id"] for m, p in calls if m == "forwardMessage"]
        self.assertEqual(forwarded, list(range(1, 11)))
        self.assertEqual(sum(1 for m, _ in calls if m == "forwardMessage") - len(deleted), 6)

    def test_missing_ids_do_not_consume_either_batch_count(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "forwardMessage" and payload["message_id"] in {2, 5}:
                return {"ok": False, "description": "message to forward not found"}
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 4000 + payload["message_id"]}}
            return {"ok": True}
        state = {"cancel_event": threading.Event(), "bot_messages": [], "progress_message_id": 0}
        with patch.object(extract.time, "sleep"):
            extract._run_extract(fake_tg, 99, state, -100123, 1, 8, 2, 2)
        deleted = [p["message_id"] for m, p in calls if m == "deleteMessage"]
        # Existing IDs: 1,3 process; 4,6 skip; 7,8 process. Missing 2 and 5
        # do not advance either skip or process counters.
        self.assertEqual(deleted, [4004, 4006])

    def test_multiple_destinations_are_processed_independently(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 900 + payload["message_id"]}}
            return {"ok": True}

        state = {
            "cancel_event": threading.Event(),
            "bot_messages": [],
            "progress_message_id": 0,
            "destination_ids": [-100555, -100556],
            "destinations": [
                {"id": -100555, "title": "First"},
                {"id": -100556, "title": "Second"},
            ],
        }
        with patch.object(extract.time, "sleep"):
            extract._run_extract(fake_tg, 99, state, -100123, 7, 7, 0, 1)

        forwards = [payload for method, payload in calls if method == "forwardMessage"]
        self.assertEqual([payload["chat_id"] for payload in forwards], [-100555, -100556])


if __name__ == "__main__":
    unittest.main()
