"""Load Telethon only when an MTProto operation is required."""

import asyncio
import math

from telethon import TelegramClient, errors
from core import telegram_limits


class CoordinatedClient(TelegramClient):
    """Keep the original Telethon request, including random_id, across waits."""

    async def _call(self, sender, request, ordered=False, flood_sleep_threshold=None):
        while True:
            await telegram_limits.gate.wait_async("mtproto")
            try:
                return await super()._call(sender, request, ordered=ordered, flood_sleep_threshold=0)
            except (
                errors.FloodWaitError,
                errors.FloodPremiumWaitError,
                errors.FloodTestPhoneWaitError,
                errors.SlowModeWaitError,
            ) as exc:
                await asyncio.to_thread(telegram_limits.gate.defer, "mtproto", max(1, math.ceil(exc.seconds)))
