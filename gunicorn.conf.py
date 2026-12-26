"""Gunicorn settings for webhook_server.py; gunicorn reads this file from its working directory.

Binds to the same FLASK_HOST / FLASK_PORT, with the same loopback default, as
`python webhook_server.py`. Like the receiver, it reads ./.env for local runs;
variables that are already set (for example by systemd) take precedence.
"""

import os

from dotenv import load_dotenv

load_dotenv(os.path.join(os.getcwd(), ".env"), override=False)

bind = f"{os.environ.get('FLASK_HOST') or '127.0.0.1'}:{os.environ.get('FLASK_PORT') or '5000'}"
workers = 2
wsgi_app = "webhook_server:create_app()"
