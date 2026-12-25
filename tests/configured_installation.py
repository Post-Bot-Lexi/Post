"""Explicit test-only installation defaults for workflows requiring setup."""
from unittest import addModuleCleanup
from unittest.mock import patch


def setUpModule():
    import bot
    from features import anime, anime_autolinks as links, auto_config, change, extract, fake, owner_settings
    for mod, key, value in [
        (change, "_FIXED_DESTINATIONS", (-1001111111112, -1001111111113)),
        (anime, "_FIXED_DESTINATIONS", (-1001111111114,)),
        (links, "HELPER_BOTS", ("OneFileBot","TwoFileBot","ThreeFileBot","FourFileBot","FiveFileBot")),
        (links, "DEFAULT_LINKS_CHANNEL", -1001111111115),
        (auto_config, "AUDIO", "Hindi #Official"),
        (auto_config, "BRANDING", "@Example"),
        (bot, "_CAPTION_DESTINATION", -1001111111116),
        (extract, "FIXED_DESTINATION_ID", -1001111111117),
        (fake, "LINK", "https://t.me/Example"),
        (fake, "BUTTONS", [[dict(b,url="https://t.me/Example") for b in row] for row in fake.BUTTONS]),
        (owner_settings, "mt_ready", lambda: True),
    ]:
        p = patch.object(mod, key, value)
        p.start()
        addModuleCleanup(p.stop)
