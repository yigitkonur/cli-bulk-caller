import base64
import csv
import json
import time
from pathlib import Path

import httpx
import pytest
from nacl.signing import SigningKey
from typer.testing import CliRunner

from cli_bulk_caller.app import Application, create_app
from cli_bulk_caller.cli import app
from cli_bulk_caller.config import Settings
from cli_bulk_caller.models import CallTranscriptionResult, TranscriptionResult
from cli_bulk_caller.services import CallService, OutputService, TranscriptionService
from cli_bulk_caller.services.call_service import load_numbers_from_file

FROM = "+12025550101"
TO = "+12025550102"
KEY = SigningKey.generate()
ENV = {
    "TELNYX_API_KEY": "dummy",
    "OPENAI_API_KEY": "dummy",
    "TELNYX_CONNECTION_ID": "connection",
    "TELNYX_FROM_NUMBER": FROM,
    "AUDIO_URL": "https://example.invalid/prompt.mp3",
    "TELNYX_PUBLIC_KEY": base64.b64encode(KEY.verify_key.encode()).decode(),
    "WEBHOOK_HOST": "127.0.0.1",
    "WEBHOOK_PORT": "54321",
    "OUTPUT_FILE": "custom.tsv",
    "MAX_WORKERS": "2",
}


@pytest.fixture
def settings(monkeypatch):
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    return Settings()


def signed(data, timestamp=None):
    body = json.dumps(data).encode()
    stamp = str(timestamp or int(time.time()))
    signature = KEY.sign(stamp.encode() + b"|" + body).signature
    return body, {
        "Telnyx-Signature-Ed25519": base64.b64encode(signature).decode(),
        "Telnyx-Timestamp": stamp,
        "Content-Type": "application/json",
    }


def event(kind, **fields):
    return {
        "data": {
            "event_type": "call." + kind,
            "id": kind,
            "payload": {
                "call_control_id": "control",
                "call_leg_id": "leg",
                "connection_id": "connection",
                "from": FROM,
                "to": TO,
                **fields,
            },
        }
    }


def rows(path="custom.tsv"):
    with open(path, newline="") as file:
        return list(csv.reader(file, delimiter="\t"))


def test_unique_valid_numbers_only():
    path = Path("batch")
    path.write_text(f" {TO} \n\n{TO}\n")
    assert load_numbers_from_file(str(path)) == [TO]
    path.write_text(f"{TO}\n+01ABC\n")
    with pytest.raises(ValueError, match="line 2"):
        load_numbers_from_file(str(path))


def test_restart_and_columns():
    for name in ("first", "second"):
        service = OutputService("custom.tsv")
        service.write_transcription_result(TranscriptionResult.success(name, "a\nb"))
        service.finalize()
    assert [row[0] for row in rows()] == ["Filename", "first", "second"]
    with pytest.raises(ValueError):
        OutputService("custom.tsv").write_call_result(CallTranscriptionResult(FROM, TO, "x", 0))
    assert len(rows()) == 3


def test_sdk_dial(settings, provider):
    _, calls = provider
    service = CallService(settings)
    result = service.initiate_calls_batch([TO, TO])
    service.adapter.close()
    assert len(result) == len(calls) == 1
    assert result[0].call_control_id == "control"
    assert json.loads(calls[0][1])["command_id"]


def test_unsigned_rejected(settings):
    server = create_app(settings)
    response = server.test_client().post("/webhook", json=event("initiated"))
    server.extensions["cli_bulk_caller"].cleanup()
    assert response.status_code == 401


def test_env_defaults(settings, monkeypatch):
    seen = []

    def intercept(self):
        seen.append(
            (self.settings.webhook_port, self.settings.output_file, self.settings.max_workers)
        )

    monkeypatch.setattr(Application, "run_server", intercept)
    result = CliRunner().invoke(app, ["server"])
    assert result.exit_code == 0, result.output
    assert seen == [(settings.webhook_port, settings.output_file, 2)]


