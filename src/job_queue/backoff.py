"""Retry backoff. Exponential with jitter, env-configurable.

Per brief: 'Retry with exponential backoff (3 attempts)':
  Attempt 1: immediate (handled by worker pickup, not this module)
  Attempt 2: after ~30 seconds
  Attempt 3: after ~2 minutes

Defaults match the brief literally (base=30s, factor=2.0 → 30s, 60s, 120s).
Override via env for fast manual demos:
  BACKOFF_BASE_SECONDS=3 BACKOFF_FACTOR=2.24 → ~3s, ~7s, ~15s.
"""
from __future__ import annotations
import random


def compute_delay_seconds(
    *,
    attempts: int,
    base_seconds: float,
    factor: float,
    cap_seconds: float,
    jitter_ratio: float,
) -> float:
    if attempts < 1:
        attempts = 1
    raw = base_seconds * (factor ** (attempts - 1))
    capped = min(raw, cap_seconds)
    jitter = capped * jitter_ratio
    return capped + random.uniform(-jitter, jitter)