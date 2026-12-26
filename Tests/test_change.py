import unittest
from unittest.mock import patch

from features import change


from configured_installation import setUpModule

class FakeMongoResult:
    def __init__(self, matched_count=1, deleted_count=1):
        self.matched_count = matched_count
        self.deleted_count = deleted_count


class FakeMongoCursor(list):
    def sort(self, key, direction):
        self[:] = sorted(self, key=lambda record: record.get(key, 0), reverse=direction < 0)
        return self


class FakeQueueCollection:
    def __init__(self):
        self.headers = {}
        self.items = {}
        self.database = self
        self.name = "change_task_queues"

    def __getitem__(self, name):
        return self

    def create_index(self, *args, **kwargs):
        return None

    def find_one(self, query, sort=None):
        if "uid" not in query:
            return self.headers.get(query["_id"])
        records = [
            record for record in self.items.values()
            if all(record.get(key) == value for key, value in query.items())
        ]
        if sort and records:
            key, direction = sort[0]
            records.sort(key=lambda record: record.get(key, 0), reverse=direction < 0)
        return dict(records[0]) if records else None

    def find_one_and_update(self, query, update, **kwargs):
        header = self.headers.setdefault(query["_id"], {"_id": query["_id"]})
        for key, value in update.get("$inc", {}).items():
            header[key] = int(header.get(key) or 0) + value
        return dict(header)

    def find(self, query, projection=None):
        if "uid" in query:
            return FakeMongoCursor([
                dict(record) for record in self.items.values()
                if record.get("uid") == query["uid"]
            ])
        return FakeMongoCursor([])

    def count_documents(self, query):
        return sum(record.get("uid") == query["uid"] for record in self.items.values())

    def update_one(self, query, update, upsert=False):
        is_item = (
            "uid" in query
            or any(key in update.get("$set", {}) for key in ("uid", "sequence", "task"))
        )
        if not is_item:
            header = self.headers.setdefault(query["_id"], {"_id": query["_id"]})
            for key, value in update.get("$set", {}).items():
                header[key] = value
            for key in update.get("$unset", {}):
                header.pop(key, None)
            for key, value in update.get("$inc", {}).items():
                header[key] = int(header.get(key) or 0) + value
            return FakeMongoResult()
        item = self.items.setdefault(query["_id"], {"_id": query["_id"]})
        for key, value in update.get("$set", {}).items():
            if key.startswith("task."):
                item.setdefault("task", {})[key[5:]] = value
            else:
                item[key] = value
        return FakeMongoResult()

    def delete_one(self, query):
        if "uid" not in query:
            return FakeMongoResult(deleted_count=int(self.headers.pop(query["_id"], None) is not None))
        return FakeMongoResult(deleted_count=int(self.items.pop(query["_id"], None) is not None))

    def delete_many(self, query):
        ids = [key for key, record in self.items.items() if record.get("uid") == query["uid"]]
        for key in ids:
            del self.items[key]
        return FakeMongoResult(deleted_count=len(ids))


class ChangePersistentPromptTests(unittest.TestCase):
    def test_prompt_explicitly_bypasses_shared_panel_router(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 88}}
        state = {"progress_message_id": 77, "bot_messages": [77]}
        change._prompt(fake_tg, 123, state, "Next step")
        self.assertTrue(calls)
        self.assertTrue(all(payload.get("_bypass_active_panel_router") for _, payload in calls))
        self.assertEqual(state["progress_message_id"], 77)

    def test_failed_edit_preserves_original_message(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "editMessageText":
                return {"ok": False, "description": "message can't be edited"}
            if method == "sendMessage":
                return {"ok": True, "result": {"message_id": 88}}
            return {"ok": True}
        state = {"progress_message_id": 77, "bot_messages": [77]}
        result = change._prompt(fake_tg, 123, state, "Next step")
        self.assertFalse(result["ok"])
        self.assertEqual(state["progress_message_id"], 77)
        self.assertEqual(state["bot_messages"], [77])
        self.assertEqual([method for method, _ in calls], ["editMessageText"])

    def test_prompt_edits_existing_message_without_blank_keyboard_helper(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "editMessageText":
                return {"ok": True, "result": {"message_id": 77}}
            return {"ok": True}
        state = {"progress_message_id": 77, "bot_messages": [77]}
        change._prompt(fake_tg, 123, state, "Next step")
        self.assertEqual(state["progress_message_id"], 77)
        self.assertEqual([method for method, _ in calls], ["editMessageText"])
        self.assertEqual(calls[0][1]["reply_markup"], {"inline_keyboard": []})

    def test_progress_prompt_removes_inline_buttons_without_sending_blank_message(self):
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 77}}

        state = {"progress_message_id": 77}
        change._progress_prompt(
            fake_tg, 123, state, "Processing", {"remove_keyboard": True},
        )
        self.assertEqual([method for method, _ in calls], ["editMessageText"])
        self.assertEqual(calls[0][1]["reply_markup"], {"inline_keyboard": []})


