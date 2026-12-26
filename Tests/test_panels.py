import unittest
from unittest.mock import Mock, patch

import bot


class DetailsReplyKeyboardCleanupTests(unittest.TestCase):
    def test_picker_survives_restart_until_keyboard_is_dismissed(self):
        from core.mongo_storage import _MemoryCollection
        store = _MemoryCollection()
        uid = 12345
        with (
            patch.object(bot, "supabase", Mock(db={bot.PROCESS_CANCEL_FENCES_COLLECTION: store})),
            patch.object(bot, "ADMIN_IDS", {uid}),
            patch.object(bot, "PICKER_LOADED", set()),
            patch.object(bot, "PICKER_ANCHORS", {}),
            patch.object(bot, "tg") as tg,
        ):
            store.update_one({"uid": uid}, {"$set": {"cancel_message_id": 71}}, upsert=True)
            bot._save_picker_anchor(uid, 72)
            bot.PICKER_LOADED.clear()
            self.assertEqual(bot._process_cancel_fence(uid), 71)
            bot._retire_picker(uid)
            tg.assert_called_once_with("deleteMessage", {"chat_id": uid, "message_id": 72})
            bot.PICKER_LOADED.clear()
            self.assertEqual(bot._process_cancel_fence(uid), 71)
            self.assertNotIn(uid, bot.PICKER_ANCHORS)

    def test_keyboard_removal_helper_deletes_its_temporary_message(self):
        calls = []
        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "sendMessage":
                return {"ok": True, "result": {"message_id": 999}}
            return {"ok": True}
        with patch.object(bot, "tg", fake_tg):
            bot._dismiss_native_reply_keyboard(123)
        self.assertIn(("sendMessage", {"chat_id": 123, "text": "\u2063", "reply_markup": {"remove_keyboard": True}}), calls)
        self.assertIn(("deleteMessage", {"chat_id": 123, "message_id": 999}), calls)

    def test_details_completion_clears_session_and_dismisses_keyboard(self):
        with (
            patch.object(bot, "_clear_session") as clear_session,
            patch.object(bot, "_dismiss_native_reply_keyboard") as dismiss_keyboard,
        ):
            bot._finish_details_workflow(123, 123)
        clear_session.assert_called_once_with(123)
        dismiss_keyboard.assert_called_once_with(123)


class PostDestinationPromptTests(unittest.TestCase):
    def test_destination_additions_edit_the_existing_selector_prompt(self):
        uid = 12345
        state = {}
        calls = []

        def fake_tg(method, payload):
            calls.append((method, dict(payload)))
            if method == "sendMessage":
                return {"ok": True, "result": {"message_id": 500}}
            return {"ok": True}

        with (
            patch.object(bot, "_session", return_value=state),
            patch.object(bot, "_set_session", side_effect=lambda _uid, value: state.update(value)),
            patch.object(bot, "_destination_resolve_names"),
            patch.object(bot, "_destination_targets", return_value=[]),
            patch.object(bot, "_active_panel_for_chat", return_value=(uid, 77)),
            patch.object(bot, "edit", return_value={"ok": True}) as edit,
            patch.object(bot, "tg", side_effect=fake_tg),
        ):
            draft = {"id": "draft-1", "created_by": uid, "targets": []}
            bot.destination_menu(uid, 77, draft)
            bot.destination_menu(uid, 77, draft)

        self.assertEqual([method for method, _ in calls].count("sendMessage"), 1)
        prompt_edits = [payload for method, payload in calls if method == "editMessageText"]
        self.assertEqual(prompt_edits, [])
        self.assertEqual([call.args[1] for call in edit.call_args_list], [77, 77])
        self.assertNotIn("Choose Group, Channel, or User", edit.call_args.args[2])
        keyboard = next(
            payload["reply_markup"]["keyboard"]
            for method, payload in calls
            if method == "sendMessage"
        )
        self.assertEqual([[b["text"] for b in row] for row in keyboard], [["Cʜᴀɴɴᴇʟ", "Gʀᴏᴜᴘ"]])
        for button in keyboard[0]:
            self.assertEqual(
                button["request_chat"]["user_administrator_rights"],
                {"can_manage_chat": True},
            )
            self.assertNotIn("user_is_admin", button["request_chat"])

    def test_single_post_chat_picker_requests_manage_chat_right(self):
        uid = 12345
        draft = {"id": "draft-1", "created_by": uid}
        for chat_type in ("channel", "group"):
            with self.subTest(chat_type=chat_type):
                calls = []

                def fake_tg(method, payload):
                    calls.append((method, dict(payload)))
                    return {"ok": True, "result": {"message_id": 501}}

                with (
                    patch.object(bot, "draft_load", return_value=draft),
                    patch.object(bot, "_destination_targets", return_value=[]),
                    patch.object(bot, "_session", return_value={}),
                    patch.object(bot, "_set_session"),
                    patch.object(bot, "tg", side_effect=fake_tg),
                ):
                    self.assertTrue(
                        bot._start_destination_picker(uid, uid, "draft-1", chat_type, 77)
                    )

                payload = next(
                    payload for method, payload in calls
                    if method == "sendMessage"
                )
                request_chat = payload["reply_markup"]["keyboard"][0][0]["request_chat"]
                self.assertEqual(
                    request_chat["user_administrator_rights"],
                    {"can_manage_chat": True},
                )
                self.assertNotIn("user_is_admin", request_chat)

    def test_title_uses_caption_with_media_and_deletes_consumed_input(self):
        uid = 12345
        state = {"flow": "post_builder", "step": "title", "pid": "draft-1"}
        draft = {"id": "draft-1"}
        media = {"type": "photo", "file_id": "photo-file"}
        msg = {
            "message_id": 501,
            "text": "",
            "caption": "A normal title",
            "caption_entities": [],
            "photo": [{"file_id": "photo-file"}],
        }
        with (
            patch.object(bot, "_session", return_value=state),
            patch.object(bot, "draft_load", return_value=draft),
            patch.object(bot, "extract_media", return_value=media),
            patch.object(bot, "draft_save", return_value=True),
            patch.object(bot, "log_activity"),
            patch.object(bot, "_title_emoji_panel_clear"),
            patch.object(bot, "_delete_admin_input_async") as delete_input,
            patch.object(bot, "_post_return", return_value={"ok": True}),
        ):
            handled = bot._handle_admin_text_unlocked(uid, uid, msg)

        self.assertTrue(handled)
        self.assertEqual(draft["title"], "A normal title")
        self.assertEqual(draft["media_items"], [media])
        delete_input.assert_called_once_with(uid, 501)


