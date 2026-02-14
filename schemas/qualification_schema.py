"""
qualification_schema.py - Pydantic models and validators for AI-extracted
qualification_ai and start_at_ai/end_at_ai. Used before saving to DB to
reduce hallucination and invalid data.
"""

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict

logger = logging.getLogger(__name__)

# Reasonable date range for notices (1990-01-01 to now + 10 years)
_MIN_DATE = datetime(1990, 1, 1, tzinfo=timezone.utc)


def _max_future_date() -> datetime:
    from datetime import datetime as dt, timezone as tz
    now = dt.now(tz.utc)
    return dt(now.year + 10, 12, 31, tzinfo=tz.utc)


class QualificationsInner(BaseModel):
    model_config = ConfigDict(extra="ignore")
    gpa_min: Optional[str] = None
    grade_level: Optional[str] = None
    income_status: Optional[str] = None
    department: Optional[str] = None
    language_requirements_text: Optional[str] = None
    military_service: Optional[str] = None
    gender: Optional[str] = None
    other: Optional[str] = None


class QualificationAISchema(BaseModel):
    model_config = ConfigDict(extra="ignore")
    qualifications: Optional[QualificationsInner] = None
    target_audience_raw: Optional[str] = None
    key_date_type: Optional[str] = None
    key_date: Optional[str] = None


def validate_qualification_ai(data: dict) -> dict | None:
    """
    Validate AI-extracted qualification JSON. Returns validated dict for
    DB storage, or None if validation fails (caller may then store null
    or skip).
    """
    if not data or not isinstance(data, dict):
        return None
    if data.get("error"):
        return None
    try:
        model = QualificationAISchema.model_validate(data)
        return model.model_dump(mode="json")
    except Exception as e:
        logger.warning("qualification_ai validation failed: %s", e)
        return None


def validate_ai_dates(
    start_at: Any,
    end_at: Any,
    ensure_utc_fn: Optional[Any] = None,
) -> tuple[datetime | None, datetime | None]:
    """
    Parse and clamp start_at_ai, end_at_ai to a reasonable range.
    Returns (start_at_utc, end_at_utc); out-of-range values become None.
    """
    if ensure_utc_fn is None:
        from calendar_utils import ensure_utc_datetime
        ensure_utc_fn = ensure_utc_datetime
    start_utc = ensure_utc_fn(start_at) if start_at is not None else None
    end_utc = ensure_utc_fn(end_at) if end_at is not None else None
    max_future = _max_future_date()
    if start_utc is not None and (start_utc < _MIN_DATE or start_utc > max_future):
        logger.debug("start_at_ai out of range: %s", start_utc)
        start_utc = None
    if end_utc is not None and (end_utc < _MIN_DATE or end_utc > max_future):
        logger.debug("end_at_ai out of range: %s", end_utc)
        end_utc = None
    return (start_utc, end_utc)
