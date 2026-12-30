"""One owner for the HTTP listener, call registry, workers and provider clients."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread

from flask import Flask
from werkzeug.serving import BaseWSGIServer, make_server

from cli_bulk_caller.config import Settings, get_settings
from cli_bulk_caller.exceptions import ConfigurationError, TelnyxAPIError
from cli_bulk_caller.models import Call, TranscriptionResult
from cli_bulk_caller.services import CallService, OutputService, TranscriptionService
from cli_bulk_caller.webhooks import WebhookHandler, create_webhook_blueprint


class Application:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.output_service = OutputService(self.settings.output_file)
        self.call_service = CallService(self.settings)
        self.transcription_service = TranscriptionService(self.settings)
        self.handler = WebhookHandler(
            self.call_service, self.transcription_service, self.output_service
        )
        self.dial_failures = 0
        self._stopped = Event()

    def start_calls(self, numbers: list[str]) -> list[Call]:
        def failure(number: str, error: Exception) -> None:
            self.dial_failures += 1
            reason = str(error) if isinstance(error, TelnyxAPIError) else type(error).__name__
            self.output_service.write_failure(
                self.settings.telnyx_from_number, number, "dial", reason
            )

        return self.call_service.initiate_calls_batch(numbers, on_call_failed=failure)

    def transcribe_directory(self, directory: str) -> list[TranscriptionResult]:
        def write(result: TranscriptionResult) -> None:
            if result.is_success:
                self.output_service.write_transcription_result(result)

        return self.transcription_service.transcribe_directory(Path(directory), on_complete=write)

    def flask_app(self) -> Flask:
        try:
            self.handler.queue.prepare()
        except (sqlite3.Error, OSError):
            raise ConfigurationError("Webhook receipt database unavailable") from None
        app = Flask(__name__)
        app.config.update(
            SETTINGS=self.settings,
            CALL_SERVICE=self.call_service,
            TRANSCRIPTION_SERVICE=self.transcription_service,
            OUTPUT_SERVICE=self.output_service,
            MAX_CONTENT_LENGTH=1024 * 1024,
        )
        app.extensions["cli_bulk_caller"] = self
        app.register_blueprint(create_webhook_blueprint(self.handler))

        @app.get("/")
        def root() -> dict:
            return {"status": "ok", "service": "cli-bulk-caller"}

        @app.get("/health")
        def health() -> tuple[dict, int]:
            unavailable = self.handler.queue.storage_error
            return {
                "status": "unavailable" if unavailable else "healthy",
                "active_calls": len(self.call_service.get_all_active_calls()),
                "failed_events": self.handler.failures,
            }, (503 if unavailable else 200)

        return app

    @contextmanager
    def listening(self) -> Iterator[BaseWSGIServer]:
        # make_server binds and listens synchronously, including on an ephemeral test port.
        server = make_server(
            self.settings.webhook_host, self.settings.webhook_port, self.flask_app()
        )
        self.settings.webhook_port = server.server_port
        self._stopped.clear()

        def serve() -> None:
            try:
                server.serve_forever(poll_interval=0.1)
            finally:
                self._stopped.set()

        thread = Thread(target=serve, name="webhook-listener")
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def run_server(self) -> None:
        with self.listening():
            self.wait()

    def wait(self) -> None:
        try:
            self._stopped.wait()
        except KeyboardInterrupt:
            return
        raise OSError("Webhook listener stopped unexpectedly")

    def cleanup(self) -> None:
        self.handler.close()
        self.transcription_service.close()
        self.call_service.adapter.close()
        self.output_service.finalize()


def create_app(settings: Settings | None = None) -> Flask:
    settings = settings or get_settings()
    errors = settings.validate(server=True)
    if errors:
        raise ConfigurationError(", ".join(errors))
    return Application(settings).flask_app()