class ChangePanelRegressionTests(unittest.TestCase):
    def test_quality_selection_has_default_first_and_no_navigation_buttons(self):
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 77}}

        state = {"progress_message_id": 77, "bot_messages": [77]}
        change._batch_start_prompt(fake_tg, 123, state)
        markup = calls[0][1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(markup[0][0]["text"], "Dᴇғᴀᴜʟᴛ")
        labels = [button["text"] for row in markup for button in row]
        self.assertNotIn("Back", labels)
        self.assertNotIn("Cancel", labels)

    def test_source_messages_first_forward_updates_the_persistent_panel(self):
        uid = 54321
        state = {
            "step": "source_auto", "progress_message_id": 77,
            "bot_messages": [77], "selection_mode": "range",
        }
        change._STATES[uid] = state
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": payload.get("message_id", 99)}}

        try:
            with patch.object(change, "_bot_admin_check", return_value=(True, "")):
                handled = change.handle_message(
                    {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
                     "message_id": 90, "forward_origin": {
                         "type": "channel", "chat": {"id": -100123, "type": "channel"},
                         "message_id": 10,
                     }},
                    fake_tg, lambda user_id: True, {uid},
                )
            self.assertTrue(handled)
            self.assertEqual(state["step"], "source_last")
            self.assertTrue(any(
                method == "editMessageText" and payload.get("message_id") == 77
                and "FIRST forward saved" in payload.get("text", "")
                for method, payload in calls
            ))
        finally:
            change._STATES.pop(uid, None)

    def test_changeT_direct_caption_starts_next_task_on_existing_panel(self):
        uid = 54322
        state = {"step": "queue_confirm", "queue_mode": True,
                 "progress_message_id": 77, "bot_messages": [77]}
        change._STATES[uid] = state
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": payload.get("message_id", 99)}}

        try:
            with patch.object(change, "_queue_count", return_value=1):
                handled = change.handle_message(
                    {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
                     "message_id": 90, "text": "Next task caption"},
                    fake_tg, lambda user_id: True, {uid},
                )
            self.assertTrue(handled)
            self.assertEqual(change._STATES[uid]["step"], "cover")
            self.assertEqual(change._STATES[uid]["caption"], "Next task caption")
            self.assertEqual(change._STATES[uid]["progress_message_id"], 77)
            self.assertTrue(any(method == "editMessageText" and payload.get("message_id") == 77
                                and "Task 2 of 100" in payload.get("text", "")
                                for method, payload in calls))
        finally:
            change._STATES.pop(uid, None)


class ChangePosterFailureTests(unittest.TestCase):
    def test_poster_metadata_failure_never_sends_normal_copy(self):
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "forwardMessage":
                return {"ok": False, "description": "source message unavailable"}
            return {"ok": True, "result": {"message_id": 900}}

        result = change._copy_change_range(
            fake_tg,
            source_chat=-100123,
            first_id=17,
            last_id=17,
            destination=-100456,
            caption="New caption",
            entities=[],
            count_start=1,
            token="test-token",
            cover_id="poster-file-id",
            metadata_chat_id=12345,
        )

        self.assertEqual(result["copied"], 0)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual([method for method, _ in calls], ["forwardMessage"])


class ChangeQualityKeyboardLayoutTests(unittest.TestCase):
    def test_starting_quality_keyboard_uses_two_buttons_per_row(self):
        expected = {"inline_keyboard": [
            [{"text": "Dᴇғᴀᴜʟᴛ", "callback_data": "change:quality-default"}],
            [{"text": "480p", "callback_data": "change:quality-start:480p"},
             {"text": "720p", "callback_data": "change:quality-start:720p"}],
            [{"text": "1080p", "callback_data": "change:quality-start:1080p"},
             {"text": "4K", "callback_data": "change:quality-start:4k"}],
        ]}
        with patch.object(change, "_prompt", side_effect=lambda tg, uid, state, text, markup=None: markup):
            result = change._quality_start_prompt(None, 12345, {})
        self.assertEqual(result, expected)

    def test_final_quality_keyboard_uses_the_same_two_column_layout(self):
        expected = {"inline_keyboard": [
            [{"text": "480p", "callback_data": "change:quality-final:480p"},
             {"text": "720p", "callback_data": "change:quality-final:720p"}],
            [{"text": "1080p", "callback_data": "change:quality-final:1080p"},
             {"text": "4K", "callback_data": "change:quality-final:4k"}],
        ]}
        with patch.object(change, "_prompt", side_effect=lambda tg, uid, state, text, markup=None: markup):
            result = change._quality_final_prompt(None, 12345, {"quality_start": 0})
        self.assertEqual(result, expected)

    def test_final_quality_keyboard_pairs_remaining_choices_without_cancel(self):
        expected = {"inline_keyboard": [
            [{"text": "720p", "callback_data": "change:quality-final:720p"},
             {"text": "1080p", "callback_data": "change:quality-final:1080p"}],
            [{"text": "4K", "callback_data": "change:quality-final:4k"}],
        ]}
        with patch.object(change, "_prompt", side_effect=lambda tg, uid, state, text, markup=None: markup):
            result = change._quality_final_prompt(None, 12345, {"quality_start": 1})
        self.assertEqual(result, expected)



class ChangeDefaultQualityPresetTests(unittest.TestCase):
    def test_batch_default_selects_480p_to_1080p_and_requests_batch_size(self):
        uid = 45671
        state = {"step": "batch_start", "bot_messages": []}
        change._STATES[uid] = state
        try:
            with patch.object(change, "_cleanup"), patch.object(change, "_prompt") as prompt:
                handled = change.handle_message(
                    {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
                     "message_id": 9, "text": "Dᴇғᴀᴜʟᴛ"},
                    lambda method, payload: {"ok": True}, lambda user_id: True, {uid},
                )
            self.assertTrue(handled)
            self.assertEqual(state["quality_start"], 0)
            self.assertEqual(state["quality_final"], 2)
            self.assertEqual(state["step"], "quality_shift")
            self.assertIn("480p → 1080p", prompt.call_args.args[3])
        finally:
            change._STATES.pop(uid, None)

    def test_multiple_default_selects_480p_to_1080p_without_quality_shift(self):
        uid = 45672
        state = {"step": "quality_start", "bot_messages": [], "cover_id": "existing-cover"}
        change._STATES[uid] = state
        try:
            with patch.object(change, "_cleanup"), patch.object(change, "_begin_source_auto", return_value=True) as begin:
                handled = change.handle_message(
                    {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
                     "message_id": 10, "text": "Dᴇғᴀᴜʟᴛ"},
                    lambda method, payload: {"ok": True}, lambda user_id: True, {uid},
                )
            self.assertTrue(handled)
            self.assertEqual(state["quality_start"], 0)
            self.assertEqual(state["quality_final"], 2)
            self.assertEqual(state["quality_shift"], 0)
            self.assertTrue(state["multiple_quality"])
            begin.assert_called_once()
        finally:
            change._STATES.pop(uid, None)


class ChangeFullVariableTests(unittest.TestCase):
    def test_full_count_formats_keep_existing_start_padding_and_multiplier_rules(self):
        cases = [
            ("{fullcount}", 3, "𝐄ᴘɪsᴏᴅᴇ: 3"),
            ("{full0count}", 1, "𝐄ᴘɪsᴏᴅᴇ: 01"),
            ("{full12count}", 1, "𝐄ᴘɪsᴏᴅᴇ: 12"),
            ("{fullcountx2}", 3, "𝐄ᴘɪsᴏᴅᴇ: 6"),
            ("{full0countx2}", 3, "𝐄ᴘɪsᴏᴅᴇ: 05"),
            ("{full02countx2}", 3, "𝐄ᴘɪsᴏᴅᴇ: 06"),
        ]
        for token, count, expected in cases:
            with self.subTest(token=token):
                rendered, _ = change._replace_count(token, [], count)
                self.assertEqual(rendered, expected)

    def test_full_quality_formats_include_complete_styled_field(self):
        plain, _ = change._replace_quality("{fullquality}", [], 1)
        detailed, _ = change._replace_quality("{fullqualityd}", [], 1)
        ultra, _ = change._replace_quality("{fullqualityd}", [], 3)
        self.assertEqual(plain, "𝐐ᴜᴀʟɪᴛʏ: 720p")
        self.assertEqual(detailed, "𝐐ᴜᴀʟɪᴛʏ: 720p [HD]")
        self.assertEqual(ultra, "𝐐ᴜᴀʟɪᴛʏ: 4K [UHD]")


class ChangeQualityProgressTests(unittest.TestCase):
    def test_quality_progress_reports_total_and_current_quality_count(self):
        state = {
            "count": 7,
            "quality_start": 0,
            "quality_final": 2,
            "quality_shift": 5,
            "quality_count": 7,
        }
        progress = change._quality_progress(state)
        self.assertIn("Total processed: 7", progress)
        self.assertIn("Quality Shift: 480p → 720p → 1080p", progress)
        self.assertIn("Current Quality: 720p", progress)
        self.assertIn("Current Quality Count: 2/5", progress)
        self.assertIn("Overall Quality Progress: 7", progress)

    def test_progress_prompt_edits_existing_message_instead_of_sending_new_one(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 123}}
        state = {"progress_message_id": 99, "bot_messages": [99]}
        result = change._progress_prompt(fake_tg, 12345, state, "Quality changed")
        self.assertTrue(result["ok"])
        self.assertEqual([method for method, _ in calls], ["editMessageText"])
        self.assertEqual(calls[0][1]["message_id"], 99)

    def test_custom_cover_skips_non_video_source(self):
        calls = []
        def fake_tg(method, payload):
            calls.append(method)
            return {"ok": True, "result": {"message_id": 555}}
        result = change._copy_change_range(
            fake_tg, -100123, 17, 17, -100456, "Caption", [], 1,
            token="test-token", cover_id="cover-id",
            source_message_override={"text": "not a video"},
        )
        self.assertEqual(result["copied"], 0)
        self.assertEqual(result["skipped"], 0)
        self.assertEqual(result["ignored"], 1)
        self.assertFalse(result["errors"])
        self.assertEqual(calls, [])


    def test_cancel_command_stops_quality_start_picker(self):
        uid = 12345
        calls = []
        state = {"step": "quality_start", "bot_messages": [88]}
        change._STATES[uid] = state
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 99}}
        try:
            handled = change.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid}, "message_id": 90, "text": "/cancel"},
                fake_tg, lambda user_id: True, {uid},
            )
            self.assertTrue(handled)
            self.assertNotIn(uid, change._STATES)
            self.assertTrue(any(m == "sendMessage" and p.get("text") == "Change cancelled." for m, p in calls))
        finally:
            change._STATES.pop(uid, None)


    def test_destination_picker_edits_same_prompt_and_keeps_message_id(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 99}}
        state = {
            "bot_messages": [99, 100],
            "destination_prompt_message_id": 99,
            "destination_keyboard_message_id": 100,
            "destination_ids": [-100123],
            "destination_names": [{"id": -100123, "title": "My Channel"}],
        }
        result = change._destination_prompt(fake_tg, 12345, state, "Select more or tap Confirm.")
        self.assertTrue(result["ok"])
        self.assertEqual([method for method, _ in calls], ["editMessageText"])
        self.assertEqual(calls[0][1]["message_id"], 99)
        self.assertIn("My Channel", calls[0][1]["text"])
        self.assertNotIn("-100123", calls[0][1]["text"])
        self.assertEqual(state["destination_prompt_message_id"], 99)

    def test_destination_keyboard_keeps_confirm_visible_before_and_after_selection(self):
        state = {}
        empty = change._destination_keyboard(state)
        state["destination_ids"] = [-100123]
        selected = change._destination_keyboard(state)
        self.assertEqual(empty, selected)
        self.assertEqual(empty["keyboard"], selected["keyboard"])
        self.assertEqual([[button["text"] for button in row] for row in empty["keyboard"]], [["Cʜᴀɴɴᴇʟ", "Gʀᴏᴜᴘ"], ["ᴄᴏɴғɪʀᴍ"]])

    def test_destination_prompt_creates_one_persistent_keyboard_message(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 777}}
        state = {"bot_messages": []}
        change._destination_prompt(fake_tg, 12345, state, "Choose a destination.")
        self.assertEqual([method for method, _ in calls], ["sendMessage", "sendMessage"])
        self.assertEqual(state["destination_prompt_message_id"], 777)
        self.assertEqual(state["destination_keyboard_message_id"], 777)
        self.assertNotIn("reply_markup", calls[0][1])
        self.assertEqual(
            [[button["text"] for button in row] for row in calls[1][1]["reply_markup"]["keyboard"]],
            [["Cʜᴀɴɴᴇʟ", "Gʀᴏᴜᴘ"], ["ᴄᴏɴғɪʀᴍ"]],
        )

    def test_multiple_quality_mode_is_offered_and_selected_explicitly(self):
        uid = 12345
        state = {"step": "quality_mode", "bot_messages": [88]}
        change._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 99}}
        try:
            handled = change.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid}, "message_id": 90, "text": "Multiple"},
                fake_tg, lambda user_id: True, {uid},
            )
            self.assertTrue(handled)
            self.assertEqual(state["step"], "quality_start")
            self.assertTrue(state["multiple_quality"])
            self.assertTrue(any(method == "sendMessage" and "Starting Quality" in payload.get("text", "") for method, payload in calls))
        finally:
            change._STATES.pop(uid, None)

    def test_batch_mode_restores_quality_batch_selection_and_shift(self):
        uid = 12346
        state = {"step": "quality_mode", "bot_messages": [88]}
        change._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 99}}
        try:
            handled = change.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid}, "message_id": 90, "text": "Batch"},
                fake_tg, lambda user_id: True, {uid},
            )
            self.assertTrue(handled)
            self.assertEqual(state["step"], "batch_start")
            self.assertFalse(state["multiple_quality"])

            handled = change.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid}, "message_id": 91, "text": "720p"},
                fake_tg, lambda user_id: True, {uid},
            )
            self.assertTrue(handled)
            self.assertEqual(state["step"], "batch_final")
            self.assertEqual(state["quality_start"], 1)

            handled = change.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid}, "message_id": 92, "text": "1080p"},
                fake_tg, lambda user_id: True, {uid},
            )
            self.assertTrue(handled)
            self.assertEqual(state["step"], "quality_shift")
            self.assertEqual(state["quality_final"], 2)

            handled = change.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid}, "message_id": 93, "text": "3"},
                fake_tg, lambda user_id: True, {uid},
            )
            self.assertTrue(handled)
            self.assertEqual(state["step"], "cover")
            self.assertEqual(state["quality_shift"], 3)
            self.assertFalse(state["multiple_quality"])
        finally:
            change._STATES.pop(uid, None)

    def test_batch_single_quality_cover_prompt_has_real_line_breaks(self):
        uid = 12347
        state = {"step": "batch_final", "quality_start": 1, "bot_messages": [88]}
        change._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 99}}
        try:
            handled = change.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid}, "message_id": 90, "text": "720p"},
                fake_tg, lambda user_id: True, {uid},
            )
            self.assertTrue(handled)
            prompt = next(payload["text"] for method, payload in calls if method == "sendMessage" and "COVER IMAGE" in payload.get("text", ""))
            self.assertEqual(state["step"], "cover")
            self.assertEqual(state["quality_shift"], 0)
            self.assertIn(chr(10) * 2, prompt)
            self.assertNotIn(chr(92) + "n", prompt)
        finally:
            change._STATES.pop(uid, None)

    def test_multiple_quality_cover_prompt_renders_real_line_breaks(self):
        uid = 12345
        state = {"step": "quality_final", "quality_start": 0, "bot_messages": [88]}
        change._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 99}}
        try:
            handled = change.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid}, "message_id": 90, "text": "720p"},
                fake_tg, lambda user_id: True, {uid},
            )
            self.assertTrue(handled)
            prompt = next(payload["text"] for method, payload in calls if method == "sendMessage" and "COVER IMAGE" in payload.get("text", ""))
            self.assertIn(chr(10) * 2, prompt)
            self.assertNotIn(chr(92) + "n", prompt)
        finally:
            change._STATES.pop(uid, None)



    def test_caption_attached_cover_skips_cover_prompt_after_quality_shift(self):
        uid = 12348
        state = {"step": "quality_shift", "bot_messages": [88], "cover_id": "attached-poster", "caption": "{quality}"}
        change._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 99}}
        try:
            with patch.object(change, "_bot_admin_check", return_value=(True, "")):
                handled = change.handle_message(
                    {"chat": {"id": uid, "type": "private"}, "from": {"id": uid}, "message_id": 90, "text": "3"},
                    fake_tg, lambda user_id: True, {uid},
                )
            self.assertTrue(handled)
            self.assertEqual(state["step"], "source_auto")
            self.assertEqual(state["cover_id"], "attached-poster")
            self.assertFalse(any("COVER IMAGE" in payload.get("text", "") for method, payload in calls if method == "sendMessage"))
        finally:
            change._STATES.pop(uid, None)

