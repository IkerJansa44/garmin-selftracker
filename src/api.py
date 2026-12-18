from __future__ import annotations

import argparse
import errno
import hashlib
import json
import logging
import math
import re
import sqlite3
import threading
from pathlib import Path
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from src.config import SettingsError, load_settings
from src.correlation_notifications import (
    CorrelationEmailSettings,
    dismiss_correlation_notifications,
    load_correlation_notifications,
    current_meaningful_correlation_keys,
    notify_new_meaningful_correlations,
)
from src.db import (
    build_sleep_consistency_by_source_date,
    build_time_to_sleep_gap_by_metric_date,
    delete_checkin_draft,
    get_checkin_drafts,
    connect_db,
    first_tracked_date,
    get_analysis_values,
    get_checkin_entries,
    get_hr_zone_bounds,
    get_setting_json,
    init_db,
    rebuild_analysis_values,
    upsert_checkin_entry,
    upsert_checkin_draft,
    upsert_setting_json,
)
from src.derived_metrics import (
    TIME_TO_SLEEP_GAP_DASHBOARD_KEYS,
    TIME_TO_SLEEP_GAP_METRICS,
)
from src.garmin_client import (
    GARMIN_RATE_LIMIT_COOLDOWN,
    is_garmin_rate_limited_error,
)
from src.notifications import (
    load_notification_preferences,
    save_notification_preferences,
)
from src.monthly_report_codex import codex_login_status
from src.monthly_reports import (
    MonthlyReportService,
    MonthlyReportServiceSettings,
    load_monthly_report_settings,
    parse_report_month,
    report_status,
    save_monthly_report_settings,
)
from src.reminders import (
    CHECKIN_REMINDER_SETTINGS_KEY,
    CheckinReminderService,
    ReminderServiceSettings,
    build_checkin_reminder_email_body,
    default_checkin_reminder_settings,
    normalize_checkin_reminder_settings,
)
from src.push_subscriptions import (
    delete_push_subscription,
    save_push_subscription,
)
from src.sync import run_sync

logger = logging.getLogger(__name__)
QUESTION_SETTINGS_KEY = "checkin_questions"
LAST_BACKFILL_KEY = "last_question_backfill"
DASHBOARD_PLOTS_SETTINGS_KEY = "dashboard_plots"
CORRELATION_DERIVED_PREDICTORS_KEY = "correlation_derived_predictors"
QUESTION_INPUT_TYPES = {"slider", "multi-choice", "boolean", "time", "text"}
QUESTION_ANALYSIS_MODES = {"predictor_next_day", "target_same_day"}
PLOT_DIRECTIONS = {"higher", "lower"}
PLOT_AGGREGATIONS = {"daily", "3days", "weekly"}
PLOT_REDUCE_METHODS = {"mean", "sum"}
PLOT_CHART_STYLES = {"line", "sleepWindowBars"}
METRIC_PLOT_DIRECTIONS = {
    "recoveryIndex": "higher",
    "bodyBattery": "higher",
    "trainingReadiness": "higher",
    "avgOvernightHrv": "higher",
    "sleepScore": "higher",
    "stress": "lower",
    "restingHr": "lower",
}
GARMIN_PLOT_DIRECTIONS = {
    "avgHr1hBeforeSleep": "lower",
    "sleepConsistency": "lower",
    "vo2Max": "higher",
}
DEFAULT_DASHBOARD_PLOTS = [
    {"key": "metric:recoveryIndex", "direction": "higher"},
    {"key": "metric:restingHr", "direction": "lower"},
    {"key": "metric:stress", "direction": "lower"},
    {"key": "metric:bodyBattery", "direction": "higher"},
    {"key": "metric:trainingReadiness", "direction": "higher"},
    {"key": "garmin:vo2Max", "direction": "higher"},
]
QUESTION_CHILD_CONDITION_OPERATORS = {
    "equals",
    "not_equals",
    "greater_than",
    "at_least",
    "non_empty",
}
QUESTION_CHILD_CONDITIONS_WITH_VALUE = {
    "equals",
    "not_equals",
    "greater_than",
    "at_least",
}
MAX_IMPORT_RANGE_DAYS = 365

DERIVED_PREDICTOR_MODES = {"threshold", "quantile"}
DERIVED_PREDICTOR_SOURCE_GARMIN_KEYS = {
    "steps",
    "calories",
    "stressAvg",
    "bodyBattery",
    "runningKilometers",
    "sleepSeconds",
    "vo2Max",
    "avgHr1hBeforeSleep",
    "sleepConsistency",
    *TIME_TO_SLEEP_GAP_DASHBOARD_KEYS,
}


@dataclass(frozen=True)
class ApiSettings:
    db_path: str
    host: str
    port: int
    garmin_email: str
    garmin_password: str
    garmin_tokenstore: str
    dashboard_url: str
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_pass: str
    timezone: str | None
    web_push_vapid_public_key: str = ""
    web_push_vapid_private_key: str = ""
    web_push_vapid_subject: str = ""
    monthly_reports_dir: str = "/data/reports"
    codex_report_timeout_seconds: int = 120


@dataclass(frozen=True)
class ImportRequest:
    mode: str
    start_date: date
    end_date: date


@dataclass(frozen=True)
class ImportStartResult:
    accepted: bool
    rejection_reason: str | None = None
    retry_at: datetime | None = None


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return min(maximum, max(minimum, value))


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _recovery_index(
    resting_hr: int | None, stress_avg: float | None, sleep_seconds: int | None
) -> int | None:
    if resting_hr is None or stress_avg is None:
        return None
    if sleep_seconds is None:
        sleep_term = 0
    else:
        sleep_score = _clamp(50 + (sleep_seconds / 3600 - 4.0) * 10, 40, 100)
        sleep_term = (sleep_score - 70) * 0.3
    value = 95 - resting_hr - stress_avg * 0.6 + sleep_term
    return int(round(_clamp(value, 20, 120)))


def _training_readiness(
    body_battery: int | None,
    sleep_seconds: int | None,
    stress_avg: float | None,
) -> int | None:
    weighted_sum = 0.0
    weight_total = 0.0

    if body_battery is not None:
        weighted_sum += body_battery * 0.45
        weight_total += 0.45
    if sleep_seconds is not None:
        sleep_score = _clamp(50 + (sleep_seconds / 3600 - 4.0) * 10, 40, 100)
        weighted_sum += sleep_score * 0.35
        weight_total += 0.35
    if stress_avg is not None:
        weighted_sum += (100 - stress_avg) * 0.20
        weight_total += 0.20

    if weight_total == 0:
        return None

    value = weighted_sum / weight_total
    return int(round(_clamp(value, 20, 100)))


def _parse_days(query: dict[str, list[str]]) -> int:
    values = query.get("days", ["365"])
    try:
        parsed = int(values[0])
    except (TypeError, ValueError):
        return 365
    return max(7, min(365, parsed))


def _parse_iso_date(raw_value: Any, *, field_name: str) -> date:
    if not isinstance(raw_value, str):
        raise ValueError(f"{field_name} must be an ISO date string")
    try:
        return date.fromisoformat(raw_value)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be YYYY-MM-DD") from exc


def _parse_date_range_query(
    query: dict[str, list[str]],
    *,
    from_field: str = "fromDate",
    to_field: str = "toDate",
    max_range_days: int | None = MAX_IMPORT_RANGE_DAYS,
) -> tuple[date, date]:
    from_values = query.get(from_field)
    to_values = query.get(to_field)
    start_date = _parse_iso_date(
        from_values[0] if from_values else None, field_name=from_field
    )
    end_date = _parse_iso_date(to_values[0] if to_values else None, field_name=to_field)
    if start_date > end_date:
        raise ValueError(f"{from_field} must be on or before {to_field}")
    span_days = (end_date - start_date).days + 1
    if max_range_days is not None and span_days > max_range_days:
        raise ValueError(f"Date range cannot exceed {max_range_days} days")
    return start_date, end_date


def _parse_import_request(
    payload: Any,
    *,
    today: date | None = None,
) -> ImportRequest:
    if not isinstance(payload, dict):
        raise ValueError("Import payload must be a JSON object")
    mode = payload.get("mode")
    if mode != "range":
        raise ValueError("mode must be 'range'")

    current_day = today or date.today()
    start_date = _parse_iso_date(payload.get("fromDate"), field_name="fromDate")
    end_date = _parse_iso_date(payload.get("toDate"), field_name="toDate")
    if start_date > end_date:
        raise ValueError("fromDate must be on or before toDate")
    if end_date > current_day:
        raise ValueError("toDate cannot be in the future")
    span_days = (end_date - start_date).days + 1
    if span_days > MAX_IMPORT_RANGE_DAYS:
        raise ValueError(f"Date range cannot exceed {MAX_IMPORT_RANGE_DAYS} days")
    return ImportRequest(mode=mode, start_date=start_date, end_date=end_date)


