"""Atomic checkpointing so reruns never recreate lists or re-add contacts."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .split import MANIFEST_COLUMNS


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class ListProgress:
    status: str = "pending"  # pending | in_progress | created | verified | halted
    expected_count: int = 0
    added_numbers: list[str] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    verified_member_count: int | None = None
    verified_mismatches: list[str] = field(default_factory=list)
    wa_list_label: str = ""
    renamed: bool = False
    updated_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "expected_count": self.expected_count,
            "added_numbers": list(self.added_numbers),
            "skipped": list(self.skipped),
            "verified_member_count": self.verified_member_count,
            "verified_mismatches": list(self.verified_mismatches),
            "wa_list_label": self.wa_list_label,
            "renamed": self.renamed,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> ListProgress:
        return cls(
            status=str(data.get("status", "pending")),
            expected_count=int(data.get("expected_count", 0)),
            added_numbers=list(data.get("added_numbers", [])),  # type: ignore[arg-type]
            skipped=list(data.get("skipped", [])),  # type: ignore[arg-type]
            verified_member_count=data.get("verified_member_count"),  # type: ignore[arg-type]
            verified_mismatches=list(data.get("verified_mismatches", [])),  # type: ignore[arg-type]
            wa_list_label=str(data.get("wa_list_label", "")),
            renamed=bool(data.get("renamed", False)),
            updated_at=str(data.get("updated_at", "")),
        )


class CheckpointStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lists: dict[str, ListProgress] = {}
        self.completed_numbers: set[str] = set()
        if path.is_file():
            self.load()

    def load(self) -> None:
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.lists = {
            lid: ListProgress.from_dict(ldata)
            for lid, ldata in raw.get("lists", {}).items()
        }
        completed: set[str] = set(raw.get("completed_numbers", []))
        for lp in self.lists.values():
            if lp.status in ("created", "verified"):
                completed.update(lp.added_numbers)
        self.completed_numbers = completed

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": _utc_now(),
            "completed_numbers": sorted(self.completed_numbers),
            "lists": {lid: lp.to_dict() for lid, lp in sorted(self.lists.items())},
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def ensure_list(self, list_id: str, expected_count: int) -> ListProgress:
        if list_id not in self.lists:
            self.lists[list_id] = ListProgress(
                status="pending",
                expected_count=expected_count,
                updated_at=_utc_now(),
            )
        return self.lists[list_id]

    def is_list_done(self, list_id: str) -> bool:
        lp = self.lists.get(list_id)
        return lp is not None and lp.status in ("created", "verified")

    def mark_list_created(self, list_id: str, added_numbers: list[str], wa_label: str = "") -> None:
        lp = self.ensure_list(list_id, len(added_numbers))
        lp.status = "created"
        lp.added_numbers = list(dict.fromkeys(added_numbers))
        lp.wa_list_label = wa_label
        lp.updated_at = _utc_now()
        self.completed_numbers.update(lp.added_numbers)
        self.save()

    def record_skip(self, list_id: str, number: str, reason: str) -> None:
        lp = self.ensure_list(list_id, 0)
        lp.skipped.append({"number": number, "reason": reason})
        lp.updated_at = _utc_now()
        self.save()


def update_manifest_statuses(manifest_path: Path, statuses: dict[str, str]) -> None:
    """Atomically update `status` column in manifest.csv for given E.164 numbers."""
    with manifest_path.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    changed = False
    for row in rows:
        num = row.get("number", "").strip()
        if num in statuses and row.get("status") != statuses[num]:
            row["status"] = statuses[num]
            changed = True
    if not changed:
        return
    tmp = manifest_path.with_suffix(manifest_path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=MANIFEST_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    tmp.replace(manifest_path)
