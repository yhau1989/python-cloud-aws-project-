"""Streaming NDJSON reader.

The ingest Lambda receives multi-hundred-megabyte drops and cannot hold them in
memory, so records are yielded line by line with a hard per-record size cap. A
malformed line is reported, not raised, so one bad record cannot fail a whole
file.
"""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import IO, Any

MAX_RECORD_BYTES = 64 * 1024
MAX_RECORDS = 1_000_000


@dataclass(slots=True)
class ParseReport:
    total: int = 0
    parsed: int = 0
    rejected: int = 0
    errors: list[dict[str, Any]] = field(default_factory=list)

    def record_error(self, line_no: int, reason: str) -> None:
        self.rejected += 1
        if len(self.errors) < 50:
            self.errors.append({"line": line_no, "reason": reason})


def iter_records(
    stream: IO[bytes],
    *,
    report: ParseReport | None = None,
    max_record_bytes: int = MAX_RECORD_BYTES,
    max_records: int = MAX_RECORDS,
) -> Iterator[dict[str, Any]]:
    report = report or ParseReport()
    for line_no, raw in enumerate(stream, start=1):
        if line_no > max_records:
            report.record_error(line_no, "record limit exceeded")
            return
        if not raw.strip():
            continue
        report.total += 1
        if len(raw) > max_record_bytes:
            report.record_error(line_no, "record exceeds size limit")
            continue
        try:
            record = json.loads(raw)
        except json.JSONDecodeError as exc:
            report.record_error(line_no, f"invalid json: {exc.msg}")
            continue
        if not isinstance(record, dict):
            report.record_error(line_no, "record must be a JSON object")
            continue
        report.parsed += 1
        yield record


def iter_records_from_bytes(
    payload: bytes, *, report: ParseReport | None = None
) -> Iterator[dict[str, Any]]:
    yield from iter_records(io.BytesIO(payload), report=report)


def batched(iterable: Iterator[Any], size: int) -> Iterator[list[Any]]:
    """Chunk a stream without materialising it (used for DynamoDB batch writes)."""
    if size < 1:
        raise ValueError("size must be >= 1")
    chunk: list[Any] = []
    for item in iterable:
        chunk.append(item)
        if len(chunk) >= size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk
