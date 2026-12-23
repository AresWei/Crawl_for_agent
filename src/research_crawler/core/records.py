from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True)
class Record:
    source: str
    kind: str
    native_id: str
    url: str
    payload: dict[str, Any]
    observed_at: str = field(default_factory=utcnow)
    source_date: str | None = None
    source_date_field: str | None = None
    coverage: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not all(isinstance(item, str) and item.strip() for item in (self.source, self.kind, self.native_id)):
            raise ValueError("Record source, kind and native_id must be nonempty strings")
        if not isinstance(self.payload, dict) or not isinstance(self.coverage, dict):
            raise ValueError("Record payload and coverage must be objects")
        if self.source_date is not None and not self.source_date_field:
            raise ValueError("A source date must identify its source field")
        canonical_json(self.payload)
        canonical_json(self.coverage)

    @property
    def key(self) -> str:
        value = canonical_json([self.source, self.kind, self.native_id])
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def _serialized_version(self) -> tuple[str, str]:
        """Hash the exact payload snapshot being written, not a later dict read."""
        payload = canonical_json(self.payload)
        dates = canonical_json({"source_date": self.source_date, "source_date_field": self.source_date_field})
        # canonical_json sorts payload before both date keys. Stream that same
        # object, omitting the second opening brace, without a second large copy.
        digest = hashlib.sha256(b'{"payload":')
        digest.update(payload.encode("utf-8"))
        digest.update(b",")
        digest.update(dates[1:].encode("utf-8"))
        return payload, digest.hexdigest()

    @property
    def content_hash(self) -> str:
        return self._serialized_version()[1]
