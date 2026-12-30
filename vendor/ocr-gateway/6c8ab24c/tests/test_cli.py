import sys

from ocr_gateway import cli


def test_cli_host_defaults_to_loopback(monkeypatch):
    calls = []
    monkeypatch.setattr(sys, "argv", ["ocr-gateway", "--config", "settings.toml"])
    monkeypatch.setattr(cli, "load_settings", lambda path: object())
    monkeypatch.setattr(cli, "create_app", lambda settings: object())
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kwargs: calls.append(kwargs))
    cli.main()
    assert calls[0]["host"] == "127.0.0.1"
    assert calls[0]["port"] == 18197


def test_cli_host_override(monkeypatch):
    calls = []
    monkeypatch.setattr(sys, "argv", [
        "ocr-gateway", "--config", "settings.toml", "--host", "0.0.0.0", "--port", "18198",
    ])
    monkeypatch.setattr(cli, "load_settings", lambda path: object())
    monkeypatch.setattr(cli, "create_app", lambda settings: object())
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kwargs: calls.append(kwargs))
    cli.main()
    assert calls[0]["host"] == "0.0.0.0"
    assert calls[0]["port"] == 18198
