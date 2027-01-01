"""Tests for unified locate()-based sequential creator, shift alignment, and safety guards."""

import ast
import tempfile
from pathlib import Path

import pytest

from wa_broadcast.creator import SafetyStopError
from wa_broadcast.sequential import (
    SequentialCheckpoint,
    SnapshotRow,
    VisibleRow,
    align_new_rows_by_shift,
    compare_name_multisets,
    compute_list_slices,
    filter_full_rows,
    find_duplicate_6row_windows,
    find_shift,
    find_unknown_headers,
    locate,
    parse_picker_hierarchy,
    read_settled_screen,
    rects_overlap,
    verify_slices_cover_snapshot,
)


def _vrow(name: str, top_y: int, enabled: bool = True, checked: bool = False, mark: bool = False) -> VisibleRow:
    return VisibleRow(name=name, checked=checked, has_check_mark=mark, enabled=enabled, bounds=(0, top_y, 1080, top_y + 198))


def test_locate_unique_and_rejects_short_or_ambiguous():
    snap = [SnapshotRow(i, n, True, "", "S") for i, n in enumerate(
        ["A", "B", "B", "C", "D", "E", "F", "B", "B", "C", "X", "Y", "Z"]
    )]
    vis_ok = [_vrow(n, 560 + i * 198) for i, n in enumerate(["B", "B", "C", "D", "E", "F"])]
    assert locate(vis_ok, snap) == 1

    # Terminal Invite boundary (<6 rows allowed when at_end=True and tail matches snap)
    tail_vis = [_vrow(n, 560 + i * 198) for i, n in enumerate(["X", "Y", "Z"])]
    assert locate(tail_vis, snap, at_end=True) == 10

    # Empty visible list with at_end=True must NOT hit snap[-0:] bug!
    with pytest.raises(SafetyStopError, match="0 full rows"):
        locate([], snap, at_end=True)

    # Mismatched tail with at_end=True must fail hard (no silent fallback)
    bad_tail = [_vrow(n, 560 + i * 198) for i, n in enumerate(["A", "B", "B"])]
    with pytest.raises(SafetyStopError, match="does not match tail"):
        locate(bad_tail, snap, at_end=True)

    # Too short (<6 rows without at_end)
    with pytest.raises(SafetyStopError, match="only 3"):
        locate(vis_ok[:3], snap)

    # Ambiguous (repeated 6-row block)
    dup_snap = [SnapshotRow(i, "Same", True, "", "S") for i in range(10)]
    dup_vis = [_vrow("Same", 560 + i * 198) for i in range(6)]
    with pytest.raises(SafetyStopError, match="hits=5"):
        locate(dup_vis, dup_snap)


def test_parse_picker_treats_blocked_contact_as_disabled():
    xml = """<hierarchy>
      <node resource-id="com.whatsapp:id/toolbar" class="android.view.ViewGroup" bounds="[0,110][1080,278]">
        <node class="android.widget.TextView" text="248 of 256 selected" bounds="[156,202][443,251]" />
      </node>
      <node resource-id="com.whatsapp:id/contacts_wds_list" class="androidx.recyclerview.widget.RecyclerView" bounds="[0,560][1080,2268]">
        <node resource-id="com.whatsapp:id/row_container" class="android.widget.CheckBox" enabled="true" checked="false" bounds="[0,600][1080,798]">
          <node resource-id="com.whatsapp:id/chat_able_contacts_row_name" text="BlockedPerson" bounds="[216,635][600,700]" />
          <node resource-id="com.whatsapp:id/chat_able_contacts_row_status" text="Blocked. Tap to unblock" bounds="[216,700][693,765]" />
        </node>
      </node>
    </hierarchy>"""
    scr = parse_picker_hierarchy(xml)
    rows = filter_full_rows(scr)
    assert rows[0].enabled is False
    assert rows[0].disabled_reason == "blocked"


def test_locate_checks_enabled_flag_to_catch_drift():
    snap = [SnapshotRow(i, n, i != 2, "", "S") for i, n in enumerate(["A", "B", "C", "D", "E", "F"])]
    # Snapshot says disabled, live says enabled -> MUST still reject!
    vis_wrong = [_vrow(n, 560 + i * 198, enabled=True) for i, n in enumerate(["A", "B", "C", "D", "E", "F"])]
    with pytest.raises(SafetyStopError, match="hits=0"):
        locate(vis_wrong, snap)
    # Snapshot says enabled, live newly classified as blocked (enabled=False) -> allowed!
    snap_all_en = [SnapshotRow(i, n, True, "", "S") for i, n in enumerate(["A", "B", "C", "D", "E", "F"])]
    vis_blocked = [_vrow(n, 560 + i * 198, enabled=(i != 2)) for i, n in enumerate(["A", "B", "C", "D", "E", "F"])]
    assert locate(vis_blocked, snap_all_en) == 0


