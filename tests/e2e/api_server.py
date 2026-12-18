from __future__ import annotations

import argparse
import signal
import tempfile
import threading
from datetime import date, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from src.api import ApiHandler
from src.db import (
    connect_db,
    init_db,
    upsert_checkin_draft,
    upsert_checkin_entry,
    upsert_setting_json,
    utc_now,
)

HISTORY_DAYS = 21

TEST_QUESTIONS = [
    {
        "id": "journal",
        "section": "General",
        "prompt": "Journal",
        "inputType": "text",
        "analysisMode": "predictor_next_day",
        "defaultIncluded": True,
    }
]


def seed_database(db_path: str) -> None:
    connection = connect_db(db_path)
    try:
        init_db(connection)
        today = date.today()
        connection.executemany(
            "INSERT INTO daily_metrics (metric_date, steps, updated_at) VALUES (?, ?, ?)",
            [
                ((today - timedelta(days=offset)).isoformat(), 8_000, utc_now())
                for offset in range(HISTORY_DAYS + 1)
            ],
        )
        sample_date = (today - timedelta(days=3)).isoformat()
        upsert_checkin_entry(
            connection, checkin_date=sample_date, answers={"journal": "Synthetic entry"}
        )
        upsert_checkin_draft(
            connection, checkin_date=sample_date, answers={"journal": "Synthetic draft"}
        )
        upsert_setting_json(connection, "checkin_questions", TEST_QUESTIONS)
        connection.commit()
    finally:
        connection.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="garmin-e2e-") as temp_dir:
        db_path = str(Path(temp_dir) / "garmin.db")
        seed_database(db_path)

        class TestApiHandler(ApiHandler):
            pass

        TestApiHandler.db_path = db_path
        server = ThreadingHTTPServer(("127.0.0.1", args.port), TestApiHandler)
        signal.signal(
            signal.SIGTERM,
            lambda *_: threading.Thread(target=server.shutdown, daemon=True).start(),
        )
        try:
            with patch(
                "src.api.codex_login_status",
                return_value={"available": False, "authenticated": False},
            ):
                server.serve_forever()
        finally:
            server.server_close()


if __name__ == "__main__":
    main()