class ChangeRangeAndCoverInputTests(unittest.TestCase):
    def test_private_channel_link_resolves_message_id(self):
        chat_id, message_id = change._forwarded_source_message(
            {"text": "https://t.me/c/123456/789"}
        )
        self.assertEqual((chat_id, message_id), (-100123456, 789))

    def test_public_channel_link_resolves_username_and_message_id(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"id": -100987654, "type": "channel"}}
        chat_id, message_id = change._forwarded_source_message(
            {"text": "Open https://t.me/news_channel/321?single"}, fake_tg
        )
        self.assertEqual((chat_id, message_id), (-100987654, 321))
        self.assertEqual(calls, [("getChat", {"chat_id": "@news_channel"})])

    def test_document_image_cover_accepts_image_filename_without_mime(self):
        msg = {"document": {"file_id": "cover-file", "file_name": "POSTER.PNG", "mime_type": "application/octet-stream"}}
        self.assertEqual(change._cover_id(msg), "cover-file")

    def test_document_image_cover_accepts_image_mime(self):
        msg = {"document": {"file_id": "cover-file", "file_name": "poster.bin", "mime_type": "image/webp"}}
        self.assertEqual(change._cover_id(msg), "cover-file")

    def test_range_skips_deleted_message_and_continues_in_ascending_order(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "forwardMessage" and payload["message_id"] == 11:
                return {"ok": False, "error_code": 400, "description": "Bad Request: message to forward not found"}
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 700 + payload["message_id"], "text": "editable post"}}
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": payload["message_id"] + 1000}}
            return {"ok": True}
        result = change._copy_change_range(
            fake_tg, -100123, 10, 12, -100456, None, [], 0,
        )
        copied_ids = [payload["message_id"] for method, payload in calls if method == "copyMessage"]
        self.assertEqual(copied_ids, [10, 12])
        self.assertEqual(result["copied"], 2)
        self.assertEqual(result["skipped"], 0)
        self.assertEqual(result["missing"], 1)
        self.assertFalse(result["errors"])

    def test_range_resume_skips_checkpointed_ids_and_keeps_count_ordinal(self):
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "forwardMessage":
                return {"ok": True, "result": {
                    "message_id": 700 + payload["message_id"],
                    "video": {"file_id": "video"},
                    "caption": "Original",
                }}
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": 900 + payload["message_id"]}}
            return {"ok": True}

        result = change._copy_change_range(
            fake_tg, -100123, 10, 12, -100456, "Episode {count}", [], 0,
            resume_after_id=11, completed_before=2,
        )
        copied_ids = [
            payload["message_id"] for method, payload in calls
            if method == "copyMessage"
        ]
        captions = [
            payload["caption"] for method, payload in calls
            if method == "editMessageCaption"
        ]
        self.assertEqual(copied_ids, [12])
        self.assertEqual(captions, ["Episode 3"])
        self.assertEqual(result["copied"], 3)

    def test_cover_range_skips_non_forwardable_message_and_continues(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "forwardMessage" and payload["message_id"] == 11:
                return {"ok": False, "error_code": 400, "description": "Bad Request: the message can't be forwarded"}
            if method == "forwardMessage":
                return {"ok": True, "result": {
                    "message_id": 800 + payload["message_id"],
                    "video": {"file_id": "video-file"},
                }}
            return {"ok": True, "result": {"message_id": 900}}
        from types import SimpleNamespace
        with patch.object(change, "_telegram_http_post", return_value=SimpleNamespace(
            json=lambda: {"ok": True, "result": {"message_id": 700}}
        )):
            result = change._copy_change_range(
                fake_tg, -100123, 10, 12, -100456, "New caption", [], 0,
                token="test-token", cover_id="poster-id", metadata_chat_id=12345,
            )
        probed_ids = [payload["message_id"] for method, payload in calls if method == "forwardMessage"]
        self.assertEqual(probed_ids, [10, 11, 12])
        self.assertEqual(result["copied"], 2)
        self.assertEqual(result["skipped"], 0)
        self.assertEqual(result["ignored"], 1)
        self.assertFalse(result["errors"])

    def test_range_still_stops_on_non_deleted_copy_error(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 700 + payload["message_id"], "text": "editable post"}}
            if method == "copyMessage":
                return {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
            return {"ok": True}
        result = change._copy_change_range(
            fake_tg, -100123, 10, 12, -100456, None, [], 0,
        )
        copied_ids = [payload["message_id"] for method, payload in calls if method == "copyMessage"]
        self.assertEqual(copied_ids, [10])
        self.assertEqual(result["copied"], 0)
        self.assertEqual(result["skipped"], 1)
        self.assertIn("stopped here to preserve sequence", result["errors"][0])

    def test_cover_range_skips_deleted_message_during_metadata_probe(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "forwardMessage" and payload["message_id"] == 11:
                return {"ok": False, "error_code": 400, "description": "Bad Request: message to forward not found"}
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 800 + payload["message_id"], "video": {"file_id": "video-file"}}}
            return {"ok": True, "result": {"message_id": 900 + payload.get("message_id", 0)}}
        from types import SimpleNamespace
        with patch.object(change, "_telegram_http_post", return_value=SimpleNamespace(json=lambda: {"ok": True, "result": {"message_id": 700}})):
            result = change._copy_change_range(
                fake_tg, -100123, 10, 12, -100456, None, [], 0,
                token="test-token", cover_id="poster-id", metadata_chat_id=12345,
            )
        probes = [payload["message_id"] for method, payload in calls if method == "forwardMessage"]
        self.assertEqual(probes, [10, 11, 12])
        self.assertEqual(result["copied"], 2)
        self.assertEqual(result["skipped"], 0)
        self.assertEqual(result["missing"], 1)
        self.assertFalse(result["errors"])

    def test_range_counts_only_editable_posts_not_stickers_or_service_notifications(self):
        calls = []
        source_messages = {
            10: {"video": {"file_id": "video-10"}},
            11: {"sticker": {"file_id": "sticker-11"}},
            12: {"pinned_message": {"message_id": 4}},
            13: {"video": {"file_id": "video-13"}},
        }
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "forwardMessage":
                source_mid = payload["message_id"]
                if source_mid == 14:
                    return {"ok": False, "error_code": 400, "description": "Bad Request: message to forward not found"}
                return {"ok": True, "result": {"message_id": 700 + source_mid, **source_messages[source_mid]}}
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": 900 + payload["message_id"]}}
            return {"ok": True}
        result = change._copy_change_range(fake_tg, -100123, 10, 14, -100456, "{count}", [], 0)
        copied_ids = [payload["message_id"] for method, payload in calls if method == "copyMessage"]
        numbered_captions = [payload["caption"] for method, payload in calls if method == "editMessageCaption"]
        self.assertEqual(copied_ids, [10, 13])
        self.assertEqual(result["copied"], 2)
        self.assertEqual(result["missing"], 1)
        self.assertEqual(result["ignored"], 2)
        self.assertEqual(result["skipped"], 0)
        self.assertEqual(numbered_captions, ["1", "2"])
        self.assertFalse(result["errors"])

    def test_cover_range_counts_only_video_posts(self):
        calls = []
        source_messages = {
            20: {"photo": [{"file_id": "photo-20"}]},
            21: {"video": {"file_id": "video-21"}},
            22: {"sticker": {"file_id": "sticker-22"}},
        }
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "forwardMessage":
                mid = payload["message_id"]
                return {"ok": True, "result": {"message_id": 700 + mid, **source_messages[mid]}}
            return {"ok": True, "result": {"message_id": 900 + payload.get("message_id", 0)}}
        from types import SimpleNamespace
        with patch.object(change, "_telegram_http_post", return_value=SimpleNamespace(
            json=lambda: {"ok": True, "result": {"message_id": 800}}
        )):
            result = change._copy_change_range(
                fake_tg, -100123, 20, 22, -100456, None, [], 0,
                token="test-token", cover_id="poster-id", metadata_chat_id=12345,
            )
        self.assertEqual(result["copied"], 1)
        self.assertEqual(result["ignored"], 2)
        self.assertEqual(result["skipped"], 0)
        self.assertFalse(result["errors"])

    def test_quality_range_preflight_keeps_original_source_message_ids(self):
        calls = []
        source_messages = {
            30: {"video": {"file_id": "video-30"}},
            31: {"sticker": {"file_id": "sticker-31"}},
            32: {"video": {"file_id": "video-32"}},
        }
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "forwardMessage":
                mid = payload["message_id"]
                return {"ok": True, "result": {"message_id": 700 + mid, **source_messages[mid]}}
            return {"ok": True}
        posts, missing, ignored, errors = change._collect_change_range_sources(
            fake_tg, -100123, 30, 32, 12345,
        )
        self.assertEqual([post["_change_source_message_id"] for post in posts], [30, 32])
        self.assertEqual(missing, 0)
        self.assertEqual(ignored, 1)
        self.assertFalse(errors)

    def test_range_returns_exact_destination_message_ids_for_auto_handoff(self):
        def fake_tg(method, payload):
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 700 + payload["message_id"], "video": {"file_id": "source"}}}
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": 9000 + payload["message_id"]}}
            return {"ok": True}
        result = change._copy_change_range(
            fake_tg, -100123, 10, 12, -100456, None, [], 0,
        )
        self.assertEqual(result["message_ids"], [9010, 9011, 9012])

    def test_multiple_quality_range_reports_each_exact_output_id_to_auto(self):
        callbacks = []
        def fake_tg(method, payload):
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": 5000 + payload["message_id"]}}
            return {"ok": True}
        state = {
            "caption": None, "entities": [], "quality_start": 0, "quality_final": 0,
            "count": 0,
        }
        def record(destination, source_id, output_id, stage):
            callbacks.append((destination, source_id, output_id, stage))
        report = change._copy_multiple_quality_rounds(
            fake_tg, 12345, state, -100123, 10, 10, [-100456], "token",
            source_messages=[{
                "message_id": 10, "_change_source_message_id": 10,
                "video": {"file_id": "source-video"},
            }],
            delivery_callback=record,
        )
        self.assertEqual(callbacks, [(-100456, 10, 5010, 0)])
        self.assertIn("Total deliveries: 1", report)

    def test_range_continues_in_exact_ascending_order_when_all_messages_exist(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 700 + payload["message_id"], "text": "editable post"}}
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": payload["message_id"] + 1000}}
            return {"ok": True}
        result = change._copy_change_range(
            fake_tg, -100123, 10, 12, -100456, None, [], 0,
        )
        copied_ids = [payload["message_id"] for method, payload in calls if method == "copyMessage"]
        self.assertEqual(copied_ids, [10, 11, 12])
        self.assertEqual(result["copied"], 3)
        self.assertEqual(result["skipped"], 0)



    def test_video_cover_upload_without_message_id_stops_range(self):
        from types import SimpleNamespace
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 900}}
        state = {"video": {"file_id": "source-video"}, "caption": "Original"}
        with patch.object(change, "_telegram_http_post", return_value=SimpleNamespace(json=lambda: {"ok": True, "result": {}})):
            result = change._copy_change_range(
                fake_tg, -100123, 10, 11, -100456, "New caption", [], 0,
                token="test-token", cover_id="poster-file",
                source_message_override=state,
            )
        self.assertEqual(result["copied"], 0)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(calls, [])
        self.assertIn("stopped here to preserve sequence", result["errors"][0])


    def test_final_quality_keeps_processing_and_counts_every_remaining_message(self):
        state = {
            "count": 25,
            "quality_start": 0,
            "quality_final": 2,
            "quality_shift": 5,
            "quality_count": 25,
        }
        progress = change._quality_progress(state)
        self.assertIn("Total processed: 25", progress)
        self.assertIn("Current Quality: 1080p", progress)
        self.assertIn("Current Quality Count: 15 (final quality)", progress)

    def test_range_processes_all_messages_after_final_quality_is_reached(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 700 + payload["message_id"], "video": {"file_id": "source-video"}}}
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": payload["message_id"] + 1000}}
            if method == "editMessageCaption":
                return {"ok": True}
            return {"ok": True}
        result = change._copy_change_range(
            fake_tg, -100123, 10, 18, -100456, "{qualityd}", [], 0,
            quality_shift=2, quality_start=0, quality_final=2,
        )
        copied_ids = [payload["message_id"] for method, payload in calls if method == "copyMessage"]
        captions = [payload["caption"] for method, payload in calls if method == "editMessageCaption"]
        self.assertEqual(copied_ids, list(range(10, 19)))
        self.assertEqual(result["copied"], 9)
        self.assertEqual(captions[:2], ["480p [SD]", "480p [SD]"])
        self.assertEqual(captions[2:4], ["720p [HD]", "720p [HD]"])
        self.assertEqual(captions[4:], ["1080p [FHD]"] * 5)


    def test_one_by_one_keeps_processing_after_final_quality(self):
        uid = 12345
        state = {
            "step": "source_one_by_one",
            "bot_messages": [88],
            "progress_message_id": 88,
            "caption": "{qualityd}",
            "entities": [],
            "destination_ids": [-100456],
            "destination_id": -100456,
            "count": 6,
            "quality_start": 0,
            "quality_final": 2,
            "quality_shift": 2,
            "quality_count": 6,
            "source_message_ids": [],
        }
        change._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 900}}
        try:
            with patch.dict("os.environ", {"BOT_TOKEN": "123456:token"}):
                handled = change.handle_message(
                    {"chat": {"id": uid, "type": "private"}, "from": {"id": uid}, "message_id": 99, "text": "source"},
                    fake_tg, lambda user_id: True, {uid},
                )
            self.assertTrue(handled)
            self.assertIn(uid, change._STATES)
            self.assertEqual(state["count"], 7)
            self.assertEqual(state["quality_count"], 7)
            self.assertTrue(any(method == "editMessageText" and "1080p" in payload["text"] for method, payload in calls))

        finally:
            change._STATES.pop(uid, None)


    def test_multiple_quality_rounds_use_next_source_message_for_each_quality(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": payload["message_id"] + 1000}}
            return {"ok": True}
        state = {
            "caption": "{qualityd} / {count} / {fullcount} / {0countx2}",
            "entities": [],
            "quality_start": 0,
            "quality_final": 1,
            "count": 0,
        }
        source_messages = [
            {"message_id": 10, "text": "source one"},
            {"message_id": 11, "text": "source two"},
            {"message_id": 12, "text": "source three"},
            {"message_id": 13, "text": "source four"},
        ]
        report = change._copy_multiple_quality_rounds(
            fake_tg, 12345, state, 12345, 0, 0, [-100456], "token",
            source_messages=source_messages,
        )
        outputs = [payload["text"] for method, payload in calls if method == "editMessageText"]
        copied_ids = [payload["message_id"] for method, payload in calls if method == "copyMessage"]
        self.assertEqual(copied_ids, [10, 11, 12, 13])
        self.assertEqual(outputs, [
            "480p [SD] / 1 / 𝐄ᴘɪsᴏᴅᴇ: 1 / 01",
            "720p [HD] / 1 / 𝐄ᴘɪsᴏᴅᴇ: 1 / 01",
            "480p [SD] / 2 / 𝐄ᴘɪsᴏᴅᴇ: 2 / 03",
            "720p [HD] / 2 / 𝐄ᴘɪsᴏᴅᴇ: 2 / 03",
        ])
        self.assertEqual(state["count"], 2)
        self.assertIn("Rounds attempted: 2", report)
        self.assertEqual(len(copied_ids), 4)

    def test_multiple_quality_delivers_identical_output_to_destinations_in_parallel(self):
        from threading import Lock
        calls = []
        lock = Lock()
        def fake_tg(method, payload):
            with lock:
                calls.append((method, dict(payload)))
            if method == "copyMessage":
                destination = abs(int(payload["chat_id"])) % 100000
                message_id = destination * 100 + int(payload["message_id"])
                return {"ok": True, "result": {"message_id": message_id}}
            return {"ok": True}
        destinations = [-100456, -100789]
        state = {
            "caption": "{qualityd} / {count}",
            "entities": [],
            "quality_start": 0,
            "quality_final": 1,
            "count": 0,
        }
        source_messages = [
            {"message_id": 20, "text": "source one"},
            {"message_id": 21, "text": "source two"},
            {"message_id": 22, "text": "source three"},
            {"message_id": 23, "text": "source four"},
        ]
        report = change._copy_multiple_quality_rounds(
            fake_tg, 12345, state, 12345, 0, 0, destinations, "token",
            source_messages=source_messages,
        )
        rendered = {destination: {} for destination in destinations}
        for method, payload in calls:
            if method == "editMessageText":
                dest_mid = int(payload["message_id"])
                for destination in destinations:
                    prefix = (abs(destination) % 100000) * 100
                    if dest_mid // 100 == abs(destination) % 100000:
                        rendered[destination][dest_mid - prefix] = payload["text"]
        expected_by_source = {
            20: "480p [SD] / 1",
            21: "720p [HD] / 1",
            22: "480p [SD] / 2",
            23: "720p [HD] / 2",
        }
        for destination in destinations:
            self.assertEqual(rendered[destination], expected_by_source)
        self.assertEqual(state["count"], 2)
        self.assertIn("Destinations: 2", report)

    def test_multiple_quality_range_uses_consecutive_message_ids_across_qualities(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            if method == "forwardMessage":
                return {"ok": True, "result": {"message_id": 700 + payload["message_id"], "video": {"file_id": "source-video"}}}
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": payload["message_id"] + 1000}}
            return {"ok": True}
        state = {
            "caption": "{quality} {count}",
            "entities": [],
            "quality_start": 1,
            "quality_final": 2,
            "count": 0,
        }
        change._copy_multiple_quality_rounds(
            fake_tg, 12345, state, -100123, 10, 15, [-100456], "token",
        )
        copied_ids = [payload["message_id"] for method, payload in calls if method == "copyMessage"]
        outputs = [payload["caption"] for method, payload in calls if method == "editMessageCaption"]
        self.assertEqual(copied_ids, [10, 11, 12, 13, 14, 15])
        self.assertEqual(outputs, ["720p 1", "1080p 1", "720p 2", "1080p 2", "720p 3", "1080p 3"])
    def test_same_start_and_final_quality_skips_shift_count_prompt(self):
        uid = 12345
        state = {"step": "quality_final", "quality_start": 2, "bot_messages": [88]}
        change._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 99}}
        try:
            handled = change.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid}, "message_id": 90, "text": "1080p"},
                fake_tg, lambda user_id: True, {uid},
            )
            self.assertTrue(handled)
            self.assertEqual(state["step"], "cover")
            self.assertEqual(state["quality_shift"], 0)
            self.assertTrue(any(method == "sendMessage" and "COVER IMAGE" in payload["text"] for method, payload in calls))
            self.assertFalse(any(method == "sendMessage" and "how many messages" in payload["text"] for method, payload in calls))
        finally:
            change._STATES.pop(uid, None)


    def test_quality_stage_never_exceeds_selected_final_quality(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 901}}
        result = change._copy_change_range(
            fake_tg, 12345, 10, 10, -100456, "{qualityd}", [], 0,
            quality_shift=2, quality_start=3, quality_final=2,
            source_message_override={"text": "original"},
        )
        self.assertEqual(result["copied"], 1)
        self.assertTrue(any(method == "editMessageText" and payload.get("text") == "1080p [FHD]" for method, payload in calls))
    def test_one_by_one_failure_keeps_original_dm_input_for_retry(self):
        uid = 12345
        calls = []
        state = {
            "step": "source_one_by_one",
            "bot_messages": [500],
            "progress_message_id": 500,
            "destination_ids": [-100456],
            "destination_id": -100456,
            "caption": None,
            "entities": [],
            "count": 0,
            "source_message_ids": [],
        }
        change._STATES[uid] = state

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "copyMessage":
                return {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
            return {"ok": True, "result": {"message_id": 500}}

        with patch.dict("os.environ", {"BOT_TOKEN": "test-token"}):
            handled = change.handle_message(
                {
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid},
                    "message_id": 901,
                    "text": "test source message",
                },
                fake_tg, lambda user_id: True, {uid},
            )

        self.assertTrue(handled)
        self.assertFalse(any(method == "deleteMessage" and payload.get("message_id") == 901 for method, payload in calls))
        self.assertFalse(state.get("source_message_ids"))
        self.assertTrue(any(method == "editMessageText" for method, _ in calls))
        change._STATES.pop(uid, None)


    def test_one_by_one_multiple_quality_processes_each_source_once_and_rotates_quality(self):
        uid = 12345
        state = {
            "step": "source_one_by_one",
            "multiple_quality": True,
            "bot_messages": [500],
            "progress_message_id": 500,
            "destination_ids": [-100456],
            "destination_id": -100456,
            "caption": "{qualityd} / {count}",
            "entities": [],
            "quality_start": 0,
            "quality_final": 2,
            "quality_shift": 0,
            "count": 0,
            "source_message_ids": [],
        }
        change._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "copyMessage":
                return {"ok": True, "result": {"message_id": 900 + len(calls)}}
            return {"ok": True, "result": {"message_id": 500}}
        try:
            with patch.dict("os.environ", {"BOT_TOKEN": "test-token"}):
                for source_mid in (901, 902, 903):
                    handled = change.handle_message(
                        {
                            "chat": {"id": uid, "type": "private"},
                            "from": {"id": uid},
                            "message_id": source_mid,
                            "text": "source post",
                        },
                        fake_tg, lambda user_id: True, {uid},
                    )
                    self.assertTrue(handled)
                    copied_for_source = [
                        payload["message_id"] for method, payload in calls
                        if method == "copyMessage"
                    ]
                    self.assertEqual(copied_for_source, [901, 902, 903][:len(copied_for_source)])
            self.assertEqual(
                [payload["message_id"] for method, payload in calls if method == "copyMessage"],
                [901, 902, 903],
            )
            self.assertEqual(
                [payload["text"] for method, payload in calls if method == "editMessageText" and payload.get("message_id") != 500],
                ["480p [SD] / 1", "720p [HD] / 1", "1080p [FHD] / 1"],
            )
            self.assertEqual(state["count"], 1)
            self.assertEqual(state["multiple_quality_position"], 0)
            self.assertEqual(state["source_message_ids"], [901, 902, 903])
        finally:
            change._STATES.pop(uid, None)

    def test_done_does_not_end_automatic_one_by_one_mode(self):
        uid = 12345
        state = {
            "step": "source_one_by_one",
            "bot_messages": [500],
            "progress_message_id": 500,
            "destination_ids": [-100456],
            "destination_id": -100456,
            "caption": None,
            "entities": [],
            "count": 0,
            "source_message_ids": [],
        }
        change._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 500}}
        try:
            handled = change.handle_message(
                {
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": uid},
                    "message_id": 902,
                    "text": "/done",
                },
                fake_tg, lambda user_id: True, {uid},
            )
            self.assertTrue(handled)
            self.assertIn(uid, change._STATES)
            self.assertFalse(any(method == "copyMessage" for method, _ in calls))
            self.assertTrue(any(method == "deleteMessage" and payload.get("message_id") == 902 for method, payload in calls))
        finally:
            change._STATES.pop(uid, None)



