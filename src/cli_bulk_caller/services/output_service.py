"""Append complete records, refusing to mix output schemas or truncate existing results."""

from __future__ import annotations

import csv
import json
import os
import threading
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from cli_bulk_caller.models import CallTranscriptionResult, TranscriptionResult

FILE_HEADER = ["Filename", "Transcription", "Duration (seconds)", "Language"]
FAILURE_HEADER = ["From Number", "To Number", "Stage", "Error"]


def needs_separator(path: Path) -> bool:
    """Inspect the final byte of a nonempty file without moving the text writer."""
    with path.open("rb") as source:
        source.seek(-1, os.SEEK_END)
        return source.read(1) not in (b"\r", b"\n")


class OutputService:
    def __init__(
        self, output_path: str | Path, format: str = "tsv", write_header: bool = True
    ) -> None:
        self.output_path = Path(output_path)
        self.format = format.lower()
        self._lock = threading.Lock()
        self._write_header = write_header
        self.failure_path = Path(f"{self.output_path}.failures.tsv")
        if self.format not in ("tsv", "csv", "json", "jsonl"):
            raise ValueError(f"Unsupported output format: {format}")

    def prepare(self, *, calls: bool) -> None:
        """Check destinations before starting paid work."""
        with self._lock:
            if self.format in ("csv", "tsv"):
                self._append(
                    self.output_path, CallTranscriptionResult.header() if calls else FILE_HEADER
                )
            if calls:
                self._append(self.failure_path, FAILURE_HEADER)

    def _append(self, path: Path, header: list[str], row: list[str] | None = None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        is_failure = path == self.failure_path
        delimiter = "," if self.format == "csv" and not is_failure else "\t"
        with path.open("a+", newline="", encoding="utf-8") as file:
            size = os.fstat(file.fileno()).st_size
            writer = csv.writer(file, delimiter=delimiter)
            if is_failure or self._write_header:
                if not size:
                    writer.writerow(header)
                else:
                    file.seek(0)
                    if next(csv.reader(file, delimiter=delimiter), None) != header:
                        raise ValueError(f"Unexpected output header in {path}")
                    file.seek(0, os.SEEK_END)
            if row is not None:
                if size and needs_separator(path):
                    file.write("\n")
                writer.writerow(row)
            file.flush()
            os.fsync(file.fileno())

    def _write_json(self, row: list[str]) -> None:
        record = {"row": row, "timestamp": datetime.now().isoformat()}
        path = self.output_path
        path.parent.mkdir(parents=True, exist_ok=True)
        if self.format == "jsonl":
            with path.open("a", encoding="utf-8") as file:
                if os.fstat(file.fileno()).st_size and needs_separator(path):
                    file.write("\n")
                file.write(json.dumps(record) + "\n")
                file.flush()
                os.fsync(file.fileno())
            return
        # Preserve the original Python API's JSON array, even between writes.
        data = (
            json.loads(path.read_text(encoding="utf-8"))
            if path.exists() and path.stat().st_size
            else []
        )
        if not isinstance(data, list):
            raise ValueError("Expected JSON array")
        data.append(record)
        with NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as temp:
            try:
                json.dump(data, temp)
                temp.flush()
                os.fsync(temp.fileno())
                temp.close()
                os.replace(temp.name, path)
            finally:
                Path(temp.name).unlink(missing_ok=True)

    def _write(self, header: list[str], row: list[str]) -> None:
        with self._lock:
            if self.format in ("json", "jsonl"):
                self._write_json(row)
            else:
                self._append(self.output_path, header, row)

    def write_call_result(self, result: CallTranscriptionResult) -> None:
        self._write(result.header(), result.to_row())

    def write_transcription_result(self, result: TranscriptionResult) -> None:
        self._write(FILE_HEADER, result.to_row())

    def write_failure(self, source: str, target: str, stage: str, reason: str) -> None:
        with self._lock:
            self._append(self.failure_path, FAILURE_HEADER, [source, target, stage, reason])

    def write_results_batch(
        self, results: list[CallTranscriptionResult | TranscriptionResult]
    ) -> None:
        for result in results:
            if isinstance(result, CallTranscriptionResult):
                self.write_call_result(result)
            else:
                self.write_transcription_result(result)

    def finalize(self) -> None:
        """Compatibility hook. Each write already flushes and closes the file."""

    @property
    def exists(self) -> bool:
        return self.output_path.exists()

    def get_stats(self) -> dict:
        with self._lock:
            if not self.exists:
                return {"exists": False, "rows": 0, "size_bytes": 0}
            with self.output_path.open(encoding="utf-8", newline="") as file:
                if self.format == "json":
                    rows = len(json.load(file))
                elif self.format == "jsonl":
                    rows = sum(1 for _ in file)
                else:
                    rows = sum(
                        1 for _ in csv.reader(file, delimiter="," if self.format == "csv" else "\t")
                    )
                    rows = max(0, rows - int(self._write_header))
            return {
                "exists": True,
                "rows": rows,
                "size_bytes": self.output_path.stat().st_size,
                "path": str(self.output_path),
            }
