"""Phase 2: Normalize WhatsApp contacts to E.164, deduplicate, and write review.csv."""

from __future__ import annotations

import csv
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import phonenumbers
from phonenumbers import NumberParseException, PhoneNumberFormat

from .config import DEFAULT_COUNTRY_CODE

DEDUPED_COLUMNS = (
    "number",
    "display_name",
    "display_name_normalized",
    "country_code",
    "region",
    "contact_ids",
    "raw_contact_ids",
    "whatsapp_jid",
    "has_voip_call",
    "has_video_call",
    "merged_count",
    "valid_number",
    "flags",
    "needs_review",
    "review_note",
)

REVIEW_COLUMNS = (
    "flag_types",
    "number",
    "display_name",
    "country_code",
    "contact_ids",
    "raw_numbers_seen",
    "merged_count",
    "group_key",
    "group_size",
    "has_voip_call",
    "has_video_call",
    "detail",
    "decision",
)

_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class DedupSummary:
    input_path: Path
    deduped_path: Path
    review_path: Path
    input_rows: int
    unique_numbers: int
    merged_duplicate_rows: int
    valid_numbers: int
    invalid_numbers: int
    country_counts: dict[str, int]
    flag_counts: dict[str, int]
    review_rows: int
    same_name_groups_exact: int
    same_name_groups_ci: int
    multi_number_contact_ids: int
    empty_or_emoji_only_names: int
    multiline_names: int
    profile_only_no_voip: int
    jid_number_mismatches: int


def clean_display_name(name: str) -> str:
    """Collapse newlines/tabs/multi-spaces for matching & UI display without altering content."""
    return _WHITESPACE_RE.sub(" ", (name or "")).strip()


def is_empty_or_emoji_only(name: str) -> bool:
    """Return True if a name is empty or contains no Unicode letters or digits."""
    s = (name or "").strip()
    if not s:
        return True
    for ch in s:
        cat = unicodedata.category(ch)
        if cat.startswith("L") or cat.startswith("N"):
            return False
    return True


def normalize_to_e164(
    raw_number: str,
    whatsapp_jid: str = "",
    default_region: str = DEFAULT_COUNTRY_CODE,
) -> tuple[str, str, str, bool, str]:
    """Normalize a phone string to E.164 without altering explicit/foreign country codes.

    Returns (normalized_or_raw, dial_code, region, is_valid, status_reason).
    """
    raw = (raw_number or "").strip()
    if not raw and whatsapp_jid and "@" in whatsapp_jid:
        local = whatsapp_jid.split("@", 1)[0].strip()
        if local.isdigit():
            raw = f"+{local}"

    if not raw:
        return "", "", "", False, "empty"

    parsed = None
    parse_mode = ""

    # 1. Explicit '+' international number: NEVER apply default_region.
    if raw.startswith("+"):
        try:
            parsed = phonenumbers.parse(raw, None)
            parse_mode = "explicit_plus"
        except NumberParseException as exc:
            return raw, "", "", False, f"parse_error:{exc.error_type}"
    else:
        digits = "".join(ch for ch in raw if ch.isdigit())
        # 2. If IDD prefix '00', parse using default_region so foreign country codes stay intact.
        if digits.startswith("00"):
            try:
                parsed = phonenumbers.parse(raw, default_region)
                parse_mode = "idd_00"
            except NumberParseException:
                parsed = None
        # 3. If >10 digits and doesn't start with trunk '0', check if it already carries a valid country code
        #    (never blindly prepend +91 to a foreign number like 447911123456 or 14155550100).
        if parsed is None and len(digits) > 10 and not digits.startswith("0"):
            try:
                cand = phonenumbers.parse(f"+{digits}", None)
                if phonenumbers.is_valid_number(cand):
                    parsed = cand
                    parse_mode = "implicit_cc"
            except NumberParseException:
                parsed = None
        # 4. Otherwise parse with default_region (+91 / IN).
        if parsed is None:
            try:
                parsed = phonenumbers.parse(raw, default_region)
                parse_mode = "default_region"
            except NumberParseException as exc:
                return raw, "", "", False, f"parse_error:{exc.error_type}"

    e164 = phonenumbers.format_number(parsed, PhoneNumberFormat.E164)
    dial_code = f"+{parsed.country_code}"
    region = phonenumbers.region_code_for_number(parsed) or ""
    if phonenumbers.is_valid_number(parsed):
        return e164, dial_code, region, True, f"valid:{parse_mode}"
    if phonenumbers.is_possible_number(parsed):
        return e164, dial_code, region, False, f"possible_not_valid:{parse_mode}"
    return e164, dial_code, region, False, f"not_possible:{parse_mode}"


