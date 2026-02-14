"""
content_hash.py - Single source of truth for notice content_hash.
Used for deduplication (college_key | normalized title | url | date).
"""

import hashlib
import re
from datetime import datetime
from typing import Optional


def content_hash(
    college_key: str,
    title: str,
    url: str,
    published_at: Optional[datetime],
) -> str:
    """
    Generate a stable hash for a notice (deduplication).
    Title is normalized (quotes/brackets removed, whitespace collapsed, lowercased).
    URL is rstrip('/'). Date is YYYY-MM-DD only.
    """
    url = url.rstrip("/")
    date_str = published_at.strftime("%Y-%m-%d") if published_at else ""
    title_normalized = re.sub(r'[\'\"\[\]''"""]', '', (title or ''))
    title_normalized = re.sub(r"\s+", " ", title_normalized.lower().strip())
    base = f"{college_key}|{title_normalized}|{url}|{date_str}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()
