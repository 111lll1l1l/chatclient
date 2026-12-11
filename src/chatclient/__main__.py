"""Command line entry point: ``uv run chatclient``."""

from __future__ import annotations

import argparse
from pathlib import Path

import uvicorn

from .app import create_app, default_data_dir


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="chatclient",
        description="BYOK chat client for OpenAI-compatible providers (local service and web UI).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8001, help="port (default: 8001)")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="folder for config.json and sessions/ (default: ./data or $CHATCLIENT_DATA_DIR)",
    )
    args = parser.parse_args(argv)

    data_dir = args.data_dir.resolve() if args.data_dir else default_data_dir()
    print(f"Data folder: {data_dir}")
    print(f"Open http://{args.host}:{args.port}")
    uvicorn.run(create_app(data_dir=data_dir), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
