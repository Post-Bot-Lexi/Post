import unittest
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import bot
from features import replace_media, widget
from ui import formatting, preview


class Timer:
    pending = []

    def __init__(self, delay, action, args=(), kwargs=None):
        self.delay, self.cancelled = delay, False
        self.action = lambda: action(*args, **(kwargs or {}))

    def start(self):
        self.pending.append(self)

    def cancel(self):
        self.cancelled = True


class OwnerChat(unittest.TestCase):
    uid = 783456

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.calls = []
        self.last = 400
        self.chat = {"type": "private", "id": self.uid}
        for key in ("ACTIVE_PANELS", "ACTIVE_CHAT_PANELS", "PRIVATE_TRANSIENT_MESSAGES",
                    "COMMAND_PANEL_IDS_MEMORY", "SESSIONS", "PAGE_PARENTS", "DIRECT_PAGES",
                    "BUILDER_PREVIEWS"):
            self.stack.enter_context(patch.object(bot, key, {}))
        self.stack.enter_context(patch.object(replace_media, "_STATES", {}))
        self.stack.enter_context(patch.object(replace_media.threading, "Timer", Timer))
        Timer.pending.clear()
        for name, value in (("ADMIN_IDS", {self.uid}), ("supabase", None),
                            ("_telegram_request", self.telegram),
                            ("_schedule_private_transient_cleanup", bot._cleanup_private_transient_messages),
                            ("_bot_mention", lambda: "@DemoBot")):
            self.stack.enter_context(patch.object(bot, name, value))

    def telegram(self, method, payload):
        self.calls.append((method, payload))
        if method == "sendMessage":
            self.last += 1
        return {"ok": True, "result": {"message_id": payload.get("message_id") or self.last}}

    def message(self, mid, **msg):
        bot.process_message(dict(msg, chat=self.chat, message_id=mid, **{"from": {"id": self.uid}}))

    def tap(self, mid, data, text=""):
        bot.callback({"id": "tap", "data": data, "from": {"id": self.uid},
                      "message": {"message_id": mid, "chat": self.chat, "text": text}})

    def forward(self, mid, target, text="Case Sensitive", **extras):
        self.message(mid, text=text, forward_origin={
            "type": "channel", "chat": {"id": -10019, "type": "channel"},
            "message_id": target}, **extras)

    def back(self, payload):
        return [b["callback_data"] for row in payload["reply_markup"]["inline_keyboard"]
                for b in row if formatting.is_back(b)]

    def test_direct_post_and_menu_post_use_one_page_with_contextual_back(self):
        self.message(17, text="/post")
        first = self.calls[0][1]
        self.assertEqual(self.calls[0][0], "sendMessage")
        self.assertEqual(self.back(first), [])
        self.assertEqual(first["text"], "<u><b>POST</b></u>\n\n<i>Create, edit, preview, and publish posts.</i>")
        self.tap(401, "post_import")
        self.assertEqual(self.back(self.calls[-1][1]), ["post"])
        self.tap(401, "post")
        self.assertEqual(self.back(self.calls[-1][1]), [])
        self.message(21, text="/start")
        self.tap(402, "post")
        self.assertEqual(self.back(self.calls[-1][1]), ["root"])
        self.assertEqual(first["text"], self.calls[-1][1]["text"])
        self.assertEqual(self.calls[-1][1]["message_id"], 402)

    def test_failed_new_command_preserves_current_page_and_input(self):
        self.message(1, text="/start")
        with patch.object(bot, "_telegram_request", return_value={"ok": False}) as request:
            self.message(2, text="/post")
        self.assertEqual([a.args[0] for a in request.call_args_list], ["sendMessage"])
        self.assertEqual(bot._active_panel_for_chat(self.uid), (self.uid, 401))

    def test_plain_feature_prompt_and_input_cleanup_only_after_navigation(self):
        self.message(1, text="/post")
        self.tap(401, "post_widget")
        self.message(2, text="m" * 32769)
        self.assertEqual(self.calls[-1][0], "sendMessage")
        self.assertIn("<i>", self.calls[-1][1]["text"])
        self.assertEqual(bot._active_panel_for_chat(self.uid), (self.uid, 401))
        self.tap(401, "post")
        self.assertEqual(self.calls[-2][0], "editMessageText")
        self.assertEqual(set(self.calls[-1][1]["message_ids"]), {2, 402})

    def test_command_before_cleanup_and_prompt_separate(self):
        self.message(5, text="/edit")
        bot.send(self.uid, "Saved successfully.")
        self.assertIn("✨", self.calls[-1][1]["text"])
        self.calls.clear()
        self.message(6, text="/caption")
        self.assertEqual(self.calls[0][0], "sendMessage")
        self.assertIn("inline_keyboard", self.calls[0][1]["reply_markup"])
        self.assertEqual(self.calls[-1][0], "sendMessage")
        self.assertNotIn("reply_markup", self.calls[-1][1])
        deleted = {n for m, p in self.calls if m == "deleteMessages" for n in p["message_ids"]}
        self.assertTrue({401, 402, 6}.issubset(deleted))
        self.assertNotIn(403, deleted)

    def test_debounce_and_stale_confirmation_and_exact_channel_targets(self):
        self.message(1, text="/replace_media")
        self.message(2, photo=[{"file_id": "big", "width": 600, "height": 500}])
        keyboard = {"inline_keyboard": [[{"text": "User Text", "url": "https://example.com"}]]}
        self.forward(3, 5, reply_markup=keyboard, entities=[{"type": "bold", "offset": 0, "length": 4}])
        self.forward(4, 6)
        first, second = Timer.pending
        self.assertTrue(first.cancelled)
        self.assertEqual(second.delay, 1.0)
        first.action()
        self.assertEqual(self.last, 401)
        second.action()
        state = replace_media._STATES[self.uid]
        old = "rm:apply:" + state.revision
        self.assertEqual(state.panel, 402)
        self.forward(5, 6)
        self.tap(402, old)
        self.assertFalse(any(m == "editMessageMedia" for m, _ in self.calls))
        self.calls.clear()
        Timer.pending[-1].action()
        self.assertEqual(self.calls[0][0], "sendMessage")
        self.assertIn(402, self.calls[1][1]["message_ids"])
        token = "rm:apply:" + state.revision
        with patch.object(bot, "_edit_source_permission", return_value=(True, "")):
            self.tap(403, token)
            self.tap(403, token)
        edits = [p for m, p in self.calls if m == "editMessageMedia"]
        self.assertEqual([p["message_id"] for p in edits], [5, 6])
        self.assertTrue(all(p["chat_id"] == -10019 for p in edits))
        self.assertEqual(edits[0]["media"]["caption"], "Case Sensitive")
        self.assertEqual(edits[0]["media"]["caption_entities"][0]["type"], "bold")
        self.assertEqual(edits[0]["reply_markup"], keyboard)
        self.assertFalse(any(m.startswith("delete") and p.get("chat_id") == -10019 for m,p in self.calls))

    def test_reject_copies_invalid_albums_and_long_captions(self):
        self.message(1, text="/replace_media")
        self.message(2, video={"file_id": "v"})
        self.message(3, text="https://t.me/c/123/456")
        self.forward(4, 7, "x" * 1025)
        self.forward(5, 8, "", media_group_id="A", audio={"file_id": "a"})
        self.assertEqual(Timer.pending, [])
        self.forward(6, 9)
        self.message(7, text="/post")
        Timer.pending[-1].action()
        self.assertNotIn(self.uid, replace_media._STATES)
        self.assertEqual(self.last, 405)

    def test_editable_preview_id_survives_buttons_and_new_media(self):
        draft = {"id": "a", "created_by": self.uid, "title": "Hello", "edit_target": {"chat_id": -10019}}
        self.message(1, text="/post")
        bot._builder_preview_refresh(self.uid, self.uid, draft)
        self.assertEqual(self.calls[-1][1]["text"], "Hello")
        draft["media"] = {"type": "photo", "file_id": "new"}
        bot._builder_preview_refresh(self.uid, self.uid, draft)
        self.assertEqual(self.calls[-1][0], "editMessageMedia")
        draft["title"] = "New caption"
        bot._builder_preview_refresh(self.uid, self.uid, draft)
        self.assertEqual(self.calls[-1][0], "editMessageCaption")
        self.assertEqual(self.calls[-1][1]["message_id"], 402)
        with patch.object(bot, "draft_load", return_value=draft):
            self.tap(401, "p_buttons:a")
        self.assertEqual(bot._builder_preview_record(self.uid, "a")["message_id"], 402)
        self.assertEqual(self.last, 402)

    def test_forward_and_copy_keep_original_button_labels(self):
        keyboard = {"inline_keyboard": [[{"text": "Add Me", "url": "https://example.com"}]]}
        with patch.object(bot.TG_LOCAL, "panel_prompt_mode", True, create=True):
            for method in ("copyMessage", "forwardMessage"):
                bot.tg(method, {"chat_id": self.uid, "from_chat_id": -10019,
                                "message_id": 19, "reply_markup": keyboard})
                self.assertEqual(self.calls[-1][1]["reply_markup"], keyboard)

    def test_restricted_start_is_replied_to_before_cleanup(self):
        with patch.object(bot, "ADMIN_IDS", set()), patch.object(bot, "_public_mode", return_value=False), \
                patch.object(bot, "has_access", return_value=False), \
                patch.object(bot, "_nonuser_message_payload", return_value=("Access is restricted.", [])):
            for name in ("/admin", "/owner", "/replace_media", "/post"):
                self.message(4, text=name)
            self.assertFalse(self.calls)
            self.message(5, text="/start")
            self.assertEqual(self.calls[0][0], "sendMessage")
            self.assertIn(5, self.calls[-1][1]["message_ids"])

    def test_native_picker_reuses_panel_and_has_one_keyboard_anchor(self):
        with patch.object(bot._forward_feature, "_STATES", {}):
            self.message(1, text="/copy_messages")
            sent = [p for m,p in self.calls if m == "sendMessage"]
            self.assertEqual(len(sent), 2)
            self.assertIn("keyboard", sent[1]["reply_markup"])
            picker = next(p for m,p in self.calls if m == "editMessageText")
            self.assertEqual(picker["message_id"], 401)
            self.assertIn("DESTINATION SELECTION", picker["text"])
            self.assertNotIn("_ui_picker", picker)
            self.assertFalse(self.back(picker))

    def test_settings_entry_remembers_where_navigation_started(self):
        self.message(1, text="/settings")
        self.tap(401, "post", text="BOT SETTINGS")
        self.assertEqual(self.back(self.calls[-1][1]), ["settings"])
        self.tap(401, "settings")
        self.assertEqual(self.back(self.calls[-1][1]), [])
        self.message(2, text="/start")
        self.tap(402, "settings")
        self.assertEqual(self.back(self.calls[-1][1]), ["root"])

    def test_permission_denied_cannot_edit(self):
        self.message(1, text="/replace_media")
        self.message(2, document={"file_id": "doc"})
        self.forward(3, 9)
        Timer.pending[-1].action()
        state = replace_media._STATES[self.uid]
        with patch.object(bot, "_edit_source_permission", return_value=(False, "Missing edit permission")):
            self.tap(402, "rm:apply:" + state.revision)
        self.assertFalse(any(m == "editMessageMedia" for m,p in self.calls))
        self.assertEqual(len(state.posts), 1)


