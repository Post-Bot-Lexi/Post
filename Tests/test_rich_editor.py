import hashlib
import unittest
from unittest.mock import patch
import hmac
import json
import time
from urllib.parse import urlencode

from pathlib import Path

import bot


def _init_data(token, user_id, auth_date=None, signature="third-party-signature"):
    fields = {
        "auth_date": str(auth_date if auth_date is not None else int(time.time())),
        "query_id": "AAE-test-query",
        "signature": signature,
        "user": json.dumps({"id": user_id, "first_name": "Post Admin"}, separators=(",", ":")),
    }
    check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode(fields)


def test_post_editor_auth_accepts_valid_admin_and_signature(monkeypatch):
    token = "123456:unit-test-token"
    monkeypatch.setattr(bot, "BOT_TOKEN", token)
    monkeypatch.setattr(bot, "ADMIN_IDS", {987654321})

    assert bot._post_editor_auth(_init_data(token, 987654321)) == 987654321


def test_post_editor_auth_rejects_tampering_and_non_admin(monkeypatch):
    token = "123456:unit-test-token"
    monkeypatch.setattr(bot, "BOT_TOKEN", token)
    monkeypatch.setattr(bot, "ADMIN_IDS", {987654321})

    valid = _init_data(token, 987654321)
    assert bot._post_editor_auth(valid.replace("Post+Admin", "Other+User")) is None
    assert bot._post_editor_auth(_init_data(token, 123456789)) is None


def test_post_editor_auth_rejects_expired_session(monkeypatch):
    token = "123456:unit-test-token"
    monkeypatch.setattr(bot, "BOT_TOKEN", token)
    monkeypatch.setattr(bot, "ADMIN_IDS", {987654321})

    expired = _init_data(token, 987654321, auth_date=int(time.time()) - 86401)
    assert bot._post_editor_auth(expired) is None


def test_post_editor_page_is_served():
    response = bot.app.test_client().get("/post-editor")
    assert response.status_code == 200
    assert b"Rich Text Editor" in response.data
    assert response.headers.get("Cache-Control", "").startswith("no-store")



def test_rich_payload_keeps_formatted_title(monkeypatch):
    monkeypatch.setattr(bot, "_button_state_sync", lambda draft: None)
    monkeypatch.setattr(bot, "build_published_keyboard", lambda rows, fmt=None: None)
    draft = {
        "id": "b2_test",
        "rich_title_format": "html",
        "rich_title_title_html": "<b>Formatted title</b>",
        "rich_title_content": "<p>Body</p>",
        "title": "Formatted title",
        "buttons": [],
        "rich_media": [],
    }

    method, payload = bot._rich_post_payload(draft, "-1001234567890")
    assert method == "sendRichMessage"
    assert payload["rich_message"]["html"] == "<h1><b>Formatted title</b></h1><p>Body</p>"


def test_rich_payload_wraps_inline_keyboard_markup(monkeypatch):
    keyboard = [[{"text": "Open", "url": "https://example.com"}]]
    monkeypatch.setattr(bot, "_button_state_sync", lambda draft: None)
    monkeypatch.setattr(bot, "build_published_keyboard", lambda rows, fmt=None: keyboard)
    draft = {
        "id": "b2_test",
        "rich_title_format": "html",
        "rich_title_content": "<p>Preview</p>",
        "buttons": [[{"text": "Open", "kind": "url", "url": "https://example.com"}]],
        "rich_media": [],
    }

    method, payload = bot._rich_post_payload(draft, "-1001234567890")

    assert method == "sendRichMessage"
    assert payload["reply_markup"] == {"inline_keyboard": keyboard}


def test_rich_payload_attaches_uploaded_media_by_reference(monkeypatch):
    monkeypatch.setattr(bot, "_button_state_sync", lambda draft: None)
    monkeypatch.setattr(bot, "build_published_keyboard", lambda rows, fmt=None: None)
    draft = {
        "id": "b2_test",
        "rich_title_format": "html",
        "rich_title_content": '<p>Photo</p><img src="tg://photo?id=rmi_1234567890abcdef"/>',
        "buttons": [],
        "rich_media": [{
            "id": "rmi_1234567890abcdef",
            "type": "photo",
            "file_id": "telegram-file-id",
        }],
    }

    method, payload = bot._rich_post_payload(draft, "-1001234567890")
    assert method == "sendRichMessage"
    assert payload["rich_message"]["media"] == [{
        "id": "rmi_1234567890abcdef",
        "media": {"type": "photo", "media": "telegram-file-id"},
    }]



