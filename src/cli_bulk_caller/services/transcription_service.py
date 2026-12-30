"""Bounded audio ingestion and a single retry policy for local and remote inputs."""

from __future__ import annotations

import io
import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import TypeVar
from urllib.parse import urlsplit

import httpx
import openai
from openai import OpenAI, omit

from cli_bulk_caller.config import Settings
from cli_bulk_caller.exceptions import TranscriptionError
from cli_bulk_caller.models import TranscriptionResult

logger = logging.getLogger(__name__)
SUPPORTED_AUDIO_FORMATS = frozenset(
    {".mp3", ".mp4", ".mpeg", ".mpga", ".m4a", ".wav", ".webm", ".ogg", ".flac"}
)
MAX_AUDIO_BYTES = 25_000_000
T = TypeVar("T")


def is_audio_file(filepath: str | Path) -> bool:
    return Path(filepath).suffix.lower() in SUPPORTED_AUDIO_FORMATS


def check_size(size: int) -> None:
    if size > MAX_AUDIO_BYTES:
        raise TranscriptionError("Audio exceeds the 25 MB limit")
    if size <= 0:
        raise TranscriptionError("Empty audio file")


class TranscriptionService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.client = OpenAI(api_key=settings.openai_api_key, max_retries=0, timeout=120.0)
        self._http_client = httpx.Client(timeout=30.0, follow_redirects=False)

    def _retry(self, operation: Callable[[], T], stage: str) -> T:
        for attempt in range(1, self.settings.max_retries + 1):
            try:
                return operation()
            except (openai.APIStatusError, httpx.HTTPStatusError) as exc:
                status = exc.response.status_code
                message = f"{stage} failed (HTTP {status})"
                if status not in (408, 409, 429) and status < 500:
                    raise TranscriptionError(message) from None
            except (openai.APIConnectionError, httpx.TransportError):
                message = f"{stage} failed (connection error)"
            except (openai.OpenAIError, httpx.HTTPError):
                raise TranscriptionError(f"{stage} failed (invalid response)") from None
            if attempt == self.settings.max_retries:
                raise TranscriptionError(f"{message} after {attempt} attempts")
            delay = min(30.0, self.settings.retry_delay * 2 ** (attempt - 1))
            logger.warning("%s, retrying in %.1fs", message, delay)
            time.sleep(delay)
        raise TranscriptionError("MAX_RETRIES must be positive")

    def _transcribe(
        self, audio: io.BufferedReader | io.BytesIO, filename: str, language: str | None
    ) -> TranscriptionResult:
        model = self.settings.transcription_model

        def upload() -> str:
            audio.seek(0)
            response = self.client.audio.transcriptions.create(
                model=model,
                file=(Path(filename).name, audio),
                languages=[language] if language and model == "gpt-transcribe" else omit,
                language=language if language and model != "gpt-transcribe" else omit,
            )
            if not isinstance(response.text, str):
                raise TranscriptionError("Transcription response missing text")
            return response.text

        return TranscriptionResult.success(
            filename, self._retry(upload, "Transcription"), language=language
        )

    def transcribe_file(
        self, filepath: str | Path, language: str | None = None
    ) -> TranscriptionResult:
        path = Path(filepath)
        try:
            if not path.is_file():
                raise TranscriptionError("File not found")
            if not is_audio_file(path):
                raise TranscriptionError("Unsupported audio format")
            check_size(path.stat().st_size)
            with path.open("rb") as audio:
                return self._transcribe(audio, str(path), language)
        except TranscriptionError as exc:
            return TranscriptionResult.failure(str(path), str(exc))
        except OSError:
            return TranscriptionResult.failure(str(path), "Cannot read audio file")

    def _download(self, url: str) -> io.BytesIO:
        with self._http_client.stream(
            "GET", url, headers={"Accept-Encoding": "identity"}
        ) as response:
            response.raise_for_status()
            length = response.headers.get("content-length")
            if length and length.isdecimal():
                check_size(int(length))
            audio = io.BytesIO()
            for chunk in response.iter_bytes(65536):
                check_size(audio.tell() + len(chunk))
                audio.write(chunk)
            check_size(audio.tell())
            return audio

    def transcribe_url(
        self, url: str, filename: str | None = None, language: str | None = None
    ) -> TranscriptionResult:
        filename = filename or Path(urlsplit(url).path).name or "recording.mp3"
        try:
            with self._retry(lambda: self._download(url), "Recording download") as audio:
                return self._transcribe(audio, filename, language)
        except TranscriptionError as exc:
            return TranscriptionResult.failure(filename, str(exc))
        except httpx.InvalidURL:
            return TranscriptionResult.failure(filename, "Invalid recording URL")

    def transcribe_directory(
        self,
        directory: str | Path,
        language: str | None = None,
        on_complete: Callable[[TranscriptionResult], None] | None = None,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> list[TranscriptionResult]:
        folder = Path(directory)
        if not folder.is_dir():
            raise TranscriptionError(f"Not a directory: {folder}")
        results = []
        with ThreadPoolExecutor(max_workers=self.settings.max_workers) as pool:
            futures = [
                pool.submit(self.transcribe_file, p, language)
                for p in folder.iterdir()
                if p.is_file() and is_audio_file(p)
            ]
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                if on_complete:
                    on_complete(result)
                if on_progress:
                    on_progress(len(results), len(futures))
        return results

    def close(self) -> None:
        self._http_client.close()
        self.client.close()

    def __enter__(self) -> TranscriptionService:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()