def test_find_shift_handles_identical_adjacent_names():
    old = [_vrow("A", 560), _vrow("Same", 758), _vrow("Same", 956), _vrow("B", 1154), _vrow("C", 1352), _vrow("D", 1550)]
    new = [_vrow("B", 563), _vrow("C", 761), _vrow("D", 959), _vrow("E", 1157), _vrow("F", 1355)]
    assert [r.name for r in align_new_rows_by_shift(old, new, tol=8, min_overlap=3)] == ["E", "F"]


def test_compute_slices_excludes_disabled_from_256_cap():
    rows = [
        SnapshotRow(0, "A", True, "", "S"),
        SnapshotRow(1, "Biz1", False, "business_not_broadcastable", "S"),
        SnapshotRow(2, "B", True, "", "S"),
        SnapshotRow(3, "C", True, "", "S"),
        SnapshotRow(4, "Biz2", False, "business_not_broadcastable", "S"),
        SnapshotRow(5, "D", True, "", "S"),
    ]
    slices = compute_list_slices(rows, list_size=2, prefix="BC")
    verify_slices_cover_snapshot(rows, slices)
    assert [(s.list_id, s.enabled_indices, s.disabled_indices) for s in slices] == [
        ("BC01", [0, 2], [1]),
        ("BC02", [3, 5], [4]),
    ]


def test_safe_tap_point_avoids_create_fab_and_checkmark_detected():
    xml = """<hierarchy>
      <node resource-id="com.whatsapp:id/toolbar" class="android.view.ViewGroup" bounds="[0,110][1080,278]">
        <node class="android.widget.TextView" text="1 of 256 selected" bounds="[156,202][443,251]" />
      </node>
      <node resource-id="com.whatsapp:id/contacts_wds_list" class="androidx.recyclerview.widget.RecyclerView" bounds="[0,560][1080,2268]">
        <node resource-id="com.whatsapp:id/row_container" class="android.view.ViewGroup" enabled="true" checked="false" bounds="[0,630][1080,828]">
          <node resource-id="com.whatsapp:id/selection_check_mark" bounds="[120,730][192,802]" />
          <node resource-id="com.whatsapp:id/chat_able_contacts_row_name" text="CheckedVG" bounds="[216,690][600,760]" />
        </node>
        <node resource-id="com.whatsapp:id/row_container" class="android.widget.CheckBox" enabled="true" checked="false" bounds="[0,2040][1080,2238]">
          <node resource-id="com.whatsapp:id/chat_able_contacts_row_name" text="UnderFab" bounds="[216,2100][600,2168]" />
        </node>
      </node>
      <node resource-id="com.whatsapp:id/next_btn" bounds="[864,2052][1032,2220]" />
    </hierarchy>"""
    scr = parse_picker_hierarchy(xml)
    rows = filter_full_rows(scr)
    assert rows[0].is_selected is True
    assert rows[0].safe_tap_point == (300, 729)  # left side, clear of FAB x=[864..1032]
    assert scr.next_btn_bounds is not None
    assert rects_overlap(rows[1].bounds, scr.next_btn_bounds, pad=8) is True


def test_parse_picker_ignores_invite_rows_and_flags_section():
    xml = """<hierarchy>
      <node resource-id="com.whatsapp:id/toolbar" class="android.view.ViewGroup" bounds="[0,110][1080,278]">
        <node class="android.widget.TextView" text="0 of 256 selected" bounds="[156,202][443,251]" />
      </node>
      <node resource-id="com.whatsapp:id/contacts_wds_list" class="androidx.recyclerview.widget.RecyclerView" bounds="[0,501][1080,2268]">
        <node resource-id="com.whatsapp:id/row_container" class="android.widget.CheckBox" enabled="true" checked="false" bounds="[0,501][1080,699]">
          <node resource-id="com.whatsapp:id/chat_able_contacts_row_name" text="LastWA" bounds="[216,560][600,630]" />
        </node>
        <node resource-id="com.whatsapp:id/header_textview" text="Invite to WhatsApp" bounds="[48,700][1000,760]" />
        <node resource-id="com.whatsapp:id/row_container" class="android.view.ViewGroup" enabled="true" checked="false" bounds="[0,760][1080,958]">
          <node resource-id="com.whatsapp:id/name" text="NotOnWA" bounds="[216,820][600,890]" />
          <node resource-id="com.whatsapp:id/invite_btn" text="Invite" bounds="[816,785][1080,929]" />
        </node>
      </node>
    </hierarchy>"""
    scr = parse_picker_hierarchy(xml)
    assert scr.saw_invite_section is True
    assert [r.name for r in filter_full_rows(scr)] == ["LastWA"]


