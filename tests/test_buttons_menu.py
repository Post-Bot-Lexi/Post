import unittest
from unittest.mock import patch

import bot


def test_buttons_menu_only_exposes_normal_and_ephemeral(monkeypatch):
    draft = {"id": "draft-test", "created_by": 123, "button_items": [], "button_row_formats": [1]}
    monkeypatch.setattr(bot, "_button_state_sync", lambda value: None)
    monkeypatch.setattr(bot, "_button_items_get", lambda value: [])
    monkeypatch.setattr(bot, "_builder_preview_refresh", lambda *args, **kwargs: None)
    captured = {}
    def fake_edit(chat_id, mid, text, rows):
        captured["rows"] = rows
        return {"ok": True}
    monkeypatch.setattr(bot, "edit", fake_edit)
    bot.buttons_menu(123, 456, draft)
    callbacks = [button.get("callback_data", "") for row in captured["rows"] for button in row]
    labels = [button.get("text", "") for row in captured["rows"] for button in row]
    assert not any(value.startswith("p_btn_style:") for value in callbacks)
    assert not any("ғᴏʀᴍᴀᴛ" in value for value in labels)
    assert not any(value.startswith("p_buttons_rich_toggle:") for value in callbacks)
    assert callbacks.count("p_buttons_mode_toggle:draft-test") == 1
    assert not any(value.startswith("p_buttons_set:") for value in callbacks)
    assert any(value.startswith("p_button_format:") for value in callbacks)



def test_retired_alarms_command_is_absent_from_both_menus():
    rows = bot.root_menu_rows(root_admin=True)
    callbacks = [button.get("callback_data") for row in rows for button in row]
    assert "alarms" not in callbacks
    assert "alarms" not in dict(bot.BOT_COMMANDS)



def test_main_post_builder_supports_full_count_tokens_and_multiplier():
    cases = [
        ("{fullcount}", 3, "𝐄ᴘɪsᴏᴅᴇ: 3"),
        ("{full0count}", 1, "𝐄ᴘɪsᴏᴅᴇ: 01"),
        ("{full12count}", 1, "𝐄ᴘɪsᴏᴅᴇ: 12"),
        ("{fullcountx2}", 3, "𝐄ᴘɪsᴏᴅᴇ: 6"),
        ("{full0countx2}", 3, "𝐄ᴘɪsᴏᴅᴇ: 05"),
        ("{full02countx2}", 3, "𝐄ᴘɪsᴏᴅᴇ: 06"),
    ]
    for token, ordinal, expected in cases:
        rendered, _ = bot._replace_post_count(token, [], ordinal)
        assert rendered == expected


def test_main_post_builder_keeps_countx2_ordinal_math():
    rendered = [
        bot._replace_post_count("{countx2}", [], ordinal)[0]
        for ordinal in (1, 2, 3, 4)
    ]
    assert rendered == ["2", "4", "6", "8"]



def test_post_button_url_formats_are_normalized_and_published():
    cases = [
        ("https://files.example.com/path?q=1", "https://files.example.com/path?q=1"),
        ("http://files.example.com/path", "http://files.example.com/path"),
        ("www.files.example.com/path", "https://www.files.example.com/path"),
        ("files.example.com/path?q=1", "https://files.example.com/path?q=1"),
        ("t.me/LexiAnimeFinderBot/hindiofficialanimes", "https://t.me/LexiAnimeFinderBot/hindiofficialanimes"),
        ("telegram.me/ExampleBot?start=abc", "https://telegram.me/ExampleBot?start=abc"),
        ("telegram.dog/ExampleBot?start=abc", "https://telegram.dog/ExampleBot?start=abc"),
        ("//files.example.com/file", "https://files.example.com/file"),
        ("tg://resolve?domain=ExampleBot", "tg://resolve?domain=ExampleBot"),
    ]
    for raw, expected in cases:
        assert bot._normalise_post_url(raw) == expected
        assert bot._extract_post_url("Link: " + raw) == expected
        parsed = bot.parse_button("Open | " + raw)
        assert parsed["kind"] == "url"
        assert parsed["url"] == expected
        published = bot.build_published_keyboard([[parsed]])
        assert published[0][0]["url"] == expected
        rich = bot._rich_button(parsed)
        assert rich["url"] == expected


def test_post_button_url_rejects_non_web_schemes_and_non_urls():
    for raw in ("javascript:alert(1)", "data:text/plain,hello", "just-a-word", "@ExampleBot"):
        assert bot._normalise_post_url(raw) == ""
        assert bot.parse_button("Open | " + raw) is None


def test_post_button_link_input_accepts_bare_domains_and_normalizes():
    assert bot._extract_post_url("please use www.example.com/a?b=1 thanks") == "https://www.example.com/a?b=1"
    assert bot._extract_post_url("t.me/LexiAnimeFinderBot/hindiofficialanimes") == "https://t.me/LexiAnimeFinderBot/hindiofficialanimes"


