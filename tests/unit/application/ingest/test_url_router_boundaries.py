"""High-precision boundary tests for IngestUrlRouter derived from cosmic-ray survivors."""

from __future__ import annotations

import pytest

from core_app.application.ingest.url_router import IngestUrlRouter


class TestUrlRouterNormalizationBoundaries:
    """Lock down scheme/port stripping, trailing slash rules, and query filtering."""

    @pytest.mark.parametrize(
        ("raw_url", "expected"),
        [
            ("http://example.com:80/video/", "http://example.com/video"),
            ("https://example.com:80/video", "https://example.com:80/video"),
            ("https://example.com:443/video/", "https://example.com/video"),
            ("http://example.com:443/video", "http://example.com:443/video"),
            ("http://example.com:8080/a/b/", "http://example.com:8080/a/b"),
            ("https://example.com/", "https://example.com/"),
            ("https://example.com", "https://example.com/"),
            ("https://example.com/page?flag=&utm_source=x&keep=1#frag", "https://example.com/page?flag=&keep=1"),
            (
                "https://www.youtube.com/watch?v=abc123&index=3&list=RDxyz&t=42&si=track",
                "https://www.youtube.com/watch?v=abc123&t=42",
            ),
            (
                "https://www.youtube.com/watch?v=abc123&list=PLrealplaylist&index=2",
                "https://www.youtube.com/watch?v=abc123&list=PLrealplaylist",
            ),
            (
                "https://x.com/user/status/12345?s=20&t=abc&lang=en",
                "https://x.com/user/status/12345?lang=en",
            ),
            (
                "https://other.example.com/watch?index=2&list=RD99&utm_campaign=c&ok=yes",
                "https://other.example.com/watch?index=2&list=RD99&ok=yes",
            ),
            (
                "https://www.youtube.com/watch?index=2&list=RD99&ok=yes",
                "https://www.youtube.com/watch?index=2&list=RD99&ok=yes",
            ),
            (
                "https://example.com/item?si=1&utm_medium=social&a=1&b=2",
                "https://example.com/item?a=1&b=2",
            ),
        ],
    )
    def test_normalize_url_boundaries(self, raw_url: str, expected: str):
        assert IngestUrlRouter.normalize_url(raw_url) == expected

    def test_normalize_preserves_blank_query_values_on_youtube_watch(self):
        out = IngestUrlRouter.normalize_url("https://www.youtube.com/watch?v=abc&feature=share&empty=")
        assert out == "https://www.youtube.com/watch?v=abc&empty="


class TestUrlRouterPlatformAndClassifyBoundaries:
    """Lock down exact host matching, short-link length thresholds, and route classification."""

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://youtu.be/abcd", True),
            ("https://youtu.be/abc", False),
            ("https://youtu.be/", False),
            ("https://b23.tv/BV1xx", True),
            ("https://sub.b23.tv/BV1xx", True),
            ("https://b23.tv/", False),
            ("https://ab23.tv/BV1xx", False),
            ("https://dai.ly/x8abc", True),
            ("https://sub.dai.ly/x8abc", True),
            ("https://dai.ly/", False),
            ("https://v.douyin.com/i123/", True),
            ("https://v.douyin.com/", False),
            ("https://www.douyin.com/video/123", True),
            ("https://www.douyin.com/home", False),
            ("https://weibo.com/tv/show/1034:123", True),
            ("https://weibo.com/detail/999", True),
            ("https://video.weibo.com/show?fid=1", True),
            ("https://video.weibo.com/profile", False),
            ("https://kick.com/streamername", True),
            ("https://kick.com/categories", False),
            ("https://kick.com/streamer/video/123", True),
            ("https://kick.com/a/b", False),
            ("https://twitch.tv/videos/12345", True),
            ("https://twitch.tv/directory", False),
            ("https://twitch.tv/mychannel", True),
            ("https://soundcloud.com/artist/track", True),
            ("https://soundcloud.com/discover/sets", False),
            ("https://on.soundcloud.com/xyz", True),
            ("https://example.com/not-a-platform/123", False),
            ("https://www.youtube.com/watch?v=abc", True),
            ("https://evil-youtube.com/watch?v=abc", False),
            ("https://dailymotion.com/video/x123", True),
            ("https://evil-dailymotion.com/video/x123", False),
            ("https://m.bilibili.com/video/BV1xx", True),
            ("https://notbilibili.com/video/BV1xx", False),
        ],
    )
    def test_is_playable_platform_page_exact_boundaries(self, url: str, expected: bool):
        assert IngestUrlRouter.is_playable_platform_page(url) is expected

    @pytest.mark.parametrize(
        ("raw_input", "expected_route"),
        [
            ("tg://resolve?domain=telegram", "telegram"),
            ("https://t.me/telegram/123", "telegram"),
            ("http://example.com/page", "web_browse"),
            ("https://example.com/video.mp4", "direct_ingest"),
            ("https://example.com/live/master.m3u8", "direct_ingest"),
            ("just some keywords", "search"),
        ],
    )
    def test_classify_routes(self, raw_input: str, expected_route: str):
        assert IngestUrlRouter.classify(raw_input)["route"] == expected_route
