"""Phase 5 (snapshot-backed sequential mode): unified locate()-driven list creator.

Architecture:
1. `scan`: Read-only full-picker scan saved to local gitignored `checkpoints/picker_snapshot.json`
   with `(index, name, enabled, disabled_reason, section)`.
2. `test-jumps`: Dry-run that only jumps to each BC01..BC08 boundary using `contacts_fast_scroller`
   + `locate()` (zero contact taps).
3. `create-seq`: Uses one unified `locate(vis, snap)` function for alignment, jumping,
   chip-bar shift handling, and resume.
   - `want = set(enabled_indices_for_slice)`, `picked = set()`.
   - Disabled rows never enter `want`, so repeated names / disabled rows on boundaries need no
     special-case logic.
   - Taps left side of each row (`x = row.bounds[0] + min(300, width // 3)`), clear of Create FAB,
     and still skips rows overlapping `next_btn_bounds` until scrolled clear.
   - `wait_until_checked()` re-reads only — never re-taps.
   - Saves `pending` BEFORE tapping Create, renames to BC01.., verifies Info recipient count +
     name multiset against that slice's snapshot names, then saves `created`/`verified`.
   - `--stay-awake` records and restores `stay_on_while_plugged_in` in a `finally:` block.

HARD GUARANTEES: Create/rename lists only. Never type, send, or forward messages.
Never call send_keys/set_input_ime/hide_keyboard/clear_text (zero pm install).
"""

from __future__ import annotations

import csv
import json
import re
import time
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import (
    DEFAULT_LIST_SIZE,
    LIST_PREFIX,
    SELECTORS,
    WHATSAPP_PACKAGE,
)
from .creator import (
    SafetyStopError,
    connect_u2_safe,
    detect_restriction_text,
    parse_selected_counter,
)

_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
_RECIPIENTS_RE = re.compile(r"^(\d+)\s+recipients?$", re.IGNORECASE)
_CHECKMARK_RID = "com.whatsapp:id/selection_check_mark"
_STATUS_RID = "com.whatsapp:id/chat_able_contacts_row_status"
_INVITE_BTN_RID = "com.whatsapp:id/invite_btn"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class VisibleRow:
    name: str
    checked: bool
    has_check_mark: bool
    enabled: bool
    bounds: tuple[int, int, int, int]
    disabled_reason: str = ""
    section: str = ""

    @property
    def is_selected(self) -> bool:
        return self.checked or self.has_check_mark

    @property
    def top_y(self) -> int:
        return self.bounds[1]

    @property
    def center_y(self) -> int:
        return (self.bounds[1] + self.bounds[3]) // 2

    @property
    def safe_tap_point(self) -> tuple[int, int]:
        """Left-side tap point safely clear of the bottom-right Create FAB."""
        x1, _, x2, _ = self.bounds
        return x1 + min(300, max(60, (x2 - x1) // 3)), self.center_y

    @property
    def height(self) -> int:
        return self.bounds[3] - self.bounds[1]


@dataclass(frozen=True)
class ParsedPickerScreen:
    selected_count: int | None
    max_allowed: int | None
    list_bounds: tuple[int, int, int, int] | None
    scroller_bounds: tuple[int, int, int, int] | None
    next_btn_bounds: tuple[int, int, int, int] | None
    headers: list[tuple[str, int]]
    rows: list[VisibleRow]
    texts: list[str]
    has_end_padding: bool
    saw_invite_section: bool = False


@dataclass(frozen=True)
class SnapshotRow:
    index: int
    name: str
    enabled: bool
    disabled_reason: str
    section: str

    def to_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "name": self.name,
            "enabled": self.enabled,
            "disabled_reason": self.disabled_reason,
            "section": self.section,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> SnapshotRow:
        return cls(
            index=int(data["index"]),  # type: ignore[arg-type]
            name=str(data["name"]),
            enabled=bool(data["enabled"]),
            disabled_reason=str(data.get("disabled_reason", "")),
            section=str(data.get("section", "")),
        )


@dataclass(frozen=True)
class ListSlice:
    list_id: str
    enabled_indices: list[int]
    disabled_indices: list[int]
    span_start: int
    span_end: int

    @property
    def target_count(self) -> int:
        return len(self.enabled_indices)

    def to_dict(self) -> dict[str, object]:
        return {
            "list_id": self.list_id,
            "span_start": self.span_start,
            "span_end": self.span_end,
            "target_count": self.target_count,
            "disabled_count": len(self.disabled_indices),
            "enabled_indices": self.enabled_indices,
            "disabled_indices": self.disabled_indices,
        }


def parse_bounds(bounds_str: str) -> tuple[int, int, int, int] | None:
    m = _BOUNDS_RE.match((bounds_str or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))


def rects_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int], pad: int = 8) -> bool:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b[0] - pad, b[1] - pad, b[2] + pad, b[3] + pad
    return not (ax2 <= bx1 or ax1 >= bx2 or ay2 <= by1 or ay1 >= by2)


def _classify_disabled(status_txt: str) -> str:
    low = status_txt.lower()
    if "business" in low and "broadcast" in low:
        return "business_not_broadcastable"
    if "block" in low:
        return "blocked"
    return "row_disabled"


def _is_blocked_status(status_txt: str) -> bool:
    low = status_txt.lower()
    return "blocked" in low and "unblock" in low


