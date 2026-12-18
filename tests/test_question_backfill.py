from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from src.api import (
    _load_checkins_payload,
    _load_dashboard_payload,
    _load_questions_payload,
    _save_checkin_draft_payload,
    _save_checkin_payload,
    _save_question_settings,
)
from src.db import connect_db, utc_now

TODAY = date.today()
FIRST = TODAY - timedelta(days=4)
DAYS = [(FIRST + timedelta(days=index)).isoformat() for index in range(5)]
QUESTION = {
    "id": "new",
    "section": "General",
    "prompt": "Synthetic question",
    "inputType": "boolean",
    "analysisMode": "predictor_next_day",
    "defaultIncluded": True,
}
LIBRARY = [{**QUESTION, "id": "original"}]
BACKFILL = {
    "questionId": "new",
    "fromDate": DAYS[0],
    "toDate": DAYS[3],
    "value": False,
    "overrides": {DAYS[1]: True},
}


@pytest.fixture
def db_path(tmp_path: Path) -> str:
    path = str(tmp_path / "synthetic.db")
    assert _save_question_settings(path, LIBRARY) == {"questions": LIBRARY}
    with closing(connect_db(path)) as connection, connection:
        connection.execute(
            "INSERT INTO daily_metrics (metric_date, updated_at) VALUES (?, ?)",
            (DAYS[0], utc_now()),
        )
    return path


def save(db_path: str, **changes: Any) -> dict[str, Any]:
    return _save_question_settings(
        db_path,
        {"questions": [*LIBRARY, QUESTION], "backfill": {**BACKFILL, **changes}},
    )["backfill"]


def test_merge_sparse_days_preserves_drafts_and_retries(db_path: str) -> None:
    first, second, third, fourth, today = DAYS
    assert _load_dashboard_payload(db_path, 7)["meta"]["firstTrackedDate"] == first
    saved = _save_checkin_payload(
        db_path, {"date": first, "answers": {"original": True}}
    )
    for day in (third, today):
        _save_checkin_payload(db_path, {"date": day, "answers": {"new": True}})
    for day in (first, second):
        _save_checkin_draft_payload(
            db_path, {"date": day, "answers": {"original": False}}
        )
    before = _load_checkins_payload(db_path, FIRST, TODAY)
    result = save(db_path)
    assert result["count"] == 3
    assert _load_questions_payload(db_path)["questions"] == [*LIBRARY, QUESTION]
    after = _load_checkins_payload(db_path, FIRST, TODAY)
    assert after["drafts"] == before["drafts"]
    entries = after["entries"]
    assert result["entries"] == entries[:-1]
    assert entries[0]["completedAt"] == saved["completedAt"]
    assert entries[0]["answers"] == {"original": True, "new": False}
    assert entries[1]["answers"] == {"new": True}
    assert entries[2] == before["entries"][1]
    assert entries[3]["answers"] == {"new": False}
    assert entries[4] == before["entries"][2]

    _save_checkin_payload(db_path, {"date": fourth, "answers": {}})
    edited = _load_checkins_payload(db_path, FIRST, TODAY)
    assert save(db_path)["count"] == 3
    with pytest.raises(ValueError):
        save(db_path, value=True)
    assert _load_checkins_payload(db_path, FIRST, TODAY) == edited


@pytest.mark.parametrize(
    "changes",
    [
        {"questionId": "original"},
        {"questionId": "unknown"},
        {"fromDate": "2025-02-29"},
        {"fromDate": (FIRST - timedelta(days=1)).isoformat()},
        {"fromDate": DAYS[2], "toDate": DAYS[0]},
        {"toDate": DAYS[4]},
        {"value": 0},
        {"value": None},
        {"overrides": []},
        {"overrides": {DAYS[4]: False}},
        {"overrides": {"2026-02-30": True}},
        {"overrides": {DAYS[1]: "yes"}},
    ],
)
def test_invalid_requests_leave_library_and_history_intact(
    db_path: str, changes: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        save(db_path, **changes)
    assert _load_questions_payload(db_path)["questions"] == LIBRARY
    assert _load_checkins_payload(db_path, FIRST, TODAY)["entries"] == []


def test_sql_failure_rolls_back_library_and_earlier_days(db_path: str) -> None:
    with closing(connect_db(db_path)) as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_second BEFORE INSERT ON checkin_entries
            WHEN EXISTS (SELECT 1 FROM checkin_entries)
            BEGIN SELECT RAISE(ABORT, 'second insert'); END
            """
        )
    with pytest.raises(sqlite3.IntegrityError, match="second insert"):
        save(db_path)
    assert _load_questions_payload(db_path)["questions"] == LIBRARY
    assert _load_checkins_payload(db_path, FIRST, TODAY)["entries"] == []


@pytest.mark.parametrize(
    ("kind", "good", "invalid"),
    [
        ("time", "00:00", ["24:00", "12:60", 0]),
        ("slider", 2, [True, -2, 12, 1, float("inf")]),
        ("multi-choice", "a", ["b", False]),
        ("text", "sample", ["  ", 42]),
    ],
)
def test_type_validation(
    db_path: str, kind: str, good: Any, invalid: list[Any]
) -> None:
    question = dict(
        QUESTION, inputType=kind, step=2, options=[{"id": "a", "label": "A"}]
    )
    payload = {
        "questions": [*LIBRARY, question],
        "backfill": {**BACKFILL, "value": good, "overrides": {}},
    }
    for value in invalid:
        with pytest.raises(ValueError):
            _save_question_settings(
                db_path,
                {**payload, "backfill": {**BACKFILL, "value": value, "overrides": {}}},
            )
    assert _save_question_settings(db_path, payload)["backfill"]["count"] == 4
