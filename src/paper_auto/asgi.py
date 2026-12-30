#!/usr/bin/env python3
"""Production ASGI entrypoint; configuration comes only from the environment."""
from .api import create_app

app = create_app()