def test_no_backoff_on_auth_error(settings, monkeypatch, provider):
    base, requests = provider
    monkeypatch.setenv("OPENAI_BASE_URL", base + "/denied")
    audio = Path("file.wav")
    audio.write_bytes(b"audio")
    monkeypatch.setattr(time, "sleep", lambda _: pytest.fail("Unnecessary retry"))
    with TranscriptionService(settings) as service:
        result = service.transcribe_file(audio)
    assert len(requests) == 1
    assert "401" in result.error_message and "sensitive" not in result.error_message


def test_dry_run_without_credentials():
    Path("numbers").write_text(f"{TO}\n{TO}")
    result = CliRunner().invoke(app, ["call", "numbers", "--dry-run"])
    assert result.exit_code == 0 and "1 unique" in result.output
    assert not Path("results.tsv").exists()


def test_live_pipeline(settings, provider):
    base, requests = provider
    settings.webhook_port = 0
    application = Application(settings)
    with (
        application.listening() as server,
        httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}") as client,
    ):
        assert client.get("/health").json()["active_calls"] == 0
        assert len(application.start_calls([TO])) == 1
        assert client.get("/health").json()["active_calls"] == 1

        def post(data):
            body, headers = signed(data)
            return client.post("/webhook", content=body, headers=headers)

        answer = event("answered")
        assert post(answer).is_success
        assert post(answer).json()["status"] == "duplicate"
        recording = event(
            "recording.saved",
            recording_id="rec",
            recording_urls={"wav": base + "/demo.wav"},
            duration_seconds=3.5,
        )
        del recording["data"]["payload"]["call_control_id"]
        assert post(recording).is_success
        recording["data"]["id"] = "another"
        assert post(recording).json()["status"] == "duplicate"
    application.cleanup()
    paths = [p for p, _ in requests]
    assert [p for p in paths if p.startswith("calls")] == [
        "calls",
        "calls/control/actions/playback_start",
        "calls/control/actions/record_start",
    ]
    assert paths.count("demo.wav") == paths.count("audio/transcriptions") == 1
    assert rows() == [CallTranscriptionResult.header(), [FROM, TO, "hello\tthere\nworld", "3.50"]]


def test_signed_standalone_replay_and_bad_bodies(settings, provider):
    base, requests = provider
    data = event(
        "recording.saved",
        recording_id="standalone",
        public_recording_urls={"wav": base + "/demo.wav"},
    )["data"]["payload"]
    for expected in ("queued", "duplicate"):
        server = create_app(settings)
        client = server.test_client()
        path = "/webhook/call-recording-saved"
        raw, headers = signed(data)
        stale, old_headers = signed(data, 1)
        assert client.post(path, data=stale, headers=old_headers).status_code == 401
        assert client.post(path, data=raw + b" ", headers=headers).status_code == 401
        assert client.post(path, data=raw, headers=headers).json["status"] == expected
        server.extensions["cli_bulk_caller"].cleanup()
    assert len(rows()) == 2
    assert len(requests) == 2


def test_work_is_queued_before_ack_and_shutdown_drains(settings, monkeypatch):
    from threading import Event

    server = create_app(settings)
    application = server.extensions["cli_bulk_caller"]
    entered = Event()
    release = Event()

    def transcribe(_url, filename):
        entered.set()
        assert release.wait(5)
        return TranscriptionResult.success(filename, "done")

    monkeypatch.setattr(application.transcription_service, "transcribe_url", transcribe)
    client = server.test_client()
    data = event("recording.saved", recording_urls={"mp3": "https://example.invalid/a"})
    raw, headers = signed(data)
    try:
        assert client.post("/webhook/", data=raw, headers=headers).json["status"] == "queued"
        assert entered.wait(2) and not Path("custom.tsv").exists()
        assert client.post("/webhook", data=raw, headers=headers).json["status"] == "duplicate"
    finally:
        release.set()
        application.cleanup()
    assert rows()[1][2] == "done"


