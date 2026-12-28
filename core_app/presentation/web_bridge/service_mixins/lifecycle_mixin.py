"""Background service lifecycle, task draining, shutdown, and logout mixin for TDriveService."""

import asyncio
import inspect
import logging
from typing import TYPE_CHECKING, Any, Dict

from core_app.application.auth.session_manager import SessionManager
from core_app.application.preview.vlc_runtime import prewarm_vlc_runtime, release_shared_video_instance
from core_app.core.errors import ErrorCode
from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection

logger = logging.getLogger(__name__)


class LifecycleServiceMixin:
    """Mixin managing TDriveService startup, cache sweeps, graceful close, and logout."""

    if TYPE_CHECKING:
        _auth_service: Any
        _file_service: Any
        _preview_cache: Any
        _schedule_background_task: Any
        _share_service: Any
        _shared_state: Any
        _transfer_service: Any
        audio_player: Any
        buffer: Any
        db_handler: Any
        forward_db_handler: Any
        forward_metadata_manager: Any
        ingest_service: Any
        metadata_manager: Any
        share_db_handler: Any
        share_metadata_manager: Any
        stop_audio_stream: Any
        stop_video_stream: Any
        update_manager: Any
        vendor_manager: Any
        video_player: Any
        _network_reconnect_task: Any
        _memory_cache_cleanup_task: Any
        _network_monitor_task: Any
        _v230_compat_repair_task: Any
        _worker_bots_ready_event: Any

    MEMORY_CACHE_IDLE_TTL_SECONDS = 300.0
    MEMORY_CACHE_SWEEP_INTERVAL_SECONDS = 60.0
    NETWORK_MONITOR_INTERVAL_SECONDS = 3.0
    NETWORK_PING_INTERVAL_SECONDS = 15.0
    NETWORK_PING_TIMEOUT_SECONDS = 10.0
    NETWORK_PING_FAILURE_THRESHOLD = 2
    COMPAT_REPAIR_BOT_WAIT_TIMEOUT_SECONDS = 15.0
    CLOSE_SYNC_TIMEOUT_SECONDS = 15.0
    CLOSE_DISCONNECT_TIMEOUT_SECONDS = 5.0

    async def check_startup_login(self) -> Dict[str, Any]:
        # initialize_drive() inside check_startup_login already calls initialize_db()
        return await self._auth_service.check_startup_login()

    def evict_idle_memory_caches(self, max_idle_seconds: float = MEMORY_CACHE_IDLE_TTL_SECONDS) -> int:
        """Evict idle entries from StreamBuffer, ImagePreviewer, and TextPreviewer memory caches."""
        evicted = 0
        if getattr(self, "buffer", None) and hasattr(self.buffer, "evict_idle"):
            evicted += self.buffer.evict_idle(max_idle_seconds)
        if getattr(self, "_file_service", None) and hasattr(self._file_service, "evict_idle_memory_caches"):
            evicted += self._file_service.evict_idle_memory_caches(max_idle_seconds)
        return evicted

    async def _memory_cache_cleanup_loop(self):
        """Periodically evict idle preview memory caches while the app stays open."""
        self._memory_cache_cleanup_task = asyncio.current_task()
        try:
            while True:
                await asyncio.sleep(self.MEMORY_CACHE_SWEEP_INTERVAL_SECONDS)
                evicted = self.evict_idle_memory_caches()
                if evicted > 0:
                    logger.debug("Evicted %d idle preview entries from memory caches", evicted)
        except asyncio.CancelledError:
            return
        finally:
            if getattr(self, "_memory_cache_cleanup_task", None) is asyncio.current_task():
                self._memory_cache_cleanup_task = None

    def _get_inflight_ping_tasks(self) -> Dict[asyncio.Task, Any]:
        """Return strong-reference map of live/abandoned keepalive ping tasks to their clients."""
        tasks = getattr(self, "_inflight_ping_tasks", None)
        if not isinstance(tasks, dict):
            tasks = {}
            self._inflight_ping_tasks = tasks
        return tasks

    async def _drain_ping_tasks(self, client: Any = None, timeout: float = 1.0) -> int:
        """Cancel and await tracked keepalive ping tasks for a disconnected client (or all on shutdown).

        Must only be invoked after the target client has been disconnected or abandoned so
        Telethon's MTProtoSender._handle_pong cannot receive a late pong for a cancelled future.
        """
        ping_tasks = self._get_inflight_ping_tasks()
        if not ping_tasks:
            return 0
        try:
            running_loop = asyncio.get_running_loop()
            current_task = asyncio.current_task(running_loop)
        except RuntimeError:
            running_loop = None
            current_task = None

        to_drain: list[asyncio.Task] = []
        for task, owner in list(ping_tasks.items()):
            if client is not None and owner is not client:
                continue
            ping_tasks.pop(task, None)
            if (
                isinstance(task, asyncio.Future)
                and task is not current_task
                and not task.done()
                and (running_loop is None or task.get_loop() is running_loop)
            ):
                task.cancel()
                to_drain.append(task)

        if to_drain:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*to_drain, return_exceptions=True),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                logger.debug("Timed out draining %d abandoned keepalive ping task(s).", len(to_drain))
        return len(to_drain)

    async def _network_monitor_loop(self) -> None:
        """Actively monitor OS connectivity, Telethon transport state, and periodic keepalive pings.

        Never cancels a PingRequest task while its client is live (Telethon's
        MTProtoSender._handle_pong lacks a cancelled-future guard); retains strong
        references in _inflight_ping_tasks until completion or post-disconnect drain so
        pending ping tasks are never garbage-collected prematurely.
        """
        import random
        import time as _time

        from telethon import TelegramClient, functions

        from core_app.core import utils

        self._network_monitor_task = asyncio.current_task()
        ping_tasks = self._get_inflight_ping_tasks()
        last_ping_ts = _time.monotonic()
        consecutive_ping_failures = 0
        inflight_ping_task: asyncio.Task | None = None
        inflight_ping_client = None
        inflight_ping_started_at = 0.0

        def _consume_late_ping(task: asyncio.Task) -> None:
            """Release strong reference and consume late PingRequest exceptions without cancelling."""
            ping_tasks.pop(task, None)
            if task.cancelled():
                return
            try:
                task.exception()
            except Exception:
                pass

        def _format_ping_error(ping_exc: BaseException) -> str:
            text = str(ping_exc)
            return f"{type(ping_exc).__name__}: {text}" if text else type(ping_exc).__name__

        def _handle_ping_exception(ping_exc: BaseException, *, late: bool) -> None:
            nonlocal consecutive_ping_failures
            is_disconnect = utils.is_network_disconnect_error(ping_exc, ss)
            if is_disconnect:
                logger.warning(
                    "Telegram keepalive ping %s: %s",
                    "failed late" if late else "failed",
                    _format_ping_error(ping_exc),
                )
            if isinstance(ping_exc, (TimeoutError, asyncio.TimeoutError)):
                consecutive_ping_failures += 1
                if consecutive_ping_failures >= self.NETWORK_PING_FAILURE_THRESHOLD:
                    logger.warning(
                        "Telegram keepalive ping timed out %d consecutive time(s); reconnecting.",
                        consecutive_ping_failures,
                    )
                    self.handle_network_disconnected(reason="ping_failed")
                    consecutive_ping_failures = 0
                return
            if is_disconnect:
                self.handle_network_disconnected(reason="ping_failed")
                consecutive_ping_failures = 0

        try:
            while True:
                await asyncio.sleep(self.NETWORK_MONITOR_INTERVAL_SECONDS)
                ss = getattr(self, "_shared_state", None)
                if ss is None or not getattr(ss, "is_logged_in", False):
                    continue
                client = getattr(ss, "client", None)
                if client is None:
                    continue

                from core_app.core.test_mode import is_test_mode_enabled

                os_online = True if is_test_mode_enabled() else utils.has_network_connectivity()
                client_connected = utils._client_is_connected(client)
                if not os_online or not client_connected:
                    consecutive_ping_failures = 0
                    inflight_ping_task = None
                    inflight_ping_client = None
                    self.handle_network_disconnected(reason="os_offline" if not os_online else "client_disconnected")
                    last_ping_ts = _time.monotonic()
                    continue

                if getattr(self, "_is_network_offline", False):
                    continue

                now = _time.monotonic()

                if inflight_ping_task is not None:
                    if inflight_ping_client is not client:
                        # Client instance was replaced; abandon the old non-cancelled ping task.
                        inflight_ping_task = None
                        inflight_ping_client = None
                        inflight_ping_started_at = 0.0
                        consecutive_ping_failures = 0
                    elif inflight_ping_task.done():
                        completed_ping_task = inflight_ping_task
                        inflight_ping_task = None
                        inflight_ping_client = None
                        if completed_ping_task.cancelled():
                            last_ping_ts = now
                        else:
                            try:
                                late_exc = completed_ping_task.exception()
                            except Exception as exc:
                                late_exc = exc
                            if late_exc is None:
                                # Late pong resolved cleanly; the socket is proven alive.
                                consecutive_ping_failures = 0
                                last_ping_ts = now
                            else:
                                _handle_ping_exception(late_exc, late=True)
                    else:
                        if now - inflight_ping_started_at >= self.NETWORK_PING_TIMEOUT_SECONDS:
                            consecutive_ping_failures += 1
                            inflight_ping_started_at = now
                            logger.warning(
                                "Telegram keepalive ping still pending after %.1fs (strike %d/%d).",
                                self.NETWORK_PING_TIMEOUT_SECONDS,
                                consecutive_ping_failures,
                                self.NETWORK_PING_FAILURE_THRESHOLD,
                            )
                            if consecutive_ping_failures >= self.NETWORK_PING_FAILURE_THRESHOLD:
                                self.handle_network_disconnected(reason="ping_failed")
                                consecutive_ping_failures = 0
                                inflight_ping_task = None
                                inflight_ping_client = None
                        # Never send overlapping PingRequests while one is still pending.
                        continue

                now = _time.monotonic()
                if now - last_ping_ts >= self.NETWORK_PING_INTERVAL_SECONDS and isinstance(client, TelegramClient):
                    ping_task = asyncio.create_task(client(functions.PingRequest(ping_id=random.getrandbits(63))))
                    ping_tasks[ping_task] = client
                    ping_task.add_done_callback(_consume_late_ping)
                    done, _pending = await asyncio.wait(
                        {ping_task},
                        timeout=self.NETWORK_PING_TIMEOUT_SECONDS,
                    )
                    last_ping_ts = _time.monotonic()
                    if ping_task in done:
                        if not ping_task.cancelled():
                            try:
                                ping_exc = ping_task.exception()
                            except Exception as exc:
                                ping_exc = exc
                            if ping_exc is None:
                                consecutive_ping_failures = 0
                            else:
                                _handle_ping_exception(ping_exc, late=False)
                    else:
                        # Keep the non-cancelled task in flight; a late pong may still succeed.
                        inflight_ping_task = ping_task
                        inflight_ping_client = client
                        inflight_ping_started_at = _time.monotonic()
                        consecutive_ping_failures += 1
                        logger.warning(
                            "Telegram keepalive ping timed out after %.1fs (strike %d/%d).",
                            self.NETWORK_PING_TIMEOUT_SECONDS,
                            consecutive_ping_failures,
                            self.NETWORK_PING_FAILURE_THRESHOLD,
                        )
                        if consecutive_ping_failures >= self.NETWORK_PING_FAILURE_THRESHOLD:
                            self.handle_network_disconnected(reason="ping_failed")
                            consecutive_ping_failures = 0
                            inflight_ping_task = None
                            inflight_ping_client = None
        except asyncio.CancelledError:
            return
        finally:
            if getattr(self, "_network_monitor_task", None) is asyncio.current_task():
                self._network_monitor_task = None

    def _pause_active_ingest_for_disconnect(self) -> None:
        """Pause any running web/telegram ingest tasks and record them for auto-resume."""
        ingest_svc = getattr(self, "ingest_service", None)
        if ingest_svc is None:
            return
        active_map = getattr(ingest_svc, "_active_ingest_tasks", None)
        if not isinstance(active_map, dict) or not active_map:
            return
        paused_ids = getattr(self, "_network_paused_ingest_ids", None)
        if not isinstance(paused_ids, set):
            paused_ids = set()
            self._network_paused_ingest_ids = paused_ids
        for tid, task in list(active_map.items()):
            if task is not None and not task.done():
                paused_ids.add(tid)
                pause_fn = getattr(ingest_svc, "pause_ingest_task", None)
                if callable(pause_fn):
                    self._schedule_background_task(pause_fn(tid))

    def _resume_network_paused_ingest(self) -> None:
        """Resume ingest tasks previously paused due to a network disconnect."""
        paused_ids = getattr(self, "_network_paused_ingest_ids", None)
        if not isinstance(paused_ids, set) or not paused_ids:
            return
        to_resume = list(paused_ids)
        paused_ids.clear()
        ingest_svc = getattr(self, "ingest_service", None)
        resume_fn = getattr(ingest_svc, "resume_or_retry_ingest_task", None) if ingest_svc else None
        if not callable(resume_fn):
            return
        for tid in to_resume:
            self._schedule_background_task(resume_fn(tid))

    async def _on_network_restored(self) -> None:
        """Unlock cloud UI, recover worker bots, and auto-resume disconnect-paused transfers."""
        self._is_network_offline = False
        ss = getattr(self, "_shared_state", None)
        if ss is not None and getattr(ss, "connection_emitter", None):
            try:
                ss.connection_emitter("restored")
            except Exception as exc:
                logger.debug("Failed emitting restored connection status: %s", exc)

        if ss is not None:
            try:
                from core_app.infrastructure.telegram.bot_manager import BotManager

                bot_mgr = BotManager()
                if callable(getattr(bot_mgr, "recover_lost_bots", None)):
                    self._schedule_background_task(bot_mgr.recover_lost_bots(ss))
            except Exception as exc:
                logger.debug("Skipped worker bot recovery after reconnect: %s", exc)

        transfer_svc = getattr(self, "_transfer_service", None)
        resume_fn = getattr(transfer_svc, "resume_network_paused_transfers", None) if transfer_svc else None
        if callable(resume_fn):
            try:
                resume_fn()
            except Exception as exc:
                logger.warning("Failed resuming network-paused transfers: %s", exc)
        self._resume_network_paused_ingest()

        for handler_attr in ("db_handler", "share_db_handler", "forward_db_handler"):
            handler = getattr(self, handler_attr, None)
            sync_mgr = getattr(handler, "sync_manager", None) if handler is not None else None
            flush_fn = getattr(sync_mgr, "flush_pending", None) if sync_mgr is not None else None
            if callable(flush_fn):
                try:
                    res = flush_fn()
                    if inspect.iscoroutine(res):
                        res.close()
                except Exception as exc:
                    logger.warning("Failed flushing pending DB sync for %s after reconnect: %s", handler_attr, exc)

    async def _background_reconnect_loop(self) -> None:
        """Reconnect Telegram in the background and restore UI/transfers once connected."""
        from core_app.core import utils

        self._network_reconnect_task = asyncio.current_task()
        try:
            ss = getattr(self, "_shared_state", None)
            if ss is None:
                return
            prev_client = ss.client
            force_disconnect = bool(getattr(self, "_force_disconnect_before_reconnect", False))
            self._force_disconnect_before_reconnect = False
            if force_disconnect and ss.client is not None and utils._client_is_connected(ss.client):
                stale_client = ss.client
                try:
                    await utils.safe_disconnect_client(
                        stale_client,
                        timeout=self.CLOSE_DISCONNECT_TIMEOUT_SECONDS,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as disc_exc:
                    logger.warning("Failed disconnecting stale Telegram client before reconnect: %s", disc_exc)
                if utils._client_is_connected(ss.client):
                    ss.client = None
                await self._drain_ping_tasks(client=stale_client)
            client = await utils.ensure_client_connected(ss)
            if prev_client is not None and prev_client is not client:
                await self._drain_ping_tasks(client=prev_client)
            if client is not None and utils._client_is_connected(client):
                await self._on_network_restored()
            else:
                self._is_network_offline = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Background reconnect loop failed: %s", exc, exc_info=True)
            self._is_network_offline = False
        finally:
            if getattr(self, "_network_reconnect_task", None) is asyncio.current_task():
                self._network_reconnect_task = None

    def handle_network_disconnected(self, reason: str = "network_lost") -> None:
        """Idempotently shield cloud pages, auto-pause active transfers, and start reconnection."""
        existing_reconn = getattr(self, "_network_reconnect_task", None)
        if (
            getattr(self, "_is_network_offline", False)
            and isinstance(existing_reconn, asyncio.Future)
            and not existing_reconn.done()
        ):
            return

        self._is_network_offline = True
        logger.warning("Network disconnect detected (%s); shielding cloud UI and pausing transfers.", reason)

        ss = getattr(self, "_shared_state", None)
        if ss is not None and getattr(ss, "connection_emitter", None):
            try:
                ss.connection_emitter("lost")
            except Exception as exc:
                logger.debug("Failed emitting lost connection status: %s", exc)

        transfer_svc = getattr(self, "_transfer_service", None)
        pause_fn = getattr(transfer_svc, "pause_all_for_disconnect", None) if transfer_svc else None
        if callable(pause_fn):
            try:
                pause_fn()
            except Exception as exc:
                logger.warning("Failed pausing active transfers on disconnect: %s", exc)
        self._pause_active_ingest_for_disconnect()
        self._force_disconnect_before_reconnect = reason == "ping_failed"

        if ss is not None and not (isinstance(existing_reconn, asyncio.Future) and not existing_reconn.done()):
            reconn_coro = self._background_reconnect_loop()
            reconn_task = ss.create_background_task(reconn_coro)
            if isinstance(reconn_task, asyncio.Future):
                self._network_reconnect_task = reconn_task
            elif (
                reconn_task is not None
                and inspect.iscoroutine(reconn_coro)
                and getattr(reconn_coro, "cr_frame", None) is not None
            ):
                reconn_coro.close()

    def report_network_status(self, is_online: bool) -> Dict[str, Any]:
        """Handle immediate browser offline/online events reported from QtWebEngine."""
        from core_app.core import utils

        if not is_online:
            self.handle_network_disconnected(reason="browser_offline")
        else:
            utils.wake_reconnect_loop(getattr(self, "_shared_state", None))
        return {"success": True}

    async def start_background_services(self):
        """Starts background tasks safely decoupled from synchronous initialization phases."""
        bots_ready_event = asyncio.Event()
        self._worker_bots_ready_event = bots_ready_event
        if getattr(self, "video_player", None) and not self.video_player.runner:
            self._schedule_background_task(self.video_player.start())
        self._schedule_background_task(self._file_service.cleanup_expired_trash())
        if getattr(self, "_preview_cache", None) and callable(
            getattr(self._preview_cache, "cleanup_orphan_blobs", None)
        ):
            self._schedule_background_task(asyncio.to_thread(self._preview_cache.cleanup_orphan_blobs))
        existing_cleanup = getattr(self, "_memory_cache_cleanup_task", None)
        if not (isinstance(existing_cleanup, asyncio.Future) and not existing_cleanup.done()):
            cleanup_coro = self._memory_cache_cleanup_loop()
            cleanup_task = self._shared_state.create_background_task(cleanup_coro)
            if isinstance(cleanup_task, asyncio.Future):
                self._memory_cache_cleanup_task = cleanup_task
            elif (
                cleanup_task is not None
                and inspect.iscoroutine(cleanup_coro)
                and getattr(cleanup_coro, "cr_frame", None) is not None
            ):
                cleanup_coro.close()

        try:
            from core_app.infrastructure.telegram.bot_manager import BotManager

            bot_manager = BotManager()

            async def setup_worker_bots():
                try:
                    await bot_manager.init_saved_bots(self._shared_state)
                finally:
                    # Release compat repairs as soon as saved worker bots are loaded.
                    bots_ready_event.set()
                await bot_manager.recover_lost_bots(self._shared_state)
                await bot_manager.provision_missing_bots(self._shared_state, target_count=5)

            self._schedule_background_task(setup_worker_bots())
        except Exception as e:
            bots_ready_event.set()
            logger.error(f"Failed to start bot manager: {e}", exc_info=True)

        if getattr(self, "vendor_manager", None) and self.vendor_manager.is_installed("vlc"):
            self._schedule_background_task(asyncio.to_thread(prewarm_vlc_runtime))

        if getattr(self, "ingest_service", None) is not None:
            self._schedule_background_task(asyncio.to_thread(self.ingest_service.startup_cleanup))

            from core_app.core.test_mode import get_active_test_mode

            active_test = get_active_test_mode()
            skip_ingest_update = bool(
                active_test is not None and active_test.config.network.disable_ingest_tool_auto_update
            )
            if not skip_ingest_update:
                async def _ensure_ingest_tools_bg():
                    try:
                        await self.ingest_service.ensure_ingest_tools()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.debug("Background ingest tools ensure skipped: %s", exc)

                self._schedule_background_task(_ensure_ingest_tools_bg())

        existing_net_mon = getattr(self, "_network_monitor_task", None)
        if not (isinstance(existing_net_mon, asyncio.Future) and not existing_net_mon.done()):
            net_mon_coro = self._network_monitor_loop()
            net_mon_task = self._shared_state.create_background_task(net_mon_coro)
            if isinstance(net_mon_task, asyncio.Future):
                self._network_monitor_task = net_mon_task
            elif (
                net_mon_task is not None
                and inspect.iscoroutine(net_mon_coro)
                and getattr(net_mon_coro, "cr_frame", None) is not None
            ):
                net_mon_coro.close()

        health_svc = getattr(self, "health_service", None)
        if health_svc is not None and callable(getattr(health_svc, "start", None)):
            health_svc.start()

        # Schedule idempotent v2.3.0 compatibility repairs (orphaned thumbnails + active video backfill).
        existing_compat = getattr(self, "_v230_compat_repair_task", None)
        if not (isinstance(existing_compat, asyncio.Future) and not existing_compat.done()):

            async def _run_compat_repairs_bg():
                try:
                    if isinstance(bots_ready_event, asyncio.Event) and not bots_ready_event.is_set():
                        try:
                            await asyncio.wait_for(
                                bots_ready_event.wait(),
                                timeout=self.COMPAT_REPAIR_BOT_WAIT_TIMEOUT_SECONDS,
                            )
                        except asyncio.TimeoutError:
                            logger.debug(
                                "Proceeding with v2.3.0 compat repairs after %.1fs without worker bots ready.",
                                self.COMPAT_REPAIR_BOT_WAIT_TIMEOUT_SECONDS,
                            )
                    from core_app.migrations import run_v230_post_login_compat_repairs

                    await run_v230_post_login_compat_repairs(self)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Post-login v2.3.0 compat repairs skipped: %s", exc)

            compat_task = self._schedule_background_task(_run_compat_repairs_bg())
            if isinstance(compat_task, asyncio.Future):
                self._v230_compat_repair_task = compat_task

    async def _disconnect_worker_bots(self):
        """Disconnect and clear all worker bot clients in the shared pool."""
        from core_app.core import utils

        pool = getattr(self._shared_state, "clients_pool", None) if self._shared_state else None
        if not pool:
            return
        for bot_client in list(pool):
            try:
                if bot_client and bot_client.is_connected():
                    await utils.safe_disconnect_client(bot_client)
            except Exception as e:
                logger.warning(f"Failed to disconnect worker bot during shutdown: {e}")
        if isinstance(pool, list):
            pool.clear()

    async def _cancel_and_drain_tasks(self) -> None:
        """Stop maintenance workers, cancel scheduled tasks/timers, and drain them before teardown."""
        try:
            running_loop = asyncio.get_running_loop()
            current_task = asyncio.current_task()
        except RuntimeError:
            running_loop = None
            current_task = None

        tasks_to_wait: list[asyncio.Future] = []

        def _collect_pending_task(task_obj):
            if (
                isinstance(task_obj, asyncio.Future)
                and task_obj is not current_task
                and not task_obj.done()
                and (running_loop is None or task_obj.get_loop() is running_loop)
                and task_obj not in tasks_to_wait
            ):
                tasks_to_wait.append(task_obj)

        if hasattr(self, "_file_service") and getattr(self._file_service, "defrag_worker", None):
            defrag_worker = self._file_service.defrag_worker
            _collect_pending_task(getattr(defrag_worker, "worker_task", None))
            _collect_pending_task(getattr(defrag_worker, "timer_task", None))
            defrag_worker.stop()

        for handler_attr in ("db_handler", "share_db_handler", "forward_db_handler"):
            handler = getattr(self, handler_attr, None)
            sync_mgr = getattr(handler, "sync_manager", None) if handler is not None else None
            if sync_mgr is not None:
                get_futs = getattr(sync_mgr, "get_active_sync_futures", None)
                if callable(get_futs):
                    active_futs = get_futs()
                    if isinstance(active_futs, (list, tuple, set)):
                        for fut in active_futs:
                            if not fut.done():
                                try:
                                    fut.cancel()
                                except Exception as exc:
                                    logger.debug(f"Failed cancelling active sync future: {exc}")
                                if running_loop is not None:
                                    try:
                                        _collect_pending_task(asyncio.wrap_future(fut, loop=running_loop))
                                    except Exception as exc:
                                        logger.debug(f"Failed wrapping active sync future: {exc}")
                sync_mgr.stop()

        transfer_service = getattr(self, "_transfer_service", None)
        if transfer_service is not None:
            watcher = getattr(transfer_service, "watcher", None)
            if watcher is not None:
                _collect_pending_task(getattr(watcher, "_loop_task", None))

        if self._shared_state and self._shared_state.db_upload_timer:
            self._shared_state.db_upload_timer.cancel()
            self._shared_state.db_upload_timer = None

        if transfer_service is not None:
            transfer_service.shutdown()

        vendor_mgr = getattr(self, "vendor_manager", None)
        if vendor_mgr is not None:
            active_vendor = getattr(vendor_mgr, "_active_tasks", None)
            if isinstance(active_vendor, dict):
                for task in list(active_vendor.values()):
                    if isinstance(task, asyncio.Future) and task is not current_task and not task.done():
                        _collect_pending_task(task)
                        task.cancel()

        update_mgr = getattr(self, "update_manager", None)
        if update_mgr is not None:
            upd_task = getattr(update_mgr, "_active_task", None)
            if isinstance(upd_task, asyncio.Future) and upd_task is not current_task and not upd_task.done():
                _collect_pending_task(upd_task)
                upd_task.cancel()

        ingest_svc = getattr(self, "ingest_service", None)
        if ingest_svc is not None and callable(getattr(ingest_svc, "cancel_all_tasks", None)):
            for task in ingest_svc.cancel_all_tasks() or ():
                _collect_pending_task(task)

        self.stop_audio_stream()
        self.stop_video_stream()

        if self._shared_state:
            for task in list(getattr(self._shared_state, "background_tasks", []) or []):
                if task is not current_task and not task.done():
                    _collect_pending_task(task)
                    task.cancel()
            active_tasks = getattr(self._shared_state, "active_tasks", None)
            if isinstance(active_tasks, dict):
                for task in list(active_tasks.values()):
                    if task is not current_task and not task.done():
                        _collect_pending_task(task)
                        task.cancel()

        compat_task = getattr(self, "_v230_compat_repair_task", None)
        if isinstance(compat_task, asyncio.Future) and compat_task is not current_task and not compat_task.done():
            _collect_pending_task(compat_task)
            compat_task.cancel()
        self._v230_compat_repair_task = None

        self._memory_cache_cleanup_task = None
        for net_attr in ("_network_monitor_task", "_network_reconnect_task"):
            net_task = getattr(self, net_attr, None)
            if isinstance(net_task, asyncio.Future) and net_task is not current_task and not net_task.done():
                _collect_pending_task(net_task)
                net_task.cancel()
            setattr(self, net_attr, None)
        self._is_network_offline = False
        self._force_disconnect_before_reconnect = False
        self._worker_bots_ready_event = None

        if tasks_to_wait:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks_to_wait, return_exceptions=True),
                    timeout=5.0,
                )
            except asyncio.TimeoutError:
                logger.warning("Timed out waiting for background tasks to cancel during teardown.")

    def _has_unsynced_db_changes(self) -> bool:
        """Return True if SyncManager or WAL still holds un-synced DB mutations."""
        db_handler = getattr(self, "db_handler", None)
        if db_handler is None:
            return True
        sync_mgr = getattr(db_handler, "sync_manager", None)
        txn_logger = getattr(db_handler, "transaction_logger", None)
        if sync_mgr is not None and hasattr(sync_mgr, "has_pending_changes"):
            has_sync_dirty = bool(sync_mgr.has_pending_changes())
            has_wal_ops = (
                bool(txn_logger.has_pending_ops())
                if (txn_logger is not None and hasattr(txn_logger, "has_pending_ops"))
                else False
            )
            return has_sync_dirty or has_wal_ops
        return True

    def _has_unsynced_share_db_changes(self) -> bool:
        """Return True if ShareDatabaseConnection SyncManager or WAL holds un-synced mutations."""
        share_db = getattr(self, "share_db_handler", None)
        if share_db is None:
            return False
        sync_mgr = getattr(share_db, "sync_manager", None)
        txn_logger = getattr(share_db, "transaction_logger", None)
        has_sync_dirty = (
            bool(sync_mgr.has_pending_changes()) if (sync_mgr and hasattr(sync_mgr, "has_pending_changes")) else False
        )
        has_wal_ops = (
            bool(txn_logger.has_pending_ops()) if (txn_logger and hasattr(txn_logger, "has_pending_ops")) else False
        )
        return has_sync_dirty or has_wal_ops

    def _has_unsynced_forward_db_changes(self) -> bool:
        """Return True if ForwardDatabaseConnection SyncManager or WAL holds un-synced mutations."""
        forward_db = getattr(self, "forward_db_handler", None)
        if forward_db is None:
            return False
        sync_mgr = getattr(forward_db, "sync_manager", None)
        txn_logger = getattr(forward_db, "transaction_logger", None)
        has_sync_dirty = (
            bool(sync_mgr.has_pending_changes()) if (sync_mgr and hasattr(sync_mgr, "has_pending_changes")) else False
        )
        has_wal_ops = (
            bool(txn_logger.has_pending_ops()) if (txn_logger and hasattr(txn_logger, "has_pending_ops")) else False
        )
        return has_sync_dirty or has_wal_ops

    @staticmethod
    def _has_wal_pending_ops(db_handler) -> bool:
        """Return True if TransactionLogger still holds buffered or persisted WAL mutations."""
        if db_handler is None:
            return False
        txn_logger = getattr(db_handler, "transaction_logger", None)
        if txn_logger is not None and callable(getattr(txn_logger, "has_pending_ops", None)):
            return bool(txn_logger.has_pending_ops())
        return False

    async def close(self):
        """Gracefully stop background workers, timers, clients, and local storage."""
        if getattr(self, "_is_closing", False) or getattr(self, "_closed", False):
            logger.debug("Skipping duplicate TDriveService.close() invocation.")
            return

        self._is_closing = True
        try:
            if getattr(self, "vendor_manager", None):
                self.vendor_manager.cancel_all()
            if getattr(self, "update_manager", None):
                self.update_manager.cancel_download()

            health_svc = getattr(self, "health_service", None)
            if health_svc is not None and callable(getattr(health_svc, "stop", None)):
                try:
                    await health_svc.stop()
                except Exception as exc:
                    logger.warning(f"Failed stopping health maintenance service during shutdown: {exc}")

            needs_db_sync_before = self._has_unsynced_db_changes()
            needs_share_db_sync_before = self._has_unsynced_share_db_changes()
            needs_forward_db_sync_before = self._has_unsynced_forward_db_changes()
            await self._cancel_and_drain_tasks()
            needs_db_sync = needs_db_sync_before or self._has_wal_pending_ops(getattr(self, "db_handler", None))
            needs_share_db_sync = needs_share_db_sync_before or self._has_wal_pending_ops(
                getattr(self, "share_db_handler", None)
            )
            needs_forward_db_sync = needs_forward_db_sync_before or self._has_wal_pending_ops(
                getattr(self, "forward_db_handler", None)
            )

            if getattr(self, "audio_player", None):
                await asyncio.to_thread(self.audio_player.cleanup)

            if getattr(self, "video_player", None):
                await self.video_player.stop()

            await asyncio.to_thread(release_shared_video_instance)

            if getattr(self, "buffer", None) and hasattr(self.buffer, "clear"):
                self.buffer.clear()

            if getattr(self, "_file_service", None) and hasattr(self._file_service, "clear_memory_caches"):
                self._file_service.clear_memory_caches()

            preview_cache = getattr(self, "_preview_cache", None)
            if preview_cache and hasattr(preview_cache, "close"):
                preview_cache.close()

            thumb_mgr = getattr(self, "thumb_manager", None)
            if thumb_mgr and hasattr(thumb_mgr, "close"):
                thumb_mgr.close()

            self._transfer_service.controller.save_pending_traffic_stats()

            if (
                self._shared_state
                and self._shared_state.client
                and self._shared_state.client.is_connected()
                and self._shared_state.is_logged_in
            ):
                try:
                    SessionManager.save_session(self._shared_state.client.session, self._shared_state.api_id)
                    if needs_db_sync:
                        logger.info("Syncing database to cloud before shutdown...")
                        await asyncio.wait_for(
                            self.metadata_manager.sync_db_to_cloud(
                                self._shared_state.client,
                                self._shared_state.group_id,
                                self._shared_state.api_id,
                            ),
                            timeout=self.CLOSE_SYNC_TIMEOUT_SECONDS,
                        )
                    else:
                        logger.info("No pending DB changes; skipping shutdown cloud sync.")
                    if needs_share_db_sync and getattr(self, "share_metadata_manager", None):
                        logger.info("Syncing share database to cloud before shutdown...")
                        await asyncio.wait_for(
                            self.share_metadata_manager.sync_db_to_cloud(
                                self._shared_state.client,
                                self._shared_state.group_id,
                                self._shared_state.api_id,
                            ),
                            timeout=self.CLOSE_SYNC_TIMEOUT_SECONDS,
                        )
                    if needs_forward_db_sync and getattr(self, "forward_metadata_manager", None):
                        logger.info("Syncing forward database to cloud before shutdown...")
                        await asyncio.wait_for(
                            self.forward_metadata_manager.sync_db_to_cloud(
                                self._shared_state.client,
                                self._shared_state.group_id,
                                self._shared_state.api_id,
                            ),
                            timeout=self.CLOSE_SYNC_TIMEOUT_SECONDS,
                        )
                except asyncio.TimeoutError:
                    logger.warning("Timed out syncing database to cloud during shutdown.")
                except Exception as e:
                    logger.error(f"Failed to sync DB on exit: {e}")

            TransferDatabaseConnection.close_all()
            tg_browser = getattr(getattr(self, "ingest_service", None), "tg_browser_service", None)
            if tg_browser is not None and callable(getattr(tg_browser, "close", None)):
                try:
                    tg_browser.close()
                except Exception as exc:
                    logger.warning(f"Failed closing Telegram browser history cache on exit: {exc}")
            for handler_attr in ("db_handler", "share_db_handler", "forward_db_handler"):
                handler = getattr(self, handler_attr, None)
                close_fn = getattr(handler, "close", None) if handler is not None else None
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception as exc:
                        logger.warning(f"Failed closing {handler_attr} on exit: {exc}")

            try:
                await asyncio.wait_for(
                    self._disconnect_worker_bots(),
                    timeout=self.CLOSE_DISCONNECT_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.warning("Timed out disconnecting worker bots during shutdown.")

            client = self._shared_state.client if self._shared_state else None
            if client and client.is_connected():
                from core_app.core import utils

                logger.info("Disconnecting from Telegram...")
                try:
                    await utils.safe_disconnect_client(
                        client,
                        timeout=self.CLOSE_DISCONNECT_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    logger.warning("Timed out disconnecting main Telegram client during shutdown.")
                except Exception as e:
                    logger.error(f"Error during Telegram client disconnection: {e}", exc_info=True)

            await self._drain_ping_tasks()

            # Yield briefly so closed sockets/transports settle their final IOCP callbacks before teardown.
            await asyncio.sleep(0.05)

            logger.info("TDriveService has been closed.")
        finally:
            self._is_closing = False
            self._closed = True

    async def logout(self) -> Dict[str, Any]:
        """Drain background tasks, flush unsynced DB snapshots, reset state, and log out."""
        if getattr(self, "_is_logging_out", False):
            logger.warning("Logout already in progress; rejecting duplicate logout request.")
            return {"success": False, "error_code": ErrorCode.BUSY}

        self._is_logging_out = True
        try:
            logger.info("Logging out, shutting down services...")
            if getattr(self, "vendor_manager", None):
                self.vendor_manager.cancel_all()
            if getattr(self, "update_manager", None):
                self.update_manager.cancel_download()

            health_svc = getattr(self, "health_service", None)
            if health_svc is not None and callable(getattr(health_svc, "stop", None)):
                try:
                    await health_svc.stop()
                except Exception as exc:
                    logger.warning(f"Failed stopping health maintenance service during logout: {exc}")

            needs_db_sync = self._has_unsynced_db_changes()
            needs_share_db_sync = self._has_unsynced_share_db_changes()
            needs_forward_db_sync = self._has_unsynced_forward_db_changes()

            await self._cancel_and_drain_tasks()

            if (
                self._shared_state
                and self._shared_state.client
                and self._shared_state.client.is_connected()
                and self._shared_state.is_logged_in
                and getattr(self._shared_state, "db_locked", False) is not True
            ):
                try:
                    if needs_db_sync and getattr(self, "metadata_manager", None):
                        logger.info("Syncing main database to cloud before logout...")
                        await asyncio.wait_for(
                            self.metadata_manager.sync_db_to_cloud(
                                self._shared_state.client,
                                self._shared_state.group_id,
                                self._shared_state.api_id,
                            ),
                            timeout=15.0,
                        )
                    if needs_share_db_sync and getattr(self, "share_metadata_manager", None):
                        logger.info("Syncing share database to cloud before logout...")
                        await asyncio.wait_for(
                            self.share_metadata_manager.sync_db_to_cloud(
                                self._shared_state.client,
                                self._shared_state.group_id,
                                self._shared_state.api_id,
                            ),
                            timeout=15.0,
                        )
                    if needs_forward_db_sync and getattr(self, "forward_metadata_manager", None):
                        logger.info("Syncing forward database to cloud before logout...")
                        await asyncio.wait_for(
                            self.forward_metadata_manager.sync_db_to_cloud(
                                self._shared_state.client,
                                self._shared_state.group_id,
                                self._shared_state.api_id,
                            ),
                            timeout=15.0,
                        )
                except Exception as exc:
                    logger.warning("Failed to sync databases to cloud during logout: %s", exc)

            if getattr(self, "audio_player", None):
                await asyncio.to_thread(self.audio_player.cleanup)

            if getattr(self, "video_player", None):
                await self.video_player.stop()

            if getattr(self, "buffer", None) and hasattr(self.buffer, "clear"):
                self.buffer.clear()

            if getattr(self, "_file_service", None) and hasattr(self._file_service, "clear_memory_caches"):
                self._file_service.clear_memory_caches()

            if getattr(self, "_preview_cache", None) and hasattr(self._preview_cache, "close"):
                self._preview_cache.close()

            tg_browser = getattr(getattr(self, "ingest_service", None), "tg_browser_service", None)
            if tg_browser is not None:
                if callable(getattr(tg_browser, "invalidate_cache", None)):
                    try:
                        tg_browser.invalidate_cache()
                    except Exception as exc:
                        logger.warning("Failed invalidating Telegram history cache during logout: %s", exc)
                if callable(getattr(tg_browser, "close", None)):
                    try:
                        tg_browser.close()
                    except Exception as exc:
                        logger.warning("Failed closing Telegram history cache during logout: %s", exc)

            if hasattr(self, "thumb_manager") and hasattr(self.thumb_manager, "close"):
                self.thumb_manager.close()

            if getattr(self, "metadata_manager", None) and hasattr(self.metadata_manager, "reset_state"):
                self.metadata_manager.reset_state()

            if getattr(self, "db_handler", None) and hasattr(self.db_handler, "reset_in_memory_db"):
                self.db_handler.reset_in_memory_db()

            if getattr(self, "share_metadata_manager", None) and hasattr(self.share_metadata_manager, "reset_state"):
                self.share_metadata_manager.reset_state()

            if getattr(self, "share_db_handler", None) and hasattr(self.share_db_handler, "reset_in_memory_db"):
                self.share_db_handler.reset_in_memory_db()

            if getattr(self, "forward_metadata_manager", None) and hasattr(
                self.forward_metadata_manager, "reset_state"
            ):
                self.forward_metadata_manager.reset_state()

            if getattr(self, "forward_db_handler", None) and hasattr(self.forward_db_handler, "reset_in_memory_db"):
                self.forward_db_handler.reset_in_memory_db()

            from core_app.infrastructure.telegram.snapshot_cache import clear_snapshot_cache

            await asyncio.to_thread(clear_snapshot_cache)

            if getattr(self, "_share_service", None) and hasattr(self._share_service, "reset_caches"):
                self._share_service.reset_caches()

            health_svc = getattr(self, "health_service", None)
            if health_svc is not None:
                state_store = getattr(health_svc, "state_store", None)
                if state_store is not None:
                    try:
                        state_store.reset()
                        state_path = getattr(state_store, "state_path", None)
                        if state_path is not None and state_path.is_file():
                            state_path.unlink()
                    except Exception as exc:
                        logger.debug("Failed clearing health_state.json during logout: %s", exc)
                lease_mgr = getattr(health_svc, "lease_manager", None)
                if lease_mgr is not None and callable(getattr(lease_mgr, "release_all", None)):
                    lease_mgr.release_all()

            TransferDatabaseConnection.close_all()

            try:
                return await self._auth_service.perform_logout()
            finally:
                await self._drain_ping_tasks()
        finally:
            self._is_logging_out = False
