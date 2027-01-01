"""CLI entry point for wa-broadcast-tool."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .adb_client import AdbClient, AdbError
from .checkpoint import CheckpointStore
from .config import DEFAULT_COUNTRY_CODE, DEFAULT_LIST_SIZE, LIST_PREFIX
from .creator import (
    ListPlan,
    SafetyStopError,
    build_execution_plan,
    format_dry_run_report,
    load_manifest,
    select_pilot_entries,
)
from .dedup import run_deduplicate
from .export import export_contacts
from .sequential import run_sequential_from_snapshot, scan_picker_snapshot, test_jumps
from .split import run_split


def _cmd_export(args: argparse.Namespace) -> int:
    client = AdbClient(adb_path=args.adb, serial=args.serial)
    summary = export_contacts(client, Path(args.output))
    print(f"Export complete -> {summary.output_path}")
    print(f"  Raw WhatsApp data rows parsed: {summary.total_raw_whatsapp_rows}")
    for mt, cnt in summary.mimetype_counts.items():
        print(f"    {mt}: {cnt}")
    print(f"  Malformed rows: {summary.malformed_rows}")
    print(f"  Exported rows (contacts.csv): {summary.exported_rows}")
    print(f"  Unique WhatsApp JIDs: {summary.unique_jids}")
    print(f"  Duplicate JID rows: {summary.duplicate_jid_rows}")
    print(f"  Profile-only (no voip call row): {summary.profile_only_without_voip}")
    print(f"  Voip/video missing from profile: {summary.voip_or_video_not_in_profile}")
    print(f"  Empty display names: {summary.empty_display_names}")
    print(f"  Multiline display names: {summary.multiline_display_names}")
    print(f"  Exact duplicate names (>1 JID): {summary.exact_duplicate_names}")
    print(f"  Case-insensitive duplicate names (>1 JID): {summary.ci_duplicate_names}")
    if summary.malformed_rows > 0:
        print("WARNING: Some rows failed to parse; inspect before continuing.", file=sys.stderr)
        return 2
    return 0


def _cmd_dedup(args: argparse.Namespace) -> int:
    summary = run_deduplicate(
        input_path=Path(args.input),
        deduped_path=Path(args.deduped),
        review_path=Path(args.review),
        default_region=args.default_region,
    )
    print(f"Deduplication complete -> {summary.deduped_path}, {summary.review_path}")
    print(f"  Input rows: {summary.input_rows}")
    print(f"  Unique phone numbers: {summary.unique_numbers}")
    print(f"  Merged duplicate rows: {summary.merged_duplicate_rows}")
    print(f"  Valid E.164 numbers: {summary.valid_numbers}")
    print(f"  Invalid / unparseable numbers: {summary.invalid_numbers}")
    print("  Country codes:")
    for cc, cnt in summary.country_counts.items():
        print(f"    {cc}: {cnt}")
    print(f"  Review rows written (review.csv): {summary.review_rows}")
    print("  Flag counts (a row may have multiple flags):")
    for fl, cnt in sorted(summary.flag_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"    {fl}: {cnt}")
    print(f"  Exact same-name groups (>1 number): {summary.same_name_groups_exact}")
    print(f"  Case-insensitive same-name groups (>1 number): {summary.same_name_groups_ci}")
    print(f"  Multi-number contact_ids: {summary.multi_number_contact_ids}")
    print(f"  Empty / emoji-only names: {summary.empty_or_emoji_only_names}")
    print(f"  Multiline names: {summary.multiline_names}")
    print(f"  Profile-only (missing voip/video): {summary.profile_only_no_voip}")
    print(f"  JID vs E.164 mismatches: {summary.jid_number_mismatches}")
    return 0


def _cmd_split(args: argparse.Namespace) -> int:
    review_path = Path(args.review) if args.review else None
    summary = run_split(
        input_path=Path(args.input),
        manifest_path=Path(args.manifest),
        review_path=review_path,
        list_size=args.list_size,
        prefix=args.prefix,
    )
    print(f"Split complete -> {summary.manifest_path}")
    print(f"  Input rows: {summary.input_rows}")
    print(f"  Excluded by review.csv (skip): {summary.excluded_by_review}")
    print(f"  Excluded invalid numbers: {summary.excluded_invalid}")
    print(f"  Assigned rows: {summary.assigned_rows}")
    print(f"  Unique numbers: {summary.unique_numbers}")
    print(f"  Duplicate numbers: {summary.duplicate_numbers}")
    print(f"  Missing numbers: {summary.missing_numbers}")
    print(f"  List size limit: {summary.list_size}")
    print(f"  Lists created ({len(summary.list_counts)}):")
    for lid, cnt in summary.list_counts.items():
        print(f"    {lid}: {cnt}")
    print(f"  Case-insensitive duplicate names crossing a list boundary: {summary.duplicate_name_pairs_crossing_boundary}")
    if summary.duplicate_numbers > 0 or summary.missing_numbers > 0:
        print("ERROR: Manifest verification failed!", file=sys.stderr)
        return 2
    return 0


def _cmd_dry_run(args: argparse.Namespace) -> int:
    entries = load_manifest(Path(args.manifest))
    ckpt = CheckpointStore(Path(args.checkpoint))
    if args.pilot:
        row_ids = [int(x.strip()) for x in args.rows.split(",") if x.strip()] if args.rows else None
        chosen = select_pilot_entries(
            entries,
            count=args.pilot_count,
            list_id=args.pilot_list,
            row_indices_1based=row_ids,
        )
        plans = [
            ListPlan(
                list_id="PILOT",
                total_in_manifest=len(chosen),
                already_completed=0,
                to_select=chosen,
                already_done_list=False,
            )
        ]
        print(format_dry_run_report(plans, is_pilot=True))
    else:
        list_filter = {x.strip() for x in args.lists.split(",") if x.strip()} if args.lists else None
        plans = build_execution_plan(entries, ckpt, list_filter=list_filter)
        print(format_dry_run_report(plans, is_pilot=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wa-broadcast",
        description="Local-only WhatsApp broadcast list creator over ADB (lists only, never sends messages).",
    )
    parser.add_argument("--adb", default=None, help="Explicit path to adb.exe")
    parser.add_argument("--serial", default=None, help="ADB device serial (if multiple connected)")

    sub = parser.add_subparsers(dest="command", required=True)
    p_export = sub.add_parser("export", help="Phase 1: Export WhatsApp contacts to contacts.csv")
    p_export.add_argument("--output", default="contacts.csv", help="Output CSV path")
    p_export.set_defaults(func=_cmd_export)

    p_dedup = sub.add_parser(
        "dedup",
        help="Phase 2: Normalize to E.164, deduplicate by phone number, write review.csv",
    )
    p_dedup.add_argument("--input", default="contacts.csv", help="Input contacts CSV")
    p_dedup.add_argument("--deduped", default="contacts_deduped.csv", help="Output deduplicated CSV")
    p_dedup.add_argument("--review", default="review.csv", help="Output review CSV")
    p_dedup.add_argument(
        "--default-region",
        default=DEFAULT_COUNTRY_CODE,
        help="Default ISO region code when country code is missing (default: IN / +91)",
    )
    p_dedup.set_defaults(func=_cmd_dedup)

    p_split = sub.add_parser(
        "split",
        help="Phase 3: Split contacts into broadcast lists and write manifest.csv",
    )
    p_split.add_argument("--input", default="contacts_deduped.csv", help="Input deduplicated CSV")
    p_split.add_argument("--review", default="review.csv", help="Optional review CSV for skip decisions")
    p_split.add_argument("--manifest", default="manifest.csv", help="Output manifest CSV")
    p_split.add_argument("--list-size", type=int, default=DEFAULT_LIST_SIZE, help="Max contacts per list (default: 256)")
    p_split.add_argument("--prefix", default=LIST_PREFIX, help="List ID prefix (default: BC)")
    p_split.set_defaults(func=_cmd_split)

    p_dry = sub.add_parser(
        "create",
        help="Phase 4/5: Plan (--dry-run) or create broadcast lists from manifest.csv",
    )
    p_dry.add_argument("--manifest", default="manifest.csv", help="Input manifest CSV")
    p_dry.add_argument("--checkpoint", default="checkpoints/state.json", help="Checkpoint JSON path")
    p_dry.add_argument("--dry-run", action="store_true", help="Print masked plan without touching the phone")
    p_dry.add_argument("--lists", default="", help="Comma-separated list IDs to include (default: all)")
    p_dry.add_argument("--pilot", action="store_true", help="Select only 5 pilot contacts")
    p_dry.add_argument("--pilot-count", type=int, default=5, help="Pilot contact count (default: 5)")
    p_dry.add_argument("--pilot-list", default="BC01", help="List ID to pull pilot contacts from")
    p_dry.add_argument("--rows", default="", help="Explicit 1-based manifest row indices for pilot, comma-separated")
    p_dry.set_defaults(func=_cmd_dry_run_or_create)

    p_scan = sub.add_parser(
        "scan",
        help="Phase 5 step 1: read-only full picker scan saved to checkpoints/picker_snapshot.json",
    )
    p_scan.add_argument("--snapshot", default="checkpoints/picker_snapshot.json", help="Output snapshot JSON")
    p_scan.add_argument("--deduped", default="contacts_deduped.csv", help="Deduplicated CSV for cross-check")
    p_scan.add_argument("--list-size", type=int, default=DEFAULT_LIST_SIZE, help="Max enabled contacts per list (default: 256)")
    p_scan.add_argument("--stay-awake", action="store_true", help="Temporarily enable svc power stayon usb and restore afterward")
    p_scan.set_defaults(func=_cmd_scan)

    p_jumps = sub.add_parser(
        "test-jumps",
        help="Dry-run on device: jump to every BC01..BC08 boundary and verify locate() (zero taps)",
    )
    p_jumps.add_argument("--snapshot", default="checkpoints/picker_snapshot.json", help="Input snapshot JSON")
    p_jumps.add_argument("--list-size", type=int, default=DEFAULT_LIST_SIZE, help="Max enabled contacts per list (default: 256)")
    p_jumps.add_argument("--prefix", default=LIST_PREFIX, help="List ID prefix (default: BC)")
    p_jumps.set_defaults(func=_cmd_test_jumps)

    p_seq = sub.add_parser(
        "create-seq",
        help="Phase 5 step 2: create BC01..BC08 strictly against checkpoints/picker_snapshot.json",
    )
    p_seq.add_argument("--snapshot", default="checkpoints/picker_snapshot.json", help="Input snapshot JSON from `scan`")
    p_seq.add_argument("--checkpoint", default="checkpoints/sequential_state.json", help="Sequential checkpoint JSON")
    p_seq.add_argument("--list-size", type=int, default=DEFAULT_LIST_SIZE, help="Max enabled contacts per list (default: 256)")
    p_seq.add_argument("--prefix", default=LIST_PREFIX, help="List ID prefix (default: BC)")
    p_seq.add_argument("--max-lists", type=int, default=12, help="Safety cap on number of lists created in one run")
    p_seq.add_argument("--no-verify-members", action="store_true", help="Skip scrolling Info member list (still checks recipient count)")
    p_seq.add_argument("--stay-awake", action="store_true", help="Temporarily enable svc power stayon usb and restore afterward")
    p_seq.add_argument("--move-px", type=int, default=990, help="Scroll step in px during selection (default: 990; raise after test-jumps)")
    p_seq.add_argument("--start-after-index", type=int, default=None, help="Start after this already-covered snapshot index (e.g. 259)")
    p_seq.add_argument("--first-list-num", type=int, default=1, help="Number of the first list to create (default: 1)")
    p_seq.set_defaults(func=_cmd_create_seq)
    return parser


def _cmd_scan(args: argparse.Namespace) -> int:
    summary = scan_picker_snapshot(
        snapshot_path=Path(args.snapshot),
        deduped_csv_path=Path(args.deduped) if args.deduped else None,
        list_size=args.list_size,
        adb_path=args.adb,
        serial=args.serial,
        stay_awake=args.stay_awake,
    )
    print(f"Scan complete -> {summary['snapshot_path']}")
    print(f"  Total rows: {summary['total_rows']} (enabled={summary['enabled_rows']}, disabled={summary['disabled_rows']})")
    print(f"  Headers seen: {summary['headers_seen']}")
    print(f"  Unknown headers: {summary['unknown_headers']}")
    print(f"  Duplicate 6-name windows: {summary['duplicate_6row_window_count']}")
    print(f"  Section counts: {summary['sections']}")
    print(f"  Disabled reasons: {summary['disabled_reasons']}")
    print(f"  Dedup cross-check: {summary['dedup_cross_check']}")
    if summary.get("diff_csv_path"):
        print(f"  Local diff CSV (gitignored, not printed): {summary['diff_csv_path']}")
    print(f"  Elapsed: {summary['elapsed_s']}s ({summary['scrolls']} scrolls)")
    print("  Planned slices:")
    for lid, target, dis, s_i, e_i in summary["slices"]:
        print(f"    {lid}: enabled={target}, disabled_skipped={dis}, range=[{s_i}..{e_i}]")
    return 0


def _cmd_test_jumps(args: argparse.Namespace) -> int:
    test_jumps(
        snapshot_path=Path(args.snapshot),
        list_size=args.list_size,
        prefix=args.prefix,
        adb_path=args.adb,
        serial=args.serial,
    )
    return 0


def _cmd_create_seq(args: argparse.Namespace) -> int:
    run_sequential_from_snapshot(
        snapshot_path=Path(args.snapshot),
        checkpoint_path=Path(args.checkpoint),
        list_size=args.list_size,
        prefix=args.prefix,
        max_lists=args.max_lists,
        verify_members=not args.no_verify_members,
        stay_awake=args.stay_awake,
        move_px=args.move_px,
        start_after_index=args.start_after_index,
        first_list_num=args.first_list_num,
        adb_path=args.adb,
        serial=args.serial,
    )
    return 0


def _cmd_dry_run_or_create(args: argparse.Namespace) -> int:
    if args.dry_run:
        return _cmd_dry_run(args)
    print(
        "Live creation is gated until u2.apk push is approved and post-selection Confirm/rename selectors are verified.",
        file=sys.stderr,
    )
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except SafetyStopError as exc:
        print(f"SAFETY STOP: {exc}", file=sys.stderr)
        return 2
    except (AdbError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