def test_transient_retry_rewinds_audio(settings, provider, monkeypatch):
    base, requests = provider
    monkeypatch.setenv("OPENAI_BASE_URL", base + "/retry")
    settings.retry_delay = 0
    with TranscriptionService(settings) as service:
        result = service.transcribe_url(base + "/demo.wav", language="en")
    assert result.is_success
    assert [p for p, _ in requests] == [
        "demo.wav",
        "retry/audio/transcriptions",
        "retry/audio/transcriptions",
    ]
    for _, body in requests[1:]:
        assert b"synthetic audio" in body and b"gpt-transcribe" in body
        assert b"languages" in body and b'name="language"' not in body


def test_limit_before_upload_and_mixed_directory(settings, provider):
    base, requests = provider
    folder = Path("samples")
    folder.mkdir()
    with (folder / "too-big.mp3").open("wb") as f:
        f.truncate(25_000_001)
    (folder / "small.wav").write_bytes(b"synthetic")
    result = CliRunner().invoke(app, ["transcribe", str(folder), "-l", "en"])
    assert result.exit_code == 1 and "25 MB" in result.output
    assert len(requests) == 1
    assert rows()[1][0] == "samples/small.wav" and rows()[1][-1] == "en"
    assert settings.output_file.exists()


def test_dial_error_not_retried_and_failure_written(settings, provider, monkeypatch):
    base, requests = provider
    monkeypatch.setenv("TELNYX_BASE_URL", base + "/fail")
    Path("numbers").write_text(TO)
    result = CliRunner().invoke(app, ["call", "numbers", "--no-server"])
    assert result.exit_code == 1 and "sensitive" not in result.output
    assert len(requests) == 1 and rows() == [CallTranscriptionResult.header()]
    assert rows(f"{settings.output_file}.failures.tsv")[1] == [
        FROM,
        TO,
        "dial",
        "Dial failed (HTTP 503)",
    ]


def test_invalid_configuration_and_flag_priority(monkeypatch):
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    runner = CliRunner()
    monkeypatch.setenv("WEBHOOK_PORT", "invalid")
    result = runner.invoke(app, ["validate"])
    assert result.exit_code == 1 and "WEBHOOK_PORT" in result.output
    monkeypatch.setenv("WEBHOOK_PORT", "5000")
    monkeypatch.setenv("TELNYX_PUBLIC_KEY", "")
    result = runner.invoke(app, ["server"])
    assert result.exit_code == 1 and "TELNYX_PUBLIC_KEY" in result.output
    result = runner.invoke(app, ["server", "--allow-unsigned", "-h", "0.0.0.0"])
    assert result.exit_code == 1 and "loopback" in result.output
    monkeypatch.setattr(Application, "run_server", lambda _self: None)
    result = runner.invoke(app, ["server", "--allow-unsigned", "-p", "5050", "-o", "override.tsv"])
    assert result.exit_code == 0 and "5050" in result.output and Path("override.tsv").exists()


def test_validate_before_dial(settings, provider):
    _, requests = provider
    Path("numbers").write_text(f"{TO}\n+notvalid")
    result = CliRunner().invoke(app, ["call", "numbers", "--no-server"])
    assert result.exit_code == 1 and "line 2" in result.output
    assert not settings.output_file.exists() and not requests
    Path("numbers").write_text(TO)
    settings.output_file.write_text("other data")
    result = CliRunner().invoke(app, ["call", "numbers", "--no-server"])
    assert result.exit_code == 1 and "header" in result.output
    assert settings.output_file.read_text() == "other data" and not requests


def test_listener_serves_early_event_before_dial_response(settings, provider, monkeypatch):
    from cli_bulk_caller.services.telnyx_adapter import TelnyxAdapter

    _, requests = provider
    original = Application.listening

    def ephemeral(self):
        self.settings.webhook_port = 0
        return original(self)

    monkeypatch.setattr(Application, "listening", ephemeral)
    original_start = Application.start_calls
    observations = []

    def start(self, numbers):
        # Make a request from the dial path, before the synthetic dial response.
        def early(_adapter, number):
            assert number == TO
            body, headers = signed(event("answered"))
            response = httpx.post(
                f"http://127.0.0.1:{self.settings.webhook_port}/webhook",
                content=body,
                headers=headers,
            )
            observations.append(response.json()["status"])
            return "control", "leg"

        monkeypatch.setattr(TelnyxAdapter, "dial", early)
        return original_start(self, numbers)

    monkeypatch.setattr(Application, "start_calls", start)
    monkeypatch.setattr(Application, "wait", lambda _self: None)
    Path("numbers").write_text(TO)
    result = CliRunner().invoke(app, ["call", "numbers"])
    assert result.exit_code == 0, result.output
    assert observations == ["queued"] and len(requests) == 2
    assert settings.output_file.exists()


