"""A fresh working directory and loopback-only providers for every test."""

import ipaddress
import socket
import threading

import pytest
from flask import Flask, request
from werkzeug.serving import make_server


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in ("TELNYX_API_KEY", "TELNYX_PUBLIC_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    blocked = []

    def check(host):
        if host != "localhost" and not ipaddress.ip_address(host).is_loopback:
            blocked.append(host)
            raise AssertionError("Only loopback is allowed")

    resolve = socket.getaddrinfo

    def local_only(host, *args, **kwargs):
        try:
            check(host)
        except ValueError:
            blocked.append(host)
            raise AssertionError("External DNS disabled") from None
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", local_only)

    def guard(method):
        def connect(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                check(address[0])
            return method(sock, address)

        return connect

    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, guard(getattr(socket.socket, name)))
    yield
    assert not blocked


@pytest.fixture
def provider(monkeypatch):
    app = Flask("synthetic")
    requests = []

    @app.route("/<path:path>", methods=["GET", "POST"])
    def reply(path):
        requests.append((path, request.get_data()))
        if path == "denied/audio/transcriptions":
            return {"error": {"message": "sensitive"}}, 401
        if path == "fail/calls":
            return {"error": "sensitive"}, 503
        if path == "retry/audio/transcriptions" and sum(p == path for p, _ in requests) == 1:
            return {"error": {"message": "busy"}}, 429
        if path == "calls":
            return {"data": {"call_control_id": "control", "call_leg_id": "leg"}}
        if path.endswith("audio/transcriptions"):
            return {"text": "hello\tthere\nworld", "languages": [{"code": "en"}]}
        if path == "demo.wav":
            return b"synthetic audio"
        return {"data": {"result": "ok"}}

    server = make_server("127.0.0.1", 0, app)
    base = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("TELNYX_BASE_URL", base)
    monkeypatch.setenv("OPENAI_BASE_URL", base)
    thread = threading.Thread(target=server.serve_forever, args=(0.05,))
    thread.start()
    try:
        yield base, requests
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
