"""
WSGI entry point of the self-service vacation page: `gunicorn server.self_wsgi:app`
(see deploy/centos/officepresence-self.service, port 8181).
"""
from server.self_vacation import create_self_app

app = create_self_app()