def test_uploaded_media_preview_url_is_signed_and_same_origin(monkeypatch):
    token = "123456:unit-test-token"
    monkeypatch.setattr(bot, "BOT_TOKEN", token)
    monkeypatch.setattr(bot, "WEBHOOK_URL", "https://post.example.com/")
    url = bot._post_editor_media_preview_url(987654321, "b2_test", "rmi_test")
    assert url.startswith("https://post.example.com/api/post-editor/media-preview?token=")
    signed = url.split("token=", 1)[1]
    encoded, signature = signed.split(".", 1)
    expected = hmac.new(token.encode(), encoded.encode(), hashlib.sha256).hexdigest()
    assert hmac.compare_digest(expected, signature)



def test_rich_button_mode_renders_buttons_inside_rich_message(monkeypatch):
    button = {"text": "Open", "kind": "url", "url": "https://example.com", "style": "primary"}
    monkeypatch.setattr(bot, "_button_state_sync", lambda draft: [[button]])
    monkeypatch.setattr(bot, "_button_items_get", lambda draft: [button])
    monkeypatch.setattr(bot, "build_published_keyboard", lambda rows, fmt=None: (_ for _ in ()).throw(AssertionError("Inline keyboard must not be used in Rich mode")))
    draft = {
        "id": "b2_test",
        "title": "Post title",
        "rich_title_format": "html",
        "rich_title_content": "<p>Body</p>",
        "buttons_mode": "rich",
        "button_items": [button],
        "buttons": [[button]],
        "button_row_formats": [1],
        "rich_media": [],
    }

    method, payload = bot._rich_post_payload(draft, "-1001234567890")

    assert method == "sendRichMessage"
    assert '<tg-button type="url" url="https://example.com" style="primary">Open</tg-button>' in payload["rich_message"]["html"]
    assert "reply_markup" not in payload


def test_rich_button_mode_without_buttons_falls_back_to_normal_post(monkeypatch):
    draft = {"title": "Plain title", "buttons_mode": "rich", "button_items": [], "buttons": []}
    monkeypatch.setattr(bot, "_button_state_sync", lambda value: [[]])
    monkeypatch.setattr(bot, "_button_items_get", lambda value: [])
    assert bot._rich_post_payload(draft, "-1001234567890") is None


def test_title_menu_always_shows_virtual_editor_for_media_drafts(monkeypatch):
    monkeypatch.setattr(bot, "WEBHOOK_URL", "https://post.example.com")
    monkeypatch.setattr(bot, "_media_items_get", lambda draft: [{"type": "photo", "file_id": "file-id"}])
    text, rows = bot._post_title_menu("draft-1", {"id": "draft-1"})
    labels = [button["text"] for row in rows for button in row]
    callbacks = [button.get("callback_data") for row in rows for button in row]
    assert "ᴠɪʀᴛᴜᴀʟ ᴇᴅɪᴛᴏʀ" in labels
    assert "p_rich_post:draft-1" in callbacks
    assert "Remove the attached media" in text


def test_title_menu_uses_https_web_app_and_real_newlines(monkeypatch):
    monkeypatch.setattr(bot, "WEBHOOK_URL", "https://post.example.com/")
    monkeypatch.setattr(bot, "_media_items_get", lambda draft: [])
    text, rows = bot._post_title_menu("draft-2", {"id": "draft-2"})
    editor = next(button for row in rows for button in row if button["text"] == "ᴠɪʀᴛᴜᴀʟ ᴇᴅɪᴛᴏʀ")
    assert editor["web_app"]["url"] == "https://post.example.com/post-editor?draft_id=draft-2"
    assert "\\\\n" not in text
    assert "\n" in text

