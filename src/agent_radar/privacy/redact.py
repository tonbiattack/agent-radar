"""Best-effort redaction before text is stored or sent anywhere.

Regex-based redaction is a safety net, not a guarantee. See README limitations.
"""

from __future__ import annotations

import re
from typing import Any

from ..config import PrivacyConfig

REDACTED = "[REDACTED]"

_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|token)"
    r"\b\s*[:=]\s*([\"']?)([^\s\"']+)\2"
)
_TOKEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{10,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
]
_EMAIL_PATTERN = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
_PHONE_PATTERN = re.compile(r"(?<![\w+])\+?\(?\d[\d\s().-]{7,}\d(?!\w)")


def _replace_assignment(match: re.Match[str]) -> str:
    return f"{match.group(1)}=[REDACTED]"


def _replace_phone(match: re.Match[str]) -> str:
    value = match.group(0)
    digits = re.sub(r"\D", "", value)
    if len(digits) < 10:
        return value
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return value
    return REDACTED


def _replace_extra(match: re.Match[str]) -> str:
    return REDACTED


def redact_text(text: str, config: PrivacyConfig) -> tuple[str, dict[str, int]]:
    """Return redacted text and counts by pattern name. Never raises on regex failure."""
    counts: dict[str, int] = {}
    try:
        current = text
        current, count = _SECRET_ASSIGNMENT.subn(_replace_assignment, current)
        if count:
            counts["secret_assignment"] = counts.get("secret_assignment", 0) + count
        for name, pattern in _TOKEN_PATTERNS:
            current, count = pattern.subn(REDACTED, current)
            if count:
                counts[name] = counts.get(name, 0) + count
        if config.redact_emails:
            current, count = _EMAIL_PATTERN.subn(REDACTED, current)
            if count:
                counts["email"] = counts.get("email", 0) + count
        if config.redact_phone_numbers:
            phone_count = 0

            def _sub_phone(match: re.Match[str]) -> str:
                nonlocal phone_count
                replacement = _replace_phone(match)
                if replacement != match.group(0):
                    phone_count += 1
                return replacement

            current = _PHONE_PATTERN.sub(_sub_phone, current)
            if phone_count:
                counts["phone"] = counts.get("phone", 0) + phone_count
        for index, raw_pattern in enumerate(config.extra_redaction_patterns):
            pattern = re.compile(raw_pattern)
            current, count = pattern.subn(_replace_extra, current)
            if count:
                counts[f"extra_{index}"] = counts.get(f"extra_{index}", 0) + count
        return current, counts
    except Exception:
        # Fail closed: never store raw text when redaction itself fails.
        return REDACTED, {"redaction_failure": 1}


def redact_data(value: Any, config: PrivacyConfig) -> tuple[Any, dict[str, int]]:
    """Recursively redact strings inside JSON-like metadata."""
    totals: dict[str, int] = {}
    if isinstance(value, str):
        redacted, counts = redact_text(value, config)
        return redacted, counts
    if isinstance(value, list):
        result = []
        for item in value:
            redacted_item, counts = redact_data(item, config)
            result.append(redacted_item)
            for key, count in counts.items():
                totals[key] = totals.get(key, 0) + count
        return result, totals
    if isinstance(value, dict):
        result_dict = {}
        for key, item in value.items():
            redacted_item, counts = redact_data(item, config)
            result_dict[str(key)] = redacted_item
            for key_name, count in counts.items():
                totals[key_name] = totals.get(key_name, 0) + count
        return result_dict, totals
    return value, totals
