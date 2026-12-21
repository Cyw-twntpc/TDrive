"""
Unit tests for core_app.application.transfer.metadata_extractor.extract_metadata.
Tests all file type branches (image/video/audio/pdf/office/opendocument/text),
import fallback behavior, and edge cases.
"""

import zipfile
from unittest.mock import MagicMock, patch

from core_app.application.transfer.metadata_extractor import extract_metadata


class TestExtractMetadataImages:
    def test_image_metadata_with_pil(self, tmp_path):
        """Image (.jpg) metadata extraction via PIL — width, format, mode, EXIF."""
        img_path = tmp_path / "photo.jpg"

        mock_img = MagicMock()
        mock_img.width = 1920
        mock_img.height = 1080
        mock_img.format = "JPEG"
        mock_img.mode = "RGB"
        mock_img.getexif.return_value = {271: "Canon", 272: "EOS R5", 34855: 400}

        with patch(
            "PIL.Image.open", return_value=MagicMock(__enter__=MagicMock(return_value=mock_img), __exit__=MagicMock())
        ):
            with patch("PIL.ExifTags.TAGS", {271: "Make", 272: "Model", 34855: "ISOSpeedRatings"}):
                meta = extract_metadata(str(img_path))

        assert meta["res"] == "1920x1080"
        assert meta["fmt"] == "JPEG"
        assert meta["mode"] == "RGB"
        assert meta["cam_mk"] == "Canon"
        assert meta["cam_mod"] == "EOS R5"
        assert meta["iso"] == "400"

    def test_image_metadata_pil_import_error(self, tmp_path):
        """When PIL is not installed, ImportError is caught silently → returns {}."""
        img_path = tmp_path / "photo.jpg"
        img_path.write_bytes(b"\xff\xd8\xff\xe0")  # minimal JPEG header

        with patch.dict("sys.modules", {"PIL": None, "PIL.Image": None, "PIL.ExifTags": None}):
            meta = extract_metadata(str(img_path))

        assert meta == {}

    def test_image_metadata_pil_runtime_error(self, tmp_path):
        """When PIL raises a runtime error (corrupt file), returns {} gracefully."""
        img_path = tmp_path / "corrupt.jpg"
        img_path.write_bytes(b"not_an_image")

        with patch("PIL.Image.open", side_effect=Exception("cannot identify image")):
            meta = extract_metadata(str(img_path))

        assert meta == {}

    def test_image_exif_extraction_error(self, tmp_path):
        """EXIF extraction failure should not prevent basic metadata from being returned."""
        img_path = tmp_path / "noexif.jpg"

        mock_img = MagicMock()
        mock_img.width = 800
        mock_img.height = 600
        mock_img.format = "JPEG"
        mock_img.mode = "RGB"
        mock_img.getexif.side_effect = Exception("EXIF corrupt")

        with patch(
            "PIL.Image.open", return_value=MagicMock(__enter__=MagicMock(return_value=mock_img), __exit__=MagicMock())
        ):
            meta = extract_metadata(str(img_path))

        assert meta["res"] == "800x600"
        assert meta["fmt"] == "JPEG"
        assert "cam_mk" not in meta


class TestExtractMetadataVideos:
    def test_video_metadata_with_cv2(self, tmp_path):
        """Video (.mp4) metadata extraction via cv2 — resolution, fps, duration."""
        vid_path = tmp_path / "clip.mp4"

        mock_cap = MagicMock()
        mock_cap.isOpened.return_value = True
        mock_cap.get.side_effect = lambda prop: {
            "CAP_PROP_FRAME_WIDTH": 1920.0,
            "CAP_PROP_FRAME_HEIGHT": 1080.0,
            "CAP_PROP_FPS": 29.97,
            "CAP_PROP_FRAME_COUNT": 900.0,
        }.get(prop, 0)

        with patch("cv2.VideoCapture", return_value=mock_cap):
            with patch("cv2.CAP_PROP_FRAME_WIDTH", "CAP_PROP_FRAME_WIDTH"):
                with patch("cv2.CAP_PROP_FRAME_HEIGHT", "CAP_PROP_FRAME_HEIGHT"):
                    with patch("cv2.CAP_PROP_FPS", "CAP_PROP_FPS"):
                        with patch("cv2.CAP_PROP_FRAME_COUNT", "CAP_PROP_FRAME_COUNT"):
                            meta = extract_metadata(str(vid_path))

        assert meta["res"] == "1920x1080"
        assert meta["fps"] == 29.97
        assert meta["dur"] == "0:30"

    def test_video_metadata_cv2_import_error(self, tmp_path):
        """When cv2 is not installed → returns {} gracefully."""
        vid_path = tmp_path / "clip.mp4"
        vid_path.write_bytes(b"\x00\x00\x00\x1cftypisom")

        with patch.dict("sys.modules", {"cv2": None}):
            meta = extract_metadata(str(vid_path))

        assert meta == {}

    def test_video_metadata_cv2_not_opened(self, tmp_path):
        """When VideoCapture cannot open file → returns {}."""
        vid_path = tmp_path / "broken.mp4"
        vid_path.write_bytes(b"not_a_video")

        mock_cap = MagicMock()
        mock_cap.isOpened.return_value = False

        with patch("cv2.VideoCapture", return_value=mock_cap):
            with patch("cv2.CAP_PROP_FRAME_WIDTH", "CAP_PROP_FRAME_WIDTH"):
                with patch("cv2.CAP_PROP_FRAME_HEIGHT", "CAP_PROP_FRAME_HEIGHT"):
                    with patch("cv2.CAP_PROP_FPS", "CAP_PROP_FPS"):
                        with patch("cv2.CAP_PROP_FRAME_COUNT", "CAP_PROP_FRAME_COUNT"):
                            meta = extract_metadata(str(vid_path))

        assert meta == {}


