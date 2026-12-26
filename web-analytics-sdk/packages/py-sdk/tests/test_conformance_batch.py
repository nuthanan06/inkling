"""A real batch from this SDK, kept in conformance/batches/py-sdk.json at the repo root, where the
collector conformance suite sends it to both collectors. This test fails when the SDK starts
sending something different, so the file can't go stale: rerun with UPDATE_CONFORMANCE=1."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from web_analytics import Analytics
from web_analytics.testing import MemoryTransport

FILE = Path(__file__).resolve().parents[4] / "conformance" / "batches" / "py-sdk.json"


def normalize(batch: Any) -> Any:
    """IDs and times change on every run, and the SDK version on every release; the rest must match."""
    text = json.dumps(batch)
    text = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<uuid>", text)
    text = re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)", "<time>", text)
    text = re.sub(r'"sdk_version": *"[^"]*"', '"sdk_version": "<version>"', text)
    return json.loads(text)


def test_sends_the_batch_the_conformance_suite_uses() -> None:
    transport = MemoryTransport()
    analytics = Analytics("https://collector.test", "wk_test", transport=transport)
    analytics.track(
        "csv_exported",
        user_id="u_123",
        target={"type": "delegate", "id": "d_456"},
        properties={"row_count": 42, "format": "csv", "filtered": True, "note": None, "ratio": 0.5},
    )
    analytics.track("login_succeeded", user_id="u_123")
    analytics.track(
        "report_generation_failed", target={"type": "report", "id": "42"}, properties={"status": 500}
    )
    analytics.track(
        "import_finished", properties={"rows": 1200, "label": "Café ☕ été", "duration_ms": 845.5}
    )
    assert analytics.flush(timeout=5)

    batches = [request.batch for request in transport.requests]
    assert len(batches) == 1
    if os.environ.get("UPDATE_CONFORMANCE") == "1":
        FILE.write_text(json.dumps(batches, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    committed = json.loads(FILE.read_text(encoding="utf-8"))
    assert [normalize(b) for b in batches] == [normalize(b) for b in committed]