def _latest_sync_run(db_path: str) -> Any | None:
    connection = connect_db(db_path)
    try:
        init_db(connection)
        row = connection.execute(
            """
            SELECT status, started_at, ended_at, days_requested, days_succeeded, error_message
            FROM sync_runs
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()
    finally:
        connection.close()
    return row


class ImportJobManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False

    def start(
        self,
        *,
        settings: ApiSettings,
        request: ImportRequest,
        now_utc: datetime | None = None,
    ) -> ImportStartResult:
        with self._lock:
            if self._running:
                return ImportStartResult(
                    accepted=False,
                    rejection_reason="already_running",
                )
            latest_run = _latest_sync_run(settings.db_path)
            if latest_run is not None and str(latest_run["status"]) == "running":
                return ImportStartResult(
                    accepted=False,
                    rejection_reason="already_running",
                )
            retry_at = _garmin_rate_limit_retry_at(
                ended_at=latest_run["ended_at"] if latest_run is not None else None,
                error_message=(
                    latest_run["error_message"] if latest_run is not None else None
                ),
                now_utc=now_utc,
            )
            if retry_at is not None:
                return ImportStartResult(
                    accepted=False,
                    rejection_reason="rate_limited",
                    retry_at=retry_at,
                )
            self._running = True

        thread = threading.Thread(
            target=self._run_job,
            args=(settings, request),
            daemon=True,
        )
        try:
            thread.start()
        except Exception:
            with self._lock:
                self._running = False
            raise
        return ImportStartResult(accepted=True)

    def _run_job(self, settings: ApiSettings, request: ImportRequest) -> None:
        previous_correlation_keys = _current_meaningful_correlation_keys(settings)
        try:
            result = run_sync(
                db_path=settings.db_path,
                garmin_email=settings.garmin_email,
                garmin_password=settings.garmin_password,
                garmin_tokenstore=settings.garmin_tokenstore,
                start_date=request.start_date,
                end_date=request.end_date,
            )
            logger.info(
                "Import completed mode=%s status=%s (%s/%s days)",
                request.mode,
                result.status,
                result.days_succeeded,
                result.days_requested,
            )
            if result.status != "failed" and result.days_succeeded > 0:
                _notify_new_meaningful_correlations(
                    settings,
                    previous_keys=previous_correlation_keys,
                )
        except Exception:
            logger.exception(
                "Import failed mode=%s from=%s to=%s",
                request.mode,
                request.start_date.isoformat(),
                request.end_date.isoformat(),
            )
        finally:
            with self._lock:
                self._running = False


class MonthlyReportJobManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running_month: str | None = None
        self._last_error: str | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running_month is not None,
                "runningMonth": self._running_month,
                "lastError": self._last_error,
            }

    def start(
        self,
        service: MonthlyReportService,
        month: date,
        *,
        send_email: bool,
    ) -> bool:
        month_key = month.strftime("%Y-%m")
        with self._lock:
            if self._running_month is not None:
                return False
            self._running_month = month_key
            self._last_error = None
        threading.Thread(
            target=self._run,
            args=(service, month, send_email),
            name=f"monthly-report-{month_key}",
            daemon=True,
        ).start()
        return True

    def _run(
        self,
        service: MonthlyReportService,
        month: date,
        send_email: bool,
    ) -> None:
        try:
            service.generate(month, send_email=send_email)
        except Exception as exc:  # pragma: no cover - runtime guard
            logger.exception("Monthly report generation failed for %s", month)
            with self._lock:
                self._last_error = str(exc)
        finally:
            with self._lock:
                self._running_month = None


def _correlation_email_settings(settings: ApiSettings) -> CorrelationEmailSettings:
    return CorrelationEmailSettings(
        db_path=settings.db_path,
        smtp_host=settings.smtp_host,
        smtp_port=settings.smtp_port,
        smtp_user=settings.smtp_user,
        smtp_pass=settings.smtp_pass,
        recipient_email=settings.garmin_email,
        dashboard_url=settings.dashboard_url,
        web_push_vapid_private_key=settings.web_push_vapid_private_key,
        web_push_vapid_subject=settings.web_push_vapid_subject,
    )


def _current_meaningful_correlation_keys(settings: ApiSettings) -> set[str] | None:
    try:
        return current_meaningful_correlation_keys(settings.db_path)
    except Exception:  # pragma: no cover - runtime guard
        logger.exception("Failed to scan meaningful correlations before import")
        return None


def _notify_new_meaningful_correlations(
    settings: ApiSettings,
    *,
    previous_keys: set[str] | None,
) -> None:
    try:
        notify_new_meaningful_correlations(
            _correlation_email_settings(settings),
            previous_keys=previous_keys,
        )
    except Exception:  # pragma: no cover - runtime guard
        logger.exception("Failed to scan meaningful correlation notifications")


def _coverage(row_exists: bool, value: Any) -> str:
    if not row_exists:
        return "missing"
    return "complete" if value is not None else "partial"


def _as_clock_time(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
        if seconds > 10_000_000_000:
            seconds = seconds / 1000
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%H:%M")
        except (OSError, OverflowError, ValueError):
            return None
    if not isinstance(value, str):
        return None

    stripped = value.strip()
    if not stripped:
        return None
    if stripped.isdigit():
        return _as_clock_time(int(stripped))
    if (
        len(stripped) >= 5
        and stripped[2] == ":"
        and stripped[:2].isdigit()
        and stripped[3:5].isdigit()
    ):
        return stripped[:5]

    try:
        normalized = stripped.replace("Z", "+00:00")
        return datetime.fromisoformat(normalized).strftime("%H:%M")
    except ValueError:
        return None


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        return datetime.fromisoformat(stripped.replace("Z", "+00:00"))
    except ValueError:
        return None


def _utc_datetime(value: Any) -> datetime | None:
    parsed = _parse_iso_datetime(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _local_timezone() -> Any:
    return datetime.now().astimezone().tzinfo or timezone.utc


def _format_duration_label(seconds: float) -> str:
    rounded_seconds = int(round(seconds))
    if rounded_seconds < 60:
        return "<1 min"

    total_minutes = max(1, rounded_seconds // 60)
    if total_minutes < 60:
        return f"~{total_minutes} min"

    hours, minutes = divmod(total_minutes, 60)
    if minutes == 0:
        return f"~{hours}h"
    return f"~{hours}h {minutes}m"


def _garmin_rate_limit_retry_at(
    *,
    ended_at: Any,
    error_message: Any,
    now_utc: datetime | None = None,
) -> datetime | None:
    if not is_garmin_rate_limited_error(error_message):
        return None

    ended_at_datetime = _utc_datetime(ended_at)
    if ended_at_datetime is None:
        return None

    retry_at = ended_at_datetime + GARMIN_RATE_LIMIT_COOLDOWN
    if now_utc is None:
        current_time = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        current_time = now_utc.replace(tzinfo=timezone.utc)
    else:
        current_time = now_utc.astimezone(timezone.utc)
    if retry_at <= current_time:
        return None
    return retry_at


def _format_eta_seconds(seconds: float) -> str:
    rounded_seconds = int(round(seconds))
    if rounded_seconds < 60:
        return "<1 min left"

    total_minutes = max(1, rounded_seconds // 60)
    if total_minutes < 60:
        return f"~{total_minutes} min left"

    hours, minutes = divmod(total_minutes, 60)
    if minutes == 0:
        return f"~{hours}h left"
    return f"~{hours}h {minutes}m left"


def _import_status_message(
    *,
    state: str,
    started_at: Any,
    ended_at: Any = None,
    days_requested: Any,
    days_succeeded: Any,
    error_message: Any = None,
    now_utc: datetime | None = None,
) -> str:
    default_message = "Daily import scheduled · 06:00 local"
    retry_at = _garmin_rate_limit_retry_at(
        ended_at=ended_at,
        error_message=error_message,
        now_utc=now_utc,
    )
    if retry_at is not None:
        current_time = now_utc or datetime.now(timezone.utc)
        if current_time.tzinfo is None:
            current_time = current_time.replace(tzinfo=timezone.utc)
        retry_in_seconds = max(
            0.0,
            (
                retry_at.astimezone(timezone.utc)
                - current_time.astimezone(timezone.utc)
            ).total_seconds(),
        )
        return (
            "Garmin login rate-limited"
            f" · Retry in {_format_duration_label(retry_in_seconds)}"
        )

    if state != "running":
        return default_message

    requested_days = _as_int(days_requested) or 0
    if requested_days <= 0:
        return "Import in progress"

    succeeded_days = _as_int(days_succeeded) or 0
    completed_days = min(max(succeeded_days, 0), requested_days)
    remaining_days = max(0, requested_days - completed_days)
    progress_message = f"Import in progress · {completed_days}/{requested_days} days"

    if remaining_days == 0:
        return f"{progress_message} · Finalizing"
    if completed_days == 0:
        return progress_message

    started_at_datetime = _parse_iso_datetime(started_at)
    if started_at_datetime is None:
        return progress_message
    if started_at_datetime.tzinfo is None:
        started_at_datetime = started_at_datetime.replace(tzinfo=timezone.utc)

    current_time = now_utc or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)

    elapsed_seconds = (
        current_time.astimezone(timezone.utc)
        - started_at_datetime.astimezone(timezone.utc)
    ).total_seconds()
    if elapsed_seconds <= 0:
        return progress_message

    eta_seconds = (elapsed_seconds / completed_days) * remaining_days
    return f"{progress_message} · {_format_eta_seconds(eta_seconds)}"


def _import_error_detail(
    *,
    state: str,
    ended_at: Any,
    error_message: Any,
) -> str | None:
    if state != "failed":
        return None
    if is_garmin_rate_limited_error(error_message):
        ended_at_datetime = _utc_datetime(ended_at)
        if ended_at_datetime is not None:
            retry_at = ended_at_datetime + GARMIN_RATE_LIMIT_COOLDOWN
            retry_label = retry_at.astimezone(_local_timezone()).strftime(
                "%a %d %b, %H:%M %Z"
            )
            return (
                "Garmin is temporarily blocking sign-in attempts. "
                f"Try again after {retry_label}."
            )
        return "Garmin is temporarily blocking sign-in attempts. Try again shortly."
    if error_message is None:
        return None
    return str(error_message)


def _metric_payload(
    row: Any | None,
) -> tuple[dict[str, int | float | None], dict[str, str]]:
    if row is None:
        metrics = {
            "recoveryIndex": None,
            "restingHr": None,
            "stress": None,
            "bodyBattery": None,
            "trainingReadiness": None,
            "deepSleepPercentage": None,
            "remSleepPercentage": None,
            "remOrDeepSleepPercentage": None,
            "avgOvernightHrv": None,
            "sleepScore": None,
        }
        coverage = {key: "missing" for key in metrics}
        return metrics, coverage

    resting_hr = _as_int(row["resting_heart_rate"])
    body_battery = _as_int(row["body_battery"])
    stress_avg = _as_float(row["stress_avg"])
    stress_value = _as_int(stress_avg)
    sleep_seconds = _as_int(row["sleep_seconds"])

    recovery_index_value = _recovery_index(resting_hr, stress_avg, sleep_seconds)
    readiness = _training_readiness(body_battery, sleep_seconds, stress_avg)

    metrics = {
        "recoveryIndex": recovery_index_value,
        "restingHr": resting_hr,
        "stress": stress_value,
        "bodyBattery": body_battery,
        "trainingReadiness": readiness,
        "deepSleepPercentage": _as_float(row["deep_sleep_percentage"]),
        "remSleepPercentage": _as_float(row["rem_sleep_percentage"]),
        "remOrDeepSleepPercentage": _as_float(row["rem_or_deep_sleep_percentage"]),
        "avgOvernightHrv": _as_float(row["avg_overnight_hrv"]),
        "sleepScore": _as_int(row["sleep_score"]),
    }
    coverage = {key: _coverage(True, value) for key, value in metrics.items()}
    return metrics, coverage


def _normalize_question_option(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    option_id = raw.get("id")
    label = raw.get("label")
    if not isinstance(option_id, str) or not option_id.strip():
        return None
    if not isinstance(label, str) or not label.strip():
        return None
    normalized: dict[str, Any] = {"id": option_id.strip(), "label": label.strip()}
    if "score" in raw:
        score = raw.get("score")
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            return None
        if not math.isfinite(float(score)):
            return None
        normalized["score"] = score
    return normalized


def _normalize_child_condition(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    operator = raw.get("operator")
    if (
        not isinstance(operator, str)
        or operator not in QUESTION_CHILD_CONDITION_OPERATORS
    ):
        return None

    normalized: dict[str, Any] = {"operator": operator}
    value = raw.get("value")

    if operator in QUESTION_CHILD_CONDITIONS_WITH_VALUE:
        if value is None:
            return None
        if operator in {"greater_than", "at_least"}:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            if not math.isfinite(float(value)):
                return None
        elif not isinstance(value, (str, int, float, bool)):
            return None
        normalized["value"] = value
        return normalized

    if value is not None:
        if not isinstance(value, (str, int, float, bool)):
            return None
        normalized["value"] = value
    return normalized


def _normalize_question_child(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    child_id = raw.get("id")
    prompt = raw.get("prompt")
    input_type = raw.get("inputType")
    analysis_mode = raw.get("analysisMode", "predictor_next_day")

    if not isinstance(child_id, str) or not child_id.strip():
        return None
    if not isinstance(prompt, str) or not prompt.strip():
        return None
    if not isinstance(input_type, str) or input_type not in QUESTION_INPUT_TYPES:
        return None
    if (
        not isinstance(analysis_mode, str)
        or analysis_mode not in QUESTION_ANALYSIS_MODES
    ):
        return None

    condition = _normalize_child_condition(raw.get("condition"))
    if condition is None:
        return None

    normalized: dict[str, Any] = {
        "id": child_id.strip(),
        "prompt": prompt.strip(),
        "inputType": input_type,
        "analysisMode": analysis_mode,
        "condition": condition,
    }

    if input_type == "slider":
        for key in ("min", "max", "step"):
            value = raw.get(key)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            normalized[key] = value

    if input_type == "multi-choice":
        options_raw = raw.get("options", [])
        if not isinstance(options_raw, list):
            return None
        options = []
        for option_raw in options_raw:
            option = _normalize_question_option(option_raw)
            if option is None:
                return None
            options.append(option)
        normalized["options"] = options

    return normalized


def _normalize_question(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    question_id = raw.get("id")
    section = raw.get("section")
    prompt = raw.get("prompt")
    input_type = raw.get("inputType")
    default_included = raw.get("defaultIncluded")
    analysis_mode = raw.get("analysisMode", "predictor_next_day")
    input_label = raw.get("inputLabel")

    if not isinstance(question_id, str) or not question_id.strip():
        return None
    if not isinstance(section, str) or not section.strip():
        return None
    if not isinstance(prompt, str) or not prompt.strip():
        return None
    if not isinstance(input_type, str) or input_type not in QUESTION_INPUT_TYPES:
        return None
    if not isinstance(default_included, bool):
        return None
    if (
        not isinstance(analysis_mode, str)
        or analysis_mode not in QUESTION_ANALYSIS_MODES
    ):
        return None

    normalized: dict[str, Any] = {
        "id": question_id.strip(),
        "section": section.strip(),
        "prompt": prompt.strip(),
        "inputType": input_type,
        "defaultIncluded": default_included,
        "analysisMode": analysis_mode,
    }

    if input_label is not None:
        if not isinstance(input_label, str) or not input_label.strip():
            return None
        normalized["inputLabel"] = input_label.strip()

    if input_type == "slider":
        for key in ("min", "max", "step"):
            value = raw.get(key)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            normalized[key] = value

    if input_type == "multi-choice":
        options_raw = raw.get("options", [])
        if not isinstance(options_raw, list):
            return None
        options = []
        for option_raw in options_raw:
            option = _normalize_question_option(option_raw)
            if option is None:
                return None
            options.append(option)
        normalized["options"] = options

    children_raw = raw.get("children")
    if children_raw is not None:
        if not isinstance(children_raw, list):
            return None
        if len(children_raw) > 3:
            return None
        children = []
        seen_child_ids: set[str] = set()
        for raw_child in children_raw:
            child = _normalize_question_child(raw_child)
            if child is None:
                return None
            child_id = str(child["id"])
            if child_id in seen_child_ids:
                return None
            seen_child_ids.add(child_id)
            children.append(child)
        normalized["children"] = children

    return normalized


def _normalize_questions_payload(payload: Any) -> list[dict[str, Any]] | None:
    if not isinstance(payload, list):
        return None
    normalized = []
    seen_ids: set[str] = set()
    for raw_question in payload:
        question = _normalize_question(raw_question)
        if question is None:
            return None
        question_id = str(question["id"])
        if question_id in seen_ids:
            return None
        seen_ids.add(question_id)
        for child in question.get("children", []):
            child_id = str(child["id"])
            if child_id in seen_ids:
                return None
            seen_ids.add(child_id)
        normalized.append(question)
    return normalized


def _default_plot_direction(plot_key: str) -> str:
    if plot_key.startswith("metric:"):
        metric_key = plot_key[7:]
        direction = METRIC_PLOT_DIRECTIONS.get(metric_key)
        if direction in PLOT_DIRECTIONS:
            return direction
    if plot_key.startswith("garmin:"):
        garmin_key = plot_key[7:]
        direction = GARMIN_PLOT_DIRECTIONS.get(garmin_key)
        if direction in PLOT_DIRECTIONS:
            return direction
    return "higher"


def _normalize_dashboard_plots_payload(payload: Any) -> list[dict] | None:
    if not isinstance(payload, list):
        return None

    normalized: list[dict] = []
    seen_plot_ids: set[str] = set()
    for index, raw_plot in enumerate(payload):
        plot_key: str
        plot_id: str
        direction: str
        aggregation: str = "daily"
        rolling: bool = False
        reduce_method: str = "mean"
        chart_style: str = "line"

        if isinstance(raw_plot, str):
            stripped = raw_plot.strip()
            if not stripped:
                return None
            plot_key = stripped
            direction = _default_plot_direction(plot_key)
            plot_id = f"plot_{index + 1}_{plot_key.replace(':', '_')}"
        elif isinstance(raw_plot, dict):
            key_value = raw_plot.get("key")
            if not isinstance(key_value, str) or not key_value.strip():
                return None
            plot_key = key_value.strip()
            fallback_plot_id = f"plot_{index + 1}_{plot_key.replace(':', '_')}"
            id_value = raw_plot.get("id")
            if id_value is None:
                plot_id = fallback_plot_id
            elif isinstance(id_value, str) and id_value.strip():
                plot_id = id_value.strip()
            else:
                return None
            direction_value = raw_plot.get("direction")
            if direction_value is None:
                direction = _default_plot_direction(plot_key)
            elif (
                isinstance(direction_value, str) and direction_value in PLOT_DIRECTIONS
            ):
                direction = direction_value
            else:
                return None
            aggregation_value = raw_plot.get("aggregation")
            if aggregation_value is not None:
                if (
                    isinstance(aggregation_value, str)
                    and aggregation_value in PLOT_AGGREGATIONS
                ):
                    aggregation = aggregation_value
                else:
                    return None
            rolling_value = raw_plot.get("rolling")
            if rolling_value is not None:
                if isinstance(rolling_value, bool):
                    rolling = rolling_value
                else:
                    return None
            reduce_method_value = raw_plot.get("reduceMethod")
            if reduce_method_value is not None:
                if (
                    isinstance(reduce_method_value, str)
                    and reduce_method_value in PLOT_REDUCE_METHODS
                ):
                    reduce_method = reduce_method_value
                else:
                    return None
            chart_style_value = raw_plot.get("chartStyle")
            if chart_style_value is not None:
                if (
                    isinstance(chart_style_value, str)
                    and chart_style_value in PLOT_CHART_STYLES
                ):
                    chart_style = chart_style_value
                else:
                    return None
        else:
            return None

        if plot_id in seen_plot_ids:
            plot_id = f"{plot_id}_{index + 1}"
        seen_plot_ids.add(plot_id)
        normalized.append(
            {
                "id": plot_id,
                "key": plot_key,
                "direction": direction,
                "aggregation": aggregation,
                "rolling": rolling,
                "reduceMethod": reduce_method,
                "chartStyle": chart_style,
            }
        )

    return normalized


def _is_valid_derived_source_key(raw_key: Any) -> bool:
    if not isinstance(raw_key, str):
        return False
    key = raw_key.strip()
    if key.startswith("garmin:"):
        source_key = key.removeprefix("garmin:")
        return source_key in DERIVED_PREDICTOR_SOURCE_GARMIN_KEYS
    if key.startswith("question:"):
        question_id = key.removeprefix("question:")
        return bool(question_id.strip())
    return False


def _normalize_derived_predictor(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None

    predictor_id = raw.get("id")
    name = raw.get("name")
    source_key = raw.get("sourceKey")
    mode = raw.get("mode")
    cut_points = raw.get("cutPoints")
    labels = raw.get("labels")

    if not isinstance(predictor_id, str) or not predictor_id.strip():
        return None
    if not isinstance(name, str) or not name.strip():
        return None
    if not _is_valid_derived_source_key(source_key):
        return None
    if not isinstance(mode, str) or mode not in DERIVED_PREDICTOR_MODES:
        return None
    if not isinstance(cut_points, list):
        return None
    if not isinstance(labels, list):
        return None
    if len(labels) < 2 or len(labels) > 5:
        return None
    if len(cut_points) != len(labels) - 1:
        return None

    normalized_cut_points: list[float] = []
    previous_value: float | None = None
    for raw_cut_point in cut_points:
        if isinstance(raw_cut_point, bool) or not isinstance(
            raw_cut_point, (int, float)
        ):
            return None
        cut_point = float(raw_cut_point)
        if not math.isfinite(cut_point):
            return None
        if previous_value is not None and cut_point <= previous_value:
            return None
        normalized_cut_points.append(cut_point)
        previous_value = cut_point

    normalized_labels: list[str] = []
    for raw_label in labels:
        if not isinstance(raw_label, str) or not raw_label.strip():
            return None
        normalized_labels.append(raw_label.strip())

    return {
        "id": predictor_id.strip(),
        "name": name.strip(),
        "sourceKey": source_key.strip(),
        "mode": mode,
        "cutPoints": normalized_cut_points,
        "labels": normalized_labels,
    }


def _normalize_derived_predictors_payload(payload: Any) -> list[dict[str, Any]] | None:
    if not isinstance(payload, list):
        return None
    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for raw_predictor in payload:
        predictor = _normalize_derived_predictor(raw_predictor)
        if predictor is None:
            return None
        predictor_id = str(predictor["id"])
        if predictor_id in seen_ids:
            return None
        seen_ids.add(predictor_id)
        normalized.append(predictor)
    return normalized


def _load_questions_payload(db_path: str) -> dict[str, Any]:
    connection = connect_db(db_path)
    try:
        init_db(connection)
        raw_payload = get_setting_json(connection, QUESTION_SETTINGS_KEY)
    finally:
        connection.close()
    normalized = _normalize_questions_payload(raw_payload)
    return {
        "questions": normalized if normalized is not None else [],
        "configured": raw_payload is not None,
    }


def _load_dashboard_plots_payload(db_path: str) -> list[dict[str, Any]]:
    connection = connect_db(db_path)
    try:
        init_db(connection)
        raw_payload = get_setting_json(connection, DASHBOARD_PLOTS_SETTINGS_KEY)
    finally:
        connection.close()
    if raw_payload is None:
        normalized_defaults = _normalize_dashboard_plots_payload(
            DEFAULT_DASHBOARD_PLOTS
        )
        return normalized_defaults if normalized_defaults is not None else []
    normalized = _normalize_dashboard_plots_payload(raw_payload)
    return normalized if normalized is not None else []


def _load_derived_predictors_payload(db_path: str) -> list[dict[str, Any]]:
    connection = connect_db(db_path)
    try:
        init_db(connection)
        raw_payload = get_setting_json(connection, CORRELATION_DERIVED_PREDICTORS_KEY)
    finally:
        connection.close()
    if raw_payload is None:
        return []
    normalized = _normalize_derived_predictors_payload(raw_payload)
    return normalized if normalized is not None else []


def _valid_backfill_answer(question: dict[str, Any], value: Any) -> bool:
    kind = question["inputType"]
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "slider":
        low = question.get("min", 0)
        high = question.get("max", 10)
        step = question.get("step", 1)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        if not (low < high and low <= value <= high and step > 0):
            return False
        ticks = (value - low) / step
        return math.isfinite(ticks) and math.isclose(
            ticks, round(ticks), rel_tol=0, abs_tol=1e-8
        )
    if not isinstance(value, str) or not value.strip():
        return False
    if kind == "multi-choice":
        options = [option["id"] for option in question["options"]]
        return len(set(options)) == len(options) and value in options
    if kind == "time":
        return re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value) is not None
    return kind == "text"


def _backfill_date(value: Any) -> date:
    parsed = _parse_iso_date(value, field_name="Backfill date")
    if parsed.isoformat() != value:
        raise ValueError("Backfill dates must be YYYY-MM-DD")
    return parsed


def _backfill_questions(
    connection: sqlite3.Connection,
    questions: list[dict[str, Any]],
    request: Any,
) -> dict[str, Any]:
    required = {"questionId", "fromDate", "toDate", "value"}
    if not isinstance(request, dict) or request.keys() - {"overrides"} != required:
        raise ValueError("Invalid backfill fields")
    key = request["questionId"]
    question = next((q for q in questions if q["id"] == key), None)
    if question is None or not _valid_backfill_answer(question, request["value"]):
        raise ValueError("Choose a valid answer for the new question")

    start = _backfill_date(request["fromDate"])
    end = _backfill_date(request["toDate"])
    first = first_tracked_date(connection)
    if not first or not _backfill_date(first) <= start <= end < date.today():
        raise ValueError("Choose dates between the first tracked day and yesterday")
    overrides = request.get("overrides", {})
    if not isinstance(overrides, dict) or any(
        not start <= _backfill_date(day) <= end
        or not _valid_backfill_answer(question, answer)
        for day, answer in overrides.items()
    ):
        raise ValueError("Invalid date or answer in overrides")

    current = get_setting_json(connection, QUESTION_SETTINGS_KEY) or []
    signature = hashlib.sha256(
        json.dumps([questions, request], sort_keys=True, allow_nan=False).encode()
    ).hexdigest()
    receipt = get_setting_json(connection, LAST_BACKFILL_KEY)
    replay = current == questions and receipt and receipt["signature"] == signature
    if not replay and any(
        field["id"] == key
        for parent in current
        for field in [parent, *parent.get("children", [])]
    ):
        raise ValueError("Only a new question can answer previous days")

    entries = get_checkin_entries(
        connection, from_date=start.isoformat(), to_date=end.isoformat()
    )
    if replay:
        return {"entries": entries, "count": receipt["count"]}

    existing = {entry["date"]: entry for entry in entries}
    count = 0
    upsert_setting_json(connection, QUESTION_SETTINGS_KEY, questions)
    for offset in range((end - start).days + 1):
        day = (start + timedelta(days=offset)).isoformat()
        entry = existing.get(day, {})
        answers = entry.get("answers", {})
        if key in answers:
            continue
        existing[day] = upsert_checkin_entry(
            connection,
            checkin_date=day,
            answers={**answers, key: overrides.get(day, request["value"])},
            completed_at=entry.get("completedAt"),
            commit=False,
        )
        count += 1
    upsert_setting_json(
        connection, LAST_BACKFILL_KEY, {"signature": signature, "count": count}
    )
    return {"entries": [existing[day] for day in sorted(existing)], "count": count}


def _save_question_settings(db_path: str, payload: Any) -> dict[str, Any]:
    body = payload if isinstance(payload, dict) else {"questions": payload}
    questions = _normalize_questions_payload(body.get("questions"))
    if questions is None:
        raise ValueError("Invalid question payload")
    result: dict[str, Any] = {"questions": questions}
    connection = connect_db(db_path)
    try:
        init_db(connection)
        with connection:
            if "backfill" in body:
                # Reserve the writer before checking newness or reading any answers.
                connection.execute("BEGIN IMMEDIATE")
                result["backfill"] = _backfill_questions(
                    connection, questions, body["backfill"]
                )
            else:
                upsert_setting_json(connection, QUESTION_SETTINGS_KEY, questions)
    finally:
        connection.close()
    return result


def _save_questions_payload(db_path: str, payload: Any) -> list[dict[str, Any]]:
    return _save_question_settings(db_path, payload)["questions"]


def _save_dashboard_plots_payload(db_path: str, payload: Any) -> list[dict[str, Any]]:
    normalized = _normalize_dashboard_plots_payload(payload)
    if normalized is None:
        raise ValueError("Invalid dashboard plots payload")
    connection = connect_db(db_path)
    try:
        init_db(connection)
        upsert_setting_json(connection, DASHBOARD_PLOTS_SETTINGS_KEY, normalized)
        connection.commit()
    finally:
        connection.close()
    return normalized


def _save_derived_predictors_payload(
    db_path: str, payload: Any
) -> list[dict[str, Any]]:
    normalized = _normalize_derived_predictors_payload(payload)
    if normalized is None:
        raise ValueError("Invalid derived predictors payload")
    connection = connect_db(db_path)
    try:
        init_db(connection)
        upsert_setting_json(connection, CORRELATION_DERIVED_PREDICTORS_KEY, normalized)
        connection.commit()
    finally:
        connection.close()
    return normalized


def _normalize_checkin_reminder_settings_payload(
    payload: Any,
) -> dict[str, Any] | None:
    return normalize_checkin_reminder_settings(payload)


def _with_checkin_reminder_email_body(
    settings: dict[str, Any], dashboard_url: str
) -> dict[str, Any]:
    if isinstance(settings.get("emailBody"), str):
        return dict(settings)
    return {
        **settings,
        "emailBody": build_checkin_reminder_email_body(
            str(settings["notifyAfter"]),
            dashboard_url,
        ),
    }


def _load_checkin_reminder_settings_payload(
    db_path: str, dashboard_url: str = ""
) -> dict[str, Any]:
    connection = connect_db(db_path)
    try:
        init_db(connection)
        raw_payload = get_setting_json(connection, CHECKIN_REMINDER_SETTINGS_KEY)
    finally:
        connection.close()
    normalized = _normalize_checkin_reminder_settings_payload(raw_payload)
    if normalized is not None:
        return _with_checkin_reminder_email_body(normalized, dashboard_url)
    return _with_checkin_reminder_email_body(
        default_checkin_reminder_settings(), dashboard_url
    )


def _save_checkin_reminder_settings_payload(
    db_path: str, payload: Any, dashboard_url: str = ""
) -> dict[str, Any]:
    normalized = _normalize_checkin_reminder_settings_payload(payload)
    if normalized is None:
        raise ValueError("Invalid check-in reminder settings payload")
    connection = connect_db(db_path)
    try:
        init_db(connection)
        upsert_setting_json(connection, CHECKIN_REMINDER_SETTINGS_KEY, normalized)
        connection.commit()
    finally:
        connection.close()
    return _with_checkin_reminder_email_body(normalized, dashboard_url)


def _normalize_answers_payload(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    normalized: dict[str, Any] = {}
    for key, value in payload.items():
        if not isinstance(key, str) or not key.strip():
            return None
        if isinstance(value, str):
            normalized[key.strip()] = value
            continue
        if isinstance(value, bool):
            normalized[key.strip()] = value
            continue
        if isinstance(value, (int, float)):
            normalized[key.strip()] = value
            continue
        return None
    return normalized


def _load_checkins_payload(
    db_path: str, from_date: date, to_date: date
) -> dict[str, list[dict[str, Any]]]:
    connection = connect_db(db_path)
    try:
        init_db(connection)
        date_range = {
            "from_date": from_date.isoformat(),
            "to_date": to_date.isoformat(),
        }
        return {
            "entries": get_checkin_entries(connection, **date_range),
            "drafts": get_checkin_drafts(connection, **date_range),
        }
    finally:
        connection.close()


def _load_checkin_range_payload(
    db_path: str, query: dict[str, list[str]]
) -> dict[str, list[dict[str, Any]]]:
    from_date, to_date = _parse_date_range_query(
        query,
        max_range_days=MAX_IMPORT_RANGE_DAYS + 1,
    )
    return _load_checkins_payload(db_path, from_date, to_date)


def _load_correlation_values_payload(
    db_path: str,
    from_date: date | None = None,
    to_date: date | None = None,
) -> list[dict[str, Any]]:
    connection = connect_db(db_path)
    try:
        init_db(connection)
        rebuild_analysis_values(connection)
        return get_analysis_values(
            connection,
            from_date=from_date.isoformat() if from_date else None,
            to_date=to_date.isoformat() if to_date else None,
        )
    finally:
        connection.close()


def _load_correlation_range_payload(
    db_path: str, query: dict[str, list[str]]
) -> dict[str, list[dict[str, Any]]]:
    if not query:
        return {"values": _load_correlation_values_payload(db_path)}
    from_date, to_date = _parse_date_range_query(
        query,
        max_range_days=None,
    )
    return {"values": _load_correlation_values_payload(db_path, from_date, to_date)}


def _save_checkin_payload(db_path: str, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Check-in payload must be a JSON object")
    checkin_date = _parse_iso_date(payload.get("date"), field_name="date")
    answers_payload = _normalize_answers_payload(payload.get("answers"))
    if answers_payload is None:
        raise ValueError("answers must be an object of scalar values")
    connection = connect_db(db_path)
    try:
        init_db(connection)
        entry = upsert_checkin_entry(
            connection,
            checkin_date=checkin_date.isoformat(),
            answers=answers_payload,
        )
        delete_checkin_draft(connection, checkin_date=checkin_date.isoformat())
        return entry
    finally:
        connection.close()


def _save_checkin_draft_payload(db_path: str, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Check-in draft payload must be a JSON object")
    checkin_date = _parse_iso_date(payload.get("date"), field_name="date")
    answers_payload = _normalize_answers_payload(payload.get("answers"))
    if answers_payload is None:
        raise ValueError("answers must be an object of scalar values")
    connection = connect_db(db_path)
    try:
        init_db(connection)
        return upsert_checkin_draft(
            connection,
            checkin_date=checkin_date.isoformat(),
            answers=answers_payload,
        )
    finally:
        connection.close()


def _load_dashboard_payload(
    db_path: str, days: int, *, end_date: date | None = None
) -> dict[str, Any]:
    end_date = end_date or date.today()
    start_date = end_date - timedelta(days=days - 1)
    lookback_start_date = start_date - timedelta(days=7)

    connection = connect_db(db_path)
    init_db(connection)

    metric_rows = connection.execute(
        """
        SELECT
            metric_date,
            steps,
            calories,
            resting_heart_rate,
            body_battery,
            stress_avg,
            sleep_seconds,
            deep_sleep_percentage,
            rem_sleep_percentage,
            rem_or_deep_sleep_percentage,
            avg_overnight_hrv,
            sleep_score,
            fell_asleep_at,
            woke_up_at,
            zone0_minutes,
            zone1_minutes,
            zone2_minutes,
            zone3_minutes,
            zone4_minutes,
            zone5_minutes,
            avg_hr_1h_before_sleep,
            vo2max
        FROM daily_metrics
        WHERE metric_date BETWEEN ? AND ?
        ORDER BY metric_date
        """,
        (lookback_start_date.isoformat(), end_date.isoformat()),
    ).fetchall()
    rows_by_date = {row["metric_date"]: row for row in metric_rows}
    available_days = sum(
        1
        for row in metric_rows
        if (
            row["metric_date"] is not None
            and start_date.isoformat()
            <= str(row["metric_date"])
            <= end_date.isoformat()
        )
    )
    sleep_consistency_by_source_date = build_sleep_consistency_by_source_date(
        metric_rows
    )
    time_to_sleep_gap_by_dashboard_key = {
        metric.dashboard_key: build_time_to_sleep_gap_by_metric_date(
            connection,
            metric_rows,
            start_date=lookback_start_date.isoformat(),
            end_date=end_date.isoformat(),
            metric=metric,
        )
        for metric in TIME_TO_SLEEP_GAP_METRICS
    }

    activity_rows = connection.execute(
        """
        SELECT substr(start_time_local, 1, 10) AS activity_date, COUNT(*) AS activity_count
        FROM activities
        WHERE start_time_local IS NOT NULL
          AND substr(start_time_local, 1, 10) BETWEEN ? AND ?
        GROUP BY activity_date
        """,
        (start_date.isoformat(), end_date.isoformat()),
    ).fetchall()
    training_days = {
        row["activity_date"]
        for row in activity_rows
        if row["activity_date"]
        and row["activity_count"]
        and int(row["activity_count"]) > 0
    }
    running_rows = connection.execute(
        """
        SELECT
            substr(start_time_local, 1, 10) AS activity_date,
            SUM(COALESCE(distance_meters, 0)) AS running_meters
        FROM activities
        WHERE start_time_local IS NOT NULL
          AND substr(start_time_local, 1, 10) BETWEEN ? AND ?
          AND lower(COALESCE(activity_type, activity_name, '')) LIKE '%running%'
        GROUP BY activity_date
        """,
        (start_date.isoformat(), end_date.isoformat()),
    ).fetchall()
    running_kilometers_by_date = {
        str(row["activity_date"]): float(row["running_meters"] or 0) / 1000
        for row in running_rows
        if row["activity_date"]
    }
    running_ratio_rows = connection.execute(
        """
        WITH runs AS (
            SELECT
                substr(start_time_local, 1, 10) AS activity_date,
                average_hr,
                distance_meters,
                COALESCE(
                    NULLIF(json_extract(raw_json, '$.averageSpeed'), 0),
                    distance_meters / NULLIF(duration_seconds, 0)
                ) * 3.6 AS average_speed_kmh
            FROM activities
            WHERE start_time_local IS NOT NULL
              AND substr(start_time_local, 1, 10) BETWEEN ? AND ?
              AND lower(COALESCE(activity_type, activity_name, '')) LIKE '%running%'
        )
        SELECT
            activity_date,
            AVG(average_hr) AS average_hr,
            AVG(average_speed_kmh) AS average_speed_kmh,
            AVG(distance_meters) / 1000.0 AS average_distance_km
        FROM runs
        WHERE average_hr IS NOT NULL AND average_speed_kmh > 0
        GROUP BY activity_date
        """,
        (start_date.isoformat(), end_date.isoformat()),
    ).fetchall()
    running_ratio_by_date = {
        str(row["activity_date"]): {
            "average_hr": float(row["average_hr"]),
            "average_speed_kmh": float(row["average_speed_kmh"]),
            "average_distance_km": _as_float(row["average_distance_km"]),
        }
        for row in running_ratio_rows
        if row["activity_date"]
    }
    strength_rows = connection.execute(
        """
        SELECT
            substr(a.start_time_local, 1, 10) AS activity_date,
            COALESCE(SUM(json_extract(exercise.value, '$.volume')), 0) / 1000.0
                AS volume_kilograms,
            COALESCE(SUM(json_extract(exercise.value, '$.sets')), 0) AS total_sets,
            COALESCE(SUM(json_extract(exercise.value, '$.reps')), 0) AS total_reps
        FROM activities AS a
        LEFT JOIN json_each(a.raw_json, '$.summarizedExerciseSets') AS exercise
        WHERE a.start_time_local IS NOT NULL
          AND substr(a.start_time_local, 1, 10) BETWEEN ? AND ?
          AND (
              lower(COALESCE(a.activity_type, '')) LIKE '%strength%'
              OR lower(COALESCE(a.activity_name, '')) LIKE '%strength%'
          )
        GROUP BY activity_date
        """,
        (start_date.isoformat(), end_date.isoformat()),
    ).fetchall()
    strength_by_date = {
        str(row["activity_date"]): {
            "volume": float(row["volume_kilograms"] or 0),
            "sets": int(row["total_sets"] or 0),
            "reps": int(row["total_reps"] or 0),
        }
        for row in strength_rows
        if row["activity_date"]
    }

    latest_run = connection.execute(
        """
        SELECT status, started_at, ended_at, days_requested, days_succeeded, error_message
        FROM sync_runs
        ORDER BY id DESC
        LIMIT 1
        """
    ).fetchone()

    first_tracked = first_tracked_date(connection)
    hr_zone_bounds = get_hr_zone_bounds(connection)
    correlation_notifications = load_correlation_notifications(connection)
    connection.close()

    if latest_run is None:
        summary_state = "ok" if available_days else "failed"
        last_import_at = None
        import_status_message = "Daily import scheduled · 06:00 local"
        import_error_detail = None
    else:
        raw_status = str(latest_run["status"])
        summary_state = "ok"
        if raw_status == "running":
            summary_state = "running"
        elif raw_status == "failed":
            summary_state = "failed"
        last_import_at = latest_run["ended_at"] or latest_run["started_at"]
        import_status_message = _import_status_message(
            state=summary_state,
            started_at=latest_run["started_at"],
            ended_at=latest_run["ended_at"],
            days_requested=latest_run["days_requested"],
            days_succeeded=latest_run["days_succeeded"],
            error_message=latest_run["error_message"],
        )
        import_error_detail = _import_error_detail(
            state=summary_state,
            ended_at=latest_run["ended_at"],
            error_message=latest_run["error_message"],
        )

    records: list[dict[str, Any]] = []
    for offset in range(days):
        current = start_date + timedelta(days=offset)
        date_key = current.isoformat()
        row = rows_by_date.get(date_key)
        metrics, coverage = _metric_payload(row)

        import_state = "ok"
        if row is None:
            import_state = "failed"
        if date_key == end_date.isoformat() and summary_state == "running":
            import_state = "running"
        elif (
            date_key == end_date.isoformat()
            and summary_state == "failed"
            and row is None
        ):
            import_state = "failed"

        predictors = {
            "steps": _as_int(row["steps"]) if row else None,
            "calories": _as_int(row["calories"]) if row else None,
            "stressAvg": _as_float(row["stress_avg"]) if row else None,
            "bodyBattery": _as_int(row["body_battery"]) if row else None,
            "runningKilometers": (
                running_kilometers_by_date.get(date_key, 0.0) if row else None
            ),
            "runningAverageHr": (
                running_ratio_by_date.get(date_key, {}).get("average_hr")
                if row
                else None
            ),
            "runningAverageSpeedKmh": (
                running_ratio_by_date.get(date_key, {}).get("average_speed_kmh")
                if row
                else None
            ),
            "runningAverageDistanceKm": (
                running_ratio_by_date.get(date_key, {}).get("average_distance_km")
                if row
                else None
            ),
            "hrToSpeedRatio": (
                running_ratio_by_date[date_key]["average_hr"]
                / running_ratio_by_date[date_key]["average_speed_kmh"]
                if row and date_key in running_ratio_by_date
                else None
            ),
            "strengthVolume": (
                strength_by_date.get(date_key, {}).get("volume", 0.0) if row else None
            ),
            "strengthSets": (
                strength_by_date.get(date_key, {}).get("sets", 0) if row else None
            ),
            "strengthReps": (
                strength_by_date.get(date_key, {}).get("reps", 0) if row else None
            ),
            "sleepSeconds": _as_int(row["sleep_seconds"]) if row else None,
            "vo2Max": _as_float(row["vo2max"]) if row else None,
            "avgHr1hBeforeSleep": (
                _as_float(row["avg_hr_1h_before_sleep"]) if row else None
            ),
            "sleepConsistency": sleep_consistency_by_source_date.get(date_key),
            "isTrainingDay": date_key in training_days,
            "zone0Minutes": _as_int(row["zone0_minutes"]) if row else None,
            "zone1Minutes": _as_int(row["zone1_minutes"]) if row else None,
            "zone2Minutes": _as_int(row["zone2_minutes"]) if row else None,
            "zone3Minutes": _as_int(row["zone3_minutes"]) if row else None,
            "zone4Minutes": _as_int(row["zone4_minutes"]) if row else None,
            "zone5Minutes": _as_int(row["zone5_minutes"]) if row else None,
        }
        predictors.update(
            {
                metric.dashboard_key: time_to_sleep_gap_by_dashboard_key[
                    metric.dashboard_key
                ].get(date_key)
                for metric in TIME_TO_SLEEP_GAP_METRICS
            }
        )
        records.append(
            {
                "date": date_key,
                "dayIndex": offset,
                "weekday": (current.weekday() + 1) % 7,
                "isTrainingDay": date_key in training_days,
                "importGap": row is None,
                "importState": import_state,
                "fellAsleepAt": _as_clock_time(row["fell_asleep_at"]) if row else None,
                "fellAsleepAtIso": (
                    str(row["fell_asleep_at"])
                    if row and row["fell_asleep_at"] is not None
                    else None
                ),
                "wokeUpAt": _as_clock_time(row["woke_up_at"]) if row else None,
                "wokeUpAtIso": (
                    str(row["woke_up_at"])
                    if row and row["woke_up_at"] is not None
                    else None
                ),
                "predictors": predictors,
                "metrics": metrics,
                "coverage": coverage,
            }
        )

    return {
        "records": records,
        "importStatus": {
            "state": summary_state,
            "lastImportAt": last_import_at,
            "message": import_status_message,
            "errorDetail": import_error_detail,
        },
        "meta": {
            "source": "sqlite",
            "days": days,
            "availableDays": available_days,
            "firstTrackedDate": first_tracked,
        },
        "hrZoneBounds": hr_zone_bounds,
        "notifications": {
            "correlations": correlation_notifications,
        },
    }


class ApiHandler(BaseHTTPRequestHandler):
    db_path: str = "/data/garmin.db"
    settings: ApiSettings | None = None
    import_job_manager = ImportJobManager()
    monthly_report_job_manager = MonthlyReportJobManager()
    monthly_report_service: MonthlyReportService | None = None

    def _send_operation(
        self,
        operation: Callable[[], Any],
        *,
        failure_log: str,
        failure_error: str,
        invalid_error: str | None = None,
        wrap: Callable[[Any], dict[str, Any]] | None = None,
    ) -> None:
        try:
            result = operation()
        except ValueError as exc:
            if invalid_error is not None:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": invalid_error, "details": str(exc)},
                )
                return
            logger.exception(failure_log)
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": failure_error, "details": str(exc)},
            )
            return
        except Exception as exc:  # pragma: no cover - runtime guard
            logger.exception(failure_log)
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": failure_error, "details": str(exc)},
            )
            return
        self._send_json(HTTPStatus.OK, wrap(result) if wrap else result)

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler signature
        parsed = urlparse(self.path)

        if parsed.path == "/api/health":
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if parsed.path == "/api/push/public-key":
            public_key = (
                self.settings.web_push_vapid_public_key if self.settings else ""
            )
            if not public_key:
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "Web Push is not configured"},
                )
                return
            self._send_json(HTTPStatus.OK, {"publicKey": public_key})
            return

        if parsed.path == "/api/dashboard":
            query = parse_qs(parsed.query)
            days = _parse_days(query)
            self._send_operation(
                lambda: _load_dashboard_payload(self.db_path, days),
                failure_log="Failed to build dashboard payload",
                failure_error="Failed to load dashboard data",
            )
            return

        if parsed.path == "/api/questions":
            self._send_operation(
                lambda: _load_questions_payload(self.db_path),
                failure_log="Failed to load question settings",
                failure_error="Failed to load question settings",
            )
            return

        if parsed.path == "/api/correlation/derived-predictors":
            self._send_operation(
                lambda: _load_derived_predictors_payload(self.db_path),
                failure_log="Failed to load derived predictors",
                failure_error="Failed to load derived predictors",
                wrap=lambda payload: {"definitions": payload},
            )
            return

        if parsed.path == "/api/correlation/values":
            query = parse_qs(parsed.query)
            self._send_operation(
                lambda: _load_correlation_range_payload(self.db_path, query),
                failure_log="Failed to load correlation values",
                failure_error="Failed to load correlation values",
                invalid_error="Invalid correlation range",
            )
            return

        if parsed.path == "/api/checkins":
            query = parse_qs(parsed.query)
            self._send_operation(
                lambda: _load_checkin_range_payload(self.db_path, query),
                failure_log="Failed to load check-ins",
                failure_error="Failed to load check-ins",
                invalid_error="Invalid check-in range",
            )
            return

        if parsed.path == "/api/dashboard-plots":
            self._send_operation(
                lambda: _load_dashboard_plots_payload(self.db_path),
                failure_log="Failed to load dashboard plot settings",
                failure_error="Failed to load dashboard plot settings",
                wrap=lambda payload: {"plots": payload},
            )
            return

        if parsed.path == "/api/checkin-reminder-settings":

            def load_reminder_settings() -> dict[str, Any]:
                dashboard_url = self.settings.dashboard_url if self.settings else ""
                return _load_checkin_reminder_settings_payload(
                    self.db_path,
                    dashboard_url,
                )

            self._send_operation(
                load_reminder_settings,
                failure_log="Failed to load check-in reminder settings",
                failure_error="Failed to load check-in reminder settings",
            )
            return

        if parsed.path == "/api/monthly-report-settings":
            self._send_operation(
                lambda: load_monthly_report_settings(self.db_path),
                failure_log="Failed to load monthly report settings",
                failure_error="Failed to load monthly report settings",
            )
            return

        if parsed.path == "/api/monthly-reports/status":
            payload = {
                **report_status(self.db_path),
                "job": self.monthly_report_job_manager.status(),
                "codex": codex_login_status(),
            }
            self._send_json(HTTPStatus.OK, payload)
            return

        if parsed.path.startswith("/api/monthly-reports/") and parsed.path.endswith(
            "/pdf"
        ):
            month_raw = (
                parsed.path.removeprefix("/api/monthly-reports/")
                .removesuffix("/pdf")
                .strip("/")
            )
            try:
                month = parse_report_month(month_raw)
                self._send_monthly_report_pdf(month)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if parsed.path == "/api/notification-preferences":
            self._send_operation(
                lambda: load_notification_preferences(self.db_path),
                failure_log="Failed to load notification preferences",
                failure_error="Failed to load notification preferences",
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler signature
        parsed = urlparse(self.path)
        if parsed.path == "/api/push/subscriptions":
            raw_payload = self._read_json_body()
            if raw_payload is None:
                return
            self._send_operation(
                lambda: save_push_subscription(self.db_path, raw_payload),
                failure_log="Failed to save push subscription",
                failure_error="Failed to save push subscription",
                invalid_error="Invalid push subscription payload",
                wrap=lambda created: {"subscribed": True, "created": created},
            )
            return

        if parsed.path == "/api/monthly-reports/generate":
            if self.monthly_report_service is None:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"error": "Monthly report service is not initialized"},
                )
                return
            raw_payload = self._read_json_body()
            if raw_payload is None:
                return
            try:
                month = parse_report_month(
                    raw_payload.get("month") if isinstance(raw_payload, dict) else None
                )
                send_email = (
                    raw_payload.get("sendEmail", False)
                    if isinstance(raw_payload, dict)
                    else False
                )
                if not isinstance(send_email, bool):
                    raise ValueError("sendEmail must be a boolean")
            except ValueError as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Invalid monthly report request", "details": str(exc)},
                )
                return
            if not self.monthly_report_job_manager.start(
                self.monthly_report_service, month, send_email=send_email
            ):
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {"error": "Monthly report generation already running"},
                )
                return
            self._send_json(
                HTTPStatus.ACCEPTED,
                {
                    "status": "accepted",
                    "month": month.strftime("%Y-%m"),
                    "sendEmail": send_email,
                },
            )
            return

        if parsed.path != "/api/import":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return

        if self.settings is None:
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "API settings are not initialized"},
            )
            return

        raw_payload = self._read_json_body()
        if raw_payload is None:
            return

        try:
            request = _parse_import_request(
                raw_payload,
            )
        except ValueError as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "Invalid import payload", "details": str(exc)},
            )
            return

        try:
            start_result = self.import_job_manager.start(
                settings=self.settings,
                request=request,
            )
        except Exception as exc:  # pragma: no cover - runtime guard
            logger.exception("Failed to start import job")
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "Failed to start import job", "details": str(exc)},
            )
            return

        if not start_result.accepted:
            if start_result.rejection_reason == "rate_limited":
                retry_at = (
                    start_result.retry_at.astimezone(_local_timezone()).isoformat()
                    if start_result.retry_at is not None
                    else None
                )
                retry_label = (
                    start_result.retry_at.astimezone(_local_timezone()).strftime(
                        "%a %d %b, %H:%M %Z"
                    )
                    if start_result.retry_at is not None
                    else None
                )
                self._send_json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    {
                        "error": "Garmin login rate-limited",
                        "details": (
                            "Garmin rejected the last login attempt with HTTP 429. "
                            f"Retry after {retry_label}."
                        ),
                        "retryAt": retry_at,
                    },
                )
                return
            self._send_json(
                HTTPStatus.CONFLICT,
                {"error": "Import already running"},
            )
            return

        logger.info(
            "Accepted import request mode=%s from=%s to=%s",
            request.mode,
            request.start_date.isoformat(),
            request.end_date.isoformat(),
        )
        self._send_json(
            HTTPStatus.ACCEPTED,
            {
                "status": "accepted",
                "mode": request.mode,
                "fromDate": request.start_date.isoformat(),
                "toDate": request.end_date.isoformat(),
                "days": (request.end_date - request.start_date).days + 1,
            },
        )

    def do_PUT(self) -> None:  # noqa: N802 - stdlib handler signature
        parsed = urlparse(self.path)

        raw_payload = self._read_json_body()
        if raw_payload is None:
            return

        if parsed.path == "/api/questions":
            self._send_operation(
                lambda: _save_question_settings(self.db_path, raw_payload),
                failure_log="Failed to save question settings",
                failure_error="Failed to save question settings",
                invalid_error="Invalid question settings payload",
            )
            return

        if parsed.path == "/api/checkins":
            self._send_operation(
                lambda: _save_checkin_payload(self.db_path, raw_payload),
                failure_log="Failed to save check-in",
                failure_error="Failed to save check-in",
                invalid_error="Invalid check-in payload",
                wrap=lambda payload: {"entry": payload},
            )
            return

        if parsed.path == "/api/checkin-drafts":
            self._send_operation(
                lambda: _save_checkin_draft_payload(self.db_path, raw_payload),
                failure_log="Failed to save check-in draft",
                failure_error="Failed to save check-in draft",
                invalid_error="Invalid check-in draft payload",
                wrap=lambda payload: {"draft": payload},
            )
            return

        if parsed.path == "/api/notifications/correlations":
            notification_ids = (
                raw_payload.get("ids") if isinstance(raw_payload, dict) else raw_payload
            )
            if not isinstance(notification_ids, list) or not all(
                isinstance(item, str) and item for item in notification_ids
            ):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Invalid notification ids payload"},
                )
                return
            self._send_operation(
                lambda: dismiss_correlation_notifications(
                    self.db_path,
                    notification_ids,
                ),
                failure_log="Failed to dismiss correlation notifications",
                failure_error="Failed to dismiss correlation notifications",
                wrap=lambda payload: {"correlations": payload},
            )
            return

        if parsed.path == "/api/correlation/derived-predictors":
            definitions_payload = (
                raw_payload.get("definitions")
                if isinstance(raw_payload, dict)
                else raw_payload
            )
            self._send_operation(
                lambda: _save_derived_predictors_payload(
                    self.db_path,
                    definitions_payload,
                ),
                failure_log="Failed to save derived predictors",
                failure_error="Failed to save derived predictors",
                invalid_error="Invalid derived predictors payload",
                wrap=lambda payload: {"definitions": payload},
            )
            return

        if parsed.path == "/api/dashboard-plots":
            plots_payload = (
                raw_payload.get("plots")
                if isinstance(raw_payload, dict)
                else raw_payload
            )
            self._send_operation(
                lambda: _save_dashboard_plots_payload(
                    self.db_path,
                    plots_payload,
                ),
                failure_log="Failed to save dashboard plot settings",
                failure_error="Failed to save dashboard plot settings",
                invalid_error="Invalid dashboard plot settings payload",
                wrap=lambda payload: {"plots": payload},
            )
            return

        if parsed.path == "/api/checkin-reminder-settings":
            settings_payload = (
                raw_payload.get("settings")
                if isinstance(raw_payload, dict) and "settings" in raw_payload
                else raw_payload
            )
            self._send_operation(
                lambda: _save_checkin_reminder_settings_payload(
                    self.db_path,
                    settings_payload,
                    self.settings.dashboard_url if self.settings else "",
                ),
                failure_log="Failed to save check-in reminder settings",
                failure_error="Failed to save check-in reminder settings",
                invalid_error="Invalid check-in reminder settings payload",
            )
            return

        if parsed.path == "/api/monthly-report-settings":
            settings_payload = (
                raw_payload.get("settings")
                if isinstance(raw_payload, dict) and "settings" in raw_payload
                else raw_payload
            )
            self._send_operation(
                lambda: save_monthly_report_settings(self.db_path, settings_payload),
                failure_log="Failed to save monthly report settings",
                failure_error="Failed to save monthly report settings",
                invalid_error="Invalid monthly report settings payload",
            )
            return

        if parsed.path == "/api/notification-preferences":
            preferences_payload = (
                raw_payload.get("preferences")
                if isinstance(raw_payload, dict) and "preferences" in raw_payload
                else raw_payload
            )
            self._send_operation(
                lambda: save_notification_preferences(
                    self.db_path, preferences_payload
                ),
                failure_log="Failed to save notification preferences",
                failure_error="Failed to save notification preferences",
                invalid_error="Invalid notification preferences payload",
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_DELETE(self) -> None:  # noqa: N802 - stdlib handler signature
        parsed = urlparse(self.path)
        if parsed.path != "/api/push/subscriptions":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return

        raw_payload = self._read_json_body()
        if raw_payload is None:
            return
        self._send_operation(
            lambda: delete_push_subscription(self.db_path, raw_payload),
            failure_log="Failed to delete push subscription",
            failure_error="Failed to delete push subscription",
            invalid_error="Invalid push subscription removal payload",
            wrap=lambda removed: {"subscribed": False, "removed": removed},
        )

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        logger.info("API %s - %s", self.address_string(), format % args)

    def _read_json_body(self) -> Any | None:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing request body"})
            return None
        try:
            length = int(length_header)
        except ValueError:
            self._send_json(
                HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length header"}
            )
            return None
        if length <= 0:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Empty request body"})
            return None

        raw_bytes = self.rfile.read(length)
        try:
            return json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "Request body must be valid JSON"},
            )
            return None

    def _send_monthly_report_pdf(self, month: date) -> None:
        connection = connect_db(self.db_path)
        try:
            init_db(connection)
            row = connection.execute(
                "SELECT pdf_path FROM monthly_reports WHERE report_month = ?",
                (month.strftime("%Y-%m"),),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Monthly report not found"})
            return
        pdf_path = Path(str(row["pdf_path"]))
        if not pdf_path.is_file():
            self._send_json(
                HTTPStatus.NOT_FOUND, {"error": "Monthly report file is missing"}
            )
            return
        data = pdf_path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Disposition", f'inline; filename="{pdf_path.name}"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        try:
            self.end_headers()
            self.wfile.write(data)
        except OSError as exc:
            if isinstance(
                exc, (BrokenPipeError, ConnectionResetError)
            ) or exc.errno in {
                errno.EPIPE,
                errno.ECONNRESET,
            }:
                logger.info("Client disconnected before response completed")
                return
            raise


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SQLite API server for dashboard data")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", default=8000, type=int)
    parser.add_argument("--db-path", default=None)
    return parser.parse_args()


def _build_settings() -> ApiSettings:
    args = _parse_args()
    env_settings = load_settings(require_garmin_credentials=True)
    db_path = args.db_path or env_settings.db_path
    return ApiSettings(
        db_path=db_path,
        host=args.host,
        port=args.port,
        garmin_email=env_settings.garmin_email,
        garmin_password=env_settings.garmin_password,
        garmin_tokenstore=env_settings.garmin_tokenstore,
        dashboard_url=env_settings.dashboard_url,
        smtp_host=env_settings.smtp_host,
        smtp_port=env_settings.smtp_port,
        smtp_user=env_settings.smtp_user,
        smtp_pass=env_settings.smtp_pass,
        timezone=env_settings.timezone,
        web_push_vapid_public_key=env_settings.web_push_vapid_public_key,
        web_push_vapid_private_key=env_settings.web_push_vapid_private_key,
        web_push_vapid_subject=env_settings.web_push_vapid_subject,
        monthly_reports_dir=env_settings.monthly_reports_dir,
        codex_report_timeout_seconds=env_settings.codex_report_timeout_seconds,
    )


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    try:
        settings = _build_settings()
    except SettingsError as exc:
        logger.error(str(exc))
        return 1

    handler = ApiHandler
    handler.db_path = settings.db_path
    handler.settings = settings
    monthly_report_service = MonthlyReportService(
        MonthlyReportServiceSettings(
            db_path=settings.db_path,
            garmin_email=settings.garmin_email,
            garmin_password=settings.garmin_password,
            garmin_tokenstore=settings.garmin_tokenstore,
            smtp_host=settings.smtp_host,
            smtp_port=settings.smtp_port,
            smtp_user=settings.smtp_user,
            smtp_pass=settings.smtp_pass,
            recipient_email=settings.garmin_email,
            reports_dir=settings.monthly_reports_dir,
            codex_timeout_seconds=settings.codex_report_timeout_seconds,
        )
    )
    handler.monthly_report_service = monthly_report_service
    reminder_service = CheckinReminderService(
        ReminderServiceSettings(
            db_path=settings.db_path,
            smtp_host=settings.smtp_host,
            smtp_port=settings.smtp_port,
            smtp_user=settings.smtp_user,
            smtp_pass=settings.smtp_pass,
            recipient_email=settings.garmin_email,
            dashboard_url=settings.dashboard_url,
            web_push_vapid_private_key=settings.web_push_vapid_private_key,
            web_push_vapid_subject=settings.web_push_vapid_subject,
        )
    )
    reminder_service.start()
    monthly_report_service.start()

    try:
        with ThreadingHTTPServer((settings.host, settings.port), handler) as server:
            logger.info(
                "Dashboard API listening on %s:%s (db=%s)",
                settings.host,
                settings.port,
                settings.db_path,
            )
            server.serve_forever()
    finally:
        monthly_report_service.stop()
        reminder_service.stop()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
