"""Phase 4/5: Dry-run planner, safety guards, and safe broadcast-list creator.

HARD GUARANTEES:
- Create lists only. Never type, send, or forward any message.
- Never call uiautomator2 send_keys()/set_input_ime()/hide_keyboard()/clear_text()
  so assets/u2.apk is never installed via `pm install`.
- Mask phone numbers in all logs and stdout output.
- Stop immediately on any unexpected screen, warning, or restriction notice.
"""

from __future__ import annotations

import csv
import os
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .checkpoint import CheckpointStore
from .config import (
    BROADCAST_HOME_ACTIVITY,
    BROADCAST_PICKER_ACTIVITY,
    HOME_ACTIVITY,
    SELECTORS,
    WHATSAPP_PACKAGE,
    find_adb,
)
from .masking import describe_name_shape, mask_number

SELECTED_COUNTER_RE = re.compile(r"^(\d+)\s+of\s+(\d+)\s+selected$", re.IGNORECASE)

# Any visible text matching these phrases halts automation immediately.
RESTRICTION_PHRASES = (
    "account is banned",
    "this account can't use whatsapp",
    "temporarily restricted",
    "account restricted",
    "your account has been",
    "too many broadcast",
    "limit reached",
    "try again later",
    "something went wrong",
    "verify your phone number",
    "spam",
    "suspicious activity",
)

EXPECTED_ACTIVITIES = {
    HOME_ACTIVITY,
    BROADCAST_HOME_ACTIVITY,
    BROADCAST_PICKER_ACTIVITY,
}


class SafetyStopError(RuntimeError):
    """Raised immediately when an unexpected screen, warning, or restriction is detected."""


@dataclass(frozen=True)
class ManifestEntry:
    number: str
    display_name: str
    list_id: str
    status: str


@dataclass(frozen=True)
class ListPlan:
    list_id: str
    total_in_manifest: int
    already_completed: int
    to_select: list[ManifestEntry]
    already_done_list: bool


def load_manifest(manifest_path: Path) -> list[ManifestEntry]:
    with manifest_path.open("r", encoding="utf-8", newline="") as fh:
        entries = [
            ManifestEntry(
                number=(r.get("number") or "").strip(),
                display_name=(r.get("display_name") or "").strip(),
                list_id=(r.get("list_id") or "").strip(),
                status=(r.get("status") or "pending").strip(),
            )
            for r in csv.DictReader(fh)
        ]
    # Validate global uniqueness before doing anything.
    seen: set[str] = set()
    for e in entries:
        if not e.number or not e.list_id:
            raise ValueError("Manifest contains row with missing number or list_id.")
        if e.number in seen:
            raise ValueError(f"Duplicate number in manifest: {mask_number(e.number)}")
        seen.add(e.number)
    return entries


def build_execution_plan(
    entries: list[ManifestEntry],
    checkpoint: CheckpointStore,
    list_filter: set[str] | None = None,
    limit_contacts: int | None = None,
) -> list[ListPlan]:
    """Compute idempotent list-creation plans excluding already-completed lists/numbers."""
    grouped: dict[str, list[ManifestEntry]] = defaultdict(list)
    for e in entries:
        if list_filter and e.list_id not in list_filter:
            continue
        grouped[e.list_id].append(e)

    plans: list[ListPlan] = []
    for lid in sorted(grouped.keys()):
        items = grouped[lid]
        done_list = checkpoint.is_list_done(lid)
        if done_list:
            plans.append(
                ListPlan(
                    list_id=lid,
                    total_in_manifest=len(items),
                    already_completed=len(items),
                    to_select=[],
                    already_done_list=True,
                )
            )
            continue
        remaining = [it for it in items if it.number not in checkpoint.completed_numbers]
        already = len(items) - len(remaining)
        if limit_contacts is not None:
            remaining = remaining[:limit_contacts]
        plans.append(
            ListPlan(
                list_id=lid,
                total_in_manifest=len(items),
                already_completed=already,
                to_select=remaining,
                already_done_list=False,
            )
        )
    return plans


def select_pilot_entries(
    entries: list[ManifestEntry],
    count: int = 5,
    list_id: str = "BC01",
    row_indices_1based: list[int] | None = None,
) -> list[ManifestEntry]:
    """Select pilot entries cleanly (by 1-based manifest rows or first N unambiguous in list_id)."""
    if row_indices_1based:
        chosen: list[ManifestEntry] = []
        for idx in row_indices_1based:
            if idx < 1 or idx > len(entries):
                raise ValueError(f"Pilot row index {idx} out of range (1..{len(entries)})")
            chosen.append(entries[idx - 1])
        return chosen

    name_counts: dict[str, int] = defaultdict(int)
    for e in entries:
        name_counts[e.display_name.strip().lower()] += 1

    # Prefer unique, ASCII/clean names from list_id so pilot tests clean exact matching first.
    pool = [
        e for e in entries
        if e.list_id == list_id and name_counts[e.display_name.strip().lower()] == 1
    ]
    if len(pool) < count:
        pool = [e for e in entries if e.list_id == list_id]
    return pool[:count]


