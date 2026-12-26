"""The collector contract in code, shared by the stub collector and the production collector.

read_batch() checks a request body, then judge() checks each event in it on its own.
"""

from .batch import MAX_BATCH_BYTES, MAX_BATCH_EVENTS, MAX_YEAR, MIN_YEAR, BadBatch, Batch, read_batch
from .judge import MAX_EVENT_BYTES, Accepted, Rejected, judge

__all__ = [
    "MAX_BATCH_BYTES",
    "MAX_BATCH_EVENTS",
    "MAX_EVENT_BYTES",
    "MAX_YEAR",
    "MIN_YEAR",
    "Accepted",
    "BadBatch",
    "Batch",
    "Rejected",
    "judge",
    "read_batch",
]
