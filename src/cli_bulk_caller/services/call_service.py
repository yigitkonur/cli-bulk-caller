"""Call registry shared by dial responses and early or standalone webhooks."""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace

import telnyx

from cli_bulk_caller.config import Settings, is_number
from cli_bulk_caller.exceptions import CallError, TelnyxAPIError
from cli_bulk_caller.models import Call, CallStatus
from cli_bulk_caller.services.telnyx_adapter import TelnyxAdapter


def unique_numbers(lines: Iterable[str]) -> list[str]:
    numbers: dict[str, None] = {}
    for index, line in enumerate(lines, 1):
        number = line.strip()
        if not number:
            continue
        if not is_number(number):
            raise ValueError(f"Invalid E.164 number on line {index}")
        numbers[number] = None
    return list(numbers)


def load_numbers_from_file(filepath: str) -> list[str]:
    with open(filepath, encoding="utf-8-sig") as file:
        return unique_numbers(file)


class CallService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.active_calls: dict[str, Call] = {}
        self._legs: dict[str, str] = {}
        self._control_legs: dict[str, str] = {}
        self._recent: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()
        self.adapter = TelnyxAdapter(settings)

    def register(self, control: str, to: str, leg: str | None = None) -> Call:
        with self._lock:
            # A webhook may have arrived before dial() returned.
            call = self.active_calls.setdefault(
                control, Call(control, to, self.settings.telnyx_from_number, CallStatus.INITIATED)
            )
            if leg:
                old = self._control_legs.get(control)
                if old and old != leg:
                    self._legs.pop(old, None)
                self._control_legs[control] = leg
                self._legs[leg] = control
            return call

    def initiate_call(self, to_number: str) -> Call:
        if not is_number(to_number):
            raise CallError("Invalid E.164 number")
        try:
            control, leg = self.adapter.dial(to_number)
        except telnyx.APIStatusError as exc:
            raise TelnyxAPIError(f"Dial failed (HTTP {exc.status_code})", exc.status_code) from None
        except telnyx.TelnyxError:
            raise TelnyxAPIError("Dial failed, delivery unknown") from None
        return self.register(control, to_number, leg)

    def get_call(self, call_control_id: str) -> Call | None:
        with self._lock:
            return self.active_calls.get(call_control_id)

    def by_leg(self, leg: str) -> Call | None:
        with self._lock:
            return self.active_calls.get(self._legs.get(leg, ""))

    def remove_call(self, call_control_id: str) -> Call | None:
        with self._lock:
            return self._forget(call_control_id)

    def _forget(self, control: str) -> Call | None:
        self._recent.pop(control, None)
        if leg := self._control_legs.pop(control, None):
            self._legs.pop(leg, None)
        return self.active_calls.pop(control, None)

    def retain_metadata(self, call: Call) -> None:
        """Allow late recordings and dial responses without keeping transcripts in memory."""
        with self._lock:
            control = call.call_control_id
            self.active_calls[control] = replace(call, recording_url=None, transcription=None)
            self._recent[control] = None
            if len(self._recent) > 1024:
                expired, _ = self._recent.popitem(last=False)
                self._forget(expired)

    def get_all_active_calls(self) -> list[Call]:
        with self._lock:
            return [call for call in self.active_calls.values() if call.is_active]

    def _require_call(self, control: str) -> Call:
        call = self.get_call(control)
        if not call:
            raise CallError("Unknown call")
        return call

    def start_playback(self, call_control_id: str) -> None:
        self._require_call(call_control_id)
        self.adapter.playback(call_control_id)

    def start_recording(self, call_control_id: str) -> None:
        call = self._require_call(call_control_id)
        self.adapter.record(call_control_id)
        with self._lock:
            if call.is_active:
                call.mark_recording()

    def handle_call_answered(self, call_control_id: str) -> None:
        call = self._require_call(call_control_id)
        with self._lock:
            if not call.is_active or call.answered_at:
                return
            call.mark_answered()
        self.start_playback(call_control_id)
        if call.is_active:
            self.start_recording(call_control_id)

    def handle_call_hangup(
        self, call_control_id: str, duration: float | None = None
    ) -> Call | None:
        with self._lock:
            call = self.active_calls.get(call_control_id)
            if call and call.is_active:
                call.mark_completed(duration)
            elif call and call.duration_seconds is None and duration is not None:
                # A recording error can end processing before the phone hangs up.
                call.duration_seconds = duration
            return call

    def set_recording_url(self, call_control_id: str, recording_url: str) -> Call | None:
        with self._lock:
            call = self.active_calls.get(call_control_id)
            if call:
                call.recording_url = recording_url
            return call

    def initiate_calls_batch(
        self,
        numbers: list[str],
        on_call_initiated: Callable[[Call], None] | None = None,
        on_call_failed: Callable[[str, Exception], None] | None = None,
    ) -> list[Call]:
        initiated = []
        targets = unique_numbers(numbers)
        with ThreadPoolExecutor(max_workers=self.settings.max_workers) as pool:
            futures = {pool.submit(self.initiate_call, n): n for n in targets}
            try:
                for future in as_completed(futures):
                    try:
                        call = future.result()
                    except Exception as exc:
                        if on_call_failed:
                            on_call_failed(futures[future], exc)
                        continue
                    initiated.append(call)
                    if on_call_initiated:
                        on_call_initiated(call)
            finally:
                for future in futures:
                    future.cancel()
        return initiated
