"""Explicit test-only installation defaults for workflows requiring setup."""
from unittest import addModuleCleanup
from unittest.mock import patch


def setUpModule():
    import bot
    from features import anime, anime_autolinks as links, auto_config, change, fake, owner_settings
    for mod, key, value in [
        (change, "_FIXED_DESTINATIONS", (-1001111111112, -1001111111113)),
        (anime, "_FIXED_DESTINATIONS", (-1001111111114,)),
        (links, "HELPER_BOTS", ("OneFileBot","TwoFileBot","ThreeFileBot","FourFileBot","FiveFileBot")),
        (links, "DEFAULT_LINKS_CHANNEL", -1001111111115),
        (auto_config, "AUDIO", "Hindi #Official"),
        (auto_config, "BRANDING", "@Example"),
        (bot, "_CAPTION_DESTINATION", -1001111111116),
        (fake, "LINK", "https://t.me/Example"),
        (fake, "BUTTONS", [[dict(b,url="https://t.me/Example") for b in row] for row in bot._CAPTION_FAKE_BUTTONS["inline_keyboard"]]),
        (owner_settings, "mt_ready", lambda: True),
        (owner_settings, "connected", lambda: True),
    ]:
        p = patch.object(mod, key, value)
        p.start()
        addModuleCleanup(p.stop)
