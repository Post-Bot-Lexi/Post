import unittest
import bot
from features import change as change
from unittest.mock import Mock, patch


class OwnerChatActionTests(unittest.TestCase):
    def test_incoming_media_does_not_claim_bot_is_uploading(self):
        for media in (
            {"photo": [{"file_id": "photo-id"}]},
            {"video": {"file_id": "video-id"}},
            {"document": {"file_id": "document-id"}},
            {"audio": {"file_id": "audio-id"}},
        ):
            with self.subTest(media=media):
                # Ordinary incoming media is not a long-running task workflow.
                self.assertIsNone(bot._owner_chat_action_for_update({"message": media}))

    def test_callback_with_sticker_word_does_not_claim_sticker_selection(self):
        # No sticker-picker flow is registered; arbitrary callback labels must
        # not show Telegram's choose_sticker action.
        for callback_data in ("sticker:choose", "p_title_emojipack:draft:pack:1"):
            with self.subTest(callback_data=callback_data):
                update = {"callback_query": {"data": callback_data}}
                self.assertIsNone(bot._owner_chat_action_for_update(update))


    def test_owner_id_accepts_comma_separated_ids(self):
        with patch.dict("os.environ", {"OWNER_ID": "12345, 67890,12345"}, clear=False):
            self.assertEqual(bot._owner_ids(), {12345, 67890})

    def test_owner_ids_accept_unlimited_numbered_render_variables(self):
        with patch.dict(
            "os.environ",
            {"OWNER_ID": "100", "OWNER_ID_2": "200", "OWNER_ID_3": "300",
             "OWNER_IDS": "400;500", "ADMIN_IDS": "999"},
            clear=True,
        ):
            self.assertEqual(bot._owner_ids(), {100, 200, 300, 400, 500})

    def test_admin_permissions_are_loaded_only_from_owner_id(self):
        with patch.dict(
            "os.environ",
            {"OWNER_ID": "12345,67890", "ADMIN_IDS": "99999", "ADMIN_ID": "88888"},
            clear=True,
        ):
            configured = bot._owner_ids()
        self.assertEqual(configured, {12345, 67890})

    def test_each_configured_owner_keeps_chat_action_without_status_message(self):
        update = {"message": {"text": "/copy_messages", "from": {"id": 67890}}}
        with patch.object(bot, "OWNER_IDS", {12345, 67890}), patch.object(bot, "tg") as tg:
            handle = bot._owner_processing_begin(67890, update)

        self.assertEqual(handle["chat_id"], 67890)
        self.assertIsNone(handle["status_message_id"])
        tg.assert_not_called()

    def test_copy_chat_action_uses_the_registered_command_name(self):
        self.assertEqual(
            bot._owner_chat_action_for_update({"message": {"text": "/copy_messages"}}),
            "typing",
        )
        self.assertIsNone(
            bot._owner_chat_action_for_update({"message": {"text": "/forward"}})
        )

    def test_non_owner_does_not_receive_processing_status(self):
        update = {"message": {"text": "/copy_messages", "from": {"id": 55555}}}
        with patch.object(bot, "OWNER_IDS", {12345, 67890}), patch.object(bot, "tg") as tg:
            self.assertIsNone(bot._owner_processing_begin(55555, update))
        tg.assert_not_called()

    def test_multiple_owner_status_is_deleted_from_triggering_owner_chat(self):
        with patch.object(bot, "OWNER_ID", 12345), patch.object(bot, "tg") as tg:
            bot._owner_processing_end({"chat_id": 67890, "status_message_id": 77})
        tg.assert_called_once_with(
            "deleteMessage", {"chat_id": 67890, "message_id": 77}
        )

    def test_owner_processing_end_deletes_the_temporary_status_message(self):
        with patch.object(bot, "OWNER_ID", 12345), patch.object(bot, "tg") as tg:
            bot._owner_processing_end({"status_message_id": 77})

        tg.assert_called_once_with(
            "deleteMessage", {"chat_id": 12345, "message_id": 77}
        )

    def test_actual_media_send_methods_map_to_native_upload_actions(self):
        expected = {
            "sendPhoto": "upload_photo",
            "sendVideo": "upload_video",
            "sendAnimation": "upload_video",
            "sendVoice": "upload_voice",
            "sendDocument": "upload_document",
            "sendVideoNote": "upload_video_note",
        }
        for method, action in expected.items():
            with self.subTest(method=method):
                self.assertEqual(bot._owner_chat_action_for_method(method, {}), action)

    def test_copy_edit_delete_and_text_work_use_typing_not_fake_uploads(self):
        for method in ("sendMessage", "sendAudio", "copyMessage", "forwardMessages", "editMessageMedia", "deleteMessage"):
            with self.subTest(method=method):
                self.assertIsNone(bot._owner_chat_action_for_method(method, {}))

    def test_change_direct_media_upload_sets_and_resets_native_action(self):
        actions = []
        response = Mock()
        change.set_chat_action_setter(actions.append)
        try:
            with patch.object(change, "_telegram_http_post_with_retry", return_value=response):
                result = change._telegram_http_post(
                    "https://api.telegram.org/bot123/sendVideo",
                    data={"chat_id": 123},
                )
            self.assertIs(result, response)
            self.assertEqual(actions, ["upload_video", "typing"])
        finally:
            change.set_chat_action_setter(None)

    def test_change_audio_send_does_not_use_unsupported_upload_audio_action(self):
        actions = []
        response = Mock()
        change.set_chat_action_setter(actions.append)
        try:
            with patch.object(change, "_telegram_http_post_with_retry", return_value=response):
                change._telegram_http_post(
                    "https://api.telegram.org/bot123/sendAudio",
                    data={"chat_id": 123},
                )
            self.assertEqual(actions, [])
        finally:
            change.set_chat_action_setter(None)

    def test_media_group_maps_only_when_all_items_share_one_native_type(self):
        self.assertEqual(
            bot._owner_chat_action_for_method(
                "sendMediaGroup", {"media": [{"type": "photo"}, {"type": "photo"}]}
            ),
            "upload_photo",
        )
        self.assertIsNone(
            bot._owner_chat_action_for_method(
                "sendMediaGroup", {"media": [{"type": "photo"}, {"type": "video"}]}
            )
        )


if __name__ == "__main__":
    unittest.main()
