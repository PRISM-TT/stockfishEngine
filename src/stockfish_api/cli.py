import argparse
import os
import secrets
from pathlib import Path

import uvicorn

from .api import create_app
from .config import Settings


def main():
    parser = argparse.ArgumentParser(prog="stockfish-api")
    parser.add_argument("command", choices=["serve", "token"])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8003)
    args = parser.parse_args()
    settings = Settings.from_env()
    token = os.environ.get("STOCKFISH_OPERATOR_TOKEN")
    if not token:
        path = Path(settings.database).resolve().parent / "operator-token"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            token = path.read_text().strip()
        else:
            token = secrets.token_urlsafe(32)
            with os.fdopen(fd, "w") as out:
                out.write(token + "\n")
    if args.command == "token":
        print(token)
    else:
        uvicorn.run(create_app(settings, token), host=args.host, port=args.port, access_log=False)


if __name__ == "__main__":
    main()
