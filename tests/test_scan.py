import unittest
import time
from unittest.mock import patch

from features import scan


class ScanRewriteTests(unittest.TestCase):
    def test_restart_timer_cannot_affect_a_later_scan(self):
        from core.mongo_storage import _MemoryCollection
        now = time.time()
        db = {"scan_tasks": _MemoryCollection(), "scam_tasks": _MemoryCollection()}
        db["scan_tasks"].insert_one({"uid": 11, "created_at": now, "expires_at": now + 600,
            "step": "done", "next_retry_at": now + 60, "records": [{"failed": True}]})
        with patch.object(scan, "_STATES", {}), patch.object(scan, "_STORAGE", None), \
                patch.object(scan.threading, "Timer") as clock, patch.object(scan, "_persist") as persist:
            scan.set_storage(db)
            args = clock.call_args.kwargs["args"]
            scan._STATES[11] = {"created_at": now + 1, "step": "done"}
            scan._retry_failed(*args)
            persist.assert_not_called()

    def test_scans_text_links_hidden_links_and_inline_button_urls(self):
        message = {
            "text": "https://t.me/AlphaBot?start=one",
            "entities": [{"type": "text_link", "offset": 0, "length": 4,
                          "url": "https://t.me/BetaBot"}],
            "reply_markup": {"inline_keyboard": [
                [{"text": "Open", "url": "https://t.me/GammaBot?start=x"}],
                [{"text": "Other", "callback_data": "keep"}],
            ]},
        }
        self.assertEqual(
            scan._scan_record(message),
            ["alphabot", "betabot", "gammabot"],
        )
        self.assertEqual(scan._link_stats(message)["total"], 3)

    def test_rewrites_only_username_and_keeps_query_payload(self):
        original = "https://t.me/OldBot?start=abc&foo=1"
        changed = scan._url_replacements(original, {"oldbot": "NewBot"})
        self.assertEqual(changed, "https://t.me/NewBot?start=abc&foo=1")

    def test_adjusts_entity_offsets_when_username_length_changes(self):
        text = "https://t.me/OldBot bold"
        entities = [{"type": "bold", "offset": 20, "length": 4}]
        updated, updated_entities, changed = scan._rewrite_text(
            text, entities, {"oldbot": "LongerNewBot"}
        )
        self.assertTrue(changed)
        self.assertTrue(updated.endswith(" bold"))
        self.assertEqual(updated_entities[0]["offset"], 26)
        self.assertEqual(updated_entities[0]["length"], 4)

    def test_updates_hidden_text_link_entity_without_changing_visible_text(self):
        entities = [{"type": "text_link", "offset": 0, "length": 5,
                     "url": "https://t.me/OldBot"}]
        text, updated, changed = scan._rewrite_text(
            "click here", entities, {"oldbot": "NewBot"}
        )
        self.assertTrue(changed)
        self.assertEqual(text, "click here")
        self.assertEqual(updated[0]["url"], "https://t.me/NewBot")

    def test_keeps_inline_keyboard_rows_and_non_url_buttons(self):
        message = {
            "text": "Open",
            "entities": [],
            "reply_markup": {"inline_keyboard": [
                [{"text": "One", "url": "https://t.me/OldBot"},
                 {"text": "Two", "callback_data": "unchanged"}],
                [{"text": "Three", "url": "https://t.me/OtherBot"}],
            ]},
        }
        method, payload, changed = scan._edited_payload(
            message, {"oldbot": "NewBot"}, -100123, 77
        )
        self.assertTrue(changed)
        self.assertEqual(method, "editMessageReplyMarkup")
        self.assertEqual(len(payload["reply_markup"]["inline_keyboard"]), 2)
        self.assertEqual(
            payload["reply_markup"]["inline_keyboard"][0][0]["url"],
            "https://t.me/NewBot",
        )
        self.assertEqual(
            payload["reply_markup"]["inline_keyboard"][0][1]["callback_data"],
            "unchanged",
        )

    def test_forwarded_user_message_is_scannable_but_has_no_editable_chat(self):
        source_chat, source_mid, _ = scan._source({
            "forward_origin": {"type": "user", "message_id": 456}
        })
        self.assertIsNone(source_chat)
        self.assertEqual(source_mid, 456)


class ScanInputCleanupTests(unittest.TestCase):
    def test_consumed_forward_is_deleted_only_after_scan_state_is_persisted(self):
        uid = 765432
        scan._STATES[uid] = {
            "step": "collect", "created_at": time.time(),
            "records": [], "usernames": [], "mapping": {}, "reports": [],
            "chat_cache": {},
        }
        calls = []
        class FakeStorage:
            def replace_one(self, query, snapshot, upsert=False):
                self.saved = snapshot
        storage = FakeStorage()
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "getChat":
                return {"ok": True, "result": {"title": "Source"}}
            return {"ok": True}
        msg = {
            "chat": {"id": uid, "type": "private"}, "from": {"id": uid},
            "message_id": 44, "forward_origin": {
                "type": "channel", "chat": {"id": -100123, "type": "channel"}, "message_id": 8,
            },
        }
        try:
            with patch.object(scan, "_STORAGE", storage):
                self.assertTrue(scan.handle_message(msg, fake_tg, lambda value: True, {uid}))
            self.assertIn(("deleteMessage", {"chat_id": uid, "message_id": 44}), calls)
            self.assertEqual(len(storage.saved["records"]), 1)
        finally:
            scan._STATES.pop(uid, None)


if __name__ == "__main__":
    unittest.main()
