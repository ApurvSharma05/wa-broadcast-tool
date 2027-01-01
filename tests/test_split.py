"""Tests for Phase 3 broadcast list splitting and manifest integrity."""

import csv
from pathlib import Path

import pytest

from wa_broadcast.split import build_manifest, run_split, verify_manifest


def _make_rows(count: int) -> list[dict[str, str]]:
    return [
        {
            "number": f"+91980000{i:04d}",
            "display_name": f"Contact {count - i:04d}",
            "display_name_normalized": f"contact {count - i:04d}",
            "valid_number": "true",
        }
        for i in range(count)
    ]


def test_split_256_chunks_no_missing_or_repeated():
    rows = _make_rows(600)
    manifest, ex_rev, ex_inv = build_manifest(rows, list_size=256)
    assert ex_rev == 0
    assert ex_inv == 0

    expected = {r["number"] for r in rows}
    dups, missing, counts, crossing = verify_manifest(expected, manifest, list_size=256)
    assert dups == 0
    assert missing == 0
    assert counts == {"BC01": 256, "BC02": 256, "BC03": 88}
    assert crossing == 0
    assert all(r["status"] == "pending" for r in manifest)
    # Deterministic sorted order check
    assert manifest[0]["display_name"] == "Contact 0001"
    assert manifest[-1]["display_name"] == "Contact 0600"


def test_split_deterministic_across_input_permutations():
    rows = _make_rows(300)
    m1, _, _ = build_manifest(rows, list_size=256)
    m2, _, _ = build_manifest(list(reversed(rows)), list_size=256)
    assert m1 == m2


def test_split_respects_review_skips_and_excludes_invalid(tmp_path: Path):
    rows = _make_rows(5)
    rows.append({
        "number": "+911234",
        "display_name": "Bad",
        "display_name_normalized": "bad",
        "valid_number": "false",
    })
    deduped_csv = tmp_path / "contacts_deduped.csv"
    with deduped_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["number", "display_name", "display_name_normalized", "valid_number"])
        w.writeheader()
        w.writerows(rows)

    review_csv = tmp_path / "review.csv"
    with review_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["number", "decision"])
        w.writeheader()
        w.writerow({"number": "+919800000000", "decision": "skip"})
        w.writerow({"number": "+919800000001", "decision": "keep"})
        w.writerow({"number": "+919800000002", "decision": ""})

    manifest_csv = tmp_path / "manifest.csv"
    summary = run_split(deduped_csv, manifest_csv, review_path=review_csv, list_size=2)
    assert summary.excluded_by_review == 1
    assert summary.excluded_invalid == 1
    assert summary.assigned_rows == 4
    assert summary.unique_numbers == 4
    assert summary.duplicate_numbers == 0
    assert summary.missing_numbers == 0
    assert summary.list_counts == {"BC01": 2, "BC02": 2}

    with manifest_csv.open("r", encoding="utf-8", newline="") as fh:
        loaded = list(csv.DictReader(fh))
        assert list(loaded[0].keys()) == ["number", "display_name", "list_id", "status"]
        assert "+919800000000" not in {r["number"] for r in loaded}
        assert "+911234" not in {r["number"] for r in loaded}


def test_split_rejects_duplicate_input_number():
    rows = _make_rows(2)
    rows.append(dict(rows[0]))
    with pytest.raises(ValueError, match="Duplicate phone number"):
        build_manifest(rows, list_size=256)
