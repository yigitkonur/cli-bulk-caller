"""Configuration shared by the CLI, services and Flask factory."""

from __future__ import annotations

import base64
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from dotenv import load_dotenv


def is_number(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"\+[1-9][0-9]{1,14}", value) is not None


def web_url(value: object, *, https: bool = False) -> bool:
    if not isinstance(value, str) or any(ch.isspace() for ch in value):
        return False
    try:
        parsed = urlsplit(value)
        return (
            bool(parsed.hostname)
            and parsed.username is None
            and parsed.port != 0
            and (parsed.scheme == "https" or (not https and parsed.scheme == "http"))
        )
    except ValueError:
        return False


def _integer(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None


def _delay() -> float:
    try:
        return float(os.getenv("RETRY_DELAY", "2"))
    except ValueError:
        raise ValueError("RETRY_DELAY must be a number") from None


@dataclass
class Settings:
    telnyx_api_key: str = field(default_factory=lambda: os.getenv("TELNYX_API_KEY", ""), repr=False)
    telnyx_connection_id: str = field(default_factory=lambda: os.getenv("TELNYX_CONNECTION_ID", ""))
    telnyx_from_number: str = field(default_factory=lambda: os.getenv("TELNYX_FROM_NUMBER", ""))
    openai_api_key: str = field(default_factory=lambda: os.getenv("OPENAI_API_KEY", ""), repr=False)
    audio_url: str = field(default_factory=lambda: os.getenv("AUDIO_URL", ""), repr=False)
    webhook_port: int = field(default_factory=lambda: _integer("WEBHOOK_PORT", 5000))
    webhook_host: str = field(default_factory=lambda: os.getenv("WEBHOOK_HOST", "0.0.0.0"))
    output_file: Path = field(default_factory=lambda: Path(os.getenv("OUTPUT_FILE", "results.tsv")))
    numbers_file: Path | None = None
    max_workers: int = field(default_factory=lambda: _integer("MAX_WORKERS", 5))
    recording_format: str = field(default_factory=lambda: os.getenv("RECORDING_FORMAT", "mp3"))
    recording_channels: str = field(
        default_factory=lambda: os.getenv("RECORDING_CHANNELS", "single")
    )
    max_retries: int = field(default_factory=lambda: _integer("MAX_RETRIES", 10))
    retry_delay: float = field(default_factory=_delay)
    telnyx_public_key: str = field(default_factory=lambda: os.getenv("TELNYX_PUBLIC_KEY", ""))
    allow_unsigned: bool = False
    transcription_model: str = field(
        default_factory=lambda: os.getenv("TRANSCRIPTION_MODEL", "gpt-transcribe")
    )

    @classmethod
    def from_env(cls, env_file: Path | None = None, **overrides: Any) -> Settings:
        load_dotenv(env_file or Path.cwd() / ".env")
        return cls(**overrides)

    def validate(self, *, server: bool = False) -> list[str]:
        errors = self.validate_for_transcription_only()
        if not self.telnyx_api_key.strip():
            errors.append("TELNYX_API_KEY is required")
        if not self.telnyx_connection_id.strip():
            errors.append("TELNYX_CONNECTION_ID is required")
        if not is_number(self.telnyx_from_number):
            errors.append("TELNYX_FROM_NUMBER must be an E.164 number")
        if not web_url(self.audio_url):
            errors.append("AUDIO_URL must be an HTTP(S) URL")
        if self.recording_format not in ("mp3", "wav"):
            errors.append("RECORDING_FORMAT must be mp3 or wav")
        if self.recording_channels not in ("single", "dual"):
            errors.append("RECORDING_CHANNELS must be single or dual")
        if server:
            if not 1 <= self.webhook_port <= 65535:
                errors.append("WEBHOOK_PORT must be between 1 and 65535")
            if not self.webhook_host.strip():
                errors.append("WEBHOOK_HOST is required")
            if self.allow_unsigned:
                if self.webhook_host not in ("127.0.0.1", "::1"):
                    errors.append("--allow-unsigned requires a loopback WEBHOOK_HOST")
            else:
                try:
                    valid = len(base64.b64decode(self.telnyx_public_key, validate=True)) == 32
                except ValueError:
                    valid = False
                if not valid:
                    errors.append("TELNYX_PUBLIC_KEY must be a base64 Ed25519 public key")
        return errors

    def validate_for_transcription_only(self) -> list[str]:
        errors = []
        if not self.openai_api_key.strip():
            errors.append("OPENAI_API_KEY is required")
        if not self.transcription_model.strip():
            errors.append("TRANSCRIPTION_MODEL is required")
        if not 1 <= self.max_workers <= 32:
            errors.append("MAX_WORKERS must be between 1 and 32")
        if not 1 <= self.max_retries <= 10:
            errors.append("MAX_RETRIES must be between 1 and 10")
        if not math.isfinite(self.retry_delay) or self.retry_delay < 0:
            errors.append("RETRY_DELAY must be finite and nonnegative")
        return errors

    @property
    def is_valid(self) -> bool:
        return not self.validate()

    @property
    def is_valid_for_transcription(self) -> bool:
        return not self.validate_for_transcription_only()


def get_settings() -> Settings:
    return Settings.from_env()