class RichButtonPlacementTests(unittest.TestCase):
    def setUp(self):
        self.d = bot.new_draft(123)
        self.d.update(title="Alpha\nBravo\nCharlie",buttons_mode="rich",
            button_items=[dict(text="Go",kind="url",url="https://example.com/a?x=1&y=2")])

    def body(self):
        result = bot.publish_payload(self.d,123)
        self.assertEqual(result,bot.publish_payload(self.d,123,preview=True))
        self.assertEqual(result[0],"sendRichMessage")
        self.assertNotIn("reply_markup",result[1])
        html=result[1]["rich_message"]["html"]
        self.assertEqual(html.count("<tg-button-row"),1)
        self.assertIn("x=1&amp;y=2",html)
        return html

    def test_top_and_bottom(self):
        for action,index in (("top",0),("bottom",3)):
            self.assertTrue(bot._position_buttons(self.d,action))
            self.assertEqual(self.body().split("<tg-button-row")[0].count("<br/>"),2 if index else 0)

    def test_move_across_lines(self):
        for action,index in (("up",2),("up",1),("down",2),("down","bottom")):
            self.assertTrue(bot._position_buttons(self.d,action))
            self.assertEqual(bot._buttons_position(self.d),index)
            left=self.body().split("<tg-button-row")[0]
            self.assertEqual(sum(word in left for word in ("Alpha","Bravo","Charlie")),3 if index=="bottom" else index)

    def test_relative_image_position(self):
        self.d.update(embed_url="https://example.org/img.jpg",embed_position=1)
        for action in ("before","after"):
            bot._position_buttons(self.d,action)
            html=self.body()
            self.assertLess(html.index("Alpha"),html.index("<tg-button-row"))
            self.assertLess(html.index("<tg-button-row"),html.index("Bravo"))
            self.assertEqual(html.index("<img")<html.index("<tg-button-row"),action=="after")

    def test_linked_image_with_rich_buttons(self):
        self.d.update(embed_url="https://example.org/img.jpg",embed_style="link")
        self.assertIn("Open media",self.body())

    def test_separate_positions_preserve_entities(self):
        self.d.update(embed_url="https://example.org/img.jpg",embed_position=2,buttons_position=1,
                      title_entities=[dict(type="bold",offset=0,length=19)])
        html=self.body()
        self.assertEqual(html.count("<b>"),3)
        self.assertEqual(html.count("</b>"),3)
        self.assertLess(html.index("<tg-button-row"),html.index("<img"))

    def test_virtual_editor(self):
        self.d.update(rich_title_format="html",rich_title_content="<p>Body</p>",buttons_position="top")
        self.assertTrue(self.body().startswith("<tg-button-row"))

    def test_inline_has_no_position_controls(self):
        self.d.update(buttons_mode="inline")
        self.assertFalse(bot._position_buttons(self.d,"top"))
        self.assertNotIn("rich_message",bot.publish_payload(self.d,123)[1])

    def test_only_one_toggle(self):
        with patch.object(bot,"_builder_preview_refresh"),patch.object(bot,"edit") as edit:
            bot.buttons_menu(123,1,self.d)
            callbacks=[b["callback_data"].split(":")[0] for row in edit.call_args.args[3] for b in row]
            self.assertEqual(callbacks.count("p_buttons_mode_toggle"),1)
            self.assertIn("p_rich_settings",callbacks)
            self.assertNotIn("p_btn_pos",callbacks)
            bot._rich_settings(123,1,self.d)
            self.assertIn("p_btn_pos",str(edit.call_args))
            self.d.update(buttons_mode="inline")
            bot.buttons_menu(123,1,self.d)
            self.assertNotIn("p_rich_settings",str(edit.call_args))
            self.assertNotIn("p_btn_response",callbacks)

    def test_row_widths_preserve_layout(self):
        self.d.update(button_items=[dict(text=x,kind="url",url="https://example.org") for x in ("First","Second")],
                      button_row_formats=[2],button_row_explicit=[True])
        for width,rows in (("compact",1),("full",2),("fill",1),("compact",1)):
            self.d.update(buttons_width=width,buttons_align="center")
            html=bot.publish_payload(self.d,123)[1]["rich_message"]["html"]
            self.assertEqual(html.count("<tg-button-row"),rows)
            self.assertEqual('align="center"' in html,width=="compact")
            self.assertEqual(html.count("<tg-button "),2)

    def test_width_callback_refreshes_and_stays_in_settings(self):
        with patch.object(bot,"draft_load",return_value=self.d),patch.object(bot,"draft_save",return_value=True),patch.object(bot,"_rich_settings") as settings,patch.object(bot,"_builder_preview_refresh") as preview:
            bot._handle_buttons_mode_toggle(123,123,10,"p_btn_pos:draft:full")
            self.assertEqual(self.d["buttons_width"],"full")
            settings.assert_called_once()
            preview.assert_called_once()
            self.assertIn("<tg-button-row>",self.body())

    def test_custom_emoji_and_copy(self):
        self.d["button_items"].append(dict(text="Copy",kind="copy",copy_text="A & B",custom_emoji_ids=["12345"]))
        html=bot.publish_payload(self.d,123)[1]["rich_message"]["html"]
        self.assertIn('type="copy_text" text="A &amp; B"',html)
        self.assertIn('emoji-id="12345"',html)

    def test_stale_mode_defaults_to_direct_link(self):
        self.d.update(buttons_mode="ephemeral")
        btn=bot.publish_payload(self.d,123)[1]["reply_markup"]["inline_keyboard"][0][0]
        self.assertIn("url",btn)
        self.assertNotIn("callback_data",btn)


def test_rich_markdown_buttons_preserve_markdown_format(monkeypatch):
    button={"text":"Open","kind":"url","url":"https://example.com"}
    monkeypatch.setattr(bot,"_button_state_sync",lambda draft:[[button]])
    monkeypatch.setattr(bot,"_button_items_get",lambda draft:[button])
    draft={"id":"b2_markdown_buttons","title":"Post title","rich_title_format":"markdown",
           "rich_title_content":"**Body**","buttons_mode":"rich","button_items":[button],
           "buttons":[[button]],"rich_media":[]}
    method,payload=bot._rich_post_payload(draft,"-1001234567890")
    assert method=="sendRichMessage"
    assert "markdown" in payload["rich_message"] and "html" not in payload["rich_message"]
    assert "**Body**" in payload["rich_message"]["markdown"]
    assert '<tg-button type="url" url="https://example.com">Open</tg-button>' in payload["rich_message"]["markdown"]


