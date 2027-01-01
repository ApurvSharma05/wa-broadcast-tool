"""Tests for Android content query parsing, WhatsApp row extraction, and masking."""

from wa_broadcast.config import (
    WHATSAPP_PROFILE_MIMETYPE,
    WHATSAPP_VIDEO_MIMETYPE,
    WHATSAPP_VOIP_MIMETYPE,
)
from wa_broadcast.export import build_export_rows, extract_raw_number, parse_content_query_output
from wa_broadcast.masking import mask_number, mask_text


def test_parse_commas_equals_unicode_and_embedded_newline():
    raw = (
        "Row: 0 _id=101, contact_id=10, raw_contact_id=20, display_name=Doe, John (A=B), "
        f"mimetype={WHATSAPP_PROFILE_MIMETYPE}, data1=910000000001@s.whatsapp.net, "
        "data2=WhatsApp, data3=Message +91 00000 00001, account_type=com.whatsapp\n"
        "Row: 1 _id=102, contact_id=11, raw_contact_id=21, display_name=Line One\n"
        "Line Two, "
        f"mimetype={WHATSAPP_PROFILE_MIMETYPE}, data1=910000000002@s.whatsapp.net, "
        "data2=WhatsApp, data3=Message +91 00000 00002, account_type=com.whatsapp\n"
        "Row: 2 _id=103, contact_id=12, raw_contact_id=22, display_name=नाम 😀, "
        f"mimetype={WHATSAPP_PROFILE_MIMETYPE}, data1=10000000003@s.whatsapp.net, "
        "data2=WhatsApp, data3=NULL, account_type=com.whatsapp\n"
    )
    rows, malformed = parse_content_query_output(raw)
    assert malformed == 0
    assert len(rows) == 3
    assert rows[0]["display_name"] == "Doe, John (A=B)"
    assert rows[1]["display_name"] == "Line One\nLine Two"
    assert rows[1]["data1"] == "910000000002@s.whatsapp.net"
    assert rows[2]["display_name"] == "नाम 😀"
    assert rows[2]["data3"] == ""


def test_parse_display_name_containing_fake_mimetype_comma():
    raw = (
        "Row: 0 _id=1, contact_id=2, raw_contact_id=3, "
        "display_name=Weird, mimetype=note, "
        f"mimetype={WHATSAPP_PROFILE_MIMETYPE}, data1=910000000009@s.whatsapp.net, "
        "data2=WhatsApp, data3=Message +91 00000 00009, account_type=com.whatsapp\n"
    )
    rows, malformed = parse_content_query_output(raw)
    assert malformed == 0
    assert rows[0]["display_name"] == "Weird, mimetype=note"
    assert rows[0]["mimetype"] == WHATSAPP_PROFILE_MIMETYPE


def test_extract_raw_number_prefers_data3_else_jid():
    assert extract_raw_number("910000000001@s.whatsapp.net", "Message +91 00000 00001") == "+91 00000 00001"
    assert extract_raw_number("10000000002@s.whatsapp.net", "Voice call +1 (000) 000-0002") == "+1 (000) 000-0002"
    assert extract_raw_number("910000000003@s.whatsapp.net", "") == "+910000000003"


def test_build_export_rows_flags_voip_and_includes_call_only_jids():
    parsed = [
        {
            "_id": "1", "contact_id": "10", "raw_contact_id": "20",
            "display_name": "Alpha", "mimetype": WHATSAPP_PROFILE_MIMETYPE,
            "data1": "910000000001@s.whatsapp.net", "data2": "WhatsApp",
            "data3": "Message +91 00000 00001", "account_type": "com.whatsapp",
        },
        {
            "_id": "2", "contact_id": "10", "raw_contact_id": "20",
            "display_name": "Alpha", "mimetype": WHATSAPP_VOIP_MIMETYPE,
            "data1": "910000000001@s.whatsapp.net", "data2": "WhatsApp",
            "data3": "Voice call +91 00000 00001", "account_type": "com.whatsapp",
        },
        {
            "_id": "3", "contact_id": "11", "raw_contact_id": "21",
            "display_name": "Beta", "mimetype": WHATSAPP_PROFILE_MIMETYPE,
            "data1": "910000000002@s.whatsapp.net", "data2": "WhatsApp",
            "data3": "Message +91 00000 00002", "account_type": "com.whatsapp",
        },
        {
            "_id": "4", "contact_id": "12", "raw_contact_id": "22",
            "display_name": "Gamma", "mimetype": WHATSAPP_VIDEO_MIMETYPE,
            "data1": "910000000003@s.whatsapp.net", "data2": "WhatsApp",
            "data3": "Video call +91 00000 00003", "account_type": "com.whatsapp",
        },
    ]
    exported, stats = build_export_rows(parsed)
    assert len(exported) == 3
    by_jid = {r["whatsapp_jid"]: r for r in exported}
    assert by_jid["910000000001@s.whatsapp.net"]["has_voip_call"] == "true"
    assert by_jid["910000000001@s.whatsapp.net"]["has_video_call"] == "false"
    assert by_jid["910000000002@s.whatsapp.net"]["has_voip_call"] == "false"
    assert by_jid["910000000003@s.whatsapp.net"]["has_video_call"] == "true"
    assert stats["profile_only_without_voip"] == 1
    assert stats["voip_or_video_not_in_profile"] == 1


def test_masking_hides_digits():
    assert mask_number("+91 98765 43210") == "+********3210"
    assert mask_number("919876543210@s.whatsapp.net") == "********3210@s.whatsapp.net"
    assert "98765" not in mask_text("Error on +91 98765 43210 and 919876543210@s.whatsapp.net")
