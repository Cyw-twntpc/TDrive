import logging
import base64
import os
import time
from typing import Optional
from collections import OrderedDict
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt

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
    def _prepare_for_jpeg(image: QImage) -> QImage:
        """Flatten alpha channels onto white and normalize to an RGB format suitable for JPEG."""
        if image.hasAlphaChannel():
            canvas = QImage(image.size(), QImage.Format.Format_RGB32)
            canvas.fill(QColor(255, 255, 255))
            painter = QPainter(canvas)
            try:
                painter.drawImage(0, 0, image)
            finally:
                painter.end()
            return canvas
        if image.format() not in (QImage.Format.Format_RGB32, QImage.Format.Format_RGB888):
            return image.convertToFormat(QImage.Format.Format_RGB888)
        return image

    @staticmethod
    def _generate_with_pillow(
        file_path: str,
        *,
        include_preview: bool = True,
        include_thumbnail: bool = True,
    ) -> tuple[Optional[bytes], Optional[bytes]]:
        """Fallback preview/thumbnail encoder via Pillow (EXIF transpose + white alpha composite)."""
        try:
            import io
            from PIL import Image, ImageOps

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
            logger.warning("Pillow image preview/thumbnail fallback failed for %s: %s", file_path, exc)
            return None, None

    def generate(self, file_path: str) -> Optional[bytes]:
        """
        Reads an image file and returns a 1080p JPG preview.
        Returns None if the original image is already <= 1080p.
        """
        needs_pillow_fallback = False
        try:
            reader = QImageReader(file_path)
            reader.setAutoTransform(True)
            try:
                if not reader.canRead():
                    logger.warning(f"Cannot read image: {file_path}")
                    needs_pillow_fallback = os.path.isfile(file_path)
                else:
                    orig_size = reader.size()
                    if orig_size.isValid():
                        if orig_size.width() <= 1920 and orig_size.height() <= 1080:
                            return None
                        reader.setScaledSize(orig_size.scaled(1920, 1080, Qt.AspectRatioMode.KeepAspectRatio))

                    image = reader.read()
                    err = reader.error()
                    if image.isNull():
                        logger.warning(f"Failed to load image: {file_path}")
                        needs_pillow_fallback = (err != QImageReader.ImageReaderError.UnknownError)
                    else:
                        if orig_size.isValid():
                            result = self._qimage_to_bytes(image, "JPG", quality=85)
                        else:
                            result = self._generate_preview(image)
                        if result is not None or (not orig_size.isValid() and image.width() <= 1920 and image.height() <= 1080):
                            return result
                        needs_pillow_fallback = True
            finally:
                del reader
        except Exception as e:
            logger.error(f"Error generating preview for {file_path}: {e}", exc_info=True)
            return None

        if needs_pillow_fallback:
            preview_bytes, _ = self._generate_with_pillow(
                file_path, include_preview=True, include_thumbnail=False
            )
            return preview_bytes
        return None

    @staticmethod
    def generate_preview_and_thumbnail(file_path: str) -> tuple[Optional[bytes], Optional[bytes]]:
        """Decode image once (capped at 1080p) and return (preview_bytes_or_None, thumb_bytes_or_None)."""
        needs_pillow_fallback = False
        try:
            reader = QImageReader(file_path)
            reader.setAutoTransform(True)
            try:
                if not reader.canRead():
                    logger.warning(f"Cannot read image: {file_path}")
                    needs_pillow_fallback = os.path.isfile(file_path)
                else:
                    orig_size = reader.size()
                    needs_preview = True
                    if orig_size.isValid():
                        needs_preview = orig_size.width() > 1920 or orig_size.height() > 1080
                        if needs_preview:
                            reader.setScaledSize(orig_size.scaled(1920, 1080, Qt.AspectRatioMode.KeepAspectRatio))

                    image = reader.read()
                    err = reader.error()
                    if image.isNull():
                        logger.warning(f"Failed to load image: {file_path}")
                        needs_pillow_fallback = (err != QImageReader.ImageReaderError.UnknownError)
                    else:
                        preview_bytes: Optional[bytes] = None
                        if orig_size.isValid():
                            if needs_preview:
                                preview_bytes = ImagePreviewer._qimage_to_bytes(image, "JPG", quality=85)
                        else:
                            needs_preview = image.width() > 1920 or image.height() > 1080
                            if needs_preview:
                                preview_img = image.scaled(
                                    1920, 1080,
                                    Qt.AspectRatioMode.KeepAspectRatio,
                                    Qt.TransformationMode.SmoothTransformation,
                                )
                                preview_bytes = ImagePreviewer._qimage_to_bytes(preview_img, "JPG", quality=85)

                        if image.width() > 400 or image.height() > 400:
                            thumb_img = image.scaled(
                                400, 400,
                                Qt.AspectRatioMode.KeepAspectRatio,
                                Qt.TransformationMode.SmoothTransformation,
                            )
                        else:
                            thumb_img = image
                        thumb_bytes = ImagePreviewer._qimage_to_bytes(thumb_img, "JPG", quality=80)
                        if thumb_bytes is not None and (not needs_preview or preview_bytes is not None):
                            return preview_bytes, thumb_bytes
                        needs_pillow_fallback = True
            finally:
                del reader
        except Exception as e:
            logger.error(f"Error generating preview/thumbnail for {file_path}: {e}", exc_info=True)
            return None, None

        if needs_pillow_fallback:
            return ImagePreviewer._generate_with_pillow(
                file_path, include_preview=True, include_thumbnail=True
            )
        return None, None

    def _generate_preview(self, image: QImage) -> Optional[bytes]:
        try:
            if image.width() <= 1920 and image.height() <= 1080:
                return None

            preview_img = image.scaled(
                1920, 1080,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            return self._qimage_to_bytes(preview_img, "JPG", quality=85)
        except Exception as e:
            logger.error(f"Preview generation failed: {e}")
            return None

    @staticmethod
    def _qimage_to_bytes(image: QImage, format_str: str, quality: int = -1) -> Optional[bytes]:
        if format_str.upper() in ("JPG", "JPEG"):
            image = ImagePreviewer._prepare_for_jpeg(image)
        byte_array = QByteArray()
        buffer = QBuffer(byte_array)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        try:
            # PySide6 stubs type format as bytes, but runtime requires str.
            saved = image.save(buffer, format_str, quality)  # type: ignore[call-overload]
        finally:
            buffer.close()
        if not saved or byte_array.isEmpty():
            return None
        return bytes(byte_array.data())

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
