# Post

## Set up one buyer's bot

Use a separate Render service and MongoDB database for each bot. Owners within one installation share its settings, drafts and delivery defaults. Each owner has their own active tasks.

1. Configure the service with the buyer's `BOT_TOKEN`, numeric Telegram `OWNER_ID` (multiple IDs can be comma-separated), `MONGODB_URI`, and a distinct `MONGODB_DATABASE`. Give the database user access only to that installation.
2. Set a unique `WEBHOOK_SECRET_TOKEN` and keep `REQUIRE_WEBHOOK_SECRET=true`. The service uses Render's external URL automatically. If setting `WEBHOOK_URL` explicitly, use this service's HTTPS base URL.
3. Set a unique `OWNER_ACTION_PASSWORD` per installation. The compatibility fallback is common to all copies. Both private maintenance commands check the owner and ask for a password on every invocation.
4. Install with `python -m pip install -r requirements.txt` and run `gunicorn -w 1 -b 0.0.0.0:$PORT bot:app`. Keep one worker and one running instance per bot.
5. Give the bot the required posting, editing and pin permissions in the intended chats. Open `/start` as the owner, then select Settings. The settings commands are intentionally omitted from Telegram's command list.

## MTProto and File Bots

The bot token identifies a bot. An authorized Telegram account is also required for File Bot automation and admin promotion. Use a dedicated account for each installation.

1. Create an application at [Telegram](https://my.telegram.org/apps). On a private computer with the project requirements installed, run `python -m scripts.mtproto_auth`. Enter the account's API ID and API hash, phone, login code and any two-step password locally.
2. Save `API_ID`, `API_HASH` and the resulting `MT_SESSION` as private service environment variables. Keep credentials out of chats, source control and build logs.
3. Restart the service. In `/mtproto_settings`, choose Verify account. Give this account access to the source and File Bot output channels.
4. Open each compatible helper bot using that account. In `/file_bots_settings`, enter the bot usernames separated by commas and the links channel ID. Configure processing destinations first, then select Check access. The access check reads Telegram metadata and recent messages. It does not run a file delivery.

## Owner settings

| Command | What to set |
| --- | --- |
| `/post_settings` | Optional default channel for new drafts. Send `off` to choose per draft. Existing drafts retain their own destinations. |
| `/change_settings` | Ordered processing chat IDs, comma-separated. |
| `/anime_settings` | Final delivery IDs, shared File Bots and output channel. An existing `ANIME_DESTINATION_ID` is used until changed. |
| `/caption_settings` | Destination, audio, attribution and shared quality button URL. |
| `/fake_buttons_settings` | Same quality button URL as Caption. |
| `/extract_settings` | Destination for extracted forwards. |
| `/auto_settings` | Complete any missing defaults, then review destinations, File Bots, qualities, templates, extras and delivery order. Initial processing order reverses the Change destinations. Saved Auto revisions remain independent. |
| `/ong_settings` | Destinations, one inline button and an optional caption format. |
| `/access_settings`, `/nonuser_message_settings` | Access and the message for people without access. |

Use `/settings` for the complete catalog. Direct shortcuts for task-specific settings include `/edit_settings`, `/copy_messages_settings`, `/replace_media_settings`, `/allpromo_settings`, `/add_admin_settings`, `/font_changer_settings` and `/details_settings`. Hiding a shortcut on Start only affects that panel.

### Ongoing caption example

Send the following as a normal formatted Telegram message under Caption Format. Apply bold, quote, italic or other formatting to the variables themselves.

```text
{ong_name}
• Season: {ong_season}
• Episode: {ong_episode}
• Audio: {ong_audio}
• Quality: {ong_quality}
{ong_divider}
◉ Presented By: {ong_branding}
```

Send a photo post and a standalone button link to `/ongoing` in either order. The template controls spacing, labels and formatting. A missing required value stops the delivery. Remove the format to copy the original caption. Legacy header text is inactive.

### Queues

Finish a Copy task and choose whether to reuse its destinations. Starting another command or reopening Copy starts a fresh selection. For Auto, supply the first and last source posts and the original season post. Start runs the access checks before scanning each queued task. Normal media use Telegram references. Media type changes such as image documents used as photo covers can require temporary conversion. Finish or cancel pending tasks before changing workflows.