class ButtonModeTests(unittest.TestCase):
    def test_two_modes_and_stale_rich_callback(self):
        draft = dict(id="draft", buttons_mode="inline", created_by=123)
        with patch.object(bot, "draft_load", return_value=draft), patch.object(bot, "draft_save", return_value=True), patch.object(bot, "buttons_menu"):
            for key, expected in (("mode","ephemeral"), ("rich","ephemeral"), ("mode","inline")):
                bot._handle_buttons_mode_toggle(123,123,789,f"p_buttons_{key}_toggle:draft")
                self.assertEqual(draft["buttons_mode"], expected)

    def test_media_input_and_embed_replacement(self):
        draft = bot.new_draft(123)
        draft.update(title="Show & Tell", title_entities=[dict(type="bold",offset=0,length=4)])
        state = dict(flow="post", step="media", pid=draft["id"])
        with patch.object(bot, "_session", return_value=state), patch.object(bot, "draft_load", return_value=draft), \
             patch.object(bot, "draft_save", return_value=True), patch.object(bot, "log_activity"), \
             patch.object(bot, "_post_return"), patch.object(bot, "_delete_admin_input_async"):
            bot._handle_admin_text_unlocked(123,123,{"text":"https://example.org/p.jpg?a=1&b=2"})
            for preview in (True,False):
                method, body = bot.publish_payload(draft, 123, preview=preview)
                self.assertEqual(method,"sendRichMessage")
                self.assertIn('<img src="https://example.org/p.jpg?a=1&amp;b=2"/>',body["rich_message"]["html"])
                self.assertIn("<b>Show</b> &amp; Tell",body["rich_message"]["html"])
            bot._handle_admin_text_unlocked(123,123,{"photo":[{"file_id":"photo"}]})
            self.assertEqual(bot.publish_payload(draft,123)[0],"sendPhoto")
            state["step"]="media_replace"
            bot._handle_admin_text_unlocked(123,123,{"text":"https://example.org/file.mp4"})
            self.assertIn("<video ",bot.publish_payload(draft,123)[1]["rich_message"]["html"])
            self.assertFalse(bot._embed_block('javascript:alert(1)'))

    def test_channel_private_alert(self):
        cq={"id":"q","data":"ep:x","from":{"id":45},"message":{"chat":{"id":-100123,"type":"channel"}}}
        action=dict(text="Open",kind="url",url="https://example.com/qa")
        with patch.object(bot,"_ephemeral_button_action_load",return_value=action), patch.object(bot,"answer") as ack, patch.object(bot,"_content_tg",return_value=dict(ok=True)) as send:
            bot._handle_ephemeral_button_callback(cq)
            ack.assert_called_once_with("q",action["url"],True)
            self.assertEqual(send.call_args.args[1]["ephemeral_message_parameters"]["receiver_user_id"],45)

    def test_channel_ephemeral_recipient(self):
        cq=dict(id="query",data="ep:token",message={"chat":{"id":-100123,"type":"channel"}})
        cq["from"]={"id":42}
        with patch.object(bot,"_ephemeral_button_action_load",return_value=dict(text="Test")), patch.object(bot,"answer"), patch.object(bot,"_content_tg",side_effect=[dict(ok=False,error_code=400),dict(ok=True)]) as send:
            bot._handle_ephemeral_button_callback(cq)
            first,second=[c.args[1]["ephemeral_message_parameters"] for c in send.call_args_list]
            self.assertEqual(first,dict(receiver_user_id=42,callback_query_id="query"))
            self.assertEqual(second,dict(callback_query_id="query"))

    def test_preview_tap_returns_private_action(self):
        draft = bot.new_draft(123)
        draft.update(title="Test", buttons_mode="ephemeral", button_items=[dict(kind="callback", text="Tap", response_text="Hello")])
        first = bot._builder_preview_payload(draft,123)
        self.assertEqual(first,bot._builder_preview_payload(draft,123))
        token = first[1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        with patch.object(bot, "_content_tg", return_value={"ok":True}) as send, patch.object(bot, "answer") as ack:
            bot._handle_ephemeral_button_callback(dict(data=token,id="query",message={"chat":{"id":123,"type":"private"}}))
            self.assertEqual(send.call_args.args[1]["text"],"Hello")
            self.assertEqual(send.call_args.args[1]["ephemeral_message_parameters"],{"callback_query_id":"query"})
            ack.assert_called_once_with("query")

    def test_preview_switch_retires_old_album(self):
        with patch.object(bot, "BUILDER_PREVIEWS", {(123,"old"):dict(chat_id=123,message_id=10,message_ids=[10,11])}), \
             patch.object(bot, "_draft_panel_refs_load",return_value={}), patch.object(bot,"_draft_panel_refs_save"), \
             patch.object(bot,"_content_tg",return_value={"ok":True,"result":{"message_id":12}}), \
             patch.object(bot,"_delete_builder_preview_messages") as delete:
            bot._builder_preview_refresh(123,123,dict(id="new",title="New"))
            delete.assert_called_once_with(123,[10,11],123)

    def test_published_ephemeral_action_survives_worker_change(self):
        from types import SimpleNamespace
        from core.mongo_storage import _MemoryCollection
        db = {"b2_ephemeral_button_actions": _MemoryCollection()}
        draft = bot.new_draft(123)
        draft.update(title="Show", buttons_mode="ephemeral", embed_url="https://example.org/a.png",
                     button_items=[dict(kind="copy",text="Get",copy_text="Hidden")])
        with patch.object(bot, "supabase", SimpleNamespace(raw_db=db)):
            method, payload = bot.publish_payload(draft,-1001)
        self.assertEqual(method, "sendRichMessage")
        self.assertNotIn("Hidden", str(payload))
        token = payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        with patch.object(bot, "supabase", SimpleNamespace(raw_db=db)), patch.object(bot, "answer") as ack, \
             patch.object(bot, "_content_tg",return_value={"ok":True}) as send:
            bot._handle_ephemeral_button_callback(dict(data=token,id="query",message={"chat":{"id":-1001,"type":"channel"}}))
            body = send.call_args.args[1]
            self.assertEqual(body["reply_markup"]["inline_keyboard"][0][0]["copy_text"]["text"],"Hidden")
            self.assertEqual(body["ephemeral_message_parameters"],{"callback_query_id":"query"})
            ack.assert_called_once_with("query","Hidden",True)

    def test_embed_positions_and_link_preview(self):
        draft = dict(title="😀 A\nB\nC",embed_url="https://example.org/photo.jpg",
                     title_entities=[dict(type="bold",offset=0,length=8)])
        for action, expected in [("top",0), ("down",1), ("down",2), ("up",1), ("bottom",3)]:
            self.assertTrue(bot._set_embed_option(draft,action))
            method, data = bot.publish_payload(draft,123,preview=True)
            self.assertEqual(method,"sendRichMessage")
            html = data["rich_message"]["html"]
            self.assertEqual(html.count("<img "),1)
            before = html.split("<img ")[0]
            self.assertEqual(sum(c in before for c in "ABC"),expected)
            self.assertEqual(html.count("<b>"),html.count("</b>"))
        bot._set_embed_option(draft,"link")
        for action in ("top","bottom"):
            bot._set_embed_option(draft,action)
            method, data = bot.publish_payload(draft,-100)
            self.assertEqual(method,"sendMessage")
            self.assertEqual(data["link_preview_options"]["show_above_text"],action=="top")
            self.assertEqual(data["link_preview_options"]["url"],draft["embed_url"])
        bot._set_embed_option(draft,"inside")
        self.assertEqual(bot.publish_payload(draft,123)[0],"sendRichMessage")

    def test_switch_updates_actual_rich_keyboard(self):
        draft = bot.new_draft(123)
        draft.update(title="QA",embed_url="https://example.org/image.jpg",
                     button_items=[dict(text="Open",kind="url",url="https://example.org")])
        old = bot._builder_preview_payload(draft,123)
        with patch.object(bot,"draft_load",return_value=draft), patch.object(bot,"draft_save",return_value=True), patch.object(bot,"buttons_menu"):
            for mode in ("ephemeral","inline"):
                bot._handle_buttons_mode_toggle(123,123,10,"p_buttons_set:"+draft["id"]+":"+mode)
                new = bot._builder_preview_payload(draft,123)
                method, data = bot.preview_ui._edit(old,new,11)
                self.assertEqual(method,"editMessageReplyMarkup")
                button = data["reply_markup"]["inline_keyboard"][0][0]
                if mode=="ephemeral":
                    self.assertEqual(button["text"], "Open")
                    self.assertTrue(button["callback_data"].startswith("ep:"))
                    self.assertEqual(button["text"], "Open")
                    self.assertNotIn("url",button)
                else:
                    self.assertEqual(button["url"],"https://example.org")
                old = new

    def test_embed_controls_only_after_url(self):
        draft=bot.new_draft(123)
        with patch.object(bot,"edit") as edit, patch.object(bot,"_prompt"):
            bot._choose_post_media(123,123,4,draft)
            self.assertIn("p_pickmedia:",str(edit.call_args))
            self.assertNotIn("p_embed:",str(edit.call_args))
            draft.update(embed_url="https://example.org/photo.jpg", title="QA")
            bot._choose_post_media(123,123,4,draft)
            self.assertIn("p_embed:",str(edit.call_args))
            bot._set_embed_option(draft,"link")
            for size in ("small","large"):
                self.assertTrue(bot._set_embed_option(draft,size))
                self.assertTrue(bot.publish_payload(draft,123)[1]["link_preview_options"]["prefer_"+size+"_media"])
            draft.update(rich_title_format="html",rich_title_content="<p>Test</p>")
            self.assertIn('Open media',bot.publish_payload(draft,123)[1]["rich_message"]["html"])
