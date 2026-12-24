import logging
from typing import Optional
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt

logger = logging.getLogger(__name__)


class ImageThumbnailGenerator:
    """
    Generates 400px JPG thumbnails from image files entirely in memory.
    Uses PySide6.QtGui for image processing.
    """

    @staticmethod
    def generate(file_path: str) -> Optional[bytes]:
        """
        Reads an image file and returns a 400px JPG thumbnail.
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

            return ImageThumbnailGenerator._qimage_to_bytes(thumb_img, "JPG", quality=80)
        except Exception as e:
            logger.error(f"Thumbnail generation failed: {e}")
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
