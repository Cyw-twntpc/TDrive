"""Phase 4 regression tests for key-derivation hardening, lazy event loops, coordinator extraction, and clean async helpers."""

import asyncio
import warnings
from unittest.mock import AsyncMock, MagicMock

import pytest

from core_app.core import crypto_handler, utils
from core_app.core.shared_state import SharedState
from core_app.presentation.web_bridge.app_service import TDriveService
from core_app.presentation.web_bridge.media_playback_coordinator import MediaPlaybackCoordinator


class TestPhase4CryptoHardening:
    def test_pbkdf2_iterations_and_domain_separated_key_derivation(self):
        assert crypto_handler.PBKDF2_ITERATIONS == 600_000

        # Boundary collisions prevented via domain-separated HMAC
        assert crypto_handler.generate_key("ab", "cd") != crypto_handler.generate_key("a", "bcd")
        k1 = crypto_handler.generate_key("a" * 64, "salt")
        k2 = crypto_handler.generate_key("a" * 64, "salt")
        assert len(k1) == 32 and k1 == k2

        crypto_handler.generate_key_from_api_id.cache_clear()
        acc1 = crypto_handler.generate_key_from_api_id("10001")
        acc2 = crypto_handler.generate_key_from_api_id("10002")
        assert len(acc1) == 32 and len(acc2) == 32 and acc1 != acc2


class TestPhase4EventLoopAndCoordinator:
    def test_shared_state_lazy_loop_avoids_orphan_loops(self, monkeypatch):
        created_loops = []
        orig_new_loop = asyncio.new_event_loop

        def tracking_new_loop(*args, **kwargs):
            lp = orig_new_loop(*args, **kwargs)
            created_loops.append(lp)
            return lp

        monkeypatch.setattr(asyncio, "new_event_loop", tracking_new_loop)

        # SharedState() outside running loop must not eagerly allocate a ProactorEventLoop
        st_lazy = SharedState()
        assert st_lazy._loop is None
        assert len(created_loops) == 0

        explicit_loop = orig_new_loop()
        try:
            st_bound = SharedState(loop=explicit_loop)
            assert st_bound.loop is explicit_loop
            assert len(created_loops) == 0

            # Closing loop closes unstarted background coroutines cleanly without RuntimeWarning
            explicit_loop.close()
            coro = asyncio.sleep(0)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", RuntimeWarning)
                assert st_bound.create_background_task(coro) is None
            assert not any("was never awaited" in str(w.message) for w in caught)
        finally:
            if not explicit_loop.is_closed():
                explicit_loop.close()
            for lp in created_loops:
                if not lp.is_closed():
                    lp.close()

    @pytest.mark.asyncio
    async def test_media_playback_coordinator_delegation_on_stub_service(self):
        stub = TDriveService.__new__(TDriveService)
        stub._video_play_seq = 0
        stub._audio_play_seq = 0
        stub._active_video_content_id = None
        stub._active_audio_content_id = None
        stub._video_prewarm_task = None
        stub._audio_prewarm_task = None
        stub.audio_player = MagicMock()
        stub.audio_player.dispatch_control.return_value = {"success": True, "state": "stopped"}
        stub.buffer = MagicMock()
        stub.vendor_manager = MagicMock()
        stub.vendor_manager.is_installed.return_value = False

        res_vid = await stub.play_video(1)
        assert res_vid["success"] is False and res_vid["missing_component"] == "vlc"
        res_aud = await stub.play_audio(2)
        assert res_aud["success"] is False and res_aud["missing_component"] == "vlc"

        assert isinstance(stub._media_coordinator, MediaPlaybackCoordinator)
        ctrl = stub.control_audio("stop")
        assert ctrl["success"] is True
        assert stub._audio_play_seq == 1

    @pytest.mark.asyncio
    async def test_ensure_client_connected_avoids_asyncmock_warning(self):
        st = SharedState(loop=asyncio.get_running_loop())
        mock_client = MagicMock()
        mock_client.is_connected = AsyncMock(return_value=True)
        st.client = mock_client

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)
            assert utils._client_is_connected(mock_client) is False
        assert not any("was never awaited" in str(w.message) for w in caught)