def test_hangup_failure_and_late_answer_do_not_replay(settings, provider):
    _, requests = provider
    server = create_app(settings)
    client = server.test_client()
    for data in (event("hangup", hangup_cause="no_answer"), event("answered")):
        raw, headers = signed(data)
        assert client.post("/webhook", data=raw, headers=headers).status_code == 200
    application = server.extensions["cli_bulk_caller"]
    application.cleanup()
    assert not requests and application.handler.failures == 1
    assert not application.call_service.get_all_active_calls()
    assert rows("custom.tsv.failures.tsv")[1] == [FROM, TO, "call.hangup", "no_answer"]


def test_signed_malformed_and_foreign_events(settings, provider):
    _, requests = provider
    server = create_app(settings)
    client = server.test_client()
    for data, status in [
        (event("recording.saved", recording_urls={"mp3": "file:///invalid"}), 400),
        (event("answered", to=None), 400),
        (event("answered", connection_id="elsewhere"), 200),
        (event("answered", direction="incoming"), 200),
        (event("hangup", duration_seconds="nan"), 400),
    ]:
        raw, headers = signed(data)
        response = client.post("/webhook", data=raw, headers=headers)
        assert response.status_code == status
        if status == 200:
            assert response.json["status"] == "ignored"
    server.extensions["cli_bulk_caller"].cleanup()
    assert not requests


@pytest.mark.parametrize("fmt", ["json", "jsonl", "csv", "tsv"])
def test_multiline_output_survives_reopen(fmt):
    path = Path(f"output.{fmt}")
    for _ in range(2):
        service = OutputService(path, format=fmt)
        service.write_transcription_result(TranscriptionResult.success("ü", "hello\nthere"))
        service.finalize()
        service.finalize()
    assert service.get_stats()["rows"] == 2


def test_full_queue_rejects_only_new_work_and_does_not_claim_it(settings, monkeypatch):
    from threading import Event

    settings.max_workers = 1
    server = create_app(settings)
    application = server.extensions["cli_bulk_caller"]
    entered = Event()
    release = Event()

    def transcribe(_url, filename):
        entered.set()
        assert release.wait(10)
        return TranscriptionResult.success(filename, "done")

    monkeypatch.setattr(application.transcription_service, "transcribe_url", transcribe)
    client = server.test_client()

    def send(index):
        data = event(
            "recording.saved",
            recording_id=f"r{index}",
            recording_urls={"mp3": "https://example.invalid/a"},
        )
        data["data"]["id"] = f"evt{index}"
        raw, headers = signed(data)
        return client.post("/webhook", data=raw, headers=headers)

    try:
        assert send(0).json["status"] == "queued"
        assert entered.wait(2)
        for index in range(1, 8):
            assert send(index).json["status"] == "queued"
        assert send(8).status_code == 503
        assert send(0).json["status"] == "duplicate"
    finally:
        release.set()
        application.cleanup()
    assert len(rows()) == 9


def test_output_error_stops_new_work_and_records_failure(settings, provider, monkeypatch):
    base, _ = provider
    server = create_app(settings)
    application = server.extensions["cli_bulk_caller"]

    def denied(_result):
        raise OSError("sensitive")

    monkeypatch.setattr(application.output_service, "write_call_result", denied)
    data = event("recording.saved", recording_urls={"wav": base + "/demo.wav"})
    raw, headers = signed(data)
    client = server.test_client()
    assert client.post("/webhook", data=raw, headers=headers).json["status"] == "queued"
    application.cleanup()
    assert application.handler.queue.storage_error
    assert client.get("/health").status_code == 503
    assert rows("custom.tsv.failures.tsv")[1][-1] == "OSError"
    assert client.post("/webhook", data=raw, headers=headers).status_code == 503


