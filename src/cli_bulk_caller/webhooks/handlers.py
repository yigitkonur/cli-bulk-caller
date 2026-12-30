"""Verify raw webhook bodies, validate event scope and admit bounded background work."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
from collections.abc import Callable
from hashlib import sha256
from urllib.parse import urlsplit

from flask import Blueprint, request

from cli_bulk_caller.config import is_number, web_url
from cli_bulk_caller.exceptions import WebhookError
from cli_bulk_caller.models import Call, CallTranscriptionResult
from cli_bulk_caller.services import CallService, OutputService, TranscriptionService
from cli_bulk_caller.webhooks.queue import EventQueue

logger = logging.getLogger(__name__)
EVENTS = {"call.initiated", "call.answered", "call.hangup", "call.recording.saved"}


class UnknownCallLeg(WebhookError):
    """The dial response or a control-bearing event has not registered this leg yet."""


def field(payload: dict, key: str) -> str:
    value = payload.get(key)
    if value is None:
        return ""
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        raise WebhookError(f"Invalid {key}")
    return value


def recording_source(payload: dict, preferred: str, local: bool) -> tuple[str, str]:
    for key in ("recording_urls", "public_recording_urls"):
        urls = payload.get(key)
        if not isinstance(urls, dict):
            continue
        for fmt in dict.fromkeys((preferred, "mp3", "wav")):
            url = urls.get(fmt)
            if not isinstance(url, str):
                continue
            if web_url(url, https=True) or (
                local and web_url(url) and urlsplit(url).hostname in ("127.0.0.1", "::1")
            ):
                return url, fmt
    raise WebhookError("Missing or invalid recording URL")


def duration(payload: dict) -> float | None:
    if payload.get("duration_seconds") is None:
        return None
    try:
        seconds = float(payload["duration_seconds"])
    except (ValueError, TypeError, OverflowError):
        raise WebhookError("Invalid duration") from None
    if not math.isfinite(seconds) or seconds < 0:
        raise WebhookError("Invalid duration")
    return seconds


class WebhookHandler:
    def __init__(
        self,
        call_service: CallService,
        transcription_service: TranscriptionService,
        output_service: OutputService,
    ) -> None:
        self.call_service = call_service
        self.transcription_service = transcription_service
        self.output_service = output_service
        self.settings = call_service.settings
        self.queue = EventQueue(output_service.output_path, self.settings.max_workers)
        self._lock = threading.Lock()
        self._failed = 0

    @property
    def failures(self) -> int:
        return self._failed + int(self.queue.storage_error)

    def _run(self, work: Callable[[Call], None], registered: Call, stage: str) -> None:
        # An earlier queued job may have replaced the call with retained metadata.
        call = self.call_service.get_call(registered.call_control_id) or registered
        try:
            work(call)
        except Exception as exc:
            with self._lock:
                self._failed += 1
            # Never print SDK error bodies, phone numbers, tokens or signed URLs.
            reason = str(exc) if isinstance(exc, WebhookError) else type(exc).__name__
            logger.error("%s failed (%s)", stage, reason)
            call.mark_failed(reason)
            self.call_service.retain_metadata(call)
            self.output_service.write_failure(call.from_number, call.to_number, stage, reason)
            if isinstance(exc, (ValueError, OSError)):
                raise

    def _record(self, call: Call, url: str, fmt: str, seconds: float | None) -> None:
        result = self.transcription_service.transcribe_url(url, filename=f"recording.{fmt}")
        if not result.is_success:
            raise WebhookError(result.error_message or "Transcription failed")
        self.output_service.write_call_result(
            CallTranscriptionResult(
                call.from_number,
                call.to_number,
                result.text,
                seconds if seconds is not None else call.duration_seconds or 0,
                call.call_control_id,
            )
        )
        call.mark_transcribed(result.text)
        self.call_service.retain_metadata(call)

    def handle_event(self, payload: dict) -> dict:
        data = payload.get("data")
        if not isinstance(data, dict) or not (kind := field(data, "event_type")):
            raise WebhookError("Missing event type")
        if kind not in EVENTS:
            return {"status": "ignored"}
        body = data.get("payload")
        if not isinstance(body, dict):
            raise WebhookError("Missing payload")
        s = self.settings
        source = field(body, "from")
        connection = field(body, "connection_id")
        if (
            (connection and connection != s.telnyx_connection_id)
            or (source and source != s.telnyx_from_number)
            or body.get("direction") == "incoming"
        ):
            return {"status": "ignored"}
        control = field(body, "call_control_id")
        leg = field(body, "call_leg_id")
        target = field(body, "to")
        event = field(data, "id")
        seconds = duration(body)
        recording = kind == "call.recording.saved"
        if recording:
            url, fmt = recording_source(
                body, s.recording_format, s.webhook_host in ("127.0.0.1", "::1")
            )
        if not control and not (recording and leg):
            raise WebhookError("Missing call identifier")

        known = self.call_service.get_call(control) or self.call_service.by_leg(leg)
        if known:
            if (control and control != known.call_control_id) or (
                target and target != known.to_number
            ):
                raise WebhookError("Conflicting call details")
            control = known.call_control_id
        identity = (field(body, "recording_id") or leg or control) if recording else control
        keys = {sha256(f"{kind}:{identity}".encode()).digest()}
        if event:
            keys.add(sha256(f"event:{event}".encode()).digest())
        cause = field(body, "hangup_cause")

        def make_work() -> Callable[[], None]:
            # Check after receipt lookup so a completed replay stays a duplicate on restart.
            if not control:
                raise UnknownCallLeg("Unknown call leg. Retry after call registration.")
            if not known and (not source or not is_number(target)):
                raise WebhookError("Unknown call without matching from and to")
            registered = self.call_service.register(
                control, known.to_number if known else target, leg
            )

            def process(call: Call) -> None:
                if recording:
                    self._record(call, url, fmt, seconds)
                elif kind == "call.answered":
                    self.call_service.handle_call_answered(control)
                elif kind == "call.hangup":
                    self.call_service.handle_call_hangup(control, seconds)
                    if cause in {
                        "call_rejected",
                        "timeout",
                        "user_busy",
                        "not_found",
                        "no_answer",
                        "originator_cancel",
                    }:
                        raise WebhookError(cause)
                    self.call_service.retain_metadata(call)

            return lambda: self._run(process, registered, kind)

        status = self.queue.submit(control, keys, recording, make_work)
        return {"status": status, "event": kind}

    def close(self) -> None:
        self.queue.close()


def create_webhook_blueprint(handler: WebhookHandler) -> Blueprint:
    bp = Blueprint("webhooks", __name__, url_prefix="/webhook")

    @bp.post("")
    @bp.post("/")
    @bp.post("/call-recording-saved")
    def webhook() -> tuple[dict, int] | tuple[dict, int, dict[str, str]]:
        if not request.is_json:
            return {"error": "Expected JSON"}, 400
        if not handler.settings.allow_unsigned:
            try:
                handler.call_service.adapter.verify(request.get_data(), dict(request.headers))
            except json.JSONDecodeError:
                return {"error": "Invalid JSON"}, 400
            except (ValueError, OverflowError):
                return {"error": "Invalid signature"}, 401
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return {"error": "Invalid JSON"}, 400
        if request.path.endswith("/call-recording-saved") and "data" not in payload:
            payload = {"data": {"event_type": "call.recording.saved", "payload": payload}}
        try:
            result = handler.handle_event(payload)
        except UnknownCallLeg as exc:
            return {"error": str(exc)}, 503, {"Retry-After": "1"}
        except WebhookError as exc:
            return {"error": str(exc)}, 400
        except (OSError, sqlite3.Error):
            return {"error": "Output unavailable"}, 503
        return result, 503 if result["status"] == "busy" else 200

    @bp.get("/health")
    def health() -> tuple[dict, int]:
        if handler.queue.storage_error:
            return {"status": "unavailable"}, 503
        return {"status": "healthy"}, 200

    return bp
