# wa-broadcast-tool

Local-only Python CLI for creating WhatsApp broadcast lists from Android contacts over ADB (USB debugging) using `uiautomator2`.

> **Safety & Privacy Scope**
> - **Create and rename broadcast lists only.** Never types, sends, or forwards any message.
> - **Read-only on phone contacts.** Never modifies, adds, deletes, or unblocks contacts.
> - **No `pm install` of helper IME APKs.** Only pushes `assets/u2.apk` to `/data/local/tmp/u2.apk` and executes it via `app_process`. Calls to `send_keys`, `set_input_ime`, `clear_text`, and `hide_keyboard` are forbidden and guarded by AST unit tests.
> - **Local-only data.** All CSV exports, review files, snapshots, checkpoints, and UI dumps are gitignored. Phone numbers are masked in logs.
> - No root, no modified WhatsApp, and no anti-detection evasion.
> - *Note:* Automated UI tapping carries WhatsApp account warning/restriction risk; creating lists manually remains the lower-risk choice.

## Requirements
- Windows / PowerShell (works cross-platform with `adb` on `PATH`)
- [`uv`](https://docs.astral.sh/uv/)
- Android SDK Platform-Tools (`adb` on `PATH`, or pass `--adb <path>` / set `ADB_PATH`)
- Android phone with USB debugging enabled and standard WhatsApp (`com.whatsapp`)

## Setup & Tests
```powershell
uv sync
uv run pytest -v
```

## Workflow
1. **Export WhatsApp contacts (read-only from `content://com.android.contacts/data`):**
   ```powershell
   uv run wa-broadcast export --output contacts.csv
   ```
2. **Normalize to E.164 & deduplicate (default region `IN` / `+91`, preserves foreign country codes):**
   ```powershell
   uv run wa-broadcast dedup --input contacts.csv --deduped contacts_deduped.csv --review review.csv
   ```
3. **Split into deterministic lists (`max 256` each) and verify zero missing/repeated numbers:**
   ```powershell
   uv run wa-broadcast split --input contacts_deduped.csv --review review.csv --manifest manifest.csv --list-size 256 --prefix BC
   ```
4. **Dry-run plan (no device touch):**
   ```powershell
   uv run wa-broadcast create --dry-run --pilot
   uv run wa-broadcast create --dry-run
   ```
5. **Read-only full scan of WhatsApp's broadcast picker (captures in-app/LID contacts & disabled/blocked rows):**
   ```powershell
   uv run wa-broadcast scan --snapshot checkpoints/picker_snapshot.json --deduped contacts_deduped.csv --list-size 256 --stay-awake
   ```
6. **Verify jump/anchor alignment across all list boundaries (zero contact taps):**
   ```powershell
   uv run wa-broadcast test-jumps --snapshot checkpoints/picker_snapshot.json --list-size 256 --prefix BC
   ```
7. **Create & rename broadcast lists sequentially (with checkpointing & `pending` guard):**
   ```powershell
   uv run wa-broadcast create-seq --snapshot checkpoints/picker_snapshot.json --checkpoint checkpoints/sequential_state.json --list-size 256 --prefix BC --max-lists 1 --stay-awake
   uv run wa-broadcast create-seq --snapshot checkpoints/picker_snapshot.json --checkpoint checkpoints/sequential_state.json --list-size 256 --prefix BC --stay-awake
   ```
   Pass `--no-verify-members` to skip scrolling the full Info member list (still checks pre-confirm count, renames, and verifies the Info recipient count header).

## Key Safeguards Built In
- Stops cleanly at the `"Invite to WhatsApp"` section (which reuses `row_container` with `invite_btn`).
- Automatically skips disabled business rows (`"You can't add this business to a Broadcast list."`) and blocked contacts (`"Blocked. Tap to unblock"`) without unblocking anyone.
- Detects recycled checked `ViewGroup` rows via `selection_check_mark` so they are never accidentally deselected.
- Uses a single unified `locate()` matcher checking both name and `enabled` state, with strict tail anchoring at the Invite boundary and settled-screen verification after long jumps.
- Retries only hierarchy reads (`read_screen`), never taps.
- Records `"pending"` before tapping `Create` so restarts never silently recreate a list.
- Saves and restores `stay_on_while_plugged_in` when `--stay-awake` is passed.

## Device Cleanup
```powershell
adb shell rm -f /data/local/tmp/u2.apk
```
