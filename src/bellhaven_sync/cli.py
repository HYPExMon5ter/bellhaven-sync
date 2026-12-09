from __future__ import annotations

import argparse
import json
import logging

from .config import load_settings
from .pipeline import run_pipeline
from .store import Store


def main() -> None:
    parser = argparse.ArgumentParser(prog="bellhaven-sync")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="Scrape the website, match against the CRM, and queue proposals for review.")
    serve = sub.add_parser("serve", help="Start the local review app.")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if args.command == "run":
        settings = load_settings()
        store = Store(settings.db_path)
        try:
            print(json.dumps(run_pipeline(settings, store), indent=2))
        finally:
            store.close()
    elif args.command == "serve":
        import uvicorn

        uvicorn.run("bellhaven_sync.web:create_app", factory=True, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