def parse_picker_hierarchy(xml_text: str) -> ParsedPickerScreen:
    root = ET.fromstring(xml_text)
    selected_count: int | None = None
    max_allowed: int | None = None
    list_bounds: tuple[int, int, int, int] | None = None
    scroller_bounds: tuple[int, int, int, int] | None = None
    next_btn_bounds: tuple[int, int, int, int] | None = None
    headers: list[tuple[str, int]] = []
    rows: list[VisibleRow] = []
    texts: list[str] = []

    for node in root.iter("node"):
        rid = node.attrib.get("resource-id", "")
        txt = node.attrib.get("text", "")
        if txt and rid not in (SELECTORS.picker_row_name, _STATUS_RID):
            texts.append(txt)
        if rid == SELECTORS.toolbar:
            for ch in node.iter("node"):
                if ch.attrib.get("class") == "android.widget.TextView":
                    parsed = parse_selected_counter(ch.attrib.get("text", ""))
                    if parsed is not None:
                        selected_count, max_allowed = parsed
        elif rid == SELECTORS.picker_list:
            list_bounds = parse_bounds(node.attrib.get("bounds", ""))
        elif rid == SELECTORS.picker_fast_scroller:
            scroller_bounds = parse_bounds(node.attrib.get("bounds", ""))
        elif rid == SELECTORS.picker_confirm_button:
            next_btn_bounds = parse_bounds(node.attrib.get("bounds", ""))
        elif rid == SELECTORS.picker_section_header:
            hb = parse_bounds(node.attrib.get("bounds", ""))
            if hb is not None and txt.strip():
                headers.append((txt.strip(), hb[1]))

    headers_sorted = sorted(headers, key=lambda h: h[1])
    saw_invite_section = any("invite to whatsapp" in h.lower() for h, _ in headers_sorted)
    for node in root.iter("node"):
        if node.attrib.get("resource-id") != SELECTORS.picker_row_container:
            continue
        b = parse_bounds(node.attrib.get("bounds", ""))
        if b is None:
            continue
        name = ""
        status_txt = ""
        has_check_mark = False
        is_invite_row = False
        for ch in node.iter("node"):
            crid = ch.attrib.get("resource-id", "")
            if crid == SELECTORS.picker_row_name:
                name = (ch.attrib.get("text") or "").strip()
            elif crid == _STATUS_RID:
                status_txt = (ch.attrib.get("text") or "").strip()
            elif crid == _CHECKMARK_RID:
                has_check_mark = True
            elif crid == _INVITE_BTN_RID:
                is_invite_row = True
        if is_invite_row:
            saw_invite_section = True
            continue
        checked = node.attrib.get("checked", "false").lower() == "true"
        enabled = node.attrib.get("enabled", "true").lower() != "false"
        # WhatsApp renders blocked contacts as enabled="true" with status "Blocked. Tap to unblock".
        # Tapping them opens an Unblock dialog — treat them as disabled so we never unblock anyone.
        if enabled and _is_blocked_status(status_txt):
            enabled = False
        sec = ""
        for h_txt, h_y in headers_sorted:
            if h_y <= b[1]:
                sec = h_txt
        rows.append(
            VisibleRow(
                name=name,
                checked=checked,
                has_check_mark=has_check_mark,
                enabled=enabled,
                bounds=b,
                disabled_reason="" if enabled else _classify_disabled(status_txt),
                section=sec,
            )
        )

    has_end_padding = bool(list_bounds is not None and rows and rows[-1].bounds[3] < list_bounds[3] - 120)
    return ParsedPickerScreen(
        selected_count=selected_count,
        max_allowed=max_allowed,
        list_bounds=list_bounds,
        scroller_bounds=scroller_bounds,
        next_btn_bounds=next_btn_bounds,
        headers=headers_sorted,
        rows=rows,
        texts=texts,
        has_end_padding=has_end_padding,
        saw_invite_section=saw_invite_section,
    )


def filter_full_rows(screen: ParsedPickerScreen, min_height: int = 160) -> list[VisibleRow]:
    if screen.list_bounds is None:
        return [r for r in screen.rows if r.height >= min_height and r.name]
    _, top, _, bottom = screen.list_bounds
    return [
        r for r in screen.rows
        if r.height >= min_height and r.name and r.bounds[1] >= top - 10 and r.bounds[3] <= bottom + 10
    ]


_KNOWN_HEADERS_LOWER = {"contacts on whatsapp", "invite to whatsapp"}


def find_duplicate_6row_windows(snap: list[SnapshotRow], window_size: int = 6) -> list[tuple[tuple[str, ...], list[int]]]:
    """Return any repeated consecutive `window_size`-name windows and their starting indices."""
    if len(snap) < window_size:
        return []
    pos: dict[tuple[str, ...], list[int]] = {}
    for i in range(len(snap) - window_size + 1):
        key = tuple(r.name for r in snap[i : i + window_size])
        pos.setdefault(key, []).append(i)
    return [(k, idxs) for k, idxs in pos.items() if len(idxs) > 1]


def find_unknown_headers(headers: list[str]) -> list[str]:
    """Return any section headers not in known safe WhatsApp broadcast picker headers."""
    return [h for h in headers if h.strip().lower() not in _KNOWN_HEADERS_LOWER]


def write_picker_vs_export_diff(
    diff_csv_path: Path,
    snap_rows: list[SnapshotRow],
    deduped_csv_path: Path,
) -> dict[str, int]:
    """Write local gitignored CSV listing missing_from_picker / extra_in_picker rows (counts returned)."""
    with deduped_csv_path.open("r", encoding="utf-8", newline="") as fh:
        expected_names = [(r.get("display_name") or "").strip() for r in csv.DictReader(fh)]
    snap_names = [r.name.strip() for r in snap_rows]
    ce = Counter(n for n in expected_names if n)
    cs = Counter(n for n in snap_names if n)
    miss = ce - cs
    extra = cs - ce

    snap_indices_by_name: dict[str, list[int]] = {}
    for r in snap_rows:
        snap_indices_by_name.setdefault(r.name.strip(), []).append(r.index)

    diff_csv_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = diff_csv_path.with_suffix(diff_csv_path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["category", "display_name", "count_diff", "snapshot_indices"])
        for nm, cnt in sorted(miss.items()):
            w.writerow(["missing_from_picker", nm, cnt, ""])
        for nm, cnt in sorted(extra.items()):
            w.writerow(["extra_in_picker", nm, cnt, ";".join(str(i) for i in snap_indices_by_name.get(nm, []))])
    tmp.replace(diff_csv_path)

    return {
        "expected_deduped": len(expected_names),
        "picker_total": len(snap_names),
        "matched_names": sum((ce & cs).values()),
        "missing_from_picker": sum(miss.values()),
        "extra_in_picker": sum(extra.values()),
    }


