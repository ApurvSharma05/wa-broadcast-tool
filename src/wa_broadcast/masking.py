"""Helpers for masking phone numbers and contact identifiers in logs/output."""

from __future__ import annotations

import re

_DIGIT_RUN_RE = re.compile(r"\+?\d[\d\s\-()]{5,}\d")
_JID_RE = re.compile(r"(\d+)@(s\.whatsapp\.net|lid|g\.us|broadcast)")


def mask_number(value: str | None) -> str:
    """Mask a phone number or WhatsApp JID, keeping only country prefix/tail hint."""
    if not value:
        return "<empty>"
    raw = value.strip()
    if "@" in raw:
        local, domain = raw.split("@", 1)
        return f"{mask_number(local)}@{domain}"
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) <= 4:
        return "*" * len(digits) if digits else "<masked>"
    prefix = "+" if raw.startswith("+") else ""
    if len(digits) >= 10:
        return f"{prefix}{'*' * (len(digits) - 4)}{digits[-4:]}"
    return f"{prefix}{'*' * (len(digits) - 2)}{digits[-2:]}"


def mask_text(text: str) -> str:
    """Redact any phone-number-like runs or JIDs inside free-form log text."""
    out = _JID_RE.sub(lambda m: f"{mask_number(m.group(1))}@{m.group(2)}", text)
    out = _DIGIT_RUN_RE.sub(lambda m: mask_number(m.group(0)), out)
    return out


def describe_name_shape(name: str | None) -> str:
    """Return a non-identifying description of a contact display name."""
    if not name or not name.strip():
        return "empty"
    s = name.strip()
    has_alnum = any(ch.isalnum() for ch in s)
    has_ascii = all(ord(ch) < 128 for ch in s)
    if not has_alnum:
        return f"symbol_or_emoji(len={len(s)})"
    return f"{'ascii' if has_ascii else 'unicode'}(len={len(s)})"
