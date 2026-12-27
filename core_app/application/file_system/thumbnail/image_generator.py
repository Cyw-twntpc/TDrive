import logging
from typing import Optional
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt

logger = logging.getLogger(__name__)


class ImageThumbnailGenerator:
    """
    Generates 400px WebP thumbnails from image files entirely in memory.
    Uses PySide6.QtGui for image processing with Pillow fallback.
    """

    @staticmethod
    def generate(file_path: str) -> Optional[bytes]:
        """
        Reads an image file and returns a 400px WebP thumbnail (quality=75).
        Returns None if the image cannot be read.
        """
        try:
            reader = QImageReader(file_path)
            reader.setAutoTransform(True)

            if not reader.canRead():
                logger.warning(f"Cannot read image: {file_path}")
                del reader
                return None

            orig_size = reader.size()
            if orig_size.isValid() and (orig_size.width() > 400 or orig_size.height() > 400):
                reader.setScaledSize(orig_size.scaled(400, 400, Qt.AspectRatioMode.KeepAspectRatio))

            image = reader.read()
            del reader

            if image.isNull():
                logger.warning(f"Failed to load image: {file_path}")
                del image
                return None

            result = ImageThumbnailGenerator._generate_thumbnail(image)
            del image
            return result

        except Exception as e:
            logger.error(f"Error generating thumbnail for {file_path}: {e}", exc_info=True)
            return None

    @staticmethod
    def _generate_thumbnail(image: QImage) -> Optional[bytes]:
        try:
            if image.width() > 400 or image.height() > 400:
                thumb_img = image.scaled(
                    400, 400, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                )
            else:
                thumb_img = image

            if thumb_img.hasAlphaChannel():
                canvas = QImage(thumb_img.size(), QImage.Format.Format_RGB32)
                canvas.fill(QColor(255, 255, 255))
                painter = QPainter(canvas)
                try:
                    painter.drawImage(0, 0, thumb_img)
                finally:
                    painter.end()
                thumb_img = canvas
            elif thumb_img.format() not in (QImage.Format.Format_RGB32, QImage.Format.Format_RGB888):
                thumb_img = thumb_img.convertToFormat(QImage.Format.Format_RGB888)

            data = ImageThumbnailGenerator._qimage_to_bytes(thumb_img, "WEBP", quality=75)
            if data:
                return data
            return ImageThumbnailGenerator._encode_webp_with_pillow(thumb_img)
        except Exception as e:
            logger.error(f"Thumbnail generation failed: {e}")
            return None

    @staticmethod
    def _encode_webp_with_pillow(image: QImage) -> Optional[bytes]:
        """Fallback WebP encoder used when Qt's WebP imageformat plugin is unavailable."""
        try:
            import io

            from PIL import Image

            rgb_img = image.convertToFormat(QImage.Format.Format_RGB888)
            width = rgb_img.width()
            height = rgb_img.height()
            if width <= 0 or height <= 0:
                return None
            bytes_per_line = rgb_img.bytesPerLine()
            raw = bytes(rgb_img.constBits())[: bytes_per_line * height]
            with Image.frombuffer("RGB", (width, height), raw, "raw", "RGB", bytes_per_line, 1) as pil_img:
                out = io.BytesIO()
                pil_img.save(out, format="WEBP", quality=75, method=4)
                data = out.getvalue()
                return data if data else None
        except Exception as exc:
            logger.warning("Pillow WebP fallback encoding failed: %s", exc)
            return None

    @staticmethod
    def _qimage_to_bytes(image: QImage, format_str: str, quality: int = -1) -> Optional[bytes]:
        byte_array = QByteArray()
        buffer = QBuffer(byte_array)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        try:
            saved = image.save(buffer, format_str, quality)  # type: ignore[call-overload]  # PySide6 stubs require bytes, runtime requires str
        finally:
            buffer.close()
        if not saved or byte_array.isEmpty():
            return None
        return bytes(byte_array.data())