class TestExtractMetadataAudio:
    def test_audio_metadata_with_pydub(self, tmp_path):
        """Audio (.mp3) metadata extraction via pydub — duration, bitrate, artist."""
        import types

        audio_path = tmp_path / "song.mp3"
        audio_path.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 100)

        mock_info = {"duration": "235.5", "bit_rate": "320000", "TAG": {"artist": "Test Artist"}}

        fake_pydub_utils = types.SimpleNamespace(mediainfo=MagicMock(return_value=mock_info))
        fake_pydub = types.SimpleNamespace(utils=fake_pydub_utils)
        with patch.dict("sys.modules", {"pydub": fake_pydub, "pydub.utils": fake_pydub_utils}):
            meta = extract_metadata(str(audio_path))

        assert meta["dur"] == "3:55"
        assert meta["bit"] == "320 kbps"
        assert meta["auth"] == "Test Artist"

    def test_audio_pydub_import_error(self, tmp_path):
        """When pydub is not installed → returns {} gracefully."""
        audio_path = tmp_path / "song.mp3"
        audio_path.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 100)

        with patch.dict("sys.modules", {"pydub": None, "pydub.utils": None}):
            meta = extract_metadata(str(audio_path))

        assert meta == {}


class TestExtractMetadataPdf:
    def test_pdf_metadata_with_pypdf(self, tmp_path):
        """PDF metadata extraction via pypdf — page count, author."""
        pdf_path = tmp_path / "report.pdf"

        mock_reader = MagicMock()
        mock_reader.pages = [MagicMock()] * 15
        mock_reader.metadata = MagicMock(author="John Doe")

        with patch("pypdf.PdfReader", return_value=mock_reader):
            with patch("builtins.open", MagicMock()):
                meta = extract_metadata(str(pdf_path))

        assert meta["pg_cnt"] == "15"
        assert meta["auth"] == "John Doe"

    def test_pdf_pypdf_import_error(self, tmp_path):
        """When pypdf is not installed → returns {} gracefully."""
        pdf_path = tmp_path / "report.pdf"
        pdf_path.write_bytes(b"%PDF-1.4 test")

        with patch.dict("sys.modules", {"pypdf": None}):
            meta = extract_metadata(str(pdf_path))

        assert meta == {}


