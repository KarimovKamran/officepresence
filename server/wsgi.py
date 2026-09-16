"""
WSGI entry point for gunicorn: `gunicorn server.wsgi:app` (see
deploy/centos/officepresence-web.service). Kept separate from webapp.py so that module
stays a plain, side-effect-free factory that's easy to import for testing.
"""
from server.webapp import create_app

app = create_app()