if __name__ == "__main__":
    unittest.main()

class FixedChangeDestinationTests(unittest.TestCase):
    def test_change_starts_with_two_code_fixed_destinations(self):
        uid = 54321
        change._STATES.pop(uid, None)
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 700}}

        try:
            with patch.object(change, "_queue_collection", return_value=FakeQueueCollection()), \
                 patch.object(change, "_queue_count", return_value=0):
                handled = change.handle_message(
                    {
                        "chat": {"id": uid, "type": "private"},
                        "from": {"id": uid},
                        "message_id": 701,
                        "text": "/change",
                    },
                    fake_tg,
                    lambda user_id: True,
                    {uid},
                )
            self.assertTrue(handled)
            state = change._STATES[uid]
            self.assertEqual(state["destination_ids"], [-1001111111112, -1001111111113])
            self.assertEqual(state["destination_id"], -1001111111112)
            self.assertTrue(state["queue_mode"])
            self.assertEqual(state["step"], "caption")
            self.assertFalse(any("Select up to 10 destinations" in str(payload.get("text") or "") for method, payload in calls))
        finally:
            change._STATES.pop(uid, None)


class ChangeTaskQueueTests(unittest.TestCase):
    def tearDown(self):
        change._TASK_QUEUE_RUNNING.clear()
        for uid in (70101, 70102, 70107, 70108, 70112):
            change._STATES.pop(uid, None)

    def test_changeT_queue_head_restores_from_durable_storage(self):
        uid = 70105
        collection = FakeQueueCollection()
        task = {"change_task_id": "saved-task", "source_chat_id": -1001,
                "source_first_id": 10, "source_last_id": 20}
        with patch.object(change, "_queue_collection", return_value=collection), \
             patch.object(change, "_queue_items_collection", return_value=collection):
            self.assertTrue(change._queue_append(uid, task))
            self.assertEqual(change._queue_count(uid), 1)
            self.assertEqual(change._queue_peek(uid), task)

    def test_changeT_legacy_queue_is_migrated_to_ordered_task_documents(self):
        uid = 70110
        collection = FakeQueueCollection()
        collection.headers[str(uid)] = {
            "_id": str(uid),
            "tasks": [
                {"change_task_id": "first", "source_first_id": 1},
                {"change_task_id": "second", "source_first_id": 2},
            ],
        }
        with patch.object(change, "_queue_collection", return_value=collection), \
             patch.object(change, "_queue_items_collection", return_value=collection):
            self.assertEqual(change._queue_count(uid), 2)
            self.assertEqual(change._queue_peek(uid)["change_task_id"], "first")
        self.assertNotIn("tasks", collection.headers[str(uid)])
        self.assertEqual(
            sorted(record["sequence"] for record in collection.items.values()),
            [1, 2],
        )

    def test_changeT_delivery_cursor_is_saved_in_mongo(self):
        uid = 70106
        collection = FakeQueueCollection()
        task = {
            "change_task_id": "task-1",
            "change_delivery_cursors": {
                "-1001": {"message_id": 25, "copied": 12},
            },
        }
        collection.items[f"{uid}:task-1"] = {
            "_id": f"{uid}:task-1", "uid": uid, "task": {"change_task_id": "task-1"},
        }
        with patch.object(change, "_queue_items_collection", return_value=collection):
            self.assertTrue(change._queue_progress_persist(uid, task))
        self.assertEqual(
            collection.items[f"{uid}:task-1"]["task"]["change_delivery_cursors"],
            task["change_delivery_cursors"],
        )

    def test_changeT_startup_offers_continue_for_checkpointed_running_task(self):
        uid = 70107
        queued = [{"change_task_id": "task-2", "source_first_id": 10,
                   "source_last_id": 20, "change_delivery_cursors": {}}]
        class FakeCollection:
            def find_one(self, query):
                return {
                    "running": True,
                    "active_task_id": "task-2",
                }

        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 906}}

        with patch.object(change, "_queue_collection", return_value=FakeCollection()), \
             patch.object(change, "_queue_count", return_value=1), \
             patch.object(change, "_queue_peek", return_value=queued[0]), \
             patch.object(change.threading, "Thread") as thread:
            change.recover_queued_tasks(
                fake_tg,
                lambda user_id: True,
                {uid},
            )
        thread.assert_not_called()
        self.assertTrue(change._STATES[uid]["queue_recovery_pending"])
        self.assertEqual(change._STATES[uid]["progress_message_id"], 906)
        markup = next(
            payload["reply_markup"]
            for method, payload in calls
            if method == "sendMessage"
        )
        self.assertEqual(
            markup["inline_keyboard"],
            [
                [{"text": "Cᴏɴᴛɪɴᴜᴇ", "callback_data": "change:queue:continue"}],
                [{"text": "Cʟᴇᴀʀ Qᴜᴇᴜᴇ", "callback_data": "change:queue:clear"}],
            ],
        )

    def test_changeT_startup_blocks_continue_for_uncheckpointed_multiple_task(self):
        uid = 70108
        queued = [{
            "change_task_id": "task-multiple",
            "multiple_quality": True,
            "change_report_message_id": 900,
        }]
        calls = []

        class FakeCollection:
            def find_one(self, query):
                return {"running": True, "active_task_id": "task-multiple"}

        with patch.object(change, "_queue_collection", return_value=FakeCollection()), \
             patch.object(change, "_queue_count", return_value=1), \
             patch.object(change, "_queue_peek", return_value=queued[0]), \
             patch.object(change.threading, "Thread") as thread:
            change.recover_queued_tasks(
                lambda method, payload: calls.append((method, dict(payload))) or {"ok": True},
                lambda user_id: True,
                {uid},
            )
        thread.assert_not_called()
        self.assertTrue(change._STATES[uid]["queue_recovery_blocked"])
        self.assertEqual(
            calls[0][1]["reply_markup"]["inline_keyboard"],
            [[{"text": "Cʟᴇᴀʀ Qᴜᴇᴜᴇ", "callback_data": "change:queue:clear"}]],
        )
        self.assertIn("Automatic replay is disabled", calls[0][1]["text"])

    def test_changeT_recovery_does_not_edit_a_completed_report(self):
        uid = 70112
        queued = [{
            "change_task_id": "completed",
            "change_report_message_id": 990,
            "change_report_completed": True,
            "change_report_text": "Final report",
        }]

        class FakeCollection:
            def find_one(self, query):
                return {"running": False}

        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 991}}

        with patch.object(change, "_queue_collection", return_value=FakeCollection()), \
             patch.object(change, "_queue_count", return_value=1), \
             patch.object(change, "_queue_peek", return_value=queued[0]):
            change.recover_queued_tasks(fake_tg, lambda user_id: True, {uid})

        self.assertFalse(any(
            method == "editMessageText" and payload.get("message_id") == 990
            for method, payload in calls
        ))
        self.assertTrue(any(
            method == "editMessageReplyMarkup" and payload["message_id"] == 990
            and payload.get("reply_markup", {}).get("inline_keyboard") for method, payload in calls
        ))
        self.assertFalse(any(method == "sendMessage" for method, _ in calls))

    def test_changeT_continue_callback_starts_only_after_owner_choice(self):
        uid = 70112
        change._STATES[uid] = {
            "step": "queue_confirm",
            "progress_message_id": 906,
            "queue_recovery_pending": True,
            "queue_recovery_blocked": False,
            "change_recovery_separate_panel": True,
        }
        callback = {
            "from": {"id": uid},
            "data": "change:queue:continue",
            "message": {
                "message_id": 906,
                "chat": {"id": uid, "type": "private"},
            },
        }
        with patch.object(change, "_delete") as delete, \
             patch.object(change.threading, "Thread") as thread:
            self.assertTrue(
                change.handle_callback(
                    callback, lambda method, payload: {"ok": True},
                    lambda user_id: True, {uid},
                )
            )
        delete.assert_called_once()
        thread.assert_called_once()
        self.assertEqual(thread.call_args.kwargs["target"], change._run_change_task_queue)
        self.assertIn(uid, change._TASK_QUEUE_RUNNING)
        self.assertNotIn(uid, change._STATES)

    def test_failed_changeT_task_stays_saved_for_safe_retry(self):
        uid = 70109
        task = {
            "change_task_id": "task-failed",
            "source_first_id": 10,
            "source_last_id": 20,
            "change_report_message_id": 800,
        }

        collection = FakeQueueCollection()
        collection.items[f"{uid}:task-failed"] = {
            "_id": f"{uid}:task-failed", "uid": uid, "sequence": 1, "task": task,
        }

        def fail_task(*args, **kwargs):
            raise RuntimeError("checkpoint failure")

        with patch.object(change, "_queue_collection", return_value=collection), \
             patch.object(change, "_queue_items_collection", return_value=collection), \
             patch.object(change, "handle_message", side_effect=fail_task):
            change._run_change_task_queue(
                uid, lambda method, payload: {"ok": True},
                lambda user_id: True, {uid},
            )
        self.assertEqual(len(collection.items), 1)
        self.assertEqual(collection.items[f"{uid}:task-failed"]["task"]["change_task_id"], "task-failed")
        self.assertFalse(collection.headers[str(uid)]["running"])

    def test_changeT_queue_uses_one_report_message_per_task(self):
        uid = 70103
        collection = FakeQueueCollection()
        with patch.object(change, "_queue_collection", return_value=collection), \
             patch.object(change, "_queue_items_collection", return_value=collection):
            self.assertTrue(change._queue_append(uid, {
                "change_task_id": "report-task",
                "source_chat_id": -1001, "source_first_id": 10, "source_last_id": 11,
                "caption": "caption",
                "change_report_message_id": 800,
            }))
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "sendMessage":
                return {"ok": True, "result": {"message_id": 900}}
            return {"ok": True, "result": {"message_id": payload.get("message_id", 800)}}
        def fake_handle(msg, task_tg, is_admin, admin_ids):
            task_tg("sendMessage", {"chat_id": uid, "text": "Processing..."})
            change._complete_change_task_report(task_tg, uid, change._STATES[uid], "Finished report")
        with patch.object(change, "handle_message", side_effect=fake_handle), \
             patch.object(change, "_queue_collection", return_value=collection), \
             patch.object(change, "_queue_items_collection", return_value=collection):
            change._run_change_task_queue(uid, fake_tg, lambda user_id: True, {uid})
        edits = [payload for method, payload in calls if method == "editMessageText"]
        self.assertTrue(any(payload.get("message_id") == 800 and payload.get("text") == "Processing..." for payload in edits))
        self.assertTrue(any(payload.get("message_id") == 800 and payload.get("text") == "Finished report" for payload in edits))
        self.assertFalse(any(method == "sendMessage" and payload.get("text", "").startswith("CHANGE TASK") for method,payload in calls))

    def test_completed_changeT_report_is_not_edited_during_queue_recovery(self):
        uid = 70111
        collection = FakeQueueCollection()
        task = {
            "change_task_id": "already-complete",
            "change_report_message_id": 990,
            "change_report_completed": True,
            "change_report_text": "Final report",
            "source_chat_id": -1001,
            "source_first_id": 1,
            "source_last_id": 2,
        }
        with patch.object(change, "_queue_collection", return_value=collection), \
             patch.object(change, "_queue_items_collection", return_value=collection):
            self.assertTrue(change._queue_append(uid, task))
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": payload.get("message_id", 991)}}

        with patch.object(change, "handle_message", side_effect=AssertionError("completed task must not be replayed")), \
             patch.object(change, "_queue_collection", return_value=collection), \
             patch.object(change, "_queue_items_collection", return_value=collection):
            change._run_change_task_queue(uid, fake_tg, lambda user_id: True, {uid})

        self.assertFalse(any(
            method == "editMessageText" and payload.get("message_id") == 990
            for method, payload in calls
        ))

    def test_changet_direct_caption_starts_next_task_and_blocks_over_limit(self):
        uid = 70104
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 901}}
        queue_count = [24]
        change._STATES[uid] = {"step": "queue_confirm", "queue_mode": True, "bot_messages": [800]}
        with patch.object(change, "_queue_count", side_effect=lambda user_id: queue_count[0]):
            handled = change.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
                 "message_id": 14, "text": "Next task caption"},
                fake_tg, lambda user_id: True, {uid},
            )
        self.assertTrue(handled)
        self.assertEqual(change._STATES[uid]["caption"], "Next task caption")
        self.assertEqual(change._STATES[uid]["step"], "cover")
        self.assertTrue(any("Task 25 of 100" in payload.get("text", "") for method, payload in calls))

        change._STATES[uid] = {"step": "queue_confirm", "queue_mode": True, "bot_messages": [800]}
        queue_count[0] = 100
        calls.clear()
        with patch.object(change, "_queue_count", side_effect=lambda user_id: queue_count[0]):
            handled = change.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
                 "message_id": 15, "text": "Another caption"},
                fake_tg, lambda user_id: True, {uid},
            )
        self.assertTrue(handled)
        self.assertEqual(change._STATES[uid]["step"], "queue_confirm")
        self.assertTrue(any("Maximum 100 tasks reached" in payload.get("text", "") for method, payload in calls))
        self.assertFalse(any(
            "Next Process" in str(payload.get("reply_markup", ""))
            for _, payload in calls
        ))
        change._STATES.pop(uid, None)

    def test_changet_restores_saved_queue_instead_of_starting_an_empty_task(self):
        uid = 70105
        queued = [{
            "source_chat_id": -1001, "source_first_id": 10, "source_last_id": 12,
            "change_report_message_id": 949,
        }]
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 950}}

        with patch.object(change, "_queue_count", return_value=1), \
             patch.object(change, "_queue_peek", return_value=queued[0]), \
             patch.object(change, "_queue_collection", return_value=object()):
            handled = change.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
                 "message_id": 16, "text": "/change"},
                fake_tg, lambda user_id: True, {uid},
            )
        self.assertTrue(handled)
        self.assertEqual(change._STATES[uid]["step"], "queue_confirm")
        self.assertTrue(any("Recovered 1 saved /change tasks" in p.get("text", "") for _, p in calls))
        self.assertTrue(any("may repeat messages already delivered" in p.get("text", "") for _, p in calls))
        self.assertTrue(any(p.get("reply_markup", {}).get("inline_keyboard") for _, p in calls))
        change._STATES.pop(uid, None)

    def test_superseding_workflow_keeps_durable_change_queue(self):
        uid = 70106
        queued = [{"source_chat_id": -1001, "source_first_id": 10, "source_last_id": 12}]
        change._STATES[uid] = {"step": "queue_confirm", "queue_mode": True, "bot_messages": []}
        with patch.object(change, "_cleanup"), patch.object(change, "_queue_clear") as clear_queue:
            handled = change.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
                 "message_id": 0, "text": "/cancel", "superseding_workflow": True},
                lambda method, payload: {"ok": True}, lambda user_id: True, {uid},
            )
        self.assertTrue(handled)
        clear_queue.assert_not_called()
        change._STATES.pop(uid, None)

    def test_changet_starts_the_existing_change_setup_with_queue_mode(self):
        uid = 70101
        calls = []
        def fake_tg(method, payload):
            calls.append((method, payload))
            return {"ok": True, "result": {"message_id": 900}}
        with patch.object(change, "_queue_collection", return_value=object()), \
             patch.object(change, "_queue_count", return_value=0):
            handled = change.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
                 "message_id": 12, "text": "/change"},
                fake_tg, lambda user_id: True, {uid},
            )
        self.assertTrue(handled)
        self.assertTrue(change._STATES[uid]["queue_mode"])
        self.assertEqual(change._STATES[uid]["step"], "caption")

    def test_last_forward_saves_task_and_shows_start_without_blank_message(self):
        uid = 70102
        state = {
            "step": "source_last", "queue_mode": True, "bot_messages": [800],
            "progress_message_id": 800, "source_chat_id": -100123,
            "source_first_id": 10, "caption": "caption", "entities": [],
            "destination_ids": [-100456], "destination_id": -100456,
        }
        change._STATES[uid] = state
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            return {"ok": True, "result": {"message_id": 901}}
        with patch.object(change, "_queue_count", return_value=0), \
             patch.object(change, "_queue_append", return_value=True) as append:
            handled = change.handle_message(
                {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
                 "message_id": 13, "forward_origin": {
                     "type": "channel", "chat": {"id": -100123, "type": "channel"},
                     "message_id": 20,
                 }},
                fake_tg, lambda user_id: True, {uid},
            )
        self.assertTrue(handled)
        task = append.call_args.args[1]
        self.assertEqual((task["source_chat_id"], task["source_first_id"], task["source_last_id"]),
                         (-100123, 10, 20))
        self.assertEqual(task["caption"], "caption")
        self.assertEqual(task["change_report_message_id"], 800)
        self.assertEqual(change._STATES[uid]["step"], "queue_confirm")
        self.assertFalse(any(m == "sendMessage" for m, _ in calls))
        self.assertEqual(change._STATES[uid]["progress_message_id"], task["change_report_message_id"])
        keyboards = [p.get("reply_markup", {}).get("inline_keyboard") for m, p in calls if m in {"sendMessage", "editMessageText"}]
        self.assertIn([[
            {"text": "Start", "callback_data": "change:queue:start"},
        ]], keyboards)
        self.assertFalse(any("Next Process" in str(markup) for markup in keyboards))
        self.assertFalse(any("Cancel" in str(markup) for markup in keyboards))
        self.assertFalse(any(
            method == "sendMessage" and not str(payload.get("text") or "").strip()
            for method, payload in calls
        ))



