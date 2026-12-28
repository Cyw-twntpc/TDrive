"""Procedural sample data seeder for TDrive Test Mode (Drive + Telegram Resource Browser)."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import struct
import time
from typing import Any, Optional
import wave
import zlib

from core_app.core import crypto_handler as cr
from core_app.core import utils
from core_app.core.app_info import APP_VERSION
from core_app.core.test_mode.config import TestModeConfig
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.telegram.mock_backend.store import MockTelegramStore

logger = logging.getLogger(__name__)

DEMO_CHANNEL_ID = -1009100000001
DEMO_FORUM_ID = -1009100000002
PROTECTED_CHANNEL_ID = -1009100000003


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _generate_sample_png(
    width: int = 320,
    height: int = 200,
    top_rgb: tuple[int, int, int] = (40, 110, 210),
    bottom_rgb: tuple[int, int, int] = (140, 210, 250),
) -> bytes:
    """Generate a valid RGB gradient PNG purely in memory (stdlib fallback if Pillow missing)."""
    try:
        from PIL import Image, ImageDraw

        img = Image.new("RGB", (width, height))
        draw = ImageDraw.Draw(img)
        for y in range(height):
            t = y / max(1, height - 1)
            rgb = tuple(int(top_rgb[c] * (1.0 - t) + bottom_rgb[c] * t) for c in range(3))
            draw.line([(0, y), (width, y)], fill=rgb)
        margin = max(12, min(width, height) // 8)
        draw.rounded_rectangle(
            [margin, margin, width - margin, height - margin],
            radius=16,
            outline=(255, 255, 255),
            width=3,
        )
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()
    except Exception:
        raw_rows = bytearray()
        for y in range(height):
            t = y / max(1, height - 1)
            r = int(top_rgb[0] * (1.0 - t) + bottom_rgb[0] * t)
            g = int(top_rgb[1] * (1.0 - t) + bottom_rgb[1] * t)
            b = int(top_rgb[2] * (1.0 - t) + bottom_rgb[2] * t)
            raw_rows.append(0)
            raw_rows.extend(bytes([r, g, b]) * width)
        ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
        return (
            b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(bytes(raw_rows), 6))
            + _png_chunk(b"IEND", b"")
        )


def _generate_thumbnail_webp(png_bytes: bytes) -> bytes:
    """Convert sample PNG bytes into a compact WebP thumbnail when Pillow is available."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(png_bytes)) as img:
            rgb = img.convert("RGB")
            rgb.thumbnail((320, 320), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            rgb.save(out, format="WEBP", quality=78)
            return out.getvalue() or png_bytes
    except Exception:
        return png_bytes


def _generate_sample_wav(duration_sec: float = 2.5, sample_rate: int = 44100) -> bytes:
    """Generate a gentle playable PCM WAV chord arpeggio using only stdlib modules."""
    notes = (261.63, 329.63, 392.00, 523.25)
    total_frames = int(duration_sec * sample_rate)
    frames = bytearray()
    for i in range(total_frames):
        t = i / sample_rate
        note_idx = min(len(notes) - 1, int(t / (duration_sec / len(notes))))
        freq = notes[note_idx]
        env = min(1.0, i / 800.0) * max(0.0, 1.0 - (i / total_frames) * 0.65)
        sample = int(12000 * env * math.sin(2.0 * math.pi * freq * t))
        frames.extend(struct.pack("<h", max(-32768, min(32767, sample))))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def _build_drive_sample_specs() -> list[tuple[Optional[str], str, bytes, Optional[bytes]]]:
    """Return list of (folder_name_or_None, file_name, payload_bytes, optional_thumb_bytes)."""
    welcome_md = (
        "# Welcome to TDrive Test Mode\n\n"
        "You are running TDrive against an **isolated local mock Telegram backend**.\n\n"
        "## What works out of the box\n"
        "- Upload, download, pause, resume, and delete files (full 8 MB chunk + AES-256-GCM pipeline)\n"
        "- Cloud DB Base/Delta snapshots persisted to `file/test_mode/mock_telegram/`\n"
        "- Image/text/audio previews and streaming playback\n"
        "- Share link creation and import (`TDrive_Share` relay simulation)\n"
        "- Telegram Resource Browser & zero-copy forward ingest\n"
    ).encode("utf-8")
    quick_start = (
        "TDrive Test Mode Quick Start\n"
        "============================\n"
        "Data sandbox : file/test_mode/\n"
        "Config file  : file/test_mode/test_config.json\n"
        "Reset command: uv run --frozen python main.py --test-mode --test-reset\n"
    ).encode("utf-8")
    sample_json = json.dumps(
        {
            "mode": "test_mode",
            "simulated_telegram": True,
            "features": ["upload", "download", "preview", "share", "tg_browser", "forward_ingest"],
            "app_version": APP_VERSION,
        },
        indent=2,
        ensure_ascii=False,
    ).encode("utf-8")
    notes_txt = (
        "TDrive 測試模式筆記 / Test Mode Notes\n"
        "- 所有檔案傳輸皆會經過真實的加密分塊流程，並寫入本機隔離區。\n"
        "- 調整 file/test_mode/test_config.json 即可模擬上傳/下載速度與延遲。\n"
    ).encode("utf-8")

    sunset_png = _generate_sample_png(640, 400, (240, 110, 80), (65, 55, 145))
    arch_png = _generate_sample_png(640, 400, (25, 125, 165), (30, 55, 95))
    melody_wav = _generate_sample_wav(duration_sec=2.5)

    return [
        (None, "QuickStart.txt", quick_start, None),
        ("Documents", "Welcome_to_TDrive_Test_Mode.md", welcome_md, None),
        ("Documents", "sample_config.json", sample_json, None),
        ("Documents", "notes.txt", notes_txt, None),
        ("Photos", "sunset_gradient.png", sunset_png, _generate_thumbnail_webp(sunset_png)),
        ("Photos", "architecture_card.png", arch_png, _generate_thumbnail_webp(arch_png)),
        ("Audio", "sample_melody.wav", melody_wav, None),
    ]


def ensure_telegram_browser_samples(store: MockTelegramStore, config: TestModeConfig) -> bool:
    """Seed demo dialogs, forum topics, and media into MockTelegramStore once per sandbox."""
    if not config.seed.seed_telegram_browser_samples:
        return False
    if store.get_meta("browser_seeded") == "1":
        return False

    now = time.time()
    user_id = int(config.account.user_id)
    avatar_png = _generate_sample_png(128, 128, (55, 130, 220), (30, 65, 120))
    photo_a = _generate_sample_png(640, 400, (35, 160, 150), (20, 75, 120))
    thumb_a = _generate_thumbnail_webp(photo_a)
    photo_b = _generate_sample_png(640, 400, (190, 85, 130), (65, 45, 125))
    thumb_b = _generate_thumbnail_webp(photo_b)
    audio_wav = _generate_sample_wav(duration_sec=2.0)

    # 1. Saved Messages
    store.upsert_chat(
        chat_id=user_id,
        title="Saved Messages",
        chat_type="private",
        is_self=True,
        avatar_bytes=avatar_png,
        updated_at=now - 60,
    )
    store.add_message(
        chat_id=user_id,
        sender_id=user_id,
        text="Test Mode Saved Messages note: try browsing or forwarding media from the demo channel.",
        date_ts=now - 120,
    )
    store.add_message(
        chat_id=user_id,
        sender_id=user_id,
        text="Saved demo snapshot image",
        payload_bytes=photo_a,
        thumb_bytes=thumb_a,
        file_name="saved_snapshot.png",
        mime_type="image/png",
        media_type="photo",
        width=640,
        height=400,
        date_ts=now - 60,
    )

    # 2. Public Demo Channel
    store.upsert_chat(
        chat_id=DEMO_CHANNEL_ID,
        title="TDrive Demo Channel",
        chat_type="channel",
        username="tdrive_demo_channel",
        is_channel=True,
        broadcast=True,
        creator=False,
        avatar_bytes=_generate_sample_png(128, 128, (240, 130, 50), (190, 70, 90)),
        updated_at=now - 30,
    )
    store.add_message(
        chat_id=DEMO_CHANNEL_ID,
        sender_id=DEMO_CHANNEL_ID,
        text="Demo landscape photo (zero-copy forwardable)",
        payload_bytes=photo_b,
        thumb_bytes=thumb_b,
        file_name="demo_banner.png",
        mime_type="image/png",
        media_type="photo",
        width=640,
        height=400,
        date_ts=now - 300,
    )
    store.add_message(
        chat_id=DEMO_CHANNEL_ID,
        sender_id=DEMO_CHANNEL_ID,
        text="Demo audio track for streaming preview & forward ingest",
        payload_bytes=audio_wav,
        file_name="demo_chime.wav",
        mime_type="audio/wav",
        media_type="audio",
        duration_sec=2.0,
        date_ts=now - 240,
    )
    store.add_message(
        chat_id=DEMO_CHANNEL_ID,
        sender_id=DEMO_CHANNEL_ID,
        text="Release checklist document",
        payload_bytes=b"Demo release notes for TDrive Test Mode.\nLine 2: forward ingest works offline.\n",
        file_name="demo_notes.txt",
        mime_type="text/plain",
        media_type="document",
        force_document=True,
        date_ts=now - 180,
    )
    store.add_message(
        chat_id=DEMO_CHANNEL_ID,
        sender_id=DEMO_CHANNEL_ID,
        text="Sample JSON payload",
        payload_bytes=b'{"channel": "tdrive_demo_channel", "test_mode": true}\n',
        file_name="channel_meta.json",
        mime_type="application/json",
        media_type="document",
        force_document=True,
        date_ts=now - 30,
    )

    # 3. Forum Supergroup with Topics
    store.upsert_chat(
        chat_id=DEMO_FORUM_ID,
        title="Design Assets Forum",
        chat_type="group",
        username="tdrive_design_forum",
        is_group=True,
        is_channel=True,
        broadcast=False,
        creator=False,
        forum=True,
        avatar_bytes=_generate_sample_png(128, 128, (90, 180, 120), (45, 110, 95)),
        updated_at=now - 200,
    )
    store.upsert_topic(DEMO_FORUM_ID, 1, "UI Mockups", icon_color=0x6FB9F0)
    store.upsert_topic(DEMO_FORUM_ID, 2, "Specs", icon_color=0xFFD67E)
    store.add_message(
        chat_id=DEMO_FORUM_ID,
        sender_id=DEMO_FORUM_ID,
        text="Homepage card mockup",
        payload_bytes=photo_a,
        thumb_bytes=thumb_a,
        file_name="ui_card_v1.png",
        mime_type="image/png",
        media_type="photo",
        width=640,
        height=400,
        topic_id=1,
        date_ts=now - 210,
    )
    store.add_message(
        chat_id=DEMO_FORUM_ID,
        sender_id=DEMO_FORUM_ID,
        text="Design tokens spec document",
        payload_bytes=b"spacing: 8px\nradius: 12px\ntheme: light|dark\n",
        file_name="design_tokens.txt",
        mime_type="text/plain",
        media_type="document",
        force_document=True,
        topic_id=2,
        date_ts=now - 200,
    )

    # 4. Forward-Restricted Channel (noforwards=True)
    store.upsert_chat(
        chat_id=PROTECTED_CHANNEL_ID,
        title="Protected Broadcast",
        chat_type="channel",
        is_channel=True,
        broadcast=True,
        creator=False,
        noforwards=True,
        avatar_bytes=_generate_sample_png(128, 128, (180, 60, 60), (95, 30, 50)),
        updated_at=now - 400,
    )
    store.add_message(
        chat_id=PROTECTED_CHANNEL_ID,
        sender_id=PROTECTED_CHANNEL_ID,
        text="Protected media (triggers encrypted fallback ingest on transfer)",
        payload_bytes=photo_b,
        thumb_bytes=thumb_b,
        file_name="protected_sample.png",
        mime_type="image/png",
        media_type="photo",
        width=640,
        height=400,
        noforwards=True,
        date_ts=now - 400,
    )

    store.set_meta("browser_seeded", "1")
    logger.info("Seeded Telegram Resource Browser demo chats into mock store.")
    return True


async def _upload_seeded_drive_file(
    *,
    shared_state: Any,
    metadata_manager: Any,
    file_repo: FileRepository,
    thumb_manager: Any,
    folder_id: int,
    file_name: str,
    payload: bytes,
    thumb_bytes: Optional[bytes],
) -> None:
    """Encrypt, upload, map, and register one seeded sample file via TDrive's real pipeline."""
    client = shared_state.client
    api_id = shared_state.api_id
    group_idx, target_gid = utils.get_upload_target(shared_state, shared_state.group_id)
    if client is None or api_id is None or target_gid is None:
        return

    file_hash = cr.hash_bytes(payload)
    key = cr.generate_key(file_hash[:32], file_hash[-32:])
    encrypted = cr.encrypt(payload, key)
    part_hash = cr.hash_bytes(encrypted)

    buf = io.BytesIO(encrypted)
    buf.name = "chunk.txt"
    msg = await client.send_file(target_gid, file=buf, force_document=True)
    global_chunk_id = utils.encode_global_msg_id(group_idx, int(msg.id))
    shared_state.current_group_msg_count = getattr(shared_state, "current_group_msg_count", 0) + 1

    file_id = file_repo.add_file(
        folder_id=folder_id,
        name=file_name,
        modif_date_ts=time.time(),
        file_hash=file_hash,
        size=len(payload),
        map_msg_id=None,
        has_thumb=bool(thumb_bytes),
        conflict_policy="skip",
        format_ver=APP_VERSION,
    )
    resolved_id = (
        file_id[0]
        if isinstance(file_id, (tuple, list)) and file_id
        else (file_id.get("file_id") if isinstance(file_id, dict) else file_id)
    )
    if resolved_id is None:
        return

    map_msg_id = await metadata_manager.save_map_file(
        client,
        target_gid,
        api_id,
        {str(resolved_id): {"c": [[1, global_chunk_id, part_hash]], "m": {}}},
    )
    file_repo.update_file_map_msg_id(int(resolved_id), int(map_msg_id))
    if thumb_bytes and thumb_manager is not None:
        await asyncio.to_thread(thumb_manager.save_thumbnails, {int(resolved_id): thumb_bytes})


async def ensure_drive_samples(
    *,
    shared_state: Any,
    db_handler: Any,
    metadata_manager: Any,
    thumb_manager: Any,
    store: MockTelegramStore,
    config: TestModeConfig,
) -> bool:
    """Seed sample folders and encrypted files into the Drive sandbox on first launch."""
    if not config.seed.seed_drive_samples:
        return False
    if store.get_meta("drive_seeded") == "1":
        return False

    folder_repo = FolderRepository(db_handler)
    file_repo = FileRepository(db_handler)
    with db_handler.locked_connection() as conn:
        root_row = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'").fetchone()
        if root_row is None:
            return False
        root_id = int(root_row["id"])
        existing_folders = conn.execute(
            "SELECT COUNT(*) AS c FROM folders WHERE parent_id = ? AND COALESCE(folder_type, 'normal') != 'shared_root'",
            (root_id,),
        ).fetchone()
        existing_files = conn.execute(
            "SELECT COUNT(*) AS c FROM file_folder_map WHERE folder_id = ?", (root_id,)
        ).fetchone()
        if int(existing_folders["c"] or 0) > 0 or int(existing_files["c"] or 0) > 0:
            store.set_meta("drive_seeded", "1")
            return False

    sync_mgr = getattr(db_handler, "sync_manager", None)
    if sync_mgr is not None and callable(getattr(sync_mgr, "set_busy", None)):
        sync_mgr.set_busy(True)
    try:
        folder_ids: dict[Optional[str], int] = {None: root_id}
        for name in ("Documents", "Photos", "Audio"):
            folder_ids[name] = int(folder_repo.add_folder(root_id, name))

        for folder_name, file_name, payload, thumb_bytes in _build_drive_sample_specs():
            await _upload_seeded_drive_file(
                shared_state=shared_state,
                metadata_manager=metadata_manager,
                file_repo=file_repo,
                thumb_manager=thumb_manager,
                folder_id=folder_ids[folder_name],
                file_name=file_name,
                payload=payload,
                thumb_bytes=thumb_bytes,
            )

        store.set_meta("drive_seeded", "1")
    finally:
        if sync_mgr is not None and callable(getattr(sync_mgr, "set_busy", None)):
            sync_mgr.set_busy(False)

    if shared_state.client is not None and shared_state.group_id is not None and shared_state.api_id is not None:
        await metadata_manager.sync_db_to_cloud(
            shared_state.client,
            shared_state.group_id,
            shared_state.api_id,
        )
    logger.info("Seeded TDrive Test Mode sample folders and encrypted files.")
    return True