class Presentation(unittest.TestCase):
    def test_mixed_html_and_small_caps(self):
        text = formatting.panel("main heading\n\nHello <code>Ab</code> and <b>World</b> ᴄᴀᴘꜱ")
        self.assertEqual(text, "<u><b>MAIN HEADING</b></u>\n\n<i>Hello</i> <code>Ab</code> <i>and</i> <b>World</b> ᴄᴀᴘꜱ")
        self.assertEqual(formatting.panel(text), text)
        self.assertEqual(bot.btn("✚ Add Link", "add")["text"], "✚ ᴀᴅᴅ ʟɪɴᴋ")
        self.assertEqual(bot.btn("❮❮ Back", "back")["text"], "❮❮ ʙᴀᴄᴋ")
        self.assertNotIn("✨", formatting.prompt("Not saved."))
        self.assertEqual(formatting.prompt("<i>Saved.</i>"), "✨ <i>Saved.</i>")

    def test_widgets_private_and_byte_limited(self):
        self.assertIn("html", widget.build_payload(1, "<p>Hi</p>"))
        for cid, source in [(-1001, "<p>Hi</p>"), (1, ""), (1, "✨" * 13000)]:
            with self.assertRaises(ValueError):
                widget.build_payload(cid, source)
        with self.assertRaises(ValueError):
            widget.build_payload(1, "Hello", chat_data="✨" * 500)

    def test_preview_preserves_album_on_network_failure(self):
        old = {"chat_id": 1, "media": [{"type": "photo", "media": "A"}, {"type": "photo", "media": "B"}]}
        record = {"chat_id": 1, "method": "sendMediaGroup", "message_ids": [11, 12],
                  "signature": preview.signature("sendMediaGroup", old)}
        old["media"][0]["caption"] = "New"
        calls = []
        def telegram(method, payload):
            calls.append((method, payload))
            return {"ok": False, "description": "timeout"}
        self.assertIsNone(preview.refresh(telegram, self.fail, record, "sendMediaGroup", old))
        self.assertEqual([m for m, _ in calls], ["editMessageCaption"])
        self.assertEqual(calls[0][1]["message_id"], 11)


class CommandMenus(unittest.IsolatedAsyncioTestCase):
    async def test_only_owners_get_the_full_command_menu(self):
        client = AsyncMock()
        with patch.object(bot, "_AIROGRAM_BOT", client), patch.object(bot, "OWNER_IDS", {42}), \
                patch.object(bot, "ADMIN_IDS", {42}), patch.object(bot, "_COMMAND_SCOPE_USERS", {}):
            await bot._register_bot_commands()
            await bot._register_user_command_scope(43, allowed=True)
            calls = client.set_my_commands.await_args_list
            default, owner, regular = [[command.command for command in call.args[0]] for call in calls]
            self.assertEqual(default, ["start"])
            self.assertEqual(regular, default)
            self.assertEqual(owner, [name for name, _ in bot.BOT_COMMANDS])
            self.assertIn("replace_media", owner)
            self.assertFalse({"admin", "owner"} & set(owner))
            self.assertEqual(calls[1].kwargs["scope"].chat_id, 42)