class TestExtractMetadataOffice:
    def test_docx_metadata_via_zipfile(self, tmp_path):
        """DOCX metadata extraction via zipfile — word count, page count, author."""
        docx_path = tmp_path / "document.docx"

        with zipfile.ZipFile(str(docx_path), "w") as zf:
            app_xml = "<Properties><Words>1234</Words><Pages>5</Pages></Properties>"
            core_xml = "<cp:coreProperties><dc:creator>Jane Smith</dc:creator></cp:coreProperties>"
            zf.writestr("docProps/app.xml", app_xml)
            zf.writestr("docProps/core.xml", core_xml)

        meta = extract_metadata(str(docx_path))
        assert meta["w_cnt"] == "1234"
        assert meta["pg_cnt"] == "5"
        assert meta["auth"] == "Jane Smith"

    def test_xlsx_metadata_via_zipfile(self, tmp_path):
        """XLSX metadata extraction — slides field not present, so pg_cnt uses Pages."""
        xlsx_path = tmp_path / "data.xlsx"

        with zipfile.ZipFile(str(xlsx_path), "w") as zf:
            app_xml = "<Properties><Words>500</Words></Properties>"
            zf.writestr("docProps/app.xml", app_xml)

        meta = extract_metadata(str(xlsx_path))
        assert meta["w_cnt"] == "500"

    def test_odt_metadata_via_zipfile(self, tmp_path):
        """ODT metadata extraction via zipfile — author, page count, word count."""
        odt_path = tmp_path / "notes.odt"

        with zipfile.ZipFile(str(odt_path), "w") as zf:
            meta_xml = (
                "<office:document-meta "
                'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
                'xmlns:meta="urn:oasis:names:tc:opendocument:xmlns:meta:1.0" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                "<office:meta>"
                "<dc:creator>Alice Writer</dc:creator>"
                '<meta:page-count="12"/>'
                '<meta:word-count="3000"/>'
                "</office:meta>"
                "</office:document-meta>"
            )
            zf.writestr("meta.xml", meta_xml)

        meta = extract_metadata(str(odt_path))
        assert meta["auth"] == "Alice Writer"
        assert meta["pg_cnt"] == "12"
        assert meta["w_cnt"] == "3000"

    def test_legacy_doc_metadata_with_olefile(self, tmp_path):
        """Legacy .doc metadata extraction via olefile — author, page count, word count."""
        doc_path = tmp_path / "legacy.doc"
        doc_path.write_bytes(b"\xd0\xcf\x11\xe0" + b"\x00" * 100)  # OLE header

        mock_ole = MagicMock()
        mock_ole.__enter__ = MagicMock(return_value=mock_ole)
        mock_ole.__exit__ = MagicMock(return_value=False)
        mock_ole.get_metadata.return_value = MagicMock(author="Legacy Author", num_pages=8, num_words=2500)

        with patch("olefile.isOleFile", return_value=True):
            with patch("olefile.OleFileIO", return_value=mock_ole):
                meta = extract_metadata(str(doc_path))

        assert meta["auth"] == "Legacy Author"
        assert meta["pg_cnt"] == "8"
        assert meta["w_cnt"] == "2500"

    def test_olefile_import_error(self, tmp_path):
        """When olefile is not installed → returns {} gracefully for .doc."""
        doc_path = tmp_path / "legacy.doc"
        doc_path.write_bytes(b"\xd0\xcf\x11\xe0" + b"\x00" * 100)

        with patch.dict("sys.modules", {"olefile": None}):
            meta = extract_metadata(str(doc_path))

        assert meta == {}


class TestExtractMetadataText:
    def test_txt_metadata_char_count(self, tmp_path):
        """Plain text (.txt) metadata — character count excluding whitespace."""
        txt_path = tmp_path / "notes.txt"
        txt_path.write_text("Hello World\nThis is a test.\r\n  spaces  ", encoding="utf-8")

        meta = extract_metadata(str(txt_path))
        # "HelloWorldThisisatest.spaces" = 28 chars
        assert meta["w_cnt"] == "28"

    def test_md_metadata_char_count(self, tmp_path):
        """Markdown (.md) metadata — character count excluding whitespace."""
        md_path = tmp_path / "readme.md"
        md_path.write_text("# Title\n\nSome content here.", encoding="utf-8")

        meta = extract_metadata(str(md_path))
        # "#TitleSomecontenthere." = 22 chars (space+newline stripped)
        assert meta["w_cnt"] == "22"

    def test_empty_txt_returns_empty_w_cnt(self, tmp_path):
        """Empty text file → w_cnt not present (char_count=0)."""
        txt_path = tmp_path / "empty.txt"
        txt_path.write_text("", encoding="utf-8")

        meta = extract_metadata(str(txt_path))
        assert "w_cnt" not in meta


class TestExtractMetadataEdgeCases:
    def test_unknown_extension_returns_empty_dict(self, tmp_path):
        """Unknown file extension → returns empty dict."""
        xyz_path = tmp_path / "data.xyz"
        xyz_path.write_bytes(b"some binary content")

        meta = extract_metadata(str(xyz_path))
        assert meta == {}

    def test_no_extension_returns_empty_dict(self, tmp_path):
        """File with no extension → returns empty dict."""
        no_ext_path = tmp_path / "Makefile"
        no_ext_path.write_text("all: build", encoding="utf-8")

        meta = extract_metadata(str(no_ext_path))
        assert meta == {}

    def test_case_insensitive_extension(self, tmp_path):
        """Extension matching should be case-insensitive (.JPG = .jpg)."""
        img_path = tmp_path / "photo.JPG"

        mock_img = MagicMock()
        mock_img.width = 640
        mock_img.height = 480
        mock_img.format = "JPEG"
        mock_img.mode = "RGB"
        mock_img.getexif.return_value = {}

        with patch(
            "PIL.Image.open", return_value=MagicMock(__enter__=MagicMock(return_value=mock_img), __exit__=MagicMock())
        ):
            meta = extract_metadata(str(img_path))

        assert meta["res"] == "640x480"
