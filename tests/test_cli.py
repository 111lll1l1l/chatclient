"""Command line defaults."""

from __future__ import annotations

import chatclient.__main__ as cli


def _run(monkeypatch, argv: list[str]) -> dict:
    seen: dict = {}
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, host, port: seen.update(app=app, host=host, port=port))
    monkeypatch.setattr(cli, "create_app", lambda data_dir: object())
    cli.main(argv)
    return seen


def test_the_default_port(monkeypatch) -> None:
    seen = _run(monkeypatch, [])
    assert seen["port"] == 8001
    assert seen["host"] == "127.0.0.1"


def test_the_port_can_be_changed(monkeypatch) -> None:
    seen = _run(monkeypatch, ["--port", "9000", "--host", "0.0.0.0"])
    assert (seen["host"], seen["port"]) == ("0.0.0.0", 9000)
