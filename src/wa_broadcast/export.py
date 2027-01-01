"""Phase 1: Export WhatsApp contacts from Android ContactsProvider to contacts.csv."""

from __future__ import annotations

import csv
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .adb_client import AdbClient
from .config import (
    CONTACTS_DATA_URI,
    WHATSAPP_MIMETYPES,
    WHATSAPP_PROFILE_MIMETYPE,
    WHATSAPP_VIDEO_MIMETYPE,
    WHATSAPP_VOIP_MIMETYPE,
)

PROJECTION_COLUMNS = (
    "_id",
    "contact_id",
    "raw_contact_id",
    "display_name",
    "mimetype",
    "data1",
    "data2",
    "data3",
    "account_type",
)

CSV_COLUMNS = (
    "row_id",
    "contact_id",
    "raw_contact_id",
    "mimetype",
    "display_name",
    "raw_number",
    "whatsapp_jid",
    "data2",
    "data3",
    "account_type",
    "has_voip_call",
    "has_video_call",
)

_ROW_SPLIT_RE = re.compile(r"(?m)^Row: \d+ ")
_DATA3_PREFIX_RE = re.compile(r"^(?:Message|Voice call|Video call)\s+(.*)$")


@dataclass(frozen=True)
class ExportSummary:
    output_path: Path
    total_raw_whatsapp_rows: int
    mimetype_counts: dict[str, int]
    exported_rows: int
    unique_jids: int
    duplicate_jid_rows: int
    profile_only_without_voip: int
    voip_or_video_not_in_profile: int
    empty_display_names: int
    multiline_display_names: int
    exact_duplicate_names: int
    ci_duplicate_names: int
    malformed_rows: int


def parse_content_query_output(
    stdout: str,
    columns: tuple[str, ...] = PROJECTION_COLUMNS,
) -> tuple[list[dict[str, str]], int]:
    """Parse `adb shell content query` output safely, handling commas & embedded newlines.

    Returns (parsed_rows, malformed_count).
    """
    text = stdout.replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip() or "No result found." in text:
        return [], 0

    parts = _ROW_SPLIT_RE.split(text)
    # Leading text before the first "Row: N " should be empty/whitespace only.
    chunks = [chunk.rstrip("\n") for chunk in parts[1:]]

    rows: list[dict[str, str]] = []
    malformed = 0

    first_col = columns[0]
    first_prefix = f"{first_col}="

    for chunk in chunks:
        if not chunk.startswith(first_prefix):
            malformed += 1
            continue

        row: dict[str, str] = {}
        pos = len(first_prefix)
        ok = True
        for idx, col in enumerate(columns):
            if idx + 1 < len(columns):
                next_col = columns[idx + 1]
                marker = f", {next_col}="
                # Anchor mimetype marker to known Android/vendor prefix when leaving free-text display_name
                if col == "display_name" and next_col == "mimetype":
                    m = re.search(r", mimetype=(?=vnd\.)", chunk[pos:])
                    if m is None:
                        next_pos = chunk.find(marker, pos)
                    else:
                        next_pos = pos + m.start()
                else:
                    next_pos = chunk.find(marker, pos)
                if next_pos == -1:
                    ok = False
                    break
                val = chunk[pos:next_pos]
                pos = next_pos + len(marker)
            else:
                val = chunk[pos:]

            row[col] = "" if val == "NULL" else val

        if not ok:
            malformed += 1
            continue
        rows.append(row)

    return rows, malformed


def extract_raw_number(data1: str, data3: str) -> str:
    """Prefer formatted phone string from data3; fall back to JID digits with '+'."""
    d3 = data3.strip()
    m = _DATA3_PREFIX_RE.match(d3)
    if m and any(ch.isdigit() for ch in m.group(1)):
        return m.group(1).strip()

    d1 = data1.strip()
    if "@" in d1:
        local = d1.split("@", 1)[0].strip()
        if local.isdigit():
            return f"+{local}"
    return d1


