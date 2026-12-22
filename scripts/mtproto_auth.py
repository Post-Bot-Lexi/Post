"""Generate a Telethon StringSession for Render deployment.

Run this locally, not in Telegram chat or on a shared machine:
    API_ID=... API_HASH=... python -m scripts.mtproto_auth

The printed SESSION_STRING is a login credential. Keep it private.
"""
import asyncio
import getpass
import os
import sys

from telethon import TelegramClient
from telethon.sessions import StringSession


async def main():
    api_id_raw = os.environ.get("API_ID", "").strip()
    api_hash = os.environ.get("API_HASH", "").strip()
    if not api_id_raw or not api_hash:
        print("Set API_ID and API_HASH environment variables first.", file=sys.stderr)
        raise SystemExit(2)
    try:
        api_id = int(api_id_raw)
    except ValueError:
        print("API_ID must be numeric.", file=sys.stderr)
        raise SystemExit(2)

    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            phone = input("Phone number (international format): ").strip()
            await client.send_code_request(phone)
            code = input("Telegram login code: ").strip()
            try:
                await client.sign_in(phone=phone, code=code)
            except Exception as exc:
                # Telethon raises SessionPasswordNeededError for 2FA.
                from telethon.errors import SessionPasswordNeededError
                if isinstance(exc, SessionPasswordNeededError):
                    password = getpass.getpass("Telegram 2-step verification password: ")
                    await client.sign_in(password=password)
                else:
                    raise
        session_string = client.session.save()
        print("\nLogin verified. Add this value to Render as MT_SESSION:")
        print(session_string)
        print("\nDo not share it or commit it. It can access your Telegram account.")
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
