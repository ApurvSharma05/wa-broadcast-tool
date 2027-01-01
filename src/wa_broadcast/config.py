"""Configuration, ADB discovery, and verified WhatsApp UI selectors (Phase 0)."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

DEFAULT_COUNTRY_CODE = "IN"
DEFAULT_LIST_SIZE = 256
LIST_PREFIX = "BC"

WHATSAPP_PACKAGE = "com.whatsapp"
WHATSAPP_BUSINESS_PACKAGE = "com.whatsapp.w4b"

WHATSAPP_PROFILE_MIMETYPE = "vnd.android.cursor.item/vnd.com.whatsapp.profile"
WHATSAPP_VOIP_MIMETYPE = "vnd.android.cursor.item/vnd.com.whatsapp.voip.call"
WHATSAPP_VIDEO_MIMETYPE = "vnd.android.cursor.item/vnd.com.whatsapp.video.call"
WHATSAPP_MIMETYPES = (
    WHATSAPP_PROFILE_MIMETYPE,
    WHATSAPP_VOIP_MIMETYPE,
    WHATSAPP_VIDEO_MIMETYPE,
)

CONTACTS_DATA_URI = "content://com.android.contacts/data"

# Verified on Android 13 / Android 16 (realme UI V13/V16, WhatsApp 2.26.49.97)
HOME_ACTIVITY = "com.whatsapp.home.ui.HomeActivity"
BROADCAST_HOME_ACTIVITY = (
    "com.whatsapp.conversation.delegate.broadcastlisthome.BroadcastListHomeActivity"
)
BROADCAST_PICKER_ACTIVITY = (
    "com.whatsapp.contact.ui.picker.broadcast.BroadcastListMembersSelector"
)
BROADCAST_CONVERSATION_ACTIVITY = "com.whatsapp.Conversation"
BROADCAST_INFO_ACTIVITY = "com.whatsapp.chatinfo.BroadcastListChatInfoActivity"


@dataclass(frozen=True)
class WhatsAppSelectors:
    """Resource IDs verified via live UI hierarchy inspection in Phase 0."""

    # HomeActivity
    overflow_button: str = "com.whatsapp:id/menuitem_overflow"
    # Overflow PopupWindow
    menu_broadcast_lists: str = "com.whatsapp:id/menuitem_new_broadcast"
    # BroadcastListHomeActivity
    broadcast_counter_container: str = "com.whatsapp:id/broadcast_counter_view_stub"
    broadcast_delivered_amount: str = "com.whatsapp:id/delivered_amount"
    broadcast_remaining_amount: str = "com.whatsapp:id/remaining_amount"
    broadcast_description: str = "com.whatsapp:id/description"
    broadcast_lists_recycler: str = "com.whatsapp:id/broadcast_lists_recycler_view"
    broadcast_list_name: str = "com.whatsapp:id/broadcast_list_name"
    broadcast_list_recipient_count: str = "com.whatsapp:id/broadcast_list_recipient_count"
    create_new_broadcast_button: str = "com.whatsapp:id/create_new_broadcast_button"
    # BroadcastListMembersSelector
    toolbar: str = "com.whatsapp:id/toolbar"
    search_button: str = "com.whatsapp:id/menuitem_search"
    search_view: str = "com.whatsapp:id/wds_search_view"
    search_input: str = "com.whatsapp:id/search_src_text"
    search_clear_button: str = "com.whatsapp:id/trailing_button"
    search_back_button: str = "com.whatsapp:id/back"
    picker_warning_text: str = "com.whatsapp:id/warning_text"
    picker_list: str = "com.whatsapp:id/contacts_wds_list"
    picker_section_header: str = "com.whatsapp:id/header_textview"
    picker_row_container: str = "com.whatsapp:id/row_container"
    picker_row_name: str = "com.whatsapp:id/chat_able_contacts_row_name"
    picker_selection_check: str = "com.whatsapp:id/selection_check"
    picker_no_matches: str = "com.whatsapp:id/search_no_matches"
    picker_fast_scroller: str = "com.whatsapp:id/contacts_fast_scroller"
    picker_selected_list: str = "com.whatsapp:id/selected_list"
    picker_selected_items: str = "com.whatsapp:id/selected_items"
    picker_confirm_button: str = "com.whatsapp:id/next_btn"
    # Broadcast Conversation (NEVER touch entry/send!)
    conversation_info_banner: str = "com.whatsapp:id/info"
    # BroadcastListChatInfoActivity
    info_group_title: str = "com.whatsapp:id/group_title"
    info_participants_title: str = "com.whatsapp:id/participants_title"
    info_edit_recipients_text: str = "com.whatsapp:id/add_participant_text"
    info_member_name: str = "com.whatsapp:id/name"
    # Rename dialog
    rename_edit_text: str = "com.whatsapp:id/edit_text"
    rename_counter: str = "com.whatsapp:id/counter_tv"
    rename_ok_button: str = "com.whatsapp:id/ok_btn"
    rename_cancel_button: str = "com.whatsapp:id/cancel_btn"


SELECTORS = WhatsAppSelectors()

_COMMON_ADB_PATHS = (
    Path(r"C:\platform-tools\adb.exe"),
    Path(r"C:\Android\platform-tools\adb.exe"),
)


def find_adb(explicit_path: str | None = None) -> str:
    """Locate adb executable via explicit flag, ADB_PATH env var, PATH, or known dirs."""
    candidates: list[str] = []
    if explicit_path:
        candidates.append(explicit_path)
    env_adb = os.environ.get("ADB_PATH")
    if env_adb:
        candidates.append(env_adb)
    which_adb = shutil.which("adb")
    if which_adb:
        candidates.append(which_adb)
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(
            str(Path(local_app_data) / "Android" / "Sdk" / "platform-tools" / "adb.exe")
        )
    candidates.extend(str(p) for p in _COMMON_ADB_PATHS)

    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate))

    raise FileNotFoundError(
        "Could not locate adb.exe. Pass --adb <path>, set ADB_PATH, or add platform-tools to PATH."
    )