def _jid_digits(jid: str) -> str:
    if not jid or "@" not in jid:
        return ""
    local = jid.split("@", 1)[0].strip()
    return local if local.isdigit() else ""


def _digits_only(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def deduplicate_rows(
    rows: list[dict[str, str]],
    default_region: str = DEFAULT_COUNTRY_CODE,
) -> tuple[list[dict[str, str]], list[dict[str, str]], dict[str, object]]:
    """Deduplicate exported WhatsApp rows by normalized E.164 number and build review rows."""
    grouped: dict[str, list[dict[str, str]]] = defaultdict(list)
    norm_meta: dict[str, tuple[str, str, bool, str]] = {}

    for row in rows:
        raw_num = row.get("raw_number", "")
        jid = row.get("whatsapp_jid", "")
        e164, dial_code, region, is_valid, reason = normalize_to_e164(
            raw_num, whatsapp_jid=jid, default_region=default_region
        )
        key = e164 if e164 else f"__INVALID__:{jid or raw_num}"
        grouped[key].append(row)
        # Preserve strictest metadata if merging multiple raw entries
        if key not in norm_meta:
            norm_meta[key] = (dial_code, region, is_valid, reason)
        else:
            prev_cc, prev_reg, prev_valid, prev_reason = norm_meta[key]
            if is_valid and not prev_valid:
                norm_meta[key] = (dial_code, region, is_valid, reason)
            elif not prev_cc and dial_code:
                norm_meta[key] = (dial_code, region or prev_reg, prev_valid, prev_reason)

    deduped: list[dict[str, str]] = []
    # For cross-row flagging
    ci_name_to_numbers: dict[str, set[str]] = defaultdict(set)
    exact_name_to_numbers: dict[str, set[str]] = defaultdict(set)
    contact_id_to_numbers: dict[str, set[str]] = defaultdict(set)

    # First pass: merge records belonging to the same unique phone number key.
    merged_records: dict[str, dict[str, object]] = {}
    for key in sorted(grouped.keys()):
        items = grouped[key]
        dial_code, region, is_valid, reason = norm_meta[key]

        raw_names = [it.get("display_name", "") for it in items]
        distinct_cleaned_names = list(
            dict.fromkeys(clean_display_name(nm) for nm in raw_names if clean_display_name(nm))
        )
        has_multiline = any("\n" in nm or "\r" in nm for nm in raw_names)
        # Never invent a choice when multiple distinct names were merged; keep sorted joined or single.
        if len(distinct_cleaned_names) == 1:
            chosen_name = distinct_cleaned_names[0]
        elif len(distinct_cleaned_names) > 1:
            chosen_name = " | ".join(distinct_cleaned_names)
        else:
            chosen_name = ""

        contact_ids = sorted({it.get("contact_id", "").strip() for it in items if it.get("contact_id", "").strip()})
        raw_contact_ids = sorted(
            {it.get("raw_contact_id", "").strip() for it in items if it.get("raw_contact_id", "").strip()}
        )
        jids = sorted({it.get("whatsapp_jid", "").strip() for it in items if it.get("whatsapp_jid", "").strip()})
        raw_numbers = list(dict.fromkeys(it.get("raw_number", "").strip() for it in items if it.get("raw_number", "").strip()))
        has_voip = any(it.get("has_voip_call", "").lower() == "true" for it in items)
        has_video = any(it.get("has_video_call", "").lower() == "true" for it in items)

        jid_mismatch = False
        if jids and key.startswith("+"):
            norm_digits = _digits_only(key)
            for j in jids:
                jd = _jid_digits(j)
                if jd and jd != norm_digits:
                    jid_mismatch = True

        merged_records[key] = {
            "number": "" if key.startswith("__INVALID__:") else key,
            "key": key,
            "display_name": chosen_name,
            "display_name_normalized": chosen_name.lower(),
            "distinct_names": distinct_cleaned_names,
            "country_code": dial_code,
            "region": region,
            "contact_ids": contact_ids,
            "raw_contact_ids": raw_contact_ids,
            "whatsapp_jid": ";".join(jids),
            "raw_numbers_seen": raw_numbers,
            "has_voip_call": has_voip,
            "has_video_call": has_video,
            "merged_count": len(items),
            "valid_number": is_valid,
            "norm_reason": reason,
            "has_multiline": has_multiline,
            "jid_mismatch": jid_mismatch,
        }

        if chosen_name:
            exact_name_to_numbers[chosen_name].add(key)
            ci_name_to_numbers[chosen_name.lower()].add(key)
        for cid in contact_ids:
            contact_id_to_numbers[cid].add(key)

    same_name_exact_groups = {nm: nums for nm, nums in exact_name_to_numbers.items() if len(nums) > 1}
    same_name_ci_groups = {nm: nums for nm, nums in ci_name_to_numbers.items() if len(nums) > 1}
    multi_num_cids = {cid: nums for cid, nums in contact_id_to_numbers.items() if len(nums) > 1}

    # Second pass: assign flags and construct deduped + review rows.
    flag_counts: Counter[str] = Counter()
    country_counts: Counter[str] = Counter()
    review_rows: list[dict[str, str]] = []
    stats_extra = {
        "empty_or_emoji_only_names": 0,
        "multiline_names": 0,
        "profile_only_no_voip": 0,
        "jid_number_mismatches": 0,
        "same_name_groups_exact": len(same_name_exact_groups),
        "same_name_groups_ci": len(same_name_ci_groups),
        "multi_number_contact_ids": len(multi_num_cids),
    }

    for key in sorted(merged_records.keys()):
        rec = merged_records[key]
        flags: list[str] = []
        details: list[str] = []
        group_keys: list[str] = []
        group_size = 1

        cc = str(rec["country_code"]) or "unknown"
        country_counts[cc] += 1

        if not rec["valid_number"]:
            flags.append("invalid_number")
            details.append(str(rec["norm_reason"]))

        if rec["jid_mismatch"]:
            flags.append("jid_number_mismatch")
            details.append("normalized E.164 digits differ from WhatsApp JID")
            stats_extra["jid_number_mismatches"] += 1

        merged_count = int(rec["merged_count"])
        if merged_count > 1:
            flags.append("duplicate_number_merged")
            distinct_names: list[str] = rec["distinct_names"]  # type: ignore[assignment]
            if len(distinct_names) > 1:
                flags.append("merged_name_conflict")
                details.append(f"merged {merged_count} rows with {len(distinct_names)} distinct names")
            else:
                details.append(f"merged {merged_count} duplicate entries for same number")

        name = str(rec["display_name"])
        if is_empty_or_emoji_only(name):
            flags.append("empty_or_emoji_only_name")
            details.append("empty or no letters/digits in display name")
            stats_extra["empty_or_emoji_only_names"] += 1

        if rec["has_multiline"]:
            flags.append("multiline_name")
            details.append("display name had embedded newline (collapsed to space)")
            stats_extra["multiline_names"] += 1

        cids: list[str] = rec["contact_ids"]  # type: ignore[assignment]
        multi_cids = [cid for cid in cids if cid in multi_num_cids]
        if multi_cids:
            flags.append("multi_number_person")
            max_sz = max(len(multi_num_cids[cid]) for cid in multi_cids)
            group_size = max(group_size, max_sz)
            group_keys.extend(f"contact_id:{cid}" for cid in multi_cids)
            details.append(f"contact_id has {max_sz} WhatsApp numbers")

        ci_name = name.lower()
        if name and ci_name in same_name_ci_groups:
            nums = same_name_ci_groups[ci_name]
            group_size = max(group_size, len(nums))
            # Check whether this is strictly across different contact_ids or same person
            group_cids = {
                cid for n in nums for cid in merged_records[n]["contact_ids"]  # type: ignore[union-attr]
            }
            if len(group_cids) > 1 or not multi_cids:
                flags.append("same_name_different_numbers")
                details.append(f"{len(nums)} different numbers share display name (case-insensitive)")
                group_keys.append(f"name_ci:{ci_name}")
            if name in same_name_exact_groups:
                details.append("exact display name collision")

        if not rec["has_voip_call"] or not rec["has_video_call"]:
            flags.append("profile_only_no_voip")
            details.append("missing voip/video call mimetype (may restrict calling)")
            stats_extra["profile_only_no_voip"] += 1

        for fl in flags:
            flag_counts[fl] += 1

        # Actionable review flags vs informational-only flags
        needs_review = bool(flags)
        deduped.append(
            {
                "number": str(rec["number"]),
                "display_name": name,
                "display_name_normalized": str(rec["display_name_normalized"]),
                "country_code": str(rec["country_code"]),
                "region": str(rec["region"]),
                "contact_ids": ";".join(cids),
                "raw_contact_ids": ";".join(rec["raw_contact_ids"]),  # type: ignore[arg-type]
                "whatsapp_jid": str(rec["whatsapp_jid"]),
                "has_voip_call": "true" if rec["has_voip_call"] else "false",
                "has_video_call": "true" if rec["has_video_call"] else "false",
                "merged_count": str(merged_count),
                "valid_number": "true" if rec["valid_number"] else "false",
                "flags": ";".join(flags),
                "needs_review": "true" if needs_review else "false",
                "review_note": "; ".join(details),
            }
        )

        if needs_review:
            review_rows.append(
                {
                    "flag_types": ";".join(flags),
                    "number": str(rec["number"]),
                    "display_name": name,
                    "country_code": str(rec["country_code"]),
                    "contact_ids": ";".join(cids),
                    "raw_numbers_seen": ";".join(rec["raw_numbers_seen"]),  # type: ignore[arg-type]
                    "merged_count": str(merged_count),
                    "group_key": ";".join(group_keys),
                    "group_size": str(group_size),
                    "has_voip_call": "true" if rec["has_voip_call"] else "false",
                    "has_video_call": "true" if rec["has_video_call"] else "false",
                    "detail": "; ".join(details),
                    "decision": "",  # User fills in: keep / skip (never auto-guessed)
                }
            )

    # Sort review.csv grouped by flag_types then group_key/display_name for easy review.
    review_rows.sort(
        key=lambda r: (
            r["flag_types"],
            r["group_key"] or r["display_name"].lower(),
            r["number"],
        )
    )

    meta = {
        "flag_counts": dict(flag_counts),
        "country_counts": dict(country_counts.most_common()),
        **stats_extra,
    }
    return deduped, review_rows, meta


def _write_csv_atomic(path: Path, fieldnames: tuple[str, ...], rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(path)


def run_deduplicate(
    input_path: Path,
    deduped_path: Path,
    review_path: Path,
    default_region: str = DEFAULT_COUNTRY_CODE,
) -> DedupSummary:
    """Read contacts.csv, normalize/deduplicate, and write contacts_deduped.csv + review.csv."""
    with input_path.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))

    deduped, review_rows, meta = deduplicate_rows(rows, default_region=default_region)
    _write_csv_atomic(deduped_path, DEDUPED_COLUMNS, deduped)
    _write_csv_atomic(review_path, REVIEW_COLUMNS, review_rows)

    valid_count = sum(1 for r in deduped if r["valid_number"] == "true")
    invalid_count = len(deduped) - valid_count

    return DedupSummary(
        input_path=input_path,
        deduped_path=deduped_path,
        review_path=review_path,
        input_rows=len(rows),
        unique_numbers=len(deduped),
        merged_duplicate_rows=len(rows) - len(deduped),
        valid_numbers=valid_count,
        invalid_numbers=invalid_count,
        country_counts=meta["country_counts"],  # type: ignore[arg-type]
        flag_counts=meta["flag_counts"],  # type: ignore[arg-type]
        review_rows=len(review_rows),
        same_name_groups_exact=int(meta["same_name_groups_exact"]),  # type: ignore[arg-type]
        same_name_groups_ci=int(meta["same_name_groups_ci"]),  # type: ignore[arg-type]
        multi_number_contact_ids=int(meta["multi_number_contact_ids"]),  # type: ignore[arg-type]
        empty_or_emoji_only_names=int(meta["empty_or_emoji_only_names"]),  # type: ignore[arg-type]
        multiline_names=int(meta["multiline_names"]),  # type: ignore[arg-type]
        profile_only_no_voip=int(meta["profile_only_no_voip"]),  # type: ignore[arg-type]
        jid_number_mismatches=int(meta["jid_number_mismatches"]),  # type: ignore[arg-type]
    )
