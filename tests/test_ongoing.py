import copy
import unittest

from features import ongoing


class FakeCollection:
    def __init__(self):
        self.records = {}

    def find_one(self, query):
        return copy.deepcopy(self.records.get(query.get("_id")))

    def update_one(self, query, update, upsert=False):
        key = query.get("_id")
        record = self.records.setdefault(key, {"_id": key})
        record.update(copy.deepcopy(update.get("$set") or {}))

    def find(self, query):
        return [copy.deepcopy(record) for record in self.records.values() if str(record.get("_id") or "").startswith("ongoing:")]



class OngoingFeatureTests(unittest.TestCase):
    def setUp(self):
        self.uid = 12345
        self.collection = FakeCollection()
        ongoing._STATES.clear()
        ongoing.set_settings_collection(self.collection)
        ongoing.set_source_markup_lookup(None)
        self.next_message_id = 1000
        self.calls = []

    def tearDown(self):
        ongoing._STATES.clear()
        ongoing.set_settings_collection(None)
        ongoing.set_source_markup_lookup(None)

    def fake_tg(self, method, payload=None):
        payload = copy.deepcopy(payload or {})
        self.calls.append((method, payload))
        if method in {"sendMessage", "copyMessage"}:
            self.next_message_id += 1
            return {"ok": True, "result": {"message_id": self.next_message_id}}
        return {"ok": True, "result": {}}

    def save_settings(self, destinations=None, button=None):
        settings = {
            "destinations": destinations or [
                {"id": -100101, "title": "Channel One"},
                {"id": -100202, "title": "Channel Two"},
            ],
            "button": button or {"text": "JOIN NOW", "style": "success"},
        }
        self.assertTrue(ongoing._save_settings(self.uid, settings))

    def message(self, message_id, text="", **extra):
        value = {
            "message_id": message_id,
            "chat": {"id": self.uid, "type": "private"},
            "from": {"id": self.uid},
            "text": text,
        }
        value.update(extra)
        return value

    def test_single_ongoing_settings_command_exposes_all_settings(self):
        self.save_settings()
        before = ongoing._load_settings(self.uid)
        admin = lambda uid: True
        self.assertFalse(ongoing.handle_message(self.message(1, "/set_ongoing"), self.fake_tg, admin, {self.uid}))
        self.assertTrue(ongoing.handle_message(self.message(2, "/ong_settings"), self.fake_tg, admin, {self.uid}))
        self.assertEqual(ongoing._STATES[self.uid]["step"], "home")
        callbacks = {button.get("callback_data")
                     for _, payload in self.calls
                     for row in (payload.get("reply_markup") or {}).get("inline_keyboard", [])
                     for button in row}
        self.assertTrue({"ongoing:destination", "ongoing:button", "ongoing:header"} <= callbacks)
        self.assertEqual(ongoing._load_settings(self.uid), before)

    def test_all_owners_read_and_write_the_same_shared_settings(self):
        first_owner = self.uid
        second_owner = self.uid + 1
        initial = {
            "destinations": [{"id": -100303, "title": "Shared Channel"}],
            "button": {"text": "SHARED BUTTON", "style": "primary"},
        }
        self.assertTrue(ongoing._save_settings(first_owner, initial))
        self.assertEqual(ongoing._load_settings(second_owner), initial)

        updated = {
            "destinations": [{"id": -100404, "title": "Updated Channel"}],
            "button": {"text": "UPDATED BUTTON", "style": "danger"},
        }
        self.assertTrue(ongoing._save_settings(second_owner, updated))
        self.assertEqual(ongoing._load_settings(first_owner), updated)
        self.assertEqual(list(self.collection.records), ["ongoing:shared"])

    def test_legacy_owner_settings_migrate_to_shared_record(self):
        legacy = {
            "_id": "ongoing:{}".format(self.uid),
            "destinations": [{"id": -100505, "title": "Legacy Channel"}],
            "button": {"text": "LEGACY BUTTON", "style": "success"},
        }
        self.collection.records[legacy["_id"]] = copy.deepcopy(legacy)
        self.assertEqual(
            ongoing._load_settings(self.uid),
            {
                "destinations": [{"id": -100505, "title": "Legacy Channel"}],
                "button": {"text": "LEGACY BUTTON", "style": "success"},
            },
        )
        self.assertIn("ongoing:shared", self.collection.records)

    def test_existing_settings_from_any_owner_migrate_even_if_empty_shared_record_exists(self):
        self.collection.records["ongoing:shared"] = {"_id": "ongoing:shared", "destinations": [], "button": None}
        legacy = {"_id": "ongoing:98765", "destinations": [{"id": -100606, "title": "Existing Owner Channel"}], "button": {"text": "EXISTING OWNER BUTTON", "style": "primary"}}
        self.collection.records[legacy["_id"]] = copy.deepcopy(legacy)
        expected = {"destinations": [{"id": -100606, "title": "Existing Owner Channel"}], "button": {"text": "EXISTING OWNER BUTTON", "style": "primary"}}
        self.assertEqual(ongoing._load_settings(self.uid + 2), expected)
        self.assertEqual(ongoing._load_settings(self.uid + 3), expected)
        self.assertTrue(self.collection.records["ongoing:shared"]["legacy_migrated"])

    def test_existing_shared_values_are_not_overwritten_by_legacy_values(self):
        shared = {"_id": "ongoing:shared", "destinations": [{"id": -100707, "title": "Current Shared Channel"}], "button": {"text": "CURRENT SHARED BUTTON", "style": "danger"}}
        legacy = {"_id": "ongoing:98766", "destinations": [{"id": -100808, "title": "Old Owner Channel"}], "button": {"text": "OLD OWNER BUTTON", "style": "success"}}
        self.collection.records[shared["_id"]] = copy.deepcopy(shared)
        self.collection.records[legacy["_id"]] = copy.deepcopy(legacy)
        self.assertEqual(ongoing._load_settings(self.uid + 4), {"destinations": shared["destinations"], "button": shared["button"]})
    def test_ongoing_copies_same_source_with_exact_label_and_replaced_url(self):
        self.save_settings()
        self.assertTrue(
            ongoing.handle_message(
                self.message(1, "/ongoing"),
                self.fake_tg,
                lambda uid: uid == self.uid,
                {self.uid},
            )
        )
        self.assertEqual(ongoing._STATES[self.uid]["step"], "message")

        self.assertTrue(
            ongoing.handle_message(
                self.message(77, "Original post with formatting"),
                self.fake_tg,
                lambda uid: True,
                {self.uid},
            )
        )
        self.assertEqual(ongoing._STATES[self.uid]["step"], "link")
        self.assertEqual(ongoing._STATES[self.uid]["source_message_id"], 77)

        self.assertTrue(
            ongoing.handle_message(
                self.message(78, "t.me/examplechannel/456"),
                self.fake_tg,
                lambda uid: True,
                {self.uid},
            )
        )
        copies = [payload for method, payload in self.calls if method == "copyMessage"]
        self.assertEqual(len(copies), 2)
        self.assertEqual(
            [payload["chat_id"] for payload in copies],
            [-100101, -100202],
        )
        for payload in copies:
            self.assertEqual(payload["from_chat_id"], self.uid)
            self.assertEqual(payload["message_id"], 77)
            self.assertEqual(
                payload["reply_markup"],
                {"inline_keyboard": [[{
                    "text": "JOIN NOW",
                    "url": "https://t.me/examplechannel/456",
                    "style": "success",
                    "_preserve_button_content": True,
                }]]},
            )
        deleted_ids = [
            payload["message_id"]
            for method, payload in self.calls
            if method == "deleteMessage"
        ]
        self.assertIn(77, deleted_ids)
        self.assertIn(78, deleted_ids)
        self.assertNotIn(self.uid, [payload.get("chat_id") for method, payload in self.calls if method == "copyMessage"])

    def test_ongoing_stays_active_for_multiple_post_and_link_pairs_until_cancel(self):
        self.save_settings()
        admin = lambda uid: True

        ongoing.handle_message(self.message(1, "/ongoing"), self.fake_tg, admin, {self.uid})
        ongoing.handle_message(self.message(77, "First post"), self.fake_tg, admin, {self.uid})
        ongoing.handle_message(self.message(78, "t.me/first/1"), self.fake_tg, admin, {self.uid})

        self.assertIn(self.uid, ongoing._STATES)
        self.assertEqual(ongoing._STATES[self.uid]["step"], "message")
        first_deleted = [
            payload["message_id"] for method, payload in self.calls
            if method == "deleteMessage"
        ]
        self.assertIn(77, first_deleted)
        self.assertIn(78, first_deleted)

        ongoing.handle_message(self.message(79, "Second post"), self.fake_tg, admin, {self.uid})
        self.assertEqual(ongoing._STATES[self.uid]["step"], "link")
        ongoing.handle_message(self.message(80, "https://example.com/second"), self.fake_tg, admin, {self.uid})

        copies = [payload for method, payload in self.calls if method == "copyMessage"]
        self.assertEqual(
            [payload["message_id"] for payload in copies],
            [77, 77, 79, 79],
        )
        self.assertEqual(ongoing._STATES[self.uid]["step"], "message")
        self.assertEqual(ongoing._STATES[self.uid]["user_input_message_ids"], [])

        self.assertTrue(
            ongoing.handle_message(self.message(81, "/cancel"), self.fake_tg, admin, {self.uid})
        )
        self.assertNotIn(self.uid, ongoing._STATES)

    def test_button_setup_saves_only_text_and_style_and_overwrites_previous(self):
        self.save_settings(button={"text": "OLD LABEL", "style": "danger"})
        ongoing._STATES[self.uid] = {
            "flow": "config",
            "step": "button",
            "bot_messages": [],
            "destination_prompt_id": 500,
        }
        post = self.message(
            90,
            "Ready post",
            reply_markup={
                "inline_keyboard": [[{
                    "text": "New Label",
                    "url": "https://old.example/link",
                    "style": "primary",
                }]]
            },
        )
        self.assertTrue(
            ongoing.handle_message(post, self.fake_tg, lambda uid: True, {self.uid})
        )
        saved = ongoing._load_settings(self.uid)
        self.assertEqual(saved["button"], {"text": "New Label", "style": "primary"})
        self.assertNotIn("url", saved["button"])
        self.assertEqual(ongoing._STATES[self.uid]["step"], "home")
        deleted_ids = [
            payload["message_id"]
            for method, payload in self.calls
            if method == "deleteMessage"
        ]
        self.assertIn(90, deleted_ids)

    def test_button_setup_rejects_multiple_inline_buttons(self):
        self.save_settings()
        ongoing._STATES[self.uid] = {"flow": "config", "step": "button", "bot_messages": []}
        post = self.message(
            91,
            "Two buttons",
            reply_markup={"inline_keyboard": [[
                {"text": "One", "url": "https://one.example"},
                {"text": "Two", "url": "https://two.example"},
            ]]},
        )
        self.assertTrue(
            ongoing.handle_message(post, self.fake_tg, lambda uid: True, {self.uid})
        )
        self.assertEqual(ongoing._load_settings(self.uid)["button"], {"text": "JOIN NOW", "style": "success"})
        self.assertEqual(ongoing._STATES[self.uid]["step"], "button")

    def test_destination_picker_uses_shared_chat_request_schema_and_small_caps(self):
        self.save_settings()
        callback = {
            "id": "callback-1",
            "from": {"id": self.uid},
            "message": {"chat": {"id": self.uid, "type": "private"}, "message_id": 123},
            "data": "ongoing:dest:add",
        }
        self.assertTrue(
            ongoing.handle_callback(
                callback,
                self.fake_tg,
                lambda uid: True,
                {self.uid},
                lambda *args: None,
            )
        )
        anchor = next(
            payload for method, payload in self.calls
            if method == "sendMessage"
            and isinstance(payload.get("reply_markup"), dict)
            and "keyboard" in payload["reply_markup"]
        )
        keyboard = anchor["reply_markup"]["keyboard"]
        self.assertEqual(keyboard[0][0]["text"], "ᴄʜᴀɴɴᴇʟ")
        self.assertEqual(keyboard[0][1]["text"], "ɢʀᴏᴜᴘ")
        self.assertEqual(keyboard[1][0]["text"], "ᴄᴏɴғɪʀᴍ")
        self.assertTrue(keyboard[0][0]["request_chat"]["chat_is_channel"])
        self.assertFalse(keyboard[0][1]["request_chat"]["chat_is_channel"])

    def test_destination_remove_is_persisted(self):
        self.save_settings()
        callback = {
            "id": "callback-2",
            "from": {"id": self.uid},
            "message": {"chat": {"id": self.uid, "type": "private"}, "message_id": 124},
            "data": "ongoing:dest:remove:-100101",
        }
        self.assertTrue(
            ongoing.handle_callback(
                callback,
                self.fake_tg,
                lambda uid: True,
                {self.uid},
                lambda *args: None,
            )
        )
        saved = ongoing._load_settings(self.uid)
        self.assertEqual(
            saved["destinations"],
            [{"id": -100202, "title": "Channel Two"}],
        )


    def test_link_first_and_header_photo_preserve_formatting(self):
        self.save_settings()
        admin = lambda uid: True
        settings = ongoing._load_settings(self.uid)
        settings["header"] = {"text": "Bold\nItalic", "entities": [
            {"type": "bold", "offset": 0, "length": 4},
            {"type": "italic", "offset": 5, "length": 6},
        ]}
        self.assertTrue(ongoing._save_settings(self.uid, settings))
        self.assertEqual(ongoing._load_settings(self.uid)["header"], settings["header"])
        ongoing.handle_message(self.message(1, "/ongoing"), self.fake_tg, admin, {self.uid})
        ongoing.handle_message(self.message(2, "https://example.com/post"), self.fake_tg, admin, {self.uid})
        self.assertFalse(any(m in ("copyMessage", "sendRichMessage") for m, _ in self.calls))
        ongoing.handle_message(self.message(3, photo=[{"file_id":"larger","width":200,"height":200}],
            caption="Caption", caption_entities=[{"type":"code","offset":0,"length":7}]),
            self.fake_tg, admin, {self.uid})
        sent = [p for m,p in self.calls if m == "copyMessage"]
        self.assertEqual(len(sent), 2)
        for p in sent:
            self.assertEqual(p["caption"], "Bold\nItalic\nCaption")
            self.assertEqual(p["caption_entities"], [
                {"type":"bold","offset":0,"length":4},
                {"type":"italic","offset":5,"length":6},
                {"type":"code","offset":12,"length":7},
            ])
            self.assertFalse(p["show_caption_above_media"])
            self.assertEqual(p["message_id"], 3)
            self.assertNotIn("rich_message", p)
            self.assertEqual(p["reply_markup"]["inline_keyboard"][0][0]["url"], "https://example.com/post")
        self.assertEqual(ongoing._STATES[self.uid]["step"], "message")

    def test_header_below_image_with_quoted_header_and_caption(self):
        header = "\n😀 New\n\n"
        caption = "\n\nTitle\n────\nEpisode: 09"
        state = {
            "header": {"text": header, "entities": [{"type":"blockquote","offset":1,"length":6}]},
            "source_content": {"photo":[{"file_id":"photo","width":100,"height":100}],
                               "caption":caption, "caption_entities":[{"type":"blockquote","offset":2,"length":5}]}
        }
        result = ongoing._header_caption(state["header"], state["source_content"])
        self.assertEqual(result["caption"], "😀 New\nTitle\n────\nEpisode: 09")
        self.assertEqual(result["caption_entities"], [
            {"type":"blockquote","offset":0,"length":6},
            {"type":"blockquote","offset":7,"length":5},
        ])
        self.assertFalse(result["show_caption_above_media"])
        self.assertEqual(state["header"]["text"], header)
        self.assertEqual(state["source_content"]["caption"], caption)

    def test_native_caption_keeps_deliberate_internal_blank_lines(self):
        result = ongoing._header_caption({"text":"First\nSecond", "entities":[]},
            {"caption":"Body\n\nEnd", "caption_entities":[]})
        self.assertEqual(result["caption"], "First\nSecond\nBody\n\nEnd")

    def test_oversized_caption_is_rejected_before_any_delivery(self):
        self.save_settings()
        settings = ongoing._load_settings(self.uid)
        settings["header"] = {"text": "Header", "entities":[]}
        ongoing._save_settings(self.uid, settings)
        admin = lambda uid: True
        ongoing.handle_message(self.message(1, "/ongoing"), self.fake_tg, admin, {self.uid})
        ongoing.handle_message(self.message(2, "https://example.com/first"), self.fake_tg, admin, {self.uid})
        ongoing.handle_message(self.message(3, photo=[{"file_id":"photo","width":100,"height":100}],
            caption="x"*1024), self.fake_tg, admin, {self.uid})
        self.assertFalse(any(m in ("copyMessage", "sendRichMessage") for m, _ in self.calls))
        self.assertEqual(ongoing._STATES[self.uid]["step"], "message")
        self.assertEqual(ongoing._STATES[self.uid]["pending_link"], "https://example.com/first")

    def test_link_first_without_header_uses_original_copy(self):
        self.save_settings()
        admin = lambda uid: True
        ongoing.handle_message(self.message(1, "/ongoing"), self.fake_tg, admin, {self.uid})
        ongoing.handle_message(self.message(2, "https://example.com/first"), self.fake_tg, admin, {self.uid})
        ongoing.handle_message(self.message(3, "Original text"), self.fake_tg, admin, {self.uid})
        self.assertEqual([p["message_id"] for m,p in self.calls if m == "copyMessage"], [3,3])


if __name__ == "__main__":
    unittest.main()
