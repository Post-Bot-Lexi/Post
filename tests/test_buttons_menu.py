import unittest
from unittest.mock import patch

import bot


def test_buttons_menu_has_no_duplicate_format_and_exposes_rich_buttons(monkeypatch):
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
    assert not any("Format" in value for value in labels)
    assert any(value.startswith("p_buttons_rich_toggle:") for value in callbacks)
    assert "Rich Buttons" in labels
    assert any(value.startswith("p_button_format:") for value in callbacks)



def test_anime_releases_are_available_from_chat_menu_and_command():
    rows = bot.root_menu_rows(root_admin=True)
    callbacks = [button.get("callback_data") for row in rows for button in row]
    assert "alarms" in callbacks
    assert ("alarms", "Open anime releases and reminders") in bot.BOT_COMMANDS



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


def test_button_mode_toggles_preserve_three_independent_modes(monkeypatch):
    draft = {"id": "draft-toggle", "buttons_mode": "inline", "created_by": 123}
    saved, shown = [], []
    monkeypatch.setattr(bot, "draft_load", lambda pid, uid: draft)
    monkeypatch.setattr(bot, "draft_save", lambda value: saved.append(value["buttons_mode"]) or True)
    monkeypatch.setattr(bot, "_builder_preview_refresh", lambda *args, **kwargs: None)
    monkeypatch.setattr(bot, "buttons_menu", lambda chat_id, mid, value: shown.append(value["buttons_mode"]))
    bot._handle_buttons_mode_toggle(123,456,789,"p_buttons_rich_toggle:draft-toggle")
    assert draft["buttons_mode"]=="rich"
    bot._handle_buttons_mode_toggle(123,456,789,"p_buttons_mode_toggle:draft-toggle")
    assert draft["buttons_mode"]=="ephemeral"
    bot._handle_buttons_mode_toggle(123,456,789,"p_buttons_rich_toggle:draft-toggle")
    assert draft["buttons_mode"]=="rich"
    bot._handle_buttons_mode_toggle(123,456,789,"p_buttons_rich_toggle:draft-toggle")
    assert draft["buttons_mode"]=="inline"
    assert saved==["rich","ephemeral","rich","inline"]
    assert shown==saved


class RichButtonModeToggleTests(unittest.TestCase):
    def test_three_modes_toggle_without_resetting_rich_to_ephemeral(self):
        draft = {"id": "draft-toggle-ci", "buttons_mode": "inline", "created_by": 123}
        saved = []
        with patch.object(bot, "draft_load", return_value=draft), \
             patch.object(bot, "draft_save", side_effect=lambda value: saved.append(value["buttons_mode"]) or True), \
             patch.object(bot, "_builder_preview_refresh"), \
             patch.object(bot, "buttons_menu"):
            bot._handle_buttons_mode_toggle(123, 456, 789, "p_buttons_rich_toggle:draft-toggle-ci")
            self.assertEqual(draft["buttons_mode"], "rich")
            bot._handle_buttons_mode_toggle(123, 456, 789, "p_buttons_mode_toggle:draft-toggle-ci")
            self.assertEqual(draft["buttons_mode"], "ephemeral")
            bot._handle_buttons_mode_toggle(123, 456, 789, "p_buttons_rich_toggle:draft-toggle-ci")
            self.assertEqual(draft["buttons_mode"], "rich")
            bot._handle_buttons_mode_toggle(123, 456, 789, "p_buttons_rich_toggle:draft-toggle-ci")
            self.assertEqual(draft["buttons_mode"], "inline")
        self.assertEqual(saved, ["rich", "ephemeral", "rich", "inline"])

