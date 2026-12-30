"""Run the private gateway using an explicit configuration file."""

import argparse
import os
from pathlib import Path

import uvicorn

from .config import load_settings
from .server import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18197)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    os.umask(0o077)
    uvicorn.run(
        create_app(load_settings(args.config)),
        host=args.host,
        port=args.port,
        access_log=False,
        proxy_headers=False,
    )
