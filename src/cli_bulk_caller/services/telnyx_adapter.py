"""Keep Telnyx v2 API calls, response shapes and SDK policy at one boundary."""

from __future__ import annotations

from uuid import NAMESPACE_URL, uuid5

from telnyx import Telnyx

from cli_bulk_caller.config import Settings
from cli_bulk_caller.exceptions import CallError


def command_id(*parts: str) -> str:
    return str(uuid5(NAMESPACE_URL, "cli-bulk-caller/" + "/".join(parts)))


class TelnyxAdapter:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # A timeout can mean an already ringing phone. Never retry a dial.
        self.client = Telnyx(api_key=settings.telnyx_api_key, max_retries=0, timeout=15.0)

    def dial(self, number: str) -> tuple[str, str | None]:
        s = self.settings
        data = self.client.calls.dial(
            connection_id=s.telnyx_connection_id,
            from_=s.telnyx_from_number,
            to=number,
            command_id=command_id("dial", s.telnyx_connection_id, s.telnyx_from_number, number),
        ).data
        if not data or not data.call_control_id:
            raise CallError("Dial response missing call_control_id")
        return data.call_control_id, data.call_leg_id

    def playback(self, control: str) -> None:
        self.client.calls.actions.start_playback(
            control, audio_url=self.settings.audio_url, command_id=command_id("play", control)
        )

    def record(self, control: str) -> None:
        self.client.calls.actions.start_recording(
            control,
            format="wav" if self.settings.recording_format == "wav" else "mp3",
            channels="dual" if self.settings.recording_channels == "dual" else "single",
            command_id=command_id("record", control),
        )

    def verify(self, body: bytes, headers: dict[str, str]) -> None:
        self.client.webhooks.unwrap(
            body.decode("utf-8"), headers=headers, key=self.settings.telnyx_public_key
        )

    def close(self) -> None:
        self.client.close()
