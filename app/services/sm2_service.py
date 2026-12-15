from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

_MIN_EFACTOR = 1.3


@dataclass
class SM2Result:
    interval: int
    repetitions: int
    efactor: float
    next_review_date: date


def compute_sm2(
    quality: int,
    interval: int,
    repetitions: int,
    efactor: float,
    today: date | None = None,
) -> SM2Result:
    if not 0 <= quality <= 5:
        raise ValueError(f"quality must be between 0 and 5, got: {quality}")
    base_day = today or datetime.now(UTC).date()
    delta = 5 - quality
    next_efactor = max(_MIN_EFACTOR, round(efactor + (0.1 - delta * (0.08 + delta * 0.02)), 4))

    if quality < 3:
        next_reps, next_interval = 0, 1
    else:
        next_reps = repetitions + 1
        next_interval = (
            1 if next_reps == 1 else 6 if next_reps == 2 else round(interval * next_efactor)
        )
    return SM2Result(
        next_interval, next_reps, next_efactor, base_day + timedelta(days=next_interval)
    )


def slice_review_queue[T](cards: list[T], cap: int = 15) -> list[T]:
    return cards[:cap]