def test_streamed_size_limit_before_upload(settings, provider, monkeypatch):
    base, requests = provider
    monkeypatch.setattr("cli_bulk_caller.services.transcription_service.MAX_AUDIO_BYTES", 5)
    with TranscriptionService(settings) as service:
        result = service.transcribe_url(base + "/demo.wav")
    assert not result.is_success and "25 MB" in result.error_message
    assert [path for path, _ in requests] == ["demo.wav"]


def test_unknown_leg_retries_on_one_control_queue(settings, provider):
    base, requests = provider
    server = create_app(settings)
    app_owner = server.extensions["cli_bulk_caller"]
    client = server.test_client()
    data = event(
        "recording.saved", recording_id="retry", recording_urls={"wav": base + "/demo.wav"}
    )
    del data["data"]["payload"]["call_control_id"]
    raw, headers = signed(data)
    try:
        early = client.post("/webhook", data=raw, headers=headers)
        app_owner.start_calls([TO])
        assert list(app_owner.call_service.active_calls) == ["control"]
        assert early.status_code == 503 and early.headers["Retry-After"] == "1"
        assert [path for path, _ in requests] == ["calls"]
        assert client.post("/webhook", data=raw, headers=headers).json["status"] == "queued"
        assert client.post("/webhook", data=raw, headers=headers).json["status"] == "duplicate"
    finally:
        app_owner.cleanup()
    restarted = create_app(settings)
    try:
        replay = restarted.test_client().post("/webhook", data=raw, headers=headers)
        assert replay.json["status"] == "duplicate"
    finally:
        restarted.extensions["cli_bulk_caller"].cleanup()
    assert [path for path, _ in requests] == ["calls", "demo.wav", "audio/transcriptions"]
    assert len(rows()) == 2


def test_hangup_after_recording_failure_keeps_duration(settings, monkeypatch):
    from threading import Event

    from cli_bulk_caller.models import CallStatus

    server = create_app(settings)
    app_owner = server.extensions["cli_bulk_caller"]
    client = server.test_client()
    adapter = app_owner.call_service.adapter
    release = Event()

    def fail_recording(_control):
        assert release.wait(5)
        raise RuntimeError("recording unavailable")

    monkeypatch.setattr(adapter, "playback", lambda _control: None)
    monkeypatch.setattr(adapter, "record", fail_recording)
    try:
        for data in (event("answered"), event("hangup", duration_seconds=13.5)):
            raw, headers = signed(data)
            assert client.post("/webhook", data=raw, headers=headers).json["status"] == "queued"
    finally:
        release.set()
        app_owner.cleanup()
    call = app_owner.call_service.by_leg("leg")
    assert call.status == CallStatus.FAILED
    assert call.duration_seconds == 13.5


def test_invalid_receipt_directory_is_configuration_error(settings):
    from cli_bulk_caller.exceptions import ConfigurationError

    Path("regular-file").touch()
    settings.output_file = Path("regular-file/results.tsv")
    application = Application(settings)
    try:
        with pytest.raises(ConfigurationError, match="receipt database"):
            application.flask_app()
    finally:
        application.cleanup()


def test_append_after_unterminated_utf8_row():
    service = OutputService("custom.tsv")
    service.write_transcription_result(TranscriptionResult.success("first", "first", language="ü"))
    path = service.output_path
    path.write_bytes(path.read_bytes().rstrip(b"\r\n"))
    service.write_transcription_result(TranscriptionResult.success("second", "next"))
    assert rows()[1:] == [["first", "first", "", "ü"], ["second", "next", "", ""]]


def test_append_after_unterminated_json_line():
    service = OutputService("output.jsonl", format="jsonl")
    service.output_path.write_text('{"row":["first"]}')
    service.write_transcription_result(TranscriptionResult.success("second", "next"))
    assert [
        json.loads(line)["row"][0] for line in service.output_path.read_text().splitlines()
    ] == ["first", "second"]
