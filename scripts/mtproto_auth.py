"""Generate a Telethon StringSession for Render deployment.

Run this locally, not in Telegram chat or on a shared machine:
    API_ID=... API_HASH=... python -m scripts.mtproto_auth

Use --existing to check an existing MT_SESSION without requesting a code.
The printed MT_SESSION is a login credential. Keep it private.
"""
import argparse
import asyncio
import getpass
import os
import sys

from telethon import TelegramClient
from telethon.sessions import StringSession


async def main(existing=False):
    api_id_raw = os.environ.get("API_ID", "").strip()
    api_hash = os.environ.get("API_HASH", "").strip()
    api_id_raw = api_id_raw or input("API ID from my.telegram.org/apps: ").strip()
    api_hash = api_hash or getpass.getpass("API hash: ").strip()
    if not api_hash:
        raise SystemExit("API hash required.")
    try:
        api_id = int(api_id_raw)
    except ValueError:
        print("API_ID must be numeric.", file=sys.stderr)
        raise SystemExit(2)

    session = ""
    if existing:
        session = os.getenv("MT_SESSION", "").strip() or getpass.getpass("Existing MT_SESSION: ").strip()
        if not session:
            raise SystemExit("MT_SESSION required.")
    try:
        client = TelegramClient(StringSession(session), api_id, api_hash)
    except Exception:
        raise SystemExit("Invalid Telethon session or application credentials.") from None
    try:
        await client.connect()
        if existing:
            if not await client.is_user_authorized() or not await client.get_me():
                raise SystemExit("Session is not authorized. Use a valid session or run a new login.")
            print("Existing MT_SESSION verified.")
            return
        if not await client.is_user_authorized():
            phone = input("Phone number (international format): ").strip()
            await client.send_code_request(phone)
            code = getpass.getpass("Telegram login code: ").strip()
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
    parser = argparse.ArgumentParser(description="Create or verify a Telethon session locally.")
    parser.add_argument("--existing", action="store_true", help="Check MT_SESSION without starting a phone login")
    asyncio.run(main(existing=parser.parse_args().existing))
