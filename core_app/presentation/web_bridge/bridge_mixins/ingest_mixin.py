"""Native browser workspace, Telegram resource browser, and media ingest slots for Bridge."""

import asyncio
import json

from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Slot

from core_app.core.errors import ErrorCode


class IngestBridgeMixin:
    """Provides workspace switching, Telegram dialog/message browsing, and web ingest slots."""

    if TYPE_CHECKING:
        _detached: bool
        _service: Any
        _run_background_task: Any
        nav_rail_state_changed: Any
        open_workspace_requested: Any
        page_transition_ready: Any
        play_video_requested: Any
        queryResultReady: Any
        telegram_jump_requested: Any

    @Slot(str)
    def sync_nav_rail_state(self, state_json: str) -> None:
        """Forward JS NavRailState (activePage, badges, theme, avatar) to native workspace."""
        try:
            state = json.loads(state_json) if state_json else {}
        except (TypeError, ValueError):
            state = {}
        if isinstance(state, dict) and not self._detached:
            self.nav_rail_state_changed.emit(state)

    @Slot(str)
    def open_web_browser_workspace(self, url: str = "") -> None:
        """Request MainWindow to switch stacked_widget to WebBrowserWorkspace."""
        if self._detached:
            return
        payload = json.dumps({"url": str(url or "").strip()})
        self.open_workspace_requested.emit("browser", payload)

    @Slot(int)
    def notify_page_transition_ready(self, token: int) -> None:
        """Notify MainWindow that Chromium has painted the target page frame for a native->web transition."""
        if not self._detached:
            self.page_transition_ready.emit(int(token))

    @Slot(str, int)
    def request_telegram_jump(self, chat_id: str, msg_id: int) -> None:
        """Request frontend #page-telegram to open a chat and scroll/highlight msg_id."""
        if self._detached:
            return
        self.telegram_jump_requested.emit(json.dumps({"chat_id": str(chat_id), "msg_id": int(msg_id)}))

    @Slot(str)
    def request_telegram_link_jump(self, link: str) -> None:
        """Ask #page-telegram to resolve a t.me link itself (public usernames need a Telegram lookup)."""
        if self._detached:
            return
        self.telegram_jump_requested.emit(json.dumps({"link": str(link or "")}))

    @Slot(str, str)
    def list_tg_dialogs_async(self, search_query: str, request_id: str) -> None:
        coro = self._service.list_tg_dialogs(search_query=str(search_query or ""))
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str, str)
    def list_tg_dialogs_page_async(self, options_json: str, request_id: str) -> None:
        """Fetch one offset-paginated dialog page with optional cache bypass."""
        async def _op():
            try:
                opts = json.loads(options_json) if options_json else {}
            except (TypeError, ValueError):
                opts = {}
            if not isinstance(opts, dict):
                opts = {}
            try:
                limit = int(opts.get("limit") or 25)
                offset_date = float(opts.get("offset_date") or 0.0)
            except (TypeError, ValueError):
                return {
                    "success": False,
                    "error_code": ErrorCode.INVALID_OPERATION,
                    "dialogs": [],
                    "has_more": False,
                    "next_offset_date": 0.0,
                }
            return await self._service.list_tg_dialogs_page(
                search_query=str(opts.get("search_query") or ""),
                limit=limit,
                offset_date=offset_date,
                force_refresh=bool(opts.get("force_refresh", False)),
            )

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(str, str)
    def list_tg_forum_topics_async(self, chat_id: str, request_id: str) -> None:
        async def _op():
            try:
                numeric_chat_id = int(chat_id)
            except (TypeError, ValueError):
                return {"success": False, "error_code": ErrorCode.INVALID_OPERATION, "topics": []}
            return await self._service.list_tg_forum_topics(numeric_chat_id)

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(str, str, str)
    def list_tg_forum_topics_with_options_async(self, chat_id: str, options_json: str, request_id: str) -> None:
        async def _op():
            try:
                numeric_chat_id = int(chat_id)
            except (TypeError, ValueError):
                return {"success": False, "error_code": ErrorCode.INVALID_OPERATION, "topics": []}
            try:
                opts = json.loads(options_json) if options_json else {}
                if not isinstance(opts, dict):
                    raise ValueError("options must be a JSON object")
            except (TypeError, ValueError, json.JSONDecodeError):
                return {"success": False, "error_code": ErrorCode.INVALID_OPERATION, "topics": []}
            force_refresh = bool(opts.get("force_refresh", False))
            return await self._service.list_tg_forum_topics(numeric_chat_id, force_refresh=force_refresh)

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(str, str, str)
    def list_tg_messages_async(self, chat_id: str, options_json: str, request_id: str) -> None:
        async def _op():
            try:
                numeric_chat_id = int(chat_id)
            except (TypeError, ValueError):
                return {"success": False, "error_code": ErrorCode.INVALID_OPERATION, "messages": []}
            try:
                opts = json.loads(options_json) if options_json else {}
                if not isinstance(opts, dict):
                    raise ValueError("options must be a JSON object")
                raw_min_id = opts.get("min_id")
                if raw_min_id is None or raw_min_id == "":
                    min_id = 0
                elif isinstance(raw_min_id, bool):
                    raise ValueError("min_id must be an integer")
                else:
                    min_id = int(raw_min_id)
                    if min_id < 0:
                        min_id = 0
                raw_unread = opts.get("unread_after_msg_id")
                if raw_unread is None or raw_unread == "":
                    unread_after_msg_id = None
                elif isinstance(raw_unread, bool):
                    raise ValueError("unread_after_msg_id must be an integer")
                else:
                    unread_val = int(raw_unread)
                    unread_after_msg_id = unread_val if unread_val > 0 else None
            except (TypeError, ValueError, json.JSONDecodeError):
                return {"success": False, "error_code": ErrorCode.INVALID_OPERATION, "messages": []}
            return await self._service.list_tg_messages(
                chat_id=numeric_chat_id,
                topic_id=opts.get("topic_id"),
                offset_id=int(opts.get("offset_id") or 0),
                limit=int(opts.get("limit") or 40),
                media_filter=str(opts.get("media_filter") or "all"),
                search_query=str(opts.get("search_query") or ""),
                around_msg_id=opts.get("around_msg_id"),
                force_refresh=bool(opts.get("force_refresh", False)),
                min_id=min_id,
                unread_after_msg_id=unread_after_msg_id,
            )

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(str, str)
    def resolve_tg_link_async(self, link: str, request_id: str) -> None:
        async def _op():
            resolved = await self._service.resolve_tg_target(str(link or ""))
            if resolved is None:
                return {"success": False, "target": None, "error_code": ErrorCode.INGEST_SOURCE_UNAVAILABLE}
            if resolved.get("chat_id") is None:
                return {"success": False, "target": resolved, "error_code": ErrorCode.CONNECTION_FAILED}
            return {"success": True, "target": resolved}

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(int, str)
    def get_original_tg_source_async(self, map_id: int, request_id: str) -> None:
        async def _op():
            src = await asyncio.to_thread(self._service.get_original_tg_source, int(map_id))
            return {"success": src is not None, "source": src}

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(str, int, str, str)
    def play_tg_preview_video_async(self, chat_id: str, msg_id: int, title: str, request_id: str) -> None:
        async def _op():
            try:
                numeric_chat_id = int(chat_id)
            except (TypeError, ValueError):
                return {"success": False, "error_code": ErrorCode.INVALID_OPERATION}
            res = await self._service.prepare_tg_video_preview(numeric_chat_id, int(msg_id), title=str(title or ""))
            if res.get("success") and not self._detached:
                self.play_video_requested.emit(res["url"], res["title"])
            return res

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(str, str)
    def enqueue_telegram_ingest_async(self, payload_json: str, request_id: str) -> None:
        async def _op():
            payload = json.loads(payload_json) if payload_json else {}
            return await self._service.enqueue_telegram_ingest(
                items=payload.get("items") or [],
                target_folder_id=payload.get("target_folder_id"),
                mode=str(payload.get("mode") or "forward"),
                local_dir=payload.get("local_dir"),
            )

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(str, str)
    def parse_ingest_url_async(self, payload_json: str, request_id: str) -> None:
        async def _op():
            payload = json.loads(payload_json) if payload_json else {}
            return await self._service.parse_ingest_url(
                url=str(payload.get("url") or ""),
                cookies=payload.get("cookies"),
                headers=payload.get("headers"),
            )

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(str, str)
    def enqueue_web_ingest_async(self, payload_json: str, request_id: str) -> None:
        async def _op():
            payload = json.loads(payload_json) if payload_json else {}
            return await self._service.enqueue_web_ingest(
                url=str(payload.get("url") or ""),
                target_folder_id=payload.get("target_folder_id"),
                strategy=payload.get("strategy"),
                format_id=str(payload.get("format_id") or "bestvideo+bestaudio/best"),
                vcodec=str(payload.get("vcodec") or "avc1"),
                acodec=str(payload.get("acodec") or "mp4a"),
                estimated_bytes=int(payload.get("estimated_bytes") or 0),
                subtitle_mode=payload.get("subtitle_mode"),
                subtitle_langs=payload.get("subtitle_langs"),
                title=payload.get("title"),
                thumbnail_url=payload.get("thumbnail_url"),
                cookies=payload.get("cookies"),
                headers=payload.get("headers"),
                allow_duplicate=bool(payload.get("allow_duplicate", False)),
                save_mode=str(payload.get("save_mode") or "cloud"),
                local_dir=payload.get("local_dir"),
                track_mode=str(payload.get("track_mode") or "av"),
                time_frame=tuple(payload["time_frame"]) if isinstance(payload.get("time_frame"), list) and len(payload["time_frame"]) == 2 else None,
                split_chapters=bool(payload.get("split_chapters", False)),
                playlist_position=payload.get("playlist_position"),
                requires_playlist_items=bool(payload.get("requires_playlist_items", False)),
                include_auto_subs=payload.get("include_auto_subs"),
            )

        self._run_background_task(_op(), self.queryResultReady, request_id)

    @Slot(str, str)
    def cancel_ingest_task_async(self, task_id: str, request_id: str) -> None:
        self._run_background_task(self._service.cancel_ingest_task(str(task_id)), self.queryResultReady, request_id)

    @Slot(str)
    def get_ingest_tools_status_async(self, request_id: str) -> None:
        coro = asyncio.to_thread(self._service.get_ingest_tools_status)
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(bool, str)
    def update_ytdlp_async(self, force: bool, request_id: str) -> None:
        self._run_background_task(self._service.update_ytdlp_tool(force=bool(force)), self.queryResultReady, request_id)

    @Slot(str, str)
    def get_ingest_task_log_async(self, task_id: str, request_id: str) -> None:
        coro = asyncio.to_thread(self._service.get_ingest_task_log, str(task_id or ""))
        self._run_background_task(coro, self.queryResultReady, request_id)

    @Slot(str)
    def recover_unfinished_ingests_async(self, request_id: str) -> None:
        self._run_background_task(self._service.recover_unfinished_ingests(), self.queryResultReady, request_id)