def test_checkpoint_pending_status_and_multiset():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "s.json"
        snap = [SnapshotRow(0, "A", True, "", "S"), SnapshotRow(1, "B", True, "", "S")]
        sl = compute_list_slices(snap, list_size=2)[0]
        c = SequentialCheckpoint(p)
        c.mark_pending("BC01", sl, snap)
        assert SequentialCheckpoint(p).status_of("BC01") == "pending"
        c.mark_done("BC01", "verified", 2, 2, 0, 0, True)
        assert SequentialCheckpoint(p).is_done("BC01")
    assert compare_name_multisets(["A", "B", "B"], ["B", "A", "B"]) == (3, 0, 0)


def test_offline_scan_audits_and_settled_screen_check():
    uniq_snap = [SnapshotRow(i, f"C{i}", True, "", "Contacts on WhatsApp") for i in range(10)]
    assert find_duplicate_6row_windows(uniq_snap) == []

    rep_names = ["A", "B", "C", "D", "E", "F", "X", "A", "B", "C", "D", "E", "F"]
    rep_snap = [SnapshotRow(i, n, True, "", "S") for i, n in enumerate(rep_names)]
    dups = find_duplicate_6row_windows(rep_snap)
    assert len(dups) == 1 and dups[0][1] == [0, 7]

    assert find_unknown_headers(["Contacts on WhatsApp", "Invite to WhatsApp"]) == []
    assert find_unknown_headers(["Frequently contacted", "Contacts on WhatsApp"]) == ["Frequently contacted"]

    # Fake device that moves on dump 1->2, then settles on dump 2->3
    dumps = [
        '<hierarchy><node resource-id="com.whatsapp:id/toolbar" class="android.view.ViewGroup"><node class="android.widget.TextView" text="0 of 256 selected"/></node><node resource-id="com.whatsapp:id/contacts_wds_list" bounds="[0,500][1080,2200]"><node resource-id="com.whatsapp:id/row_container" enabled="true" bounds="[0,520][1080,718]"><node resource-id="com.whatsapp:id/chat_able_contacts_row_name" text="A"/></node></node></hierarchy>',
        '<hierarchy><node resource-id="com.whatsapp:id/toolbar" class="android.view.ViewGroup"><node class="android.widget.TextView" text="0 of 256 selected"/></node><node resource-id="com.whatsapp:id/contacts_wds_list" bounds="[0,500][1080,2200]"><node resource-id="com.whatsapp:id/row_container" enabled="true" bounds="[0,600][1080,798]"><node resource-id="com.whatsapp:id/chat_able_contacts_row_name" text="A"/></node></node></hierarchy>',
        '<hierarchy><node resource-id="com.whatsapp:id/toolbar" class="android.view.ViewGroup"><node class="android.widget.TextView" text="0 of 256 selected"/></node><node resource-id="com.whatsapp:id/contacts_wds_list" bounds="[0,500][1080,2200]"><node resource-id="com.whatsapp:id/row_container" enabled="true" bounds="[0,600][1080,798]"><node resource-id="com.whatsapp:id/chat_able_contacts_row_name" text="A"/></node></node></hierarchy>',
    ]

    class _FakeDev:
        def __init__(self):
            self.i = 0

        def dump_hierarchy(self, compressed=False):
            out = dumps[min(self.i, len(dumps) - 1)]
            self.i += 1
            return out

    settled = read_settled_screen(_FakeDev(), expected_count=0, settle_gap_s=0.01)
    assert settled.selected_count == 0
    assert filter_full_rows(settled)[0].top_y == 600


def test_sequential_source_never_calls_ime_or_message_send():
    src = Path(__file__).resolve().parents[1] / "src" / "wa_broadcast" / "sequential.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    forbidden = {"send_keys", "set_input_ime", "set_fastinput_ime", "hide_keyboard", "clear_text"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in forbidden:
            pytest.fail(f"Forbidden call: {node.func.attr}()")
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in ("com.whatsapp:id/send", "com.whatsapp:id/entry"):
            pytest.fail(f"Forbidden selector: {node.value}")