def test_rich_message_count_variables_are_replaced_in_body():
    draft={"id":"b2_rich_count","title":"Naruto Shippuden","rich_title_format":"html",
           "rich_title_content":"<p>Episode {395count}</p>","buttons_mode":"inline",
           "button_items":[],"buttons":[[]],"rich_media":[],"title_count":0}
    method,payload=bot.publish_payload(draft,"-1001234567890",count_value=1)
    assert method=="sendRichMessage"
    assert "Episode 395" in payload["rich_message"]["html"]
    assert "{395count}" not in payload["rich_message"]["html"]


def test_rich_delivery_edit_uses_edit_message_text_without_deleting_original(monkeypatch):
    calls=[]
    monkeypatch.setattr(bot,"tg",lambda method,payload:calls.append((method,payload)) or {"ok":True})
    result=bot._edit_delivery_message(
        {"method":"sendRichMessage","target":"-1001234567890","message_id":77},
        ("sendRichMessage",{"chat_id":"-1001234567890","rich_message":{"html":"<p>Updated</p>"}}))
    assert result["ok"] is True and len(calls)==1
    assert calls[0][0]=="editMessageText"
    assert calls[0][1]["message_id"]==77
    assert calls[0][1]["rich_message"]=={"html":"<p>Updated</p>"}
    assert calls[0][1]["reply_markup"]=={"inline_keyboard":[]}


def test_virtual_editor_uses_safe_editable_rich_html_controls():
    source = Path("features/rich_editor.html").read_text(encoding="utf-8")
    assert 'id="applyRawHtml"' in source
    assert "function sanitizeMarkup(" in source
    assert "walk(child);" in source
    assert "data-highlight" not in source
    assert "function insertHTML(html)" in source
    assert "new URL(url)" in source


class RichMessageRegressionTests(unittest.TestCase):
    def test_markdown_rich_buttons_keep_markdown_payload(self):
        button = {"text": "Open", "kind": "url", "url": "https://example.com"}
        with patch.object(bot, "_button_state_sync", return_value=[[button]]), \
             patch.object(bot, "_button_items_get", return_value=[button]):
            method, payload = bot._rich_post_payload({
                "id": "b2_markdown_ci", "title": "Heading",
                "rich_title_format": "markdown", "rich_title_content": "**Body**",
                "buttons_mode": "rich", "button_items": [button],
                "buttons": [[button]], "rich_media": [],
            }, "-1001234567890")
        self.assertEqual(method, "sendRichMessage")
        self.assertIn("markdown", payload["rich_message"])
        self.assertNotIn("html", payload["rich_message"])
        self.assertIn("**Body**", payload["rich_message"]["markdown"])
        self.assertIn("<tg-button-row", payload["rich_message"]["markdown"])

    def test_rich_body_counter_is_replaced(self):
        method, payload = bot.publish_payload({
            "id": "b2_count_ci", "title": "Naruto",
            "rich_title_format": "html", "rich_title_content": "<p>Episode {395count}</p>",
            "buttons_mode": "inline", "buttons": [[]], "button_items": [],
            "rich_media": [], "title_count": 0,
        }, "-1001234567890", count_value=1)
        self.assertEqual(method, "sendRichMessage")
        self.assertIn("Episode 395", payload["rich_message"]["html"])
        self.assertNotIn("{395count}", payload["rich_message"]["html"])

    def test_rich_delivery_edit_never_deletes_existing_message(self):
        calls = []
        with patch.object(bot, "tg", side_effect=lambda method, payload: calls.append((method, payload)) or {"ok": True}):
            result = bot._edit_delivery_message(
                {"method": "sendRichMessage", "target": "-1001234567890", "message_id": 77},
                ("sendRichMessage", {"rich_message": {"html": "<p>Updated</p>"}}),
            )
        self.assertTrue(result["ok"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "editMessageText")
        self.assertEqual(calls[0][1]["message_id"], 77)
        self.assertEqual(calls[0][1]["reply_markup"], {"inline_keyboard": []})

    def test_virtual_editor_html_tools_are_safe_and_editable(self):
        source = Path("features/rich_editor.html").read_text(encoding="utf-8")
        self.assertIn('id="applyRawHtml"', source)
        self.assertIn("walk(child);", source)
        self.assertNotIn("data-highlight", source)
        self.assertIn("new URL(url)", source)
