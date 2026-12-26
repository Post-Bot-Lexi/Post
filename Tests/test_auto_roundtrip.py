"""Contract test with real scanning, caption generation, counting and final serialization."""

import hashlib
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import bot  # noqa: F401 - register the production caption engine
from features import anime, auto, anime_autolinks as links, change
from test_auto_delivery import UniqueCollection


def simulate(cfg=None, start=1):
    uploads, posts = [], []
    pins = []
    keys = auto.policy.keys(cfg) if cfg else ("480", "720", "1080")
    job = dict(
        job_id="round",
        uid=44,
        status="active",
        step="first",
        first_id=1,
        last_id=len(keys) * 2,
        source_chat_id=-1000,
        anime_name="Test Title",
        configuration=dict(
            change_destinations=[-1001, -1002],
            anime_destinations=[-1003],
            sticker_one="start",
            sticker_two="end",
        ),
        cover_id="cover",
        details_message_id=74,
        panel_message_id=401,
        parsed_details=dict(
            season="01", season_display="01", is_movie=False, title="Test Title", fields=[], synopsis=""
        ),
    )
    if hasattr(auto, "policy"):
        cfg = cfg or auto.policy.defaults()
        job["auto_settings"] = cfg
        job["shared_html"] = auto._shared_html(job["parsed_details"], cfg)

    def inspect(tg, uid, src, mid):
        ep, q = divmod(mid - 1, len(keys))
        caption = f"Test Title\nSeason: 01\nEpisode {start + ep:02d}\nQuality: {keys[q]}p"
        return mid, dict(video={"file_id": str(mid)}, caption=caption), None

    def send_video(url, data, **kwargs):
        assert url.endswith("/sendVideo")
        uploads.append(data)
        return SimpleNamespace(
            json=lambda: {"ok": True, "result": {"message_id": 100 + int(data["video"])}}
        )

    def telegram(method, payload):
        if payload["chat_id"] < 0:
            assert payload["chat_id"] == -1003
            if method == "pinChatMessage":
                pins.append(payload)
                return {"ok": True}
            posts.append([method, payload])
        return {"ok": True, "result": {"message_id": payload.get("message_id") or len(posts) + 500}}

    with (
        patch.object(auto, "_JOBS", UniqueCollection()),
        patch.object(auto, "_ITEMS", UniqueCollection()),
        patch.object(auto, "_inspect_one", inspect),
        patch.object(auto, "_panel"),
        patch.object(anime, "_wait_destination_send_slot"),
        patch.object(change, "_progress_prompt"),
        patch.object(change, "_telegram_http_post", send_video),
        patch.dict(os.environ, BOT_TOKEN="fixture"),
    ):
        assert auto._save_job(job)
        assert auto._scan_range(telegram, job), job.get("last_error")
        assert auto._run_change(telegram, job)
        assert len(uploads) == len(keys) * 4
        ids = auto._processed_ids_for_filebots(job, -1001)
        metadata = {100 + int(x["video"]): x["caption"] for x in uploads if x["chat_id"] == -1001}
        assert ids == sorted(metadata)
        bot_name = "OneFileBot"
        outputs = [
            SimpleNamespace(
                id=n + 30,
                message=metadata[n],
                buttons=[[SimpleNamespace(url=f"https://t.me/{bot_name}?start=msg{n}")]],
            )
            for n in reversed(ids)
        ]
        args = [cfg] if cfg else []
        batch = links._verified_payloads({bot_name: ids}, metadata, outputs, *args)
        for result in batch:
            assert auto._put_item(
                "round", str(result["message_id"]), {"kind": "filebot", "payload": result}
            )
        assert auto._map_filebot_payloads(job, len(ids))
        assert auto._run_delivery(telegram, job)
        assert auto._run_delivery(telegram, job)
    assert pins == [{"chat_id": -1003, "message_id": 501, "disable_notification": True}]
    return sorted(uploads, key=lambda x: (x["chat_id"], x["video"])), posts


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


from configured_installation import setUpModule

class AutoRoundTrip(unittest.TestCase):
    def test_original_payloads(self):
        cfg = auto.policy.defaults()
        for k, name in zip(auto.policy.STICKERS, ("start", "end")):
            cfg[k] = [dict(kind="sticker", file_id=name, text="", entities=[])]
        uploads, posts = simulate(cfg)
        self.assertEqual(len(posts), 9)
        self.assertEqual(
            fingerprint([uploads, posts]),
            "fa58f3e0302d3deeaf476fc308a7ff3867197ada632d0b90bf88b3d63e2b1cef",
        )

    def test_custom_branding_and_audio_apply_to_both_captions(self):
        cfg = dict(auto.policy.defaults(), audio="Dual & Sub", branding="@CustomBrand")
        uploads, posts = simulate(cfg)
        captions = [u["caption"] for u in uploads] + [p["caption"] for method, p in posts if method == "sendPhoto"]
        for text in captions:
            self.assertIn("Dual & Sub", text)
            self.assertIn("@CustomBrand", text)
            self.assertNotIn("@Example", text)

    def test_empty_and_mixed_extras(self):
        _, posts = simulate()
        self.assertEqual(len(posts), 6)
        cfg = auto.policy.defaults()
        for k in auto.policy.STICKERS:
            cfg[k] = [dict(kind="text", file_id="", text=k, entities=[]),
                      dict(kind="photo", file_id="photo", text="Caption", entities=[])]
        _, posts = simulate(cfg)
        self.assertEqual([m for m, _ in posts], ["sendMessage", "copyMessage", "sendMessage", "sendPhoto"]
                         + ["sendMessage", "sendPhoto", "sendMessage", "sendPhoto"] * 2)
        self.assertEqual(posts[2][1]["text"], "season_sticker")
        self.assertEqual(posts[-2][1]["text"], "episode_sticker")

    def test_reordered_custom_media_and_quality(self):
        cfg = auto.policy.defaults()
        cfg.update(
            qualities=[auto.policy.quality_row("1440"), cfg["qualities"][0]],
            poster_photo="newposter",
            video_cover="newcover",
            caption_above=True,
            video_caption=dict(text="Episode {episode}\nQuality: {quality}", entities=[], buttons=[]),
        )
        uploads, posts = simulate(cfg, start=9)
        self.assertEqual([m for m, _ in posts], ["sendMessage", "sendPhoto"] * 2)
        self.assertEqual(uploads[0]["caption"], "Episode 09\nQuality: 1440p")
        self.assertTrue(
            all(u["cover"] == "newcover" and u["show_caption_above_media"] == "true" for u in uploads)
        )
        self.assertEqual(posts[1][1]["photo"], "newposter")
        self.assertTrue(posts[1][1]["show_caption_above_media"])
        row = posts[1][1]["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([x["text"] for x in row], ["1440p", "480p [SD]"])
        self.assertEqual([x["url"].split("=")[-1] for x in row], ["msg101", "msg102"])

    def test_invalid_count_aborts_before_sending(self):
        cfg = auto.policy.defaults()
        cfg["video_caption"] = dict(text="Episode {count}\nQuality: {quality}", entities=[], buttons=[])
        with self.assertRaisesRegex(ValueError, "selected episode"):
            simulate(cfg, start=9)
