import io
import logging
import base64
import os
import time
from typing import Optional
from collections import OrderedDict
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)


class LRUCache:
    def __init__(self, capacity_mb: int = 100):
        self.capacity_bytes = capacity_mb * 1024 * 1024
        self.current_size = 0
        self.cache: OrderedDict[int, bytes] = OrderedDict()
        self._timestamps: dict[int, float] = {}

    def get(self, key: int) -> Optional[bytes]:
        if key not in self.cache:
            return None
        self.cache.move_to_end(key)
        self._timestamps[key] = time.monotonic()
        return self.cache[key]

    def put(self, key: int, value: bytes):
        if len(value) > self.capacity_bytes:
            return
        if key in self.cache:
            self.current_size -= len(self.cache[key])
            self.cache.move_to_end(key)

        self.cache[key] = value
        self._timestamps[key] = time.monotonic()
        self.current_size += len(value)

        while self.current_size > self.capacity_bytes and self.cache:
            evicted_key, evicted_val = self.cache.popitem(last=False)
            self._timestamps.pop(evicted_key, None)
            self.current_size -= len(evicted_val)

    def delete(self, key: int):
        """Remove a single cached item if present and update current byte count."""
        val = self.cache.pop(key, None)
        self._timestamps.pop(key, None)
        if val is not None:
            self.current_size = max(0, self.current_size - len(val))

    def evict_idle(self, max_idle_seconds: float) -> int:
        """Evict cached items that have not been read within max_idle_seconds."""
        now = time.monotonic()
        stale_keys = [
            k for k, ts in self._timestamps.items()
            if (now - ts) >= max_idle_seconds
        ]
        for k in stale_keys:
            self.delete(k)
        return len(stale_keys)

    def clear(self):
        """Clear all cached items from memory."""
        self.cache.clear()
        self._timestamps.clear()
        self.current_size = 0


class ImagePreviewer:
    """
    Generates 1080p JPG previews from image files.
    Maintains an in-memory LRU cache of preview bytes keyed by content_id.
    """

    def __init__(self):
        self._preview_cache = LRUCache(capacity_mb=100)

    @staticmethod
    def _encode_with_pillow(
        file_path: str,
        *,
        include_preview: bool = True,
        include_thumbnail: bool = True,
    ) -> tuple[Optional[bytes], Optional[bytes]]:
        """Encode 1080p JPEG preview and/or 400px JPEG thumbnail with Pillow."""
        if not file_path or not os.path.isfile(file_path):
            return None, None
        try:
            with Image.open(file_path) as raw_img:
                img = ImageOps.exif_transpose(raw_img)
                if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                    rgba = img.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.split()[3])
                    rgb = bg
                elif img.mode != "RGB":
                    rgb = img.convert("RGB")
                else:
                    rgb = img

                preview_bytes: Optional[bytes] = None
                if include_preview and (rgb.width > 1920 or rgb.height > 1080):
                    prev_img = rgb.copy()
                    prev_img.thumbnail((1920, 1080), Image.Resampling.LANCZOS)
                    out_p = io.BytesIO()
                    prev_img.save(out_p, format="JPEG", quality=85, optimize=True)
                    data_p = out_p.getvalue()
                    preview_bytes = data_p if data_p else None

                thumb_bytes: Optional[bytes] = None
                if include_thumbnail:
                    thumb_img = rgb.copy()
                    if thumb_img.width > 400 or thumb_img.height > 400:
                        thumb_img.thumbnail((400, 400), Image.Resampling.LANCZOS)
                    out_t = io.BytesIO()
                    thumb_img.save(out_t, format="JPEG", quality=80, optimize=True)
                    data_t = out_t.getvalue()
                    thumb_bytes = data_t if data_t else None

                return preview_bytes, thumb_bytes
        except Exception as exc:
            logger.warning("Pillow image preview/thumbnail generation failed for %s: %s", file_path, exc)
            return None, None

    @staticmethod
    def _generate_with_pillow(
        file_path: str,
        *,
        include_preview: bool = True,
        include_thumbnail: bool = True,
    ) -> tuple[Optional[bytes], Optional[bytes]]:
        """Compatibility wrapper delegating to _encode_with_pillow."""
        return ImagePreviewer._encode_with_pillow(
            file_path,
            include_preview=include_preview,
            include_thumbnail=include_thumbnail,
        )

    def generate(self, file_path: str) -> Optional[bytes]:
        """Read an image file and return a 1080p JPEG preview, or None if already <= 1080p."""
        preview_bytes, _ = self._generate_with_pillow(
            file_path, include_preview=True, include_thumbnail=False
        )
        return preview_bytes

    @staticmethod
    def generate_preview_and_thumbnail(file_path: str) -> tuple[Optional[bytes], Optional[bytes]]:
        """Decode image once via Pillow and return (preview_bytes_or_None, thumb_bytes_or_None)."""
        return ImagePreviewer._generate_with_pillow(
            file_path, include_preview=True, include_thumbnail=True
        )

    def cache_preview(self, content_id: int, image_bytes: bytes):
        self._preview_cache.put(content_id, image_bytes)

    def get_cached_preview(self, content_id: int) -> Optional[str]:
        data = self._preview_cache.get(content_id)
        if data:
            return base64.b64encode(data).decode('utf-8')
        return None

    def get_cached_preview_bytes(self, content_id: int) -> Optional[bytes]:
        """Return raw cached JPEG preview bytes without base64 encoding."""
        return self._preview_cache.get(content_id)

    def invalidate(self, content_id: int):
        """Invalidate cached image preview for a deleted file."""
        self._preview_cache.delete(content_id)

    def evict_idle(self, max_idle_seconds: float = 300.0) -> int:
        """Evict idle image previews older than max_idle_seconds from memory."""
        return self._preview_cache.evict_idle(max_idle_seconds)

    def clear_cache(self):
        """Release all in-memory image previews."""
        self._preview_cache.clear()
