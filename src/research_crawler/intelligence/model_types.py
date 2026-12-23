"""Shared types for the selected answer backends: the Codex account or a named API profile.

The project no longer ships a local language model. ``answer_backend="local"`` is
recognised only so that persisted legacy jobs end as an explicit unavailable
partial result instead of silently switching to a networked backend.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class ModelUnavailable(RuntimeError):
    """The selected backend is absent, rejected the request, or exceeded its budget."""


# Legacy name kept for existing callers and persisted error handling.
LocalModelUnavailable = ModelUnavailable


@dataclass(frozen=True)
class ModelCompletion:
    text: str
    model: str
    usage: dict[str, Any]
    latency_ms: float
    finish_reason: str
    served_model: str | None = None


def model_cache_identity(root, model):
    """Reuse cached model output only for a client that states its own identity."""
    identity = getattr(model, "cache_identity", None)
    return identity if isinstance(identity, dict) and identity.get("model_id") else None