class PublishedButtonLabelTests(unittest.TestCase):
    def test_published_button_label_is_preserved_through_keyboard_and_telegram_send(self):
        original_label = "ᴏᴘᴇɴ NOW"
        rows = bot.build_published_keyboard([[
            {
                "text": original_label,
                "kind": "url",
                "url": "https://example.com",
            }
        ]])
        markup = bot.kb(rows)
        expected_label = original_label
        self.assertEqual(markup["inline_keyboard"][0][0]["text"], expected_label)

        captured = {}

        class FakeResponse:
            def json(self):
                return {"ok": True, "result": {"message_id": 1}}

        class FakeSession:
            def post(self, url, json, timeout):
                captured["payload"] = json
                return FakeResponse()

        with patch.object(bot, "BOT_TOKEN", "test-token"), patch.object(
            bot, "_tg_session", return_value=FakeSession()
        ):
            result = bot.tg("sendMessage", {
                "chat_id": -100123,
                "text": "Post",
                "reply_markup": markup,
            })

        self.assertTrue(result["ok"])
        button = captured["payload"]["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["text"], expected_label)
        self.assertNotIn("_preserve_button_content", button)


class OutgoingKeyboardLabelPreservationTests(unittest.TestCase):
    def test_source_and_user_authored_button_markers_preserve_exact_text(self):
        captured = {}

        class FakeResponse:
            def json(self):
                return {"ok": True, "result": {"message_id": 3}}

        class FakeSession:
            def post(self, url, json, timeout):
                captured["payload"] = json
                return FakeResponse()

        with patch.object(bot, "BOT_TOKEN", "test-token"), patch.object(
            bot, "_tg_session", return_value=FakeSession()
        ):
            result = bot.tg("sendMessage", {
                "chat_id": -100123,
                "text": "Post",
                "reply_markup": {"inline_keyboard": [[{
                    "text": "Watch Episode",
                    "callback_data": "watch",
                    "_preserve_button_content": True,
                    "_user_button_text": True,
                }]]},
            })

        self.assertTrue(result["ok"])
        button = captured["payload"]["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["text"], "Watch Episode")
        self.assertNotIn("_preserve_button_content", button)
        self.assertNotIn("_user_button_text", button)


class ReplyKeyboardSmallCapsTests(unittest.TestCase):
    def test_native_reply_keyboard_labels_are_small_caps(self):
        captured = {}

        class FakeResponse:
            def json(self):
                return {"ok": True, "result": {"message_id": 2}}

        class FakeSession:
            def post(self, url, json, timeout):
                captured["payload"] = json
                return FakeResponse()

        markup = {
            "keyboard": [
                ["CHANNEL", "GROUP"],
                [{"text": "CONFIRM", "request_chat": {"request_id": 1}},
                 {"text": "Cancel"}],
            ],
            "resize_keyboard": True,
        }
        with patch.object(bot, "BOT_TOKEN", "test-token"), patch.object(
            bot, "_tg_session", return_value=FakeSession()
        ):
            result = bot.tg("sendMessage", {
                "chat_id": -100123,
                "text": "Choose destination",
                "reply_markup": markup,
            })

        self.assertTrue(result["ok"])
        labels = captured["payload"]["reply_markup"]["keyboard"]
        self.assertEqual(labels[0], ["ᴄʜᴀɴɴᴇʟ", "ɢʀᴏᴜᴘ"])
        self.assertEqual(labels[1][0]["text"], "ᴄᴏɴғɪʀᴍ")
        self.assertEqual(labels[1][1]["text"], "ᴄᴀɴᴄᴇʟ")
        self.assertEqual(markup["keyboard"][0], ["CHANNEL", "GROUP"])


class SmallCapsControlTextTests(unittest.TestCase):
    def test_small_caps_cancel_and_confirm_normalize_to_control_values(self):
        self.assertEqual(bot._fontpost_normalize_control_text("ᴄᴀɴᴄᴇʟ"), "cancel")
        self.assertEqual(bot._fontpost_normalize_control_text("ᴄᴏɴғɪʀᴍ"), "confirm")
        self.assertEqual(bot._fontpost_normalize_control_text("ᴏɴᴇ ʙʏ ᴏɴᴇ"), "one by one")

    def test_arbitrary_user_content_is_not_normalized(self):
        value = "ᴍʏ ᴘᴏsᴛ ᴛᴇxᴛ"
        self.assertEqual(bot._fontpost_normalize_control_text(value), value)


class SettingsMenuTests(unittest.TestCase):
    def test_settings_page_lists_distinct_features_without_draft_subpage(self):
        rows = bot.settings_menu_rows()
        callbacks = [button.get("callback_data") for row in rows for button in row]
        self.assertIn("cfg:open:post", callbacks)
        self.assertCountEqual(callbacks, [
            "cfg:open:post", "as:open", "cfg:open:anime", "cfg:open:change",
            "cfg:open:ongoing", "cfg:open:caption", "cfg:open:fake",
            "cfg:open:mtproto", "cfg:open:files", "root",
        ])
        self.assertNotIn("cfg:open:extract", callbacks)
        self.assertIn("cfg:open:fake", callbacks)
        self.assertNotIn("settings_feature:empty", callbacks)
        self.assertNotIn("settings_feature:replace", callbacks)
        self.assertNotIn("post_drafts", callbacks)
        labels = [button.get("text") for row in rows for button in row]
        self.assertEqual(len(labels), len(set(labels)))


class FirstFeaturePromptPanelTests(unittest.TestCase):
    def test_plain_feature_prompt_never_becomes_a_panel(self):
        uid = 12345
        captured = {}
        class FakeResponse:
            def json(self):
                return {"ok": True, "result": {"message_id": 901}}
        class FakeSession:
            def post(self, url, json, timeout):
                captured["payload"] = json
                return FakeResponse()
        previous = getattr(bot.TG_LOCAL, "panel_prompt_mode", False)
        bot.TG_LOCAL.panel_prompt_mode = True
        try:
            with (
                patch.object(bot, "BOT_TOKEN", "test-token"),
                patch.object(bot, "ADMIN_IDS", {uid}),
                patch.object(bot, "_tg_session", return_value=FakeSession()),
                patch.object(bot, "_active_panel_for_chat", return_value=None),
                patch.object(bot, "_remember_panel") as remember,
                patch.object(bot, "_command_panel_ids_save") as save,
            ):
                result = bot.tg("sendMessage", {"chat_id": uid, "text": "First feature prompt"})
            self.assertTrue(result["ok"])
            remember.assert_not_called()
            save.assert_not_called()
            self.assertEqual(captured["payload"]["text"], "<i>First feature prompt</i>")
        finally:
            bot.TG_LOCAL.panel_prompt_mode = previous

    def test_native_reply_keyboard_is_not_promoted_to_inline_panel(self):
        uid = 12345
        class FakeResponse:
            def json(self):
                return {"ok": True, "result": {"message_id": 902}}
        class FakeSession:
            def post(self, url, json, timeout):
                return FakeResponse()
        previous = getattr(bot.TG_LOCAL, "panel_prompt_mode", False)
        bot.TG_LOCAL.panel_prompt_mode = True
        try:
            with (
                patch.object(bot, "BOT_TOKEN", "test-token"),
                patch.object(bot, "ADMIN_IDS", {uid}),
                patch.object(bot, "_tg_session", return_value=FakeSession()),
                patch.object(bot, "_active_panel_for_chat", return_value=None),
                patch.object(bot, "_remember_panel") as remember,
            ):
                bot.tg("sendMessage", {"chat_id": uid, "text": "Choose", "reply_markup": {"keyboard": [["Cancel"]]}})
            remember.assert_not_called()
        finally:
            bot.TG_LOCAL.panel_prompt_mode = previous


class FeatureCommandPanelCleanupTests(unittest.TestCase):
    def test_feature_start_clears_old_panel_without_sending_a_new_panel(self):
        uid = 12345
        with (
            patch.object(bot, "_builder_preview_clear"),
            patch.object(bot, "_command_panel_ids_load", return_value=[(uid, 77)]),
            patch.object(bot, "_active_panel_for_chat", return_value=(uid, 77)),
            patch.object(bot, "_forget_panel") as forget,
            patch.object(bot, "_delete_command_panel_ids", return_value=[]) as delete,
            patch.object(bot, "_command_panel_ids_save") as save,
            patch.object(bot, "_cleanup_private_transient_messages"),
        ):
            bot.command_panel_clear(uid, uid)
        forget.assert_called_once_with(uid)
        delete.assert_called_once_with([(uid, 77)], uid)
        save.assert_called_once_with(uid, [])


class OwnerProcessingMessageTests(unittest.TestCase):
    def test_owner_processing_indicator_does_not_send_a_status_message(self):
        uid = 12345
        with (
            patch.object(bot, "OWNER_IDS", {uid}),
            patch.object(bot, "_owner_chat_action_for_update", return_value="typing"),
            patch.object(bot, "tg") as tg,
        ):
            handle = bot._owner_processing_begin(uid, {"message": {"text": "/copy_messages"}})
        self.assertIsNone(handle["status_message_id"])
        self.assertIn("state", handle)
        tg.assert_not_called()


class PersistentPanelTests(unittest.TestCase):
    def test_media_button_opens_add_prompt_without_intermediate_menu(self):
        draft = {"id": "media-add"}
        with (
            patch.object(bot, "_media_items_get", return_value=[]),
            patch.object(bot, "_prompt") as prompt,
            patch.object(bot, "btn", return_value={"text": "Back"}),
            patch.object(bot, "edit", return_value={"ok": True}) as edit,
        ):
            result = bot._open_media_prompt(12345, 12345, 77, draft)

        self.assertTrue(result["ok"])
        prompt.assert_called_once_with(
            12345, "post", "media", mid=77, pid="media-add",
            return_cb="p_open:media-add",
        )
        self.assertIn("ADD MEDIA", edit.call_args.args[2])

    def test_media_button_opens_replace_prompt_for_existing_media(self):
        draft = {"id": "media-replace"}
        with (
            patch.object(bot, "_media_items_get", return_value=[{"type": "photo"}]),
            patch.object(bot, "_prompt") as prompt,
            patch.object(bot, "btn", return_value={"text": "Back"}),
            patch.object(bot, "edit", return_value={"ok": True}) as edit,
        ):
            result = bot._open_media_prompt(12345, 12345, 77, draft)

        self.assertTrue(result["ok"])
        prompt.assert_called_once_with(
            12345, "post", "media_replace", mid=77, pid="media-replace",
            media_index=0, return_cb="p_open:media-replace",
        )
        self.assertIn("REPLACE MEDIA #1", edit.call_args.args[2])

    def test_publish_starts_delivery_without_confirmation_panel(self):
        uid = 12345
        draft = {"id": "instant-publish"}
        state = {}
        targets = [{"type": "channel", "id": "-100123", "resolved": "-100123"}]
        with (
            patch.object(bot, "_session", return_value=state),
            patch.object(bot, "_set_session") as set_session,
            patch.object(bot, "_destination_resolve_names") as resolve_names,
            patch.object(bot, "_destination_targets", return_value=targets),
            patch.object(bot, "publish_payload", return_value=("sendMessage", {})),
            patch.object(bot, "_execute_publish_confirmation", return_value={"ok": True}) as execute,
            patch.object(bot, "_confirm_panel") as confirm,
        ):
            result = bot.publish(uid, uid, draft)

        self.assertTrue(result["ok"])
        resolve_names.assert_not_called()
        self.assertEqual(set_session.call_args.args[1]["confirm_pending"], {
            "kind": "publish", "pid": "instant-publish",
            "targets": targets, "delivery_action": "new",
        })
        execute.assert_called_once_with(uid, uid, draft)
        confirm.assert_not_called()
    def test_post_return_to_media_uses_media_menu_without_starting_replacement(self):
        uid = 12345
        draft = {"id": "media-return"}
        state = {"return_cb": "p_media:media-return"}
        with (
            patch.object(bot, "_session", return_value=state),
            patch.object(bot, "_builder_preview_record", return_value=None),
            patch.object(bot, "_builder_preview_payload", return_value=("sendMessage", {})),
            patch.object(bot, "_builder_preview_refresh"),
            patch.object(bot, "_title_emoji_panel_clear"),
            patch.object(bot, "_clear_session"),
            patch.object(bot, "_active_panel_for_chat", return_value=(uid, 77)),
            patch.object(bot, "_choose_post_media", return_value={"ok": True}) as open_media,
            patch.object(bot, "_open_media_prompt") as prompt,
        ):
            result = bot._post_return(uid, uid, draft)

        self.assertTrue(result["ok"])
        open_media.assert_called_once_with(uid, uid, 77, draft)
        prompt.assert_not_called()

    def test_panel_send_recovers_persisted_panel_after_restart(self):
        keyboard = [[{"text": "Back", "callback_data": "root"}]]
        with (
            patch.object(bot, "_active_panel_for_chat", return_value=None),
            patch.object(bot, "_command_panel_ids_load", return_value=[(12345, 77)]),
            patch.object(bot, "_ensure_page_separator", side_effect=lambda value: value),
            patch.object(bot, "edit", return_value={"ok": True}) as edit,
            patch.object(bot, "send") as send,
        ):
            result = bot.panel_send(12345, 12345, "Builder", keyboard)

        self.assertTrue(result["ok"])
        edit.assert_called_once_with(12345, 77, "Builder", keyboard, uid=12345)
        send.assert_not_called()

    def test_builder_preview_cleanup_batches_all_ids(self):
        chat_id = 12345
        ids = list(range(1, 206))
        with (
            patch.object(bot, "ADMIN_IDS", {chat_id}),
            patch.object(bot, "tg", return_value={"ok": True}) as tg,
        ):
            failed = bot._delete_builder_preview_messages(chat_id, ids, uid=chat_id)

        self.assertEqual(failed, [])
        self.assertEqual([len(call.args[1]["message_ids"]) for call in tg.call_args_list], [100, 100, 5])

    def test_access_duration_prompt_sets_expected_user_flow(self):
        with (
            patch.object(bot, "_panel_uid_for_chat", return_value=12345),
            patch.object(bot, "_prompt") as prompt,
            patch.object(bot, "_page_text", return_value="Duration"),
            patch.object(bot, "btn", return_value={"text": "Back"}),
            patch.object(bot, "edit", return_value={"ok": True}) as edit,
        ):
            result = bot._duration_prompt(12345, 77, 9988, "extend", "user_open:9988")

        self.assertTrue(result["ok"])
        prompt.assert_called_once_with(
            12345, "users", "extend", mid=77,
            target_uid=9988, back="user_open:9988",
        )
        edit.assert_called_once()

    def test_async_cleanup_snapshot_does_not_delete_a_new_prompt(self):
        from concurrent.futures import Future

        chat_id = 12345
        captured = []
        with (
            patch.object(bot, "ADMIN_IDS", {chat_id}),
            patch.object(bot, "_active_panel_for_chat", return_value=None),
            patch.object(bot, "BUILDER_PREVIEWS", {}),
            patch.object(bot, "PRIVATE_TRANSIENT_MESSAGES", {chat_id: [10]}),
            patch.object(bot, "CLEANUP_BACKGROUND") as executor,
            patch.object(bot, "tg", return_value={"ok": True}) as tg,
        ):
            def capture(fn, *args):
                captured.append((fn, args))
                future = Future()
                return future
            executor.submit.side_effect = capture
            bot._schedule_private_transient_cleanup(chat_id, chat_id)
            bot.PRIVATE_TRANSIENT_MESSAGES[chat_id].append(11)
            fn, args = captured[0]
            fn(*args)

            self.assertEqual(tg.call_args[0][1]["message_ids"], [10])
            self.assertEqual(bot.PRIVATE_TRANSIENT_MESSAGES[chat_id], [11])

    def test_failed_admin_input_delete_is_queued_for_retry(self):
        from concurrent.futures import Future

        chat_id, message_id = 12345, 77
        with (
            patch.object(bot, "ADMIN_DELETE_BACKGROUND") as executor,
            patch.object(bot, "tg", return_value={"ok": False, "description": "network timeout"}),
            patch.object(bot, "PRIVATE_TRANSIENT_MESSAGES", {}),
            patch.object(bot, "ADMIN_INPUT_DELETE_PENDING", set()),
        ):
            def run_inline(fn):
                future = Future()
                try:
                    future.set_result(fn())
                except BaseException as exc:
                    future.set_exception(exc)
                return future
            executor.submit.side_effect = run_inline
            bot._delete_admin_input_async(chat_id, message_id)
            self.assertEqual(bot.PRIVATE_TRANSIENT_MESSAGES[chat_id], [message_id])
            self.assertNotIn((chat_id, message_id), bot.ADMIN_INPUT_DELETE_PENDING)

    def test_multi_destination_publish_uses_one_count_and_advances_once(self):
        uid = 12345
        draft = {
            "id": "draft-count",
            "created_by": uid,
            "title": "{count} update",
            "title_count": 0,
        }
        pending = {
            "confirm_pending": {
                "kind": "publish",
                "pid": "draft-count",
                "targets": [
                    {"type": "channel", "id": "-1001", "resolved": "-1001"},
                    {"type": "channel", "id": "-1002", "resolved": "-1002"},
                ],
            }
        }
        with (
            patch.object(bot, "_session", return_value=pending),
            patch.object(bot, "_resolve_post_target", side_effect=lambda target, dtype: target),
            patch.object(bot, "publish_payload", return_value=("sendMessage", {})),
            patch.object(bot, "_publish_new", return_value={"ok": True}) as publish,
            patch.object(bot, "draft_save", return_value=True),
            patch.object(bot, "log_activity"),
            patch.object(bot, "_clear_session"),
            patch.object(bot, "builder", return_value={"ok": True}),
        ):
            result = bot._execute_publish_confirmation(uid, uid, draft)

        self.assertTrue(result["ok"])
        self.assertEqual(publish.call_count, 2)
        for call in publish.call_args_list:
            self.assertEqual(call.kwargs["count_value"], 1)
            self.assertFalse(call.kwargs["update_count"])
        self.assertEqual(draft["title_count"], 1)

    def test_destination_builder_lists_all_saved_destinations_without_chat_lookup(self):
        uid = 12345
        draft = {
            "id": "multi-destination",
            "created_by": uid,
            "name": "Test Post",
            "targets": [
                {"type": "channel", "id": "-1001234567890", "title": "News Channel"},
                {"type": "group", "id": "-1001234567891", "title": "Community Group"},
            ],
        }
        with (
            patch.object(bot, "_active_panel_for_chat", return_value=(uid, 77)),
            patch.object(bot, "_media_items_get", return_value=[]),
            patch.object(bot, "_builder_preview_refresh"),
            patch.object(bot, "_draft_panel_refs_load", return_value={}),
            patch.object(bot, "_draft_panel_refs_save"),
            patch.object(bot, "edit", return_value={"ok": True}) as edit,
            patch.object(bot, "tg") as tg,
        ):
            result = bot.builder(uid, 77, draft)
        self.assertTrue(result["ok"])
        text = edit.call_args.args[2]
        rows = edit.call_args.args[3]
        self.assertIn("News Channel / Community Group", text)
        callbacks = [button.get("callback_data") for row in rows for button in row]
        self.assertIn("post_drafts", callbacks)
        tg.assert_not_called()

    def test_destination_add_persists_display_name_for_fast_builder_render(self):
        draft = {"targets": []}
        ok, message = bot._destination_add(draft, "channel", "-1001234567890", title="News Channel")
        self.assertTrue(ok, message)
        self.assertEqual(draft["targets"][0]["id"], "-1001234567890")
        self.assertEqual(draft["targets"][0]["title"], "News Channel")
        self.assertEqual(bot._destination_display_label(draft), "News Channel")

    def test_destination_picker_error_clears_stale_picker_and_returns_to_destination_panel(self):
        uid = 12345
        state = {
            "destination_picker": {"pid": "draft-1"},
            "destination_picker_requests": {"123": {"pid": "draft-1"}},
            "active_destination_draft": "draft-1",
            "destination_keyboard_prompt": {"chat_id": uid, "message_id": 99},
        }
        draft = {"id": "draft-1", "created_by": uid}
        with (
            patch.object(bot, "_session", return_value=state),
            patch.object(bot, "_set_session") as set_session,
            patch.object(bot, "_active_panel_for_chat", return_value=(uid, 77)),
            patch.object(bot, "tg", return_value={"ok": True}) as tg,
            patch.object(bot, "destination_menu", return_value={"ok": True}) as destination_menu,
        ):
            result = bot._destination_picker_error(uid, uid, {"panel_mid": 77}, draft, "Bot is not admin.")
        self.assertFalse(result)
        saved_state = set_session.call_args.args[1]
        self.assertNotIn("destination_picker", saved_state)
        self.assertNotIn("destination_picker_requests", saved_state)
        self.assertNotIn("active_destination_draft", saved_state)
        self.assertNotIn("destination_keyboard_prompt", saved_state)
        self.assertTrue(any(
            args[0] == "sendMessage" and args[1].get("reply_markup") == {"remove_keyboard": True}
            for args, _ in tg.call_args_list
        ))
        destination_menu.assert_called_once_with(uid, 77, draft)

    def test_destination_bot_admin_check_uses_bot_id_from_token(self):
        with (
            patch.object(bot, "BOT_TOKEN", "123456:token"),
            patch.object(bot, "tg", return_value={"ok": True, "result": {"status": "administrator"}}) as tg,
        ):
            ok, error = bot._destination_bot_is_admin("-1001234567890")
        self.assertTrue(ok, error)
        tg.assert_called_once_with("getChatMember", {"chat_id": "-1001234567890", "user_id": 123456})

    def test_command_panel_cleanup_batches_every_id_and_retains_failures(self):
        ids = [(12345, message_id) for message_id in range(1, 206)]
        calls = []

        def fake_tg(method, payload):
            calls.append((method, payload))
            if len(calls) == 1:
                return {"ok": False, "description": "temporary delete failure"}
            return {"ok": True}

        with patch.object(bot, "tg", side_effect=fake_tg):
            failed = bot._delete_command_panel_ids(ids, uid=12345)

        self.assertEqual([len(payload["message_ids"]) for _, payload in calls], [100, 100, 5])
        self.assertEqual([method for method, _ in calls], ["deleteMessages"] * 3)
        self.assertEqual(failed, ids[:100])



    def test_post_return_keeps_button_settings_open_after_save(self):
        uid = 12345
        chat_id = 12345
        draft = {"id": "draft-1", "created_by": uid}
        with (
            patch.object(bot, "_builder_preview_record", return_value=None),
            patch.object(bot, "_builder_preview_payload", return_value=("sendMessage", {})),
            patch.object(bot, "_builder_preview_refresh") as refresh,
            patch.object(bot, "_active_panel_for_chat", return_value=(uid, 77)),
            patch.object(bot, "_session", return_value={"return_cb": "p_btn_edit:draft-1:i:3"}),
            patch.object(bot, "_title_emoji_panel_clear"),
            patch.object(bot, "_clear_session"),
            patch.object(bot, "_button_index_from_ref", return_value=3) as resolve_index,
            patch.object(bot, "button_settings_menu") as button_settings,
            patch.object(bot, "builder") as builder,
        ):
            bot._post_return(uid, chat_id, draft)
        resolve_index.assert_called_once_with(draft, "i", "3")
        button_settings.assert_called_once_with(chat_id, 77, draft, 3)
        builder.assert_not_called()
        refresh.assert_called_once_with(uid, chat_id, draft)


    def test_bot_commands_are_complete_and_prioritized(self):
        commands = [name for name, _ in bot.BOT_COMMANDS]
        self.assertEqual(len(commands), len(set(commands)))
        self.assertEqual(
            commands,
            [
                "start", "post", "edit", "auto", "anime", "change", "ongoing",
                "copy_messages", "caption", "fake_buttons", "replace_media",
                "allpromo", "font_changer", "details", "done", "cancel",
            ],
        )
        self.assertNotIn("replace", commands)
        self.assertNotIn("empty", commands)
        self.assertNotIn("admin", commands)
        self.assertNotIn("owner", commands)
        self.assertNotIn("copy", commands)
        self.assertNotIn("fake", commands)
        self.assertNotIn("font", commands)
        self.assertNotIn("scan", commands)
        self.assertNotIn("addadmin", commands)


    def test_post_media_selects_highest_resolution_photo(self):
        media = bot.extract_media({
            "photo": [
                {"file_id": "small", "width": 320, "height": 240},
                {"file_id": "large", "width": 1280, "height": 960},
                {"file_id": "medium", "width": 640, "height": 480},
            ]
        })
        self.assertEqual(media, {"type": "photo", "file_id": "large"})

    def test_post_document_media_keeps_original_file_type(self):
        media = bot.extract_media({
            "document": {"file_id": "original-file", "mime_type": "video/mp4"}
        })
        self.assertEqual(media, {"type": "document", "file_id": "original-file", "mime_type": "video/mp4"})


    def test_edit_source_permission_rejects_group_posts(self):
        with patch.object(bot, "tg", return_value={"ok": True, "result": {"type": "supergroup"}}) as tg:
            allowed, reason = bot._edit_source_permission(-100123)
        self.assertFalse(allowed)
        self.assertIn("channel posts", reason)
        tg.assert_called_once_with("getChat", {"chat_id": -100123})

    def test_edit_source_permission_requires_edit_messages_right(self):
        responses = [
            {"ok": True, "result": {"type": "channel"}},
            {"ok": True, "result": {"status": "administrator", "can_edit_messages": False}},
        ]
        with patch.object(bot, "tg", side_effect=responses) as tg, patch.object(bot, "_telegram_bot_id", return_value=123):
            allowed, reason = bot._edit_source_permission(-100123)
        self.assertFalse(allowed)
        self.assertIn("Edit Messages", reason)
        self.assertEqual(tg.call_count, 2)

    def test_post_return_restores_exact_button_row_format_page(self):
        uid = 12345
        draft = {"id": "row-format-return", "created_by": uid}
        with (
            patch.object(bot, "_builder_preview_record", return_value={"chat_id": uid, "method": "sendMessage"}),
            patch.object(bot, "_builder_preview_payload", return_value=("sendMessage", {})),
            patch.object(bot, "_builder_preview_refresh") as refresh,
            patch.object(bot, "_active_panel_for_chat", return_value=(uid, 77)),
            patch.object(bot, "_session", return_value={"return_cb": "p_open:stale"}),
            patch.object(bot, "_title_emoji_panel_clear"),
            patch.object(bot, "_clear_session"),
            patch.object(bot, "button_format_menu", return_value={"ok": True}) as format_menu,
            patch.object(bot, "button_rows_menu") as rows_menu,
            patch.object(bot, "builder") as builder,
        ):
            result = bot._post_return(uid, uid, draft, fallback="p_button_format:row-format-return:2")

        self.assertTrue(result["ok"])
        format_menu.assert_called_once_with(uid, 77, draft, 2)
        rows_menu.assert_not_called()
        builder.assert_not_called()
        refresh.assert_called_once_with(uid, uid, draft)

    def test_post_return_restores_button_rows_parent_page(self):
        uid = 12345
        draft = {"id": "row-format-parent", "created_by": uid}
        with (
            patch.object(bot, "_builder_preview_record", return_value={"chat_id": uid, "method": "sendMessage"}),
            patch.object(bot, "_builder_preview_payload", return_value=("sendMessage", {})),
            patch.object(bot, "_builder_preview_refresh"),
            patch.object(bot, "_active_panel_for_chat", return_value=(uid, 77)),
            patch.object(bot, "_session", return_value={}),
            patch.object(bot, "_title_emoji_panel_clear"),
            patch.object(bot, "_clear_session"),
            patch.object(bot, "button_rows_menu", return_value={"ok": True}) as rows_menu,
            patch.object(bot, "button_format_menu") as format_menu,
            patch.object(bot, "builder") as builder,
        ):
            result = bot._post_return(uid, uid, draft, fallback="p_button_format:row-format-parent")

        self.assertTrue(result["ok"])
        rows_menu.assert_called_once_with(uid, 77, draft)
        format_menu.assert_not_called()
        builder.assert_not_called()

    def test_health_response_exposes_only_public_bot_id_for_service_check(self):
        with patch.object(bot, "BOT_TOKEN", "123456:private-token"):
            payload, status = bot._health_response()

        self.assertEqual(status, 200)
        self.assertEqual(payload["bot_id"], 123456)
        self.assertNotIn("private-token", str(payload))


    def test_builder_does_not_wait_for_legacy_destination_name_lookups(self):
        uid = 12345
        draft = {
            "id": "fast-builder",
            "created_by": uid,
            "targets": [{"type": "channel", "id": "-1001234567890"}],
        }
        with (
            patch.object(bot, "_active_panel_for_chat", return_value=(uid, 77)),
            patch.object(bot, "_media_items_get", return_value=[]),
            patch.object(bot, "_builder_preview_refresh"),
            patch.object(bot, "_draft_panel_refs_load", return_value={}),
            patch.object(bot, "_draft_panel_refs_save"),
            patch.object(bot, "_destination_resolve_names") as resolve_names,
            patch.object(bot, "edit", return_value={"ok": True}) as edit,
        ):
            result = bot.builder(uid, 77, draft)

        self.assertTrue(result["ok"])
        resolve_names.assert_not_called()
        self.assertIn("Chat", edit.call_args.args[2])


    def test_telegram_ui_and_callback_requests_use_short_timeouts(self):
        session = Mock()
        session.post.return_value.json.return_value = {"ok": True, "result": {}}
        requests = (
            ("sendMessage", {"chat_id": 12345, "text": "Panel"}, (2.5, 8.0)),
            ("editMessageText", {"chat_id": 12345, "message_id": 77, "text": "Panel"}, (2.5, 8.0)),
            ("editMessageCaption", {"chat_id": 12345, "message_id": 77, "caption": "Panel"}, (2.5, 8.0)),
            ("editMessageReplyMarkup", {"chat_id": 12345, "message_id": 77}, (2.5, 8.0)),
            ("editMessageMedia", {"chat_id": 12345, "message_id": 77, "media": {}}, (3.0, 12.0)),
            ("answerCallbackQuery", {"callback_query_id": "callback-id"}, (1.0, 2.0)),
            ("sendChatAction", {"chat_id": 12345, "action": "typing"}, (1.0, 2.0)),
        )
        with (
            patch.object(bot, "BOT_TOKEN", "123456:private-token"),
            patch.object(bot, "_tg_session", return_value=session),
            patch.object(bot, "ADMIN_IDS", set()),
        ):
            for method, payload, expected_timeout in requests:
                with self.subTest(method=method):
                    bot.tg(method, payload)
                    self.assertEqual(session.post.call_args.kwargs["timeout"], expected_timeout)


    def test_admin_start_page_uses_this_service_bot_mention(self):
        mention = '<a href="https://t.me/SecondaryBot">Secondary Bot</a>'
        with patch.object(bot, "_bot_mention", return_value=mention):
            page = bot._page_text("admin_root")

        self.assertIn(mention, page)
        self.assertNotIn("LexiPostbot", page)


    def test_bulk_button_link_completion_uses_fixed_builder_return(self):
        uid = 12345
        pid = "bulk-link-fixed"
        draft = {"id": pid, "button_items": [{"text": "CTA"}]}
        state = {
            "flow": "post_bulk_button_links",
            "step": "link",
            "pid": pid,
            "button_index": 0,
            "prompt_mid": 88,
            "panel_mid": 77,
            "return_cb": "p_buttons:stale-draft",
        }
        with (
            patch.object(bot, "_session", return_value=state),
            patch.object(bot, "draft_load", return_value=draft),
            patch.object(bot, "_button_items_get", return_value=draft["button_items"]),
            patch.object(bot, "draft_save", return_value=True),
            patch.object(bot, "tg", return_value={"ok": True}),
            patch.object(bot, "_builder_preview_refresh"),
            patch.object(bot, "_clear_session"),
            patch.object(bot, "_post_return") as post_return,
        ):
            handled = bot.handle_admin_text(uid, uid, {
                "text": "https://example.com",
                "message_id": 99,
            })

        self.assertTrue(handled)
        post_return.assert_called_once()
        self.assertEqual(post_return.call_args.kwargs["fallback"], f"p_open:{pid}")

    def test_bulk_button_link_save_error_back_uses_fixed_builder_return(self):
        uid = 12345
        pid = "bulk-link-error"
        draft = {"id": pid, "button_items": [{"text": "CTA"}]}
        state = {
            "flow": "post_bulk_button_links",
            "step": "link",
            "pid": pid,
            "button_index": 0,
            "prompt_mid": 88,
            "panel_mid": 77,
            "return_cb": "p_buttons:stale-draft",
        }
        with (
            patch.object(bot, "_session", return_value=state),
            patch.object(bot, "draft_load", return_value=draft),
            patch.object(bot, "_button_items_get", return_value=draft["button_items"]),
            patch.object(bot, "draft_save", side_effect=[True, False]),
            patch.object(bot, "tg", return_value={"ok": True}),
            patch.object(bot, "_clear_session"),
            patch.object(bot, "panel_send") as panel_send,
        ):
            handled = bot.handle_admin_text(uid, uid, {
                "text": "https://example.com",
                "message_id": 99,
            })

        self.assertTrue(handled)
        keyboard = panel_send.call_args.args[3]
        self.assertEqual(keyboard[0][0]["callback_data"], f"p_open:{pid}")


class DraftDestinationPersistenceTests(unittest.TestCase):
    def test_destination_name_is_looked_up_once_and_saved_in_draft(self):
        draft = {
            "id": "draft-one",
            "targets": [{"type": "channel", "id": "-1001234567890"}],
        }
        api_result = {"ok": True, "result": {"title": "News Channel"}}
        with (
            patch.object(bot, "tg", return_value=api_result) as tg,
            patch.object(bot, "draft_save", return_value=True) as save,
        ):
            bot._destination_resolve_names(draft)
            bot._destination_resolve_names(draft)

        tg.assert_called_once_with("getChat", {"chat_id": "-1001234567890"})
        save.assert_called_once_with(draft)
        self.assertEqual(draft["targets"][0]["id"], "-1001234567890")
        self.assertEqual(draft["targets"][0]["title"], "News Channel")
        self.assertEqual(draft["target_name"], "News Channel")

    def test_destination_removal_cleans_its_saved_name_from_draft(self):
        draft = {
            "id": "draft-two",
            "targets": [
                {"type": "channel", "id": "-1001111111111", "title": "Keep"},
                {"type": "group", "id": "-2222222222", "title": "Remove"},
            ],
        }
        targets = bot._destination_targets(draft)
        self.assertEqual(len(targets), 2)
        targets.pop(1)
        bot._destination_sync_legacy(draft, targets)

        self.assertEqual(
            draft["targets"],
            [
                {"type": "channel", "id": "-1001111111111", "title": "Keep"},
            ],
        )
        self.assertEqual(draft["target_name"], "Keep")


class DraftOpenDestinationRefreshTests(unittest.TestCase):
    def test_each_draft_open_refreshes_and_saves_destination_name(self):
        draft = {
            "id": "draft-refresh",
            "targets": [{"type": "channel", "id": "-1001234567890", "title": "Old Name"}],
        }
        with (
            patch.object(bot, "tg", side_effect=[
                {"ok": True, "result": {"title": "New Name"}},
                {"ok": True, "result": {"title": "Newest Name"}},
            ]) as tg,
            patch.object(bot, "draft_save", return_value=True) as save,
        ):
            bot._destination_resolve_names(draft, refresh=True)
            self.assertEqual(draft["targets"][0]["title"], "New Name")
            bot._destination_resolve_names(draft, refresh=True)

        self.assertEqual(tg.call_count, 2)
        self.assertEqual(save.call_count, 2)
        self.assertEqual(draft["target_name"], "Newest Name")
        self.assertEqual(draft["targets"][0]["title"], "Newest Name")

    def test_failed_open_refresh_keeps_last_saved_destination_name(self):
        draft = {
            "id": "draft-refresh-fail",
            "targets": [{"type": "channel", "id": "-1001234567890", "title": "Known Name"}],
        }
        with (
            patch.object(bot, "tg", return_value={"ok": False, "result": {}}),
            patch.object(bot, "draft_save") as save,
        ):
            bot._destination_resolve_names(draft, refresh=True)

        self.assertEqual(draft["targets"][0]["title"], "Known Name")
        save.assert_not_called()




class ActiveWorkflowPromptCleanupTests(unittest.TestCase):
    def test_active_destination_prompt_is_protected_from_generic_cleanup(self):
        from types import SimpleNamespace

        chat_id = 12345
        feature = SimpleNamespace(_STATES={
            chat_id: {"step": "destination", "destination_prompt_id": 77, "bot_messages": [77, 78], "prompt_ids": [77, 78]}
        })
        with (
            patch.object(bot, "ADMIN_IDS", {chat_id}),
            patch.object(bot, "_active_panel_for_chat", return_value=None),
            patch.object(bot, "BUILDER_PREVIEWS", {}),
            patch.object(bot, "PRIVATE_TRANSIENT_MESSAGES", {chat_id: [77, 78, 88]}),
            patch.object(bot, "_forward_feature", feature),
            patch.object(bot, "_anime_feature", None),
            patch.object(bot, "_change_feature", None),
            patch.object(bot, "_scan_feature", None),
        ):
            found_chat, stale = bot._private_transient_cleanup_snapshot(chat_id, chat_id)
            self.assertEqual(found_chat, chat_id)
            self.assertEqual(stale, [78, 88])
            self.assertEqual(bot.PRIVATE_TRANSIENT_MESSAGES[chat_id], [77])


class WorkflowCancellationKeyboardTests(unittest.TestCase):
    def test_new_command_cancellation_removes_reply_keyboard_but_suppresses_notice(self):
        from types import SimpleNamespace

        uid = 12345
        calls = []

        def fake_handler(message, tg, is_admin, admin_ids):
            tg("sendMessage", {
                "chat_id": uid, "text": "\\u2063",
                "reply_markup": {"remove_keyboard": True},
            })
            tg("sendMessage", {"chat_id": uid, "text": "cancel notice"})
            return True

        feature = SimpleNamespace(handle_message=fake_handler)
        def fake_tg(method, payload):
            calls.append((method, dict(payload or {})))
            return {"ok": True}

        with (
            patch.object(bot, "tg", side_effect=fake_tg),
            patch.object(bot, "is_admin", return_value=True),
            patch.object(bot, "ADMIN_IDS", {uid}),
            patch.dict(bot.owner_settings._GRANTS, {uid: "/replace_links"}),
            patch.object(bot, "_scan_feature", feature),
            patch.object(bot, "_forward_feature", None),
            patch.object(bot, "_anime_feature", None),
            patch.object(bot, "_change_feature", None),
        ):
            bot._cancel_user_feature_workflows(uid, uid, notify=False)

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "sendMessage")
        self.assertTrue(calls[0][1]["reply_markup"]["remove_keyboard"])


class DoneWorkflowRoutingTests(unittest.TestCase):
    def test_done_does_not_cancel_active_scan_before_feature_handler(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        uid = 12345
        message = {
            "message_id": 9003,
            "from": {"id": uid},
            "chat": {"id": uid, "type": "private"},
            "text": "/done",
        }
        handler = Mock(return_value=True)
        feature = SimpleNamespace(handle_message=handler)

        with (
            patch.object(bot, "ADMIN_IDS", {uid}),
            patch.object(bot, "is_admin", return_value=True),
            patch.object(bot, "_session", return_value={}),
            patch.object(bot, "_cancel_user_feature_workflows") as cancel,
            patch.dict(bot.owner_settings._GRANTS, {uid: "/replace_links"}),
            patch.object(bot, "_scan_feature", feature),
            patch.object(bot, "_ongoing_feature", None),
            patch.object(bot, "_allpromo_feature", None),
            patch.object(bot, "_fake_feature", None),
            patch.object(bot, "_forward_feature", None),
            patch.object(bot, "_anime_feature", None),
            patch.object(bot, "_change_feature", None),
        ):
            bot._process_message_impl(message)

        cancel.assert_not_called()
        handler.assert_called_once()


class AdminInputDeletionOrderTests(unittest.TestCase):
    def test_admin_input_is_not_globally_deleted_after_processing(self):
        events = []
        message = {
            "message_id": 9001,
            "from": {"id": 12345},
            "chat": {"id": 12345, "type": "private"},
            "text": "/post",
        }

        def process_response(_msg):
            events.append("response")

        def queue_delete(chat_id, message_id):
            events.append(("delete", chat_id, message_id))

        with (
            patch.object(bot, "ADMIN_IDS", {12345}),
            patch.object(bot, "is_admin", return_value=True),
            patch.object(bot, "_session", return_value={}),
            patch.object(bot, "_forward_feature", None),
            patch.object(bot, "_scan_feature", None),
            patch.object(bot, "_process_message_impl", side_effect=process_response),
            patch.object(bot, "_delete_admin_input_async", side_effect=queue_delete),
        ):
            bot.process_message(message)

        self.assertEqual(events, ["response"])

    def test_copy_command_input_is_preserved_for_copy_workflow(self):
        message = {
            "message_id": 9002,
            "from": {"id": 12345},
            "chat": {"id": 12345, "type": "private"},
            "text": "/copy_messages",
        }
        with (
            patch.object(bot, "ADMIN_IDS", {12345}),
            patch.object(bot, "is_admin", return_value=True),
            patch.object(bot, "_session", return_value={}),
            patch.object(bot, "_forward_feature", None),
            patch.object(bot, "_scan_feature", None),
            patch.object(bot, "_process_message_impl"),
            patch.object(bot, "_delete_admin_input_async") as delete,
        ):
            bot.process_message(message)

        delete.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class OptionalPostDestinationTests(unittest.TestCase):
    def test_default_only_seeds_new_drafts_and_can_be_removed(self):
        with patch.object(bot, "_POST_DEFAULT", ""):
            self.assertEqual(bot._destination_targets(bot.new_draft(123)), [])
        with patch.object(bot, "_POST_DEFAULT", "-1001234567890"):
            draft = bot.new_draft(123)
            self.assertEqual(bot._destination_targets(draft)[0]["id"], "-1001234567890")
            bot._destination_sync_legacy(draft, [])
            self.assertEqual(bot._destination_targets(draft), [])
            old = {"targets": [{"type":"channel","id":"-1004444444444","title":"Extra"}]}
            bot._normalize_post_destinations(old)
            self.assertEqual([x["id"] for x in old["targets"]], ["-1004444444444"])


class CanonicalCommandMenuTests(unittest.TestCase):
    def test_command_menu_hides_legacy_anime_and_change_aliases(self):
        commands = {name for name, _ in bot.BOT_COMMANDS}
        self.assertIn("anime", commands)
        self.assertIn("change", commands)
        self.assertNotIn("animet", commands)
        self.assertNotIn("changet", commands)
