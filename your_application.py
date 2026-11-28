"""Compatibility package shim for Render's configured gunicorn target."""
import sys
from bot import app
application = app
__path__ = []
# Make the configured dotted module path resolve without changing Render settings.
sys.modules.setdefault(__name__ + ".wsgi", sys.modules[__name__])
