"""Tests for Phase 4 dry-run planning, checkpointing, masking, and safety guards."""

from pathlib import Path

import pytest

from wa_broadcast.checkpoint import CheckpointStore
from wa_broadcast.creator import (
    ManifestEntry,
    build_execution_plan,
    detect_restriction_text,
    format_dry_run_report,
    parse_selected_counter,
    select_pilot_entries,
)


def _sample_entries() -> list[ManifestEntry]:
    return [
        ManifestEntry("+919800000001", "Alice", "BC01", "pending"),
        ManifestEntry("+919800000002", "Bob", "BC01", "pending"),
        ManifestEntry("+919800000003", "Bob", "BC01", "pending"),  # duplicate name
        ManifestEntry("+919800000004", "Charlie", "BC01", "pending"),
        ManifestEntry("+919800000005", "Deepak", "BC01", "pending"),
        ManifestEntry("+919800000006", "Esha", "BC01", "pending"),
        ManifestEntry("+919800000007", "Farah", "BC01", "pending"),
        ManifestEntry("+919800000008", "Gaurav", "BC02", "pending"),
    ]


def test_checkpoint_skips_completed_lists_and_contacts(tmp_path: Path):
    ckpt_path = tmp_path / "state.json"
    ckpt = CheckpointStore(ckpt_path)
    ckpt.mark_list_created("BC01", ["+919800000001", "+919800000002"])

    reloaded = CheckpointStore(ckpt_path)
    assert reloaded.is_list_done("BC01")
    assert not reloaded.is_list_done("BC02")
    assert "+919800000001" in reloaded.completed_numbers

    plans = build_execution_plan(_sample_entries(), reloaded)
    by_id = {p.list_id: p for p in plans}
    assert by_id["BC01"].already_done_list
    assert by_id["BC01"].to_select == []
    assert [e.number for e in by_id["BC02"].to_select] == ["+919800000008"]


def test_pilot_prefers_unique_names_and_dry_run_masks_numbers(tmp_path: Path):
    entries = _sample_entries()
    pilot = select_pilot_entries(entries, count=5, list_id="BC01")
    assert len(pilot) == 5
    # Both "Bob" entries skipped in favor of unique names
    assert all(e.display_name != "Bob" for e in pilot)

    report = format_dry_run_report(
        build_execution_plan(pilot, CheckpointStore(tmp_path / "none.json")),
        is_pilot=True,
    )
    assert "9800000001" not in report
    assert "Alice" not in report
    assert "+********0001" in report


def test_counter_and_restriction_detectors():
    assert parse_selected_counter("0 of 256 selected") == (0, 256)
    assert parse_selected_counter("5 of 256 selected") == (5, 256)
    assert parse_selected_counter("Broadcasts") is None
    assert detect_restriction_text(["Contacts on WhatsApp"]) is None
    assert detect_restriction_text(["Your account is temporarily restricted"]) == "temporarily restricted"


def test_creator_source_never_calls_ime_or_message_send():
    import ast

    src = Path(__file__).resolve().parents[1] / "src" / "wa_broadcast" / "creator.py"
    code = src.read_text(encoding="utf-8")
    tree = ast.parse(code)
    forbidden_calls = {"send_keys", "set_input_ime", "set_fastinput_ime", "hide_keyboard", "clear_text"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in forbidden_calls:
                pytest.fail(f"Forbidden method call in creator.py: {func.attr}()")
            if isinstance(func, ast.Name) and func.id in forbidden_calls:
                pytest.fail(f"Forbidden function call in creator.py: {func.id}()")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            # Ignore module/function docstrings? None of our string literals should mention send/entry ids.
            if node.value in ("com.whatsapp:id/send", "com.whatsapp:id/entry"):
                pytest.fail(f"Forbidden message selector in creator.py: {node.value}")