def locate(
    vis: list[VisibleRow],
    snap: list[SnapshotRow],
    min_rows: int = 6,
    at_end: bool = False,
) -> int:
    """Uniquely place the visible full-height run inside snap; raises SafetyStopError if ambiguous.

    When `at_end=True` (Invite header/rows are visible immediately below `vis` on the CURRENT screen),
    requires `n > 0` and exact match against the tail of `snap` (`snap[-n:]`).
    """
    n = len(vis)
    if n == 0:
        raise SafetyStopError("cannot place screen uniquely: 0 full rows visible")
    names = [r.name for r in vis]
    en_flags = [r.enabled for r in vis]
    if at_end:
        tail_idx = len(snap) - n
        if (
            tail_idx >= 0
            and [s.name for s in snap[tail_idx:]] == names
            and all(s.enabled == e or (s.enabled and not e) for s, e in zip(snap[tail_idx:], en_flags))
        ):
            return tail_idx
        raise SafetyStopError(
            f"terminal Invite-boundary screen does not match tail of snapshot (visible={n})"
        )
    if n < min_rows:
        raise SafetyStopError(f"cannot place screen uniquely: only {n} full rows visible (need >= {min_rows})")
    # Allow a row recorded as enabled=True in an older snapshot to now parse as enabled=False
    # (e.g., "Blocked. Tap to unblock" contacts), while still rejecting the reverse drift.
    hits = [
        i for i in range(len(snap) - n + 1)
        if [s.name for s in snap[i : i + n]] == names
        and all(s.enabled == e or (s.enabled and not e) for s, e in zip(snap[i : i + n], en_flags))
    ]
    if len(hits) != 1:
        raise SafetyStopError(f"cannot place screen uniquely (hits={len(hits)}, visible={n})")
    return hits[0]


def find_shift(
    old_rows: list[VisibleRow],
    new_rows: list[VisibleRow],
    tol: int = 8,
    min_overlap: int = 3,
    direction: str = "down",
) -> int:
    """Unique pixel y-shift between consecutive screens (used only by initial read-only `scan`)."""
    if direction == "down":
        shifts = {o.top_y - n.top_y for o in old_rows for n in new_rows if o.name == n.name and o.top_y > n.top_y}
    else:
        shifts = {o.top_y - n.top_y for o in old_rows for n in new_rows if o.name == n.name and o.top_y < n.top_y}

    clusters: list[int] = []
    for s in sorted(shifts):
        if not clusters or abs(s - clusters[-1]) > tol:
            clusters.append(s)

    valid: list[int] = []
    for dy in clusters:
        pairs = 0
        ok = True
        for n in new_rows:
            matches = [o for o in old_rows if abs(n.top_y + dy - o.top_y) <= tol]
            if len(matches) > 1:
                ok = False
                break
            if len(matches) == 1:
                o = matches[0]
                if n.name != o.name or n.enabled != o.enabled:
                    ok = False
                    break
                pairs += 1
        if ok and pairs >= min_overlap:
            valid.append(dy)

    if len(valid) != 1:
        raise SafetyStopError(
            f"Ambiguous or lost pixel-shift overlap ({direction}): valid_shifts={valid} "
            f"(old={len(old_rows)}, new={len(new_rows)})"
        )
    return valid[0]


def align_new_rows_by_shift(
    old_rows: list[VisibleRow],
    new_rows: list[VisibleRow],
    tol: int = 8,
    min_overlap: int = 3,
) -> list[VisibleRow]:
    dy = find_shift(old_rows, new_rows, tol=tol, min_overlap=min_overlap, direction="down")
    matched = [
        idx for idx, n in enumerate(new_rows)
        if any(abs(n.top_y + dy - o.top_y) <= tol for o in old_rows)
    ]
    if not matched:
        raise SafetyStopError("Pixel-shift matched zero indices.")
    return new_rows[max(matched) + 1 :]


def compute_list_slices(
    snap: list[SnapshotRow],
    list_size: int = DEFAULT_LIST_SIZE,
    prefix: str = LIST_PREFIX,
    start_after_index: int | None = None,
    first_list_num: int = 1,
) -> list[ListSlice]:
    min_idx = 0 if start_after_index is None else start_after_index + 1
    enabled_all = [r.index for r in snap if r.enabled and r.index >= min_idx]
    if not enabled_all:
        return []
    total_lists = (len(enabled_all) + list_size - 1) // list_size
    width = max(2, len(str(first_list_num + total_lists - 1)))
    slices: list[ListSlice] = []
    for k in range(total_lists):
        chunk = enabled_all[k * list_size : (k + 1) * list_size]
        s_idx = min_idx if k == 0 else slices[-1].span_end + 1
        e_idx = chunk[-1] if k < total_lists - 1 else snap[-1].index
        dis = [r.index for r in snap[s_idx : e_idx + 1] if not r.enabled]
        slices.append(
            ListSlice(
                list_id=f"{prefix}{first_list_num + k:0{width}d}",
                enabled_indices=chunk,
                disabled_indices=dis,
                span_start=s_idx,
                span_end=e_idx,
            )
        )
    return slices


def verify_slices_cover_snapshot(snap: list[SnapshotRow], slices: list[ListSlice]) -> None:
    expected = [r.index for r in snap if r.enabled]
    got = [i for sl in slices for i in sl.enabled_indices]
    if got != expected:
        raise AssertionError("Slices do not cover every enabled snapshot index exactly once.")


