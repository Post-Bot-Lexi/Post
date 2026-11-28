"""Render/Gunicorn WSGI entrypoint for the Font-Post bot."""
from bot import app

# Render's existing start command expects the conventional WSGI name.
application = app

__all__ = ["app", "application"]