def build_export_rows(
    parsed_rows: list[dict[str, str]],
) -> tuple[list[dict[str, str]], dict[str, int]]:
    """Build one lossless export record per WhatsApp profile row (+ any extra call-only JIDs)."""
    mt_counts = Counter(r.get("mimetype", "") for r in parsed_rows)
    voip_jids = {
        r["data1"].strip()
        for r in parsed_rows
        if r.get("mimetype") == WHATSAPP_VOIP_MIMETYPE and r.get("data1", "").strip()
    }
    video_jids = {
        r["data1"].strip()
        for r in parsed_rows
        if r.get("mimetype") == WHATSAPP_VIDEO_MIMETYPE and r.get("data1", "").strip()
    }

    profile_rows = [
        r for r in parsed_rows if r.get("mimetype") == WHATSAPP_PROFILE_MIMETYPE
    ]
    profile_jids = {r.get("data1", "").strip() for r in profile_rows if r.get("data1", "").strip()}

    # Safety net: include any JID present in voip/video call rows but missing from profile rows.
    extra_rows: list[dict[str, str]] = []
    seen_extra: set[str] = set()
    for r in parsed_rows:
        mt = r.get("mimetype", "")
        jid = r.get("data1", "").strip()
        if mt in (WHATSAPP_VOIP_MIMETYPE, WHATSAPP_VIDEO_MIMETYPE) and jid and jid not in profile_jids and jid not in seen_extra:
            extra_rows.append(r)
            seen_extra.add(jid)

    exported: list[dict[str, str]] = []
    for r in (*profile_rows, *extra_rows):
        jid = r.get("data1", "").strip()
        exported.append(
            {
                "row_id": r.get("_id", ""),
                "contact_id": r.get("contact_id", ""),
                "raw_contact_id": r.get("raw_contact_id", ""),
                "mimetype": r.get("mimetype", ""),
                "display_name": r.get("display_name", ""),
                "raw_number": extract_raw_number(jid, r.get("data3", "")),
                "whatsapp_jid": jid,
                "data2": r.get("data2", ""),
                "data3": r.get("data3", ""),
                "account_type": r.get("account_type", ""),
                "has_voip_call": "true" if jid in voip_jids else "false",
                "has_video_call": "true" if jid in video_jids else "false",
            }
        )

    stats = {
        "profile_only_without_voip": len(profile_jids - voip_jids),
        "voip_or_video_not_in_profile": len(seen_extra),
    }
    return exported, {**dict(mt_counts), **stats}


def query_whatsapp_contacts(client: AdbClient) -> tuple[list[dict[str, str]], int]:
    """Query ContactsProvider over ADB for all verified WhatsApp mimetypes."""
    proj = ":".join(PROJECTION_COLUMNS)
    where = " OR ".join(f"mimetype='{mt}'" for mt in WHATSAPP_MIMETYPES)
    cmd = f'content query --uri {CONTACTS_DATA_URI} --projection {proj} --where "{where}"'
    stdout = client.shell(cmd, timeout=180)
    return parse_content_query_output(stdout, PROJECTION_COLUMNS)


def export_contacts(client: AdbClient, output_path: Path) -> ExportSummary:
    """Export WhatsApp contacts to `output_path` CSV and return masked aggregate summary."""
    parsed_rows, malformed = query_whatsapp_contacts(client)
    exported, extra_stats = build_export_rows(parsed_rows)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    # Write atomically using UTF-8 with BOM? Plain UTF-8 is cleanest for Python/tools;
    # newline="" preserves embedded newlines safely inside quoted CSV fields.
    tmp_path = output_path.with_suffix(output_path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(exported)
    tmp_path.replace(output_path)

    mt_counts = {mt: extra_stats.get(mt, 0) for mt in WHATSAPP_MIMETYPES}
    jids = [row["whatsapp_jid"] for row in exported if row["whatsapp_jid"]]
    unique_jids = set(jids)

    name_exact: dict[str, set[str]] = {}
    name_ci: dict[str, set[str]] = {}
    empty_names = 0
    multiline_names = 0
    for row in exported:
        nm = row["display_name"]
        if "\n" in nm:
            multiline_names += 1
        stripped = nm.strip()
        if not stripped:
            empty_names += 1
        name_exact.setdefault(stripped, set()).add(row["whatsapp_jid"])
        name_ci.setdefault(stripped.lower(), set()).add(row["whatsapp_jid"])

    return ExportSummary(
        output_path=output_path,
        total_raw_whatsapp_rows=len(parsed_rows),
        mimetype_counts=mt_counts,
        exported_rows=len(exported),
        unique_jids=len(unique_jids),
        duplicate_jid_rows=len(jids) - len(unique_jids),
        profile_only_without_voip=extra_stats["profile_only_without_voip"],
        voip_or_video_not_in_profile=extra_stats["voip_or_video_not_in_profile"],
        empty_display_names=empty_names,
        multiline_display_names=multiline_names,
        exact_duplicate_names=sum(1 for v in name_exact.values() if len(v) > 1),
        ci_duplicate_names=sum(1 for v in name_ci.values() if len(v) > 1),
        malformed_rows=malformed,
    )