class ChangeFloodWaitTests(unittest.TestCase):
    def test_retry_after_is_not_capped(self):
        self.assertEqual(change._telegram_retry_delay(
            {"parameters": {"retry_after": 125}}, 0
        ), 125)

    def test_429_waits_and_retries_until_telegram_accepts_request(self):
        responses = [
            {"ok": False, "error_code": 429, "parameters": {"retry_after": 91}},
            {"ok": False, "error_code": 429, "parameters": {"retry_after": 123}},
            {"ok": False, "error_code": 429, "parameters": {"retry_after": 4}},
            {"ok": False, "error_code": 429, "parameters": {"retry_after": 7}},
            {"ok": True, "result": {"message_id": 1}},
        ]
        waits = []
        def fake_call(*args, **kwargs):
            return responses.pop(0)
        with patch.object(change.time, "sleep", side_effect=waits.append):
            result = change._telegram_with_retry(fake_call, "copyMessage", {})
        self.assertTrue(result["ok"])
        self.assertEqual(waits, [91, 123, 4, 7])



    def test_saved_tasks_run_in_order_and_each_report_is_kept(self):
        uid = 70103
        collection = FakeQueueCollection()
        tasks = [
            {"change_task_id": "task-first", "change_report_message_id": 801, "source_chat_id": -1001, "source_first_id": 10, "source_last_id": 12, "caption": "first"},
            {"change_task_id": "task-second", "change_report_message_id": 802, "source_chat_id": -1002, "source_first_id": 20, "source_last_id": 22, "caption": "second"},
        ]
        with patch.object(change, "_queue_collection", return_value=collection), \
             patch.object(change, "_queue_items_collection", return_value=collection):
            for task in tasks:
                self.assertTrue(change._queue_append(uid, task))
            self.assertTrue(change._queue_append(uid, tasks[0]))
            self.assertEqual(change._queue_count(uid), 2)
        order = []
        sent = []
        next_message_id = [700]
        def fake_handle(msg, tg, is_admin, admin_ids):
            state = change._STATES[uid]
            origin = msg["forward_origin"]
            order.append((state["caption"], origin["chat"]["id"], origin["message_id"]))
            change._complete_change_task_report(
                tg, uid, state, "Final report for " + state["caption"],
            )
            change._STATES.pop(uid, None)
            return True
        def fake_tg(method, payload):
            sent.append((method, dict(payload)))
            result_id = int(payload.get("message_id") or next_message_id[0])
            if method == "sendMessage":
                next_message_id[0] += 1
            return {"ok": True, "result": {"message_id": result_id}}
        with patch.object(change, "handle_message", side_effect=fake_handle), \
             patch.object(change, "_queue_collection", return_value=collection), \
             patch.object(change, "_queue_items_collection", return_value=collection):
            self.assertEqual(
                sorted(record["sequence"] for record in collection.items.values()),
                [1, 2],
            )
            change._run_change_task_queue(uid, fake_tg, lambda user_id: True, {uid})
        self.assertEqual(order, [
            ("first", -1001, 12),
            ("second", -1002, 22),
        ])
        report_edits = [p for method, p in sent if method == "editMessageText" and "Final report" in p.get("text", "")]
        self.assertEqual([p["message_id"] for p in report_edits], [801, 802])
        self.assertIn("Final report for first", report_edits[0]["text"])
        self.assertIn("Final report for second", report_edits[1]["text"])
        self.assertFalse(any("Final report" in p.get("text", "") for method, p in sent if method == "sendMessage"))
        self.assertNotIn(uid, change._STATES)



class ChangeCommandRemapTests(unittest.TestCase):
    def test_change_starts_the_existing_queue_workflow(self):
        uid = 7654322
        change._STATES.pop(uid, None)
        try:
            calls = []

            def fake_tg(method, payload):
                calls.append((method, dict(payload)))
                return {"ok": True, "result": {"message_id": 88}}

            with (
                patch.object(change, "_queue_collection", return_value=FakeQueueCollection()),
                patch.object(change, "_queue_count", return_value=0),
                patch.object(change, "_FIXED_DESTINATIONS", [-100123]),
                patch.object(change, "_delete"),
            ):
                handled = change.handle_message(
                    {"chat": {"id": uid, "type": "private"}, "from": {"id": uid},
                     "message_id": 11, "text": "/change"},
                    fake_tg, lambda user_id: True, {uid},
                )
            self.assertTrue(handled)
            self.assertTrue(change._STATES[uid]["queue_mode"])
            self.assertEqual(change._STATES[uid]["step"], "caption")
            self.assertTrue(any(method == "sendMessage" for method, _ in calls))
        finally:
            change._STATES.pop(uid, None)