def save_snapshot(path: Path, rows: list[SnapshotRow], meta: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    slices = compute_list_slices(rows, list_size=int(meta.get("list_size", DEFAULT_LIST_SIZE)))  # type: ignore[arg-type]
    verify_slices_cover_snapshot(rows, slices)
    payload = {
        "created_at": _utc_now(),
        "meta": meta,
        "total_rows": len(rows),
        "enabled_rows": sum(1 for r in rows if r.enabled),
        "disabled_rows": sum(1 for r in rows if not r.enabled),
        "slices": [s.to_dict() for s in slices],
        "rows": [r.to_dict() for r in rows],
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def load_snapshot(path: Path) -> tuple[list[SnapshotRow], dict[str, object]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return [SnapshotRow.from_dict(x) for x in raw["rows"]], dict(raw.get("meta", {}))


def read_screen(d, tries: int = 4, require_counter: bool = True) -> ParsedPickerScreen:
    """Retry ONLY read/dump operations (never taps)."""
    last_err = ""
    for i in range(tries):
        try:
            scr = parse_picker_hierarchy(d.dump_hierarchy(compressed=False))
            hit = detect_restriction_text(scr.texts)
            if hit:
                raise SafetyStopError(f"Detected warning/restriction notice: {hit!r}")
            if not require_counter or scr.selected_count is not None:
                return scr
            last_err = f"toolbar counter missing (rows={len(scr.rows)})"
        except ET.ParseError as exc:
            last_err = f"XML ParseError: {exc}"
        time.sleep(0.15 * (i + 1))

    try:
        cur, screen_on = d.app_current(), d.info.get("screenOn")
    except Exception:
        cur, screen_on = {}, None
    raise SafetyStopError(f"counter unreadable ({last_err}; app={cur}; screenOn={screen_on})")


def wait_until_checked(
    d,
    snap: list[SnapshotRow],
    just_tapped_indices: list[int],
    expected_count: int,
    tries: int = 6,
) -> ParsedPickerScreen:
    """Re-read until counter == expected_count and tapped visible rows show selected (never re-taps)."""
    want_set = set(just_tapped_indices)
    last_count: int | None = None
    for i in range(tries):
        scr = read_screen(d)
        last_count = scr.selected_count
        if scr.selected_count == expected_count:
            vis = filter_full_rows(scr)
            if len(vis) >= 6 or (scr.saw_invite_section and len(vis) >= 1):
                top = locate(vis, snap, at_end=scr.saw_invite_section)
                visible_map = {top + k: r for k, r in enumerate(vis)}
                if all(visible_map[idx].is_selected for idx in want_set if idx in visible_map):
                    return scr
            else:
                return scr
        time.sleep(0.15 * (i + 1))
    raise SafetyStopError(
        f"Tap verification failed (never re-tapped): UI counter={last_count}, expected={expected_count}"
    )


def read_settled_screen(
    d,
    expected_count: int | None = None,
    max_attempts: int = 6,
    settle_gap_s: float = 0.20,
) -> ParsedPickerScreen:
    """Read until two consecutive dumps have identical full-row (name, bounds) and expected counter."""
    prev = read_screen(d)
    prev_sig = [(r.name, r.bounds) for r in filter_full_rows(prev)]
    for _ in range(max_attempts):
        time.sleep(settle_gap_s)
        cur = read_screen(d)
        cur_sig = [(r.name, r.bounds) for r in filter_full_rows(cur)]
        if cur_sig == prev_sig:
            if expected_count is not None and cur.selected_count != expected_count:
                raise SafetyStopError(
                    f"counter mismatch after jump settled: UI={cur.selected_count}, expected={expected_count}"
                )
            return cur
        prev, prev_sig = cur, cur_sig
    raise SafetyStopError("screen did not settle after jump (rows kept moving)")


def configure_u2(d) -> None:
    try:
        d.jsonrpc.setConfigurator({"waitForIdleTimeout": 100})
    except Exception:
        pass


def scroll_down_no_fling(
    d,
    list_bounds: tuple[int, int, int, int],
    move_px: int = 990,
    duration: float = 0.06,
    settle_s: float = 0.16,
) -> None:
    """3-point swipe with repeated endpoint (pause before lift -> zero fling, ~4.5x faster than 5-point)."""
    x1, y1, x2, y2 = list_bounds
    cx = (x1 + x2) // 2
    start_y = y2 - 170
    end_y = max(y1 + 120, start_y - move_px)
    pts = [(cx, start_y), (cx, end_y), (cx, end_y)]
    d.swipe_points(pts, duration=duration)
    time.sleep(settle_s)


def scroll_up_no_fling(
    d,
    list_bounds: tuple[int, int, int, int],
    move_px: int = 950,
    duration: float = 0.06,
    settle_s: float = 0.16,
) -> None:
    x1, y1, x2, y2 = list_bounds
    cx = (x1 + x2) // 2
    start_y = y1 + 180
    end_y = min(y2 - 140, start_y + move_px)
    pts = [(cx, start_y), (cx, end_y), (cx, end_y)]
    d.swipe_points(pts, duration=duration)
    time.sleep(settle_s)


def _stay_on_get(d) -> str | None:
    try:
        return d.shell("settings get global stay_on_while_plugged_in").output.strip()
    except Exception:
        return None


def _stay_on_restore(d, original: str | None) -> None:
    if original is None or original == "null":
        return
    try:
        d.shell(f"settings put global stay_on_while_plugged_in {original}")
    except Exception:
        pass


def _wait_activity_suffix(d, suffix: str, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        cur = d.app_current()
        if cur.get("package") == WHATSAPP_PACKAGE and cur.get("activity", "").endswith(suffix):
            return True
        time.sleep(0.25)
    return False


def _assert_activity(d, allowed_suffixes: tuple[str, ...]) -> str:
    cur = d.app_current()
    pkg, act = cur.get("package", ""), cur.get("activity", "")
    if pkg != WHATSAPP_PACKAGE or not any(act.endswith(s) for s in allowed_suffixes):
        raise SafetyStopError(f"Unexpected foreground screen: pkg={pkg!r} act={act!r}")
    return act


def _navigate_to_picker(d) -> None:
    act = _assert_activity(d, (".HomeActivity", ".BroadcastListHomeActivity", ".BroadcastListMembersSelector"))
    if act.endswith(".HomeActivity"):
        d(resourceId=SELECTORS.overflow_button).click()
        if not d(resourceId=SELECTORS.menu_broadcast_lists).wait(timeout=5.0):
            raise SafetyStopError("Missing 'Broadcast lists' menu option.")
        d(resourceId=SELECTORS.menu_broadcast_lists).click()
        if not _wait_activity_suffix(d, ".BroadcastListHomeActivity", timeout=6.0):
            raise SafetyStopError("Did not reach BroadcastListHomeActivity.")
        act = _assert_activity(d, (".BroadcastListHomeActivity",))
    if act.endswith(".BroadcastListHomeActivity"):
        d(resourceId=SELECTORS.create_new_broadcast_button).click()
        if not _wait_activity_suffix(d, ".BroadcastListMembersSelector", timeout=6.0):
            raise SafetyStopError("Did not reach BroadcastListMembersSelector.")
    _assert_activity(d, (".BroadcastListMembersSelector",))


def compare_name_multisets(expected_names: list[str], actual_names: list[str]) -> tuple[int, int, int]:
    ce = Counter(n.strip() for n in expected_names if n.strip())
    ca = Counter(n.strip() for n in actual_names if n.strip())
    return sum((ce & ca).values()), sum((ce - ca).values()), sum((ca - ce).values())


def scan_picker_snapshot(
    snapshot_path: Path,
    deduped_csv_path: Path | None = None,
    list_size: int = DEFAULT_LIST_SIZE,
    adb_path: str | None = None,
    serial: str | None = None,
    stay_awake: bool = False,
) -> dict[str, object]:
    """Read-only full scan of WhatsApp's broadcast picker (zero contact taps)."""
    d = connect_u2_safe(adb_path=adb_path, serial=serial)
    configure_u2(d)
    orig_stay = _stay_on_get(d) if stay_awake else None
    t0 = time.monotonic()
    try:
        if stay_awake:
            d.shell("svc power stayon usb")
        _navigate_to_picker(d)
        time.sleep(0.45)

        scr = read_screen(d)
        if scr.selected_count != 0:
            raise SafetyStopError(f"Expected 0 selected during scan, found {scr.selected_count}.")
        unknown_init = find_unknown_headers([h for h, _ in scr.headers])
        if unknown_init:
            raise SafetyStopError(f"Unknown picker section header(s) found during scan: {unknown_init}")
        prev_rows = filter_full_rows(scr)
        if not prev_rows:
            raise SafetyStopError("No full-height contact rows on initial picker screen.")

        snap_rows = [
            SnapshotRow(i, r.name, r.enabled, r.disabled_reason, r.section)
            for i, r in enumerate(prev_rows)
        ]
        headers_seen = list(dict.fromkeys(h for h, _ in scr.headers))
        stalled = 0
        scrolls = 0

        while True:
            if scr.list_bounds is None:
                raise SafetyStopError("Missing contacts_wds_list bounds during scan.")
            scroll_down_no_fling(d, scr.list_bounds, move_px=990)
            scrolls += 1
            scr = read_screen(d)
            for h, _ in scr.headers:
                if h not in headers_seen:
                    headers_seen.append(h)
                    if find_unknown_headers([h]):
                        raise SafetyStopError(f"Unknown picker section header found during scan: {h!r}")
            cur_rows = filter_full_rows(scr)
            if not cur_rows:
                if scr.saw_invite_section:
                    break
                raise SafetyStopError("No full-height rows visible after scroll during scan.")

            if [(r.name, r.top_y) for r in cur_rows] == [(r.name, r.top_y) for r in prev_rows]:
                stalled += 1
                if scr.has_end_padding or scr.saw_invite_section or stalled >= 3:
                    break
                continue
            stalled = 0

            # If we just entered Invite section and only 1-2 WhatsApp rows remain above the Invite header,
            # allow smaller overlap ONLY on this terminal transition screen (still requires >=1 matching row).
            min_ov = 1 if scr.saw_invite_section and len(cur_rows) < 4 else 3
            if scr.saw_invite_section and len(cur_rows) <= 2:
                # Match tail of prev_rows against cur_rows by name + top_y > new top_y
                try:
                    new_rows = align_new_rows_by_shift(prev_rows, cur_rows, tol=8, min_overlap=min_ov)
                except SafetyStopError:
                    new_rows = []
            else:
                new_rows = align_new_rows_by_shift(prev_rows, cur_rows, tol=8, min_overlap=min_ov)

            for r in new_rows:
                snap_rows.append(
                    SnapshotRow(len(snap_rows), r.name, r.enabled, r.disabled_reason, r.section)
                )
            prev_rows = cur_rows
            if scrolls % 25 == 0:
                print(f"  scanning... scrolls={scrolls} rows={len(snap_rows)}", flush=True)
            if scr.saw_invite_section or (scr.has_end_padding and not new_rows):
                break

        elapsed = round(time.monotonic() - t0, 1)
        sections = dict(Counter(r.section for r in snap_rows))
        disabled_reasons = dict(Counter(r.disabled_reason for r in snap_rows if not r.enabled))
        slices = compute_list_slices(snap_rows, list_size=list_size)

        # Offline safety audits (zero names/numbers printed to stdout)
        dup_windows = find_duplicate_6row_windows(snap_rows, window_size=6)
        unknown_headers = find_unknown_headers(headers_seen)

        dedup_check: dict[str, int] = {}
        diff_csv_path: str = ""
        if deduped_csv_path and deduped_csv_path.is_file():
            diff_file = snapshot_path.parent / "picker_vs_export_diff.csv"
            dedup_check = write_picker_vs_export_diff(diff_file, snap_rows, deduped_csv_path)
            diff_csv_path = str(diff_file)

        meta = {
            "list_size": list_size,
            "elapsed_s": elapsed,
            "scrolls": scrolls,
            "headers_seen": headers_seen,
            "unknown_headers": unknown_headers,
            "duplicate_6row_window_count": len(dup_windows),
            "duplicate_6row_window_indices": [idxs for _, idxs in dup_windows],
            "sections": sections,
            "disabled_reasons": disabled_reasons,
            "dedup_cross_check": dedup_check,
            "diff_csv_path": diff_csv_path,
        }
        save_snapshot(snapshot_path, snap_rows, meta)
        return {
            "snapshot_path": str(snapshot_path),
            "total_rows": len(snap_rows),
            "enabled_rows": sum(1 for r in snap_rows if r.enabled),
            "disabled_rows": sum(1 for r in snap_rows if not r.enabled),
            "headers_seen": headers_seen,
            "unknown_headers": unknown_headers,
            "duplicate_6row_window_count": len(dup_windows),
            "sections": sections,
            "disabled_reasons": disabled_reasons,
            "dedup_cross_check": dedup_check,
            "diff_csv_path": diff_csv_path,
            "slices": [(s.list_id, s.target_count, len(s.disabled_indices), s.span_start, s.span_end) for s in slices],
            "elapsed_s": elapsed,
            "scrolls": scrolls,
        }
    finally:
        if stay_awake:
            _stay_on_restore(d, orig_stay)


def _fast_scroll_down_jump(d, list_bounds: tuple[int, int, int, int], dur_ms: int = 120) -> None:
    """Fast vertical fling (never a tap!) to jump far down the picker during goto()."""
    x1, y1, x2, y2 = list_bounds
    cx = (x1 + x2) // 2
    start_y = y2 - 180
    end_y = y1 + 180
    d.shell(f"input swipe {cx} {start_y} {cx} {end_y} {dur_ms}")
    time.sleep(0.55 if dur_ms >= 150 else 0.90)


def _fast_scroll_up_jump(d, list_bounds: tuple[int, int, int, int], dur_ms: int = 120) -> None:
    """Fast vertical fling upward (never a tap!) during goto()."""
    x1, y1, x2, y2 = list_bounds
    cx = (x1 + x2) // 2
    start_y = y1 + 180
    end_y = y2 - 180
    d.shell(f"input swipe {cx} {start_y} {cx} {end_y} {dur_ms}")
    time.sleep(0.55 if dur_ms >= 150 else 0.90)


def goto(
    d,
    snap: list[SnapshotRow],
    target_idx: int,
    max_steps: int = 90,
    expected_count: int = 0,
) -> tuple[int, ParsedPickerScreen]:
    """Scroll to target_idx using adaptive vertical flings (never clicking scroller) + locate().

    After any fling, requires two consecutive settled dumps with identical (name, bounds) and
    verifies `selected_count == expected_count` before returning.
    """
    just_flung = False
    for _ in range(max_steps):
        if just_flung:
            scr = read_settled_screen(d, expected_count=expected_count, max_attempts=10)
            just_flung = False
        else:
            scr = read_screen(d)
            if scr.selected_count != expected_count:
                raise SafetyStopError(
                    f"counter mismatch inside goto(): UI={scr.selected_count}, expected={expected_count}"
                )
        vis = filter_full_rows(scr)
        if not vis:
            if scr.saw_invite_section and scr.list_bounds is not None:
                scroll_up_no_fling(d, scr.list_bounds, move_px=950)
                continue
            raise SafetyStopError("No visible full-height rows inside goto().")
        top = locate(vis, snap, at_end=scr.saw_invite_section)
        if top <= target_idx < top + len(vis):
            return top, scr
        if scr.list_bounds is None:
            raise SafetyStopError("Missing list_bounds inside goto().")
        dist = target_idx - top
        adist = abs(dist)
        if adist > 120:
            dur_ms = 80
        elif adist > 55:
            dur_ms = 120
        elif adist > 25:
            dur_ms = 200
        else:
            dur_ms = 0
        if dur_ms > 0:
            if dist > 0:
                _fast_scroll_down_jump(d, scr.list_bounds, dur_ms=dur_ms)
            else:
                _fast_scroll_up_jump(d, scr.list_bounds, dur_ms=dur_ms)
            just_flung = True
        elif dist > 0:
            scroll_down_no_fling(d, scr.list_bounds, move_px=990)
        else:
            scroll_up_no_fling(d, scr.list_bounds, move_px=950)

    raise SafetyStopError(f"goto() could not reach target index {target_idx} within {max_steps} steps.")


def test_jumps(
    snapshot_path: Path,
    list_size: int = DEFAULT_LIST_SIZE,
    prefix: str = LIST_PREFIX,
    adb_path: str | None = None,
    serial: str | None = None,
) -> list[dict[str, object]]:
    """Dry-run on device: jumps to every BC01..BC08 boundary AND the final screen (zero taps)."""
    snap, _ = load_snapshot(snapshot_path)
    slices = compute_list_slices(snap, list_size=list_size, prefix=prefix)
    targets: list[tuple[str, int]] = [(sl.list_id, sl.enabled_indices[0]) for sl in slices]
    if snap:
        targets.append(("FINAL", snap[-1].index))
    d = connect_u2_safe(adb_path=adb_path, serial=serial)
    configure_u2(d)
    _navigate_to_picker(d)
    out: list[dict[str, object]] = []
    for label, tgt in targets:
        t0 = time.monotonic()
        top, scr = goto(d, snap, tgt, expected_count=0)
        if scr.selected_count != 0:
            raise SafetyStopError(
                f"test-jumps accidentally selected a contact ({scr.selected_count} selected) at {label}!"
            )
        dt = round(time.monotonic() - t0, 1)
        out.append({"list_id": label, "target_idx": tgt, "landed_top": top, "elapsed_s": dt})
        print(f"JUMP OK {label}: target={tgt} landed_top={top} counter=0 elapsed={dt}s", flush=True)
    return out


class SequentialCheckpoint:
    """Tracks per-list status: todo | pending | created | verified."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lists: dict[str, dict[str, object]] = {}
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            self.lists = dict(data.get("lists", {}))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps({"updated_at": _utc_now(), "lists": self.lists}, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def status_of(self, list_id: str) -> str:
        info = self.lists.get(list_id)
        return str(info.get("status", "todo")) if info else "todo"

    def is_done(self, list_id: str) -> bool:
        return self.status_of(list_id) in ("created", "verified")

    def mark_pending(self, list_id: str, sl: ListSlice, snap: list[SnapshotRow]) -> None:
        en_rows = [snap[i] for i in sl.enabled_indices]
        self.lists[list_id] = {
            "status": "pending",
            "span_start": sl.span_start,
            "span_end": sl.span_end,
            "target_count": sl.target_count,
            "disabled_count": len(sl.disabled_indices),
            "first_name": en_rows[0].name if en_rows else "",
            "last_name": en_rows[-1].name if en_rows else "",
            "updated_at": _utc_now(),
        }
        self.save()

    def mark_done(
        self,
        list_id: str,
        status: str,
        verified_count: int | None,
        matched: int,
        missing: int,
        extra: int,
        renamed: bool,
    ) -> None:
        info = self.lists[list_id]
        info.update({
            "status": status,
            "verified_count": verified_count,
            "verified_matched": matched,
            "verified_missing": missing,
            "verified_extra": extra,
            "renamed": renamed,
            "updated_at": _utc_now(),
        })
        self.save()


def select_list(
    d,
    snap: list[SnapshotRow],
    idx: list[int],
    move_px: int = 990,
    start_from_current: bool = False,
) -> tuple[ParsedPickerScreen, list[int]]:
    """Unified locate()-based selection with zero redundant read_screen() calls.

    Returns (final_screen, skipped_live_indices) where `skipped_live_indices` holds any rows
    discovered live to be blocked/unselectable (e.g., "Blocked. Tap to unblock") — never tapped.
    """
    want, picked = set(idx), set()
    skipped_live: set[int] = set()
    if start_from_current:
        scr = read_screen(d)
        picked = set()  # caller handles clean start; default False
    else:
        _, scr = goto(d, snap, idx[0], expected_count=0)
    stalled = 0
    backup_steps = 0
    prev_sig: list[tuple[str, int]] = []

    while picked != (want - skipped_live):
        vis = filter_full_rows(scr)
        top = locate(vis, snap, at_end=scr.saw_invite_section)
        if scr.selected_count != len(picked):
            raise SafetyStopError(f"counter mismatch: UI={scr.selected_count} != picked={len(picked)}")

        # Any row in want that turned out to be blocked/disabled live is skipped cleanly (never tapped).
        for k, r in enumerate(vis):
            abs_i = top + k
            if abs_i in (want - picked - skipped_live) and not r.enabled:
                skipped_live.add(abs_i)
                print(f"    SKIP live disabled/blocked row idx={abs_i} ({r.disabled_reason})", flush=True)
        if picked == (want - skipped_live):
            break

        remaining = want - picked - skipped_live
        todo = [
            (top + k, r) for k, r in enumerate(vis)
            if (top + k) in remaining
            and r.enabled
            and (scr.next_btn_bounds is None or not rects_overlap(r.bounds, scr.next_btn_bounds, pad=8))
        ]
        if not todo:
            next_needed = min(remaining)
            if top > next_needed:
                backup_steps += 1
                if backup_steps > 3 or scr.list_bounds is None:
                    raise SafetyStopError(f"scrolled past unpicked index {next_needed} (top={top})")
                scroll_up_no_fling(d, scr.list_bounds, move_px=950)
                scr = read_screen(d)
                continue
            backup_steps = 0
            sig = [(r.name, r.top_y) for r in vis]
            if sig == prev_sig:
                stalled += 1
                if stalled >= 3:
                    raise SafetyStopError(f"picker stopped moving before picking all rows (remaining={len(remaining)})")
            else:
                stalled = 0
            prev_sig = sig
            if scr.list_bounds is None:
                raise SafetyStopError("missing list_bounds before scroll")
            scroll_down_no_fling(d, scr.list_bounds, move_px=move_px, duration=0.06, settle_s=0.16)
            scr = read_screen(d)
            continue

        stalled = 0
        backup_steps = 0
        if not picked:
            todo = todo[:1]  # chip bar slides in after 0 -> 1 and shifts layout
        for _, r in todo:
            if r.is_selected:
                raise SafetyStopError("row already checked or has selection_check_mark before tap")
            d.click(*r.safe_tap_point)
            time.sleep(0.08 if len(picked) < 180 else 0.11)
        scr = wait_until_checked(d, snap, [i for i, _ in todo], len(picked) + len(todo))
        prev_len = len(picked)
        picked |= {i for i, _ in todo}
        if (len(picked) // 50) > (prev_len // 50) or len(picked) == len(want - skipped_live):
            print(f"    progress: {len(picked)}/{len(want - skipped_live)} selected", flush=True)
    return scr, sorted(skipped_live)


def _read_info_and_rename(
    d,
    list_id: str,
    expected_names: list[str],
    verify_members: bool = True,
) -> tuple[int | None, int, int, int, bool]:
    _assert_activity(d, (".Conversation",))
    ov = d(resourceId=SELECTORS.overflow_button)
    if not ov.wait(timeout=5.0):
        raise SafetyStopError("Missing overflow menu on newly created Conversation.")
    ov.click()
    time.sleep(0.40)
    info_item = d(textContains="Broadcast list info")
    if not info_item.wait(timeout=4.0):
        raise SafetyStopError("Missing 'Broadcast list info' option.")
    info_item.click()
    if not _wait_activity_suffix(d, ".BroadcastListChatInfoActivity", timeout=6.0):
        raise SafetyStopError("Did not reach BroadcastListChatInfoActivity.")
    _assert_activity(d, (".BroadcastListChatInfoActivity",))

    pt = d(resourceId=SELECTORS.info_participants_title)
    v_count: int | None = None
    if pt.wait(timeout=4.0):
        m = _RECIPIENTS_RE.match((pt.info.get("text") or "").strip())
        if m:
            v_count = int(m.group(1))

    renamed = False
    ov2 = d(resourceId=SELECTORS.overflow_button)
    if ov2.wait(timeout=4.0):
        ov2.click()
        time.sleep(0.40)
        ren_item = d(textContains="Change broadcast list name")
        if ren_item.wait(timeout=3.0):
            ren_item.click()
            edit = d(resourceId=SELECTORS.rename_edit_text)
            if not edit.wait(timeout=4.0):
                raise SafetyStopError("Rename edit_text not found.")
            edit.set_text(list_id)
            time.sleep(0.20)
            ok = d(resourceId=SELECTORS.rename_ok_button)
            if not ok.wait(timeout=3.0):
                raise SafetyStopError("Rename OK button not found.")
            ok.click()
            time.sleep(0.65)
            gt = d(resourceId=SELECTORS.info_group_title)
            renamed = bool(gt.exists and (gt.info.get("text") or "").strip() == list_id)
            if not renamed:
                raise SafetyStopError(f"Rename verification failed for {list_id}.")
        else:
            d.press("back")
            time.sleep(0.30)

    matched = missing = extra = 0
    if verify_members and v_count is not None:
        w, h = d.window_size()
        actual_names: list[str] = []
        prev_names: list[str] = []
        stalled = 0
        for _ in range(max(20, (v_count // 3) + 25)):
            root = ET.fromstring(d.dump_hierarchy(compressed=False))
            cur_names: list[str] = []
            for n in root.iter("node"):
                if n.attrib.get("resource-id") == SELECTORS.info_member_name:
                    b = parse_bounds(n.attrib.get("bounds", ""))
                    nm = (n.attrib.get("text") or "").strip()
                    # Ignore clipped rows under top toolbar or bottom nav bar.
                    if b and nm and (b[3] - b[1]) >= 40 and b[1] > 180 and b[3] < h - 80:
                        cur_names.append(nm)
            if not prev_names:
                actual_names.extend(cur_names)
                prev_names = cur_names
            elif cur_names == prev_names:
                stalled += 1
            else:
                max_k = min(len(prev_names), len(cur_names))
                ov = next((k for k in range(max_k, 1, -1) if prev_names[-k:] == cur_names[:k]), 0)
                if ov == 0:
                    stalled += 1
                else:
                    actual_names.extend(cur_names[ov:])
                    prev_names = cur_names
                    stalled = 0
            if len(actual_names) >= v_count or stalled >= 3:
                break
            pts = [(w // 2, int(h * 0.72)), (w // 2, int(h * 0.42)), (w // 2, int(h * 0.42))]
            d.swipe_points(pts, duration=0.06)
            time.sleep(0.18)
        matched, missing, extra = compare_name_multisets(expected_names, actual_names)

    for _ in range(4):
        if d.app_current().get("activity", "").endswith(".BroadcastListHomeActivity"):
            break
        d.press("back")
        time.sleep(0.45)
    _assert_activity(d, (".BroadcastListHomeActivity",))
    return v_count, matched, missing, extra, renamed


def run_sequential_from_snapshot(
    snapshot_path: Path,
    checkpoint_path: Path,
    list_size: int = DEFAULT_LIST_SIZE,
    prefix: str = LIST_PREFIX,
    max_lists: int = 12,
    verify_members: bool = True,
    stay_awake: bool = False,
    move_px: int = 990,
    start_after_index: int | None = None,
    first_list_num: int = 1,
    adb_path: str | None = None,
    serial: str | None = None,
) -> list[dict[str, object]]:
    snap, _ = load_snapshot(snapshot_path)
    slices = compute_list_slices(
        snap,
        list_size=list_size,
        prefix=prefix,
        start_after_index=start_after_index,
        first_list_num=first_list_num,
    )
    if start_after_index is None:
        verify_slices_cover_snapshot(snap, slices)
    else:
        expected = [r.index for r in snap if r.enabled and r.index > start_after_index]
        got = [i for sl in slices for i in sl.enabled_indices]
        if got != expected:
            raise AssertionError("Offset slices do not cover remaining enabled snapshot indices exactly once.")

    ckpt = SequentialCheckpoint(checkpoint_path)
    pending = [sl.list_id for sl in slices if ckpt.status_of(sl.list_id) == "pending"]
    if pending:
        raise SafetyStopError(
            f"{pending[0]} is marked 'pending' from an interrupted run. "
            "Check Broadcasts hub manually before resuming so no list is recreated."
        )

    d = connect_u2_safe(adb_path=adb_path, serial=serial)
    configure_u2(d)
    orig_stay = _stay_on_get(d) if stay_awake else None
    results: list[dict[str, object]] = []
    try:
        if stay_awake:
            d.shell("svc power stayon usb")
        created_now = 0
        for sl in slices:
            if ckpt.is_done(sl.list_id):
                print(f"SKIP {sl.list_id} (already {ckpt.status_of(sl.list_id)})", flush=True)
                continue
            if created_now >= max_lists:
                break
            t0 = time.monotonic()
            print(
                f"Starting {sl.list_id}: target={sl.target_count} enabled, "
                f"span=[{sl.span_start}..{sl.span_end}], disabled_skipped={len(sl.disabled_indices)}...",
                flush=True,
            )
            _navigate_to_picker(d)
            time.sleep(0.25)
            scr_final, skipped_live = select_list(d, snap, sl.enabled_indices, move_px=move_px)
            final_indices = [i for i in sl.enabled_indices if i not in set(skipped_live)]
            final_target = len(final_indices)

            if scr_final.selected_count != final_target:
                raise SafetyStopError(
                    f"Pre-confirm mismatch in {sl.list_id}: UI={scr_final.selected_count} vs target={final_target}"
                )

            ckpt.mark_pending(sl.list_id, sl, snap)
            btn = d(resourceId=SELECTORS.picker_confirm_button)
            if not btn.wait(timeout=4.0):
                raise SafetyStopError(f"Create button missing for {sl.list_id}.")
            btn.click()
            if not _wait_activity_suffix(d, ".Conversation", timeout=8.0):
                raise SafetyStopError(f"Did not enter Conversation after Create for {sl.list_id}.")
            time.sleep(0.75)

            expected_names = [snap[i].name for i in final_indices]
            v_count, matched, missing, extra, renamed = _read_info_and_rename(
                d, sl.list_id, expected_names, verify_members=verify_members
            )
            status = "verified" if (v_count == final_target and missing == 0 and extra == 0) else "created"
            ckpt.mark_done(sl.list_id, status, v_count, matched, missing, extra, renamed)
            if skipped_live:
                ckpt.lists[sl.list_id]["skipped_live_indices"] = skipped_live
                ckpt.save()
            elapsed = round(time.monotonic() - t0, 1)
            res = {
                "list_id": sl.list_id,
                "count": final_target,
                "disabled_skipped": len(sl.disabled_indices) + len(skipped_live),
                "verified_count": v_count,
                "matched": matched,
                "missing": missing,
                "extra": extra,
                "renamed": renamed,
                "status": status,
                "elapsed_s": elapsed,
            }
            results.append(res)
            created_now += 1
            print(
                f"DONE {sl.list_id}: count={res['count']} disabled_skipped={res['disabled_skipped']} "
                f"verified={res['verified_count']} (match={res['matched']} miss={res['missing']} extra={res['extra']}) "
                f"renamed={res['renamed']} elapsed={elapsed}s",
                flush=True,
            )
        return results
    finally:
        if stay_awake:
            _stay_on_restore(d, orig_stay)