def parse_selected_counter(text: str) -> tuple[int, int] | None:
    """Parse WhatsApp picker counter string like '5 of 256 selected'."""
    m = SELECTED_COUNTER_RE.match((text or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def detect_restriction_text(visible_texts: list[str]) -> str | None:
    """Return the matched restriction keyword if any warning/ban text is visible."""
    for txt in visible_texts:
        low = (txt or "").lower()
        for phrase in RESTRICTION_PHRASES:
            if phrase in low:
                return phrase
    return None


def format_dry_run_report(plans: list[ListPlan], is_pilot: bool = False) -> str:
    """Return masked human-readable dry-run report (never prints full numbers or names)."""
    mode = "PILOT DRY-RUN" if is_pilot else "DRY-RUN"
    lines = [
        f"=== {mode} (no device connection, no taps, no messages) ===",
        f"Total lists in plan: {len(plans)}",
    ]
    total_to_add = 0
    for p in plans:
        if p.already_done_list:
            lines.append(
                f"  {p.list_id}: SKIP (already checkpointed as done, {p.total_in_manifest} contacts)"
            )
            continue
        lines.append(
            f"  {p.list_id}: select {len(p.to_select)} / {p.total_in_manifest} "
            f"(already checkpointed: {p.already_completed})"
        )
        total_to_add += len(p.to_select)
        preview = p.to_select[:5]
        for idx, entry in enumerate(preview, 1):
            lines.append(
                f"    [{idx}] {mask_number(entry.number)} ({describe_name_shape(entry.display_name)})"
            )
        if len(p.to_select) > 5:
            lines.append(f"    ... ({len(p.to_select) - 5} more)")
    lines.append(f"Total contacts scheduled to select: {total_to_add}")
    lines.append(
        "Safety checks armed: u2.apk push-only (no pm install), no send_keys/IME, "
        "exact 1-row match check, pre-confirm counter check, restriction halt."
    )
    return "\n".join(lines)


def connect_u2_safe(adb_path: str | None = None, serial: str | None = None):
    """Connect via uiautomator2 reusing the resolved adb executable (via find_adb()).

    NOTE: Only pushes assets/u2.apk to /data/local/tmp/u2.apk and runs app_process.
    Never calls set_input_ime() / send_keys() / clear_text() / hide_keyboard().
    """
    resolved_adb = find_adb(adb_path)
    os.environ["ADBUTILS_ADB_PATH"] = resolved_adb
    import uiautomator2 as u2  # lazy import so dry-run works without touching adb

    d = u2.connect_usb(serial) if serial else u2.connect_usb()
    return d


def assert_safe_screen(d, allowed_activities: set[str] | None = None) -> tuple[str, str]:
    """Verify foreground package/activity is expected and no warning/restriction text shows."""
    cur = d.app_current()
    pkg = cur.get("package", "")
    act = cur.get("activity", "")
    allowed = allowed_activities if allowed_activities is not None else EXPECTED_ACTIVITIES
    if pkg != WHATSAPP_PACKAGE:
        raise SafetyStopError(f"Unexpected foreground package: {pkg!r} (activity={act!r})")
    if allowed and act not in allowed and not any(act.endswith(a.split(".")[-1]) for a in allowed):
        raise SafetyStopError(f"Unexpected foreground activity: {act!r}")

    # Inspect visible text nodes for restriction/warning banners.
    texts: list[str] = []
    for node in d.xpath("//android.widget.TextView").all():
        t = node.attrib.get("text", "")
        if t:
            texts.append(t)
    hit = detect_restriction_text(texts)
    if hit:
        raise SafetyStopError(f"Detected warning/restriction phrase on screen: {hit!r}")
    return pkg, act


def read_picker_selected_count(d) -> tuple[int, int] | None:
    """Read '(selected, max_allowed)' from the picker toolbar counter."""
    toolbar = d(resourceId=SELECTORS.toolbar)
    if not toolbar.exists:
        return None
    for child in toolbar.child(className="android.widget.TextView"):
        txt = child.info.get("text", "") or ""
        parsed = parse_selected_counter(txt)
        if parsed is not None:
            return parsed
    return None
