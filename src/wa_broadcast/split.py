"""Phase 3: Split unique contacts into deterministic broadcast lists (manifest.csv)."""

from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .config import DEFAULT_LIST_SIZE, LIST_PREFIX

MANIFEST_COLUMNS = ("number", "display_name", "list_id", "status")


@dataclass(frozen=True)
class SplitSummary:
    input_path: Path
    manifest_path: Path
    input_rows: int
    excluded_by_review: int
    excluded_invalid: int
    assigned_rows: int
    unique_numbers: int
    duplicate_numbers: int
    missing_numbers: int
    list_size: int
    list_counts: dict[str, int]
    duplicate_name_pairs_crossing_boundary: int


def load_skipped_numbers(review_path: Path | None) -> set[str]:
    """Read numbers marked decision=skip in review.csv (blank or keep stays included)."""
    if review_path is None or not review_path.is_file():
        return set()
    skipped: set[str] = set()
    with review_path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            decision = (row.get("decision") or "").strip().lower()
            num = (row.get("number") or "").strip()
            if decision in ("skip", "exclude", "no", "drop") and num:
                skipped.add(num)
    return skipped


def _format_list_id(index_1based: int, total_lists: int, prefix: str = LIST_PREFIX) -> str:
    width = max(2, len(str(total_lists)))
    return f"{prefix}{index_1based:0{width}d}"


def build_manifest(
    deduped_rows: list[dict[str, str]],
    skipped_numbers: set[str] | None = None,
    list_size: int = DEFAULT_LIST_SIZE,
    prefix: str = LIST_PREFIX,
) -> tuple[list[dict[str, str]], int, int]:
    """Build deterministic manifest rows sorted by (display_name_normalized, number).

    Returns (manifest_rows, excluded_by_review, excluded_invalid).
    """
    if list_size <= 0:
        raise ValueError("list_size must be positive")
    skipped = skipped_numbers or set()

    eligible: list[dict[str, str]] = []
    seen_numbers: set[str] = set()
    excluded_review = 0
    excluded_invalid = 0

    for row in deduped_rows:
        num = (row.get("number") or "").strip()
        if not num or row.get("valid_number", "true").lower() != "true":
            excluded_invalid += 1
            continue
        if num in skipped:
            excluded_review += 1
            continue
        if num in seen_numbers:
            raise ValueError("Duplicate phone number detected in deduplicated input.")
        seen_numbers.add(num)
        eligible.append(row)

    # Fixed, deterministic sort order matching WhatsApp alphabetical order + unique number tie-break.
    eligible.sort(
        key=lambda r: (
            (r.get("display_name_normalized") or r.get("display_name") or "").strip().lower(),
            (r.get("number") or "").strip(),
        )
    )

    total_lists = (len(eligible) + list_size - 1) // list_size if eligible else 0
    manifest: list[dict[str, str]] = []
    for idx, row in enumerate(eligible):
        list_index = (idx // list_size) + 1
        manifest.append(
            {
                "number": row["number"].strip(),
                "display_name": (row.get("display_name") or "").strip(),
                "list_id": _format_list_id(list_index, total_lists, prefix=prefix),
                "status": "pending",
            }
        )

    return manifest, excluded_review, excluded_invalid


def verify_manifest(
    expected_numbers: set[str],
    manifest_rows: list[dict[str, str]],
    list_size: int = DEFAULT_LIST_SIZE,
) -> tuple[int, int, dict[str, int], int]:
    """Verify no number is missing or repeated and every list obeys list_size.

    Returns (duplicate_count, missing_count, list_counts, crossing_boundary_name_groups).
    """
    counts = Counter(r["number"] for r in manifest_rows)
    duplicates = sum(1 for c in counts.values() if c > 1)
    manifest_set = set(counts.keys())
    missing = len(expected_numbers - manifest_set)
    unexpected = len(manifest_set - expected_numbers)
    if unexpected > 0:
        raise AssertionError(f"Manifest contains {unexpected} unexpected numbers.")

    list_counts: dict[str, int] = {}
    name_to_lists: dict[str, set[str]] = {}
    for r in manifest_rows:
        lid = r["list_id"]
        list_counts[lid] = list_counts.get(lid, 0) + 1
        nm = r["display_name"].strip().lower()
        name_to_lists.setdefault(nm, set()).add(lid)

    for lid, cnt in list_counts.items():
        if cnt > list_size:
            raise AssertionError(f"List {lid} exceeds max size {list_size} (has {cnt}).")

    crossing = sum(1 for lids in name_to_lists.values() if len(lids) > 1)
    return duplicates, missing, list_counts, crossing


def run_split(
    input_path: Path,
    manifest_path: Path,
    review_path: Path | None = None,
    list_size: int = DEFAULT_LIST_SIZE,
    prefix: str = LIST_PREFIX,
) -> SplitSummary:
    """Read contacts_deduped.csv, split into fixed lists, write manifest.csv, and verify."""
    with input_path.open("r", encoding="utf-8", newline="") as fh:
        deduped_rows = list(csv.DictReader(fh))

    skipped = load_skipped_numbers(review_path)
    manifest, excluded_review, excluded_invalid = build_manifest(
        deduped_rows,
        skipped_numbers=skipped,
        list_size=list_size,
        prefix=prefix,
    )

    expected = {
        (r.get("number") or "").strip()
        for r in deduped_rows
        if (r.get("number") or "").strip()
        and r.get("valid_number", "true").lower() == "true"
        and (r.get("number") or "").strip() not in skipped
    }
    duplicates, missing, list_counts, crossing = verify_manifest(
        expected, manifest, list_size=list_size
    )

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = manifest_path.with_suffix(manifest_path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=MANIFEST_COLUMNS)
        writer.writeheader()
        writer.writerows(manifest)
    tmp.replace(manifest_path)

    return SplitSummary(
        input_path=input_path,
        manifest_path=manifest_path,
        input_rows=len(deduped_rows),
        excluded_by_review=excluded_review,
        excluded_invalid=excluded_invalid,
        assigned_rows=len(manifest),
        unique_numbers=len({r["number"] for r in manifest}),
        duplicate_numbers=duplicates,
        missing_numbers=missing,
        list_size=list_size,
        list_counts=list_counts,
        duplicate_name_pairs_crossing_boundary=crossing,
    )
