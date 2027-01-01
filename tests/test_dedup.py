"""Tests for Phase 2 E.164 normalization, deduplication, and review flagging."""

from wa_broadcast.dedup import (
    clean_display_name,
    deduplicate_rows,
    is_empty_or_emoji_only,
    normalize_to_e164,
)


def test_normalize_default_india_and_preserves_other_countries():
    # Indian local 10-digit and trunk 0-prefixed -> +91
    assert normalize_to_e164("98765 43210")[:4] == ("+919876543210", "+91", "IN", True)
    assert normalize_to_e164("09876543210")[:4] == ("+919876543210", "+91", "IN", True)
    # Explicit international numbers MUST keep their own country codes
    assert normalize_to_e164("+1 (415) 555-0100")[:4] == ("+14155550100", "+1", "US", True)
    assert normalize_to_e164("+971 50 123 4567")[:4] == ("+971501234567", "+971", "AE", True)
    assert normalize_to_e164("+44 7911 123456")[:4] == ("+447911123456", "+44", "GG", True)
    # IDD 00 prefix keeps foreign country code
    assert normalize_to_e164("0014155550100")[:4] == ("+14155550100", "+1", "US", True)
    # Implicit country code without '+' (>10 digits)
    assert normalize_to_e164("447911123456")[:4] == ("+447911123456", "+44", "GG", True)
    # Invalid / short number
    _, _, _, valid, _ = normalize_to_e164("12345")
    assert not valid


def test_emoji_only_and_unicode_names():
    assert is_empty_or_emoji_only("")
    assert is_empty_or_emoji_only("   ")
    assert is_empty_or_emoji_only("😀🙏")
    assert is_empty_or_emoji_only("... --- !!")
    assert not is_empty_or_emoji_only("राम")
    assert not is_empty_or_emoji_only("A 😀")
    assert not is_empty_or_emoji_only("123")
    assert clean_display_name("Line 1\n  Line\t2") == "Line 1 Line 2"


def test_deduplicate_merges_same_number_and_flags_all_cases():
    rows = [
        # Two rows, same E.164 number in different formats
        {
            "contact_id": "1", "raw_contact_id": "10", "display_name": "Alice",
            "raw_number": "9876543210", "whatsapp_jid": "919876543210@s.whatsapp.net",
            "has_voip_call": "true", "has_video_call": "true",
        },
        {
            "contact_id": "2", "raw_contact_id": "20", "display_name": "Alice Work",
            "raw_number": "+91 98765 43210", "whatsapp_jid": "919876543210@s.whatsapp.net",
            "has_voip_call": "true", "has_video_call": "true",
        },
        # Same name (case-insensitive), different contact_ids & numbers
        {
            "contact_id": "3", "raw_contact_id": "30", "display_name": "Bob",
            "raw_number": "+91 98111 11111", "whatsapp_jid": "919811111111@s.whatsapp.net",
            "has_voip_call": "true", "has_video_call": "true",
        },
        {
            "contact_id": "4", "raw_contact_id": "40", "display_name": "bob",
            "raw_number": "+91 98222 22222", "whatsapp_jid": "919822222222@s.whatsapp.net",
            "has_voip_call": "true", "has_video_call": "true",
        },
        # One person (same contact_id) with two WhatsApp numbers
        {
            "contact_id": "5", "raw_contact_id": "50", "display_name": "Charlie",
            "raw_number": "+91 98333 33333", "whatsapp_jid": "919833333333@s.whatsapp.net",
            "has_voip_call": "true", "has_video_call": "true",
        },
        {
            "contact_id": "5", "raw_contact_id": "51", "display_name": "Charlie",
            "raw_number": "+1 415 555 0199", "whatsapp_jid": "14155550199@s.whatsapp.net",
            "has_voip_call": "false", "has_video_call": "false",
        },
        # Emoji-only name
        {
            "contact_id": "6", "raw_contact_id": "60", "display_name": "🙏🔥",
            "raw_number": "+91 98444 44444", "whatsapp_jid": "919844444444@s.whatsapp.net",
            "has_voip_call": "true", "has_video_call": "true",
        },
        # Invalid number
        {
            "contact_id": "7", "raw_contact_id": "70", "display_name": "Bad Num",
            "raw_number": "1234", "whatsapp_jid": "",
            "has_voip_call": "true", "has_video_call": "true",
        },
        # Multiline name + clean unique contact
        {
            "contact_id": "8", "raw_contact_id": "80", "display_name": "Deepak\nSharma",
            "raw_number": "+91 98555 55555", "whatsapp_jid": "919855555555@s.whatsapp.net",
            "has_voip_call": "true", "has_video_call": "true",
        },
        # Completely clean row -> should NOT appear in review.csv
        {
            "contact_id": "9", "raw_contact_id": "90", "display_name": "Clean Contact",
            "raw_number": "+91 98666 66666", "whatsapp_jid": "919866666666@s.whatsapp.net",
            "has_voip_call": "true", "has_video_call": "true",
        },
    ]

    deduped, review, meta = deduplicate_rows(rows)
    assert len(deduped) == 9  # 10 rows -> 9 unique numbers
    by_num = {r["number"]: r for r in deduped}
    assert "duplicate_number_merged" in by_num["+919876543210"]["flags"]
    assert "merged_name_conflict" in by_num["+919876543210"]["flags"]
    assert "same_name_different_numbers" in by_num["+919811111111"]["flags"]
    assert "same_name_different_numbers" in by_num["+919822222222"]["flags"]
    assert "multi_number_person" in by_num["+919833333333"]["flags"]
    assert "profile_only_no_voip" in by_num["+14155550199"]["flags"]
    assert "empty_or_emoji_only_name" in by_num["+919844444444"]["flags"]
    assert "invalid_number" in by_num["+911234"]["flags"]
    assert "multiline_name" in by_num["+919855555555"]["flags"]
    assert by_num["+919866666666"]["needs_review"] == "false"
    assert all(r["decision"] == "" for r in review)
    assert meta["multi_number_contact_ids"] == 1
    assert meta["same_name_groups_ci"] >= 1
