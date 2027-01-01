"""Format curation helpers and custom elided popup dropdown for DownloadPanelWidget."""

from typing import Any, Dict, List, Optional

from PySide6.QtCore import QPoint, QSize, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFrame,
    QListWidget,
    QListWidgetItem,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from core_app.presentation.native_ui.workspace.icons import render_svg_pixmap


def _friendly_vcodec(vcodec: str) -> str:
    vc = str(vcodec or "").strip().lower()
    if not vc or vc == "none":
        return ""
    if "av01" in vc or vc.startswith("av1"):
        return "AV1"
    if "vp09" in vc or "vp9" in vc:
        return "VP9"
    if "vp8" in vc:
        return "VP8"
    if "avc" in vc or "h264" in vc:
        return "H.264"
    if "hev" in vc or "hvc" in vc or "h265" in vc:
        return "HEVC"
    return vc.split(".")[0].upper()


def _friendly_acodec(acodec: str) -> str:
    ac = str(acodec or "").strip().lower()
    if not ac or ac == "none":
        return ""
    if "mp4a" in ac or "aac" in ac:
        return "AAC"
    if "opus" in ac:
        return "Opus"
    if "vorbis" in ac:
        return "Vorbis"
    if "mp3" in ac or "mp4a.40.34" in ac:
        return "MP3"
    if "flac" in ac:
        return "FLAC"
    if "ec-3" in ac or "ec3" in ac or "eac3" in ac:
        return "EAC3"
    if "ac-3" in ac or "ac3" in ac:
        return "AC3"
    return ac.split(".")[0].upper()


def format_file_size(size: int, estimated: bool = True) -> str:
    """Format byte count as exact ('142.5 MB') or estimated ('~142.5 MB'), empty when <= 0."""
    val = int(size or 0)
    if val <= 0:
        return ""
    prefix = "~" if estimated else ""
    if val >= 1024 ** 3:
        return f"{prefix}{val / (1024 ** 3):.2f} GB"
    if val >= 1024 ** 2:
        return f"{prefix}{val / (1024 ** 2):.1f} MB"
    if val >= 1024:
        return f"{prefix}{val / 1024:.0f} KB"
    return f"{prefix}{val} B"


def _format_size_short(size: int) -> str:
    return format_file_size(size, estimated=True)


def _resolution_badge(height: int) -> str:
    h = int(height or 0)
    if h >= 2160:
        return f"{h}p 4K"
    if h >= 1440:
        return f"{h}p 2K"
    if h > 0:
        return f"{h}p"
    return ""


def _is_mp4_vcodec(vcodec: str) -> bool:
    vc = str(vcodec or "").strip().lower()
    return any(tok in vc for tok in ("avc1", "avc3", "h264", "hev1", "hvc1", "h265", "mp4v"))


def _build_audio_options(
    audio_only: List[Dict[str, Any]],
    best_m4a: Optional[Dict[str, Any]],
    best_audio: Optional[Dict[str, Any]],
    lbls: Dict[str, str],
) -> List[Dict[str, Any]]:
    """Build curated audio-only track options sorted by bitrate descending."""
    best_a_size = int(best_m4a["filesize"]) if best_m4a else 0
    best_label = lbls.get("best_audio") or "Best Audio Only"
    best_sz = _format_size_short(best_a_size)
    if best_sz:
        best_label = f"{best_label} · {best_sz}"
    options: List[Dict[str, Any]] = [{
        "label": best_label,
        "format_id": "bestaudio[ext=m4a]/bestaudio/best",
        "vcodec": "none",
        "acodec": best_m4a["acodec"] if best_m4a else (best_audio["acodec"] if best_audio else "mp4a"),
        "track_mode": "audio",
        "estimated_bytes": best_a_size,
        "is_size_estimated": bool(best_m4a and best_m4a.get("is_size_estimated")),
    }]
    seen_audio = set()
    for f in audio_only:
        ac_label = _friendly_acodec(f["acodec"])
        bitrate = round(f["abr"] or f["tbr"])
        lang = str(f.get("language") or "").strip()
        has_ad = bool(f.get("has_audio_desc"))
        dedup_key = (f["ext"], ac_label, bitrate, lang.lower(), has_ad)
        if dedup_key in seen_audio:
            continue
        seen_audio.add(dedup_key)
        ext_up = f["ext"].upper() or "AUDIO"
        head = f"{ext_up} ({ac_label})" if ac_label and ac_label != ext_up else ext_up
        parts = [head]
        if lang:
            parts.append(f"{lang} (AD)" if has_ad else lang)
        elif has_ad:
            parts.append("AD")
        if bitrate > 0:
            parts.append(f"{bitrate} kbps")
        sz = _format_size_short(f["filesize"])
        if sz:
            parts.append(sz)
        options.append({
            "label": " · ".join(parts),
            "format_id": f["format_id"],
            "vcodec": "none",
            "acodec": f["acodec"],
            "track_mode": "audio",
            "estimated_bytes": f["filesize"],
            "language": lang,
            "has_audio_desc": has_ad,
        })
        if len(options) >= 24:
            break
    return options


def build_format_options(
    formats: List[Dict[str, Any]],
    track_mode: str = "av",
    labels: Optional[Dict[str, str]] = None,
    duration: float = 0.0,
) -> List[Dict[str, Any]]:
    """Curate, deduplicate, and label parsed yt-dlp formats for av, audio-only, or video-only modes."""
    mode = str(track_mode or "av").strip().lower()
    if mode not in ("av", "audio", "video"):
        mode = "av"
    lbls = labels or {}
    dur_sec = max(0.0, float(duration or 0.0))

    parsed: List[Dict[str, Any]] = []
    for fmt in formats or []:
        if not isinstance(fmt, dict):
            continue
        fid = str(fmt.get("format_id") or "").strip()
        ext = str(fmt.get("ext") or "").strip()
        proto = str(fmt.get("protocol") or "").strip().lower()
        height = int(fmt.get("height") or 0)
        fps = float(fmt.get("fps") or 0.0)
        abr = float(fmt.get("abr") or 0.0)
        tbr = float(fmt.get("tbr") or 0.0)
        fsize = int(fmt.get("filesize") or fmt.get("filesize_approx") or 0)
        is_est = not bool(fmt.get("filesize"))
        if fsize <= 0 and dur_sec > 0 and (tbr or abr) > 0:
            fsize = int(((tbr or abr) * 1000.0 / 8.0) * dur_sec)
            is_est = True

        raw_vc = fmt.get("vcodec")
        raw_ac = fmt.get("acodec")
        vc_str = str(raw_vc or "").strip()
        ac_str = str(raw_ac or "").strip()

        if not fid or ext.lower() == "mhtml" or proto == "mhtml":
            continue
        if fid.lower().endswith("-sr"):
            continue
        if vc_str.lower() == "none" and ac_str.lower() == "none":
            continue

        if raw_vc is not None:
            has_video = vc_str.lower() != "none"
        else:
            has_video = height > 0 or ext.lower() in ("mp4", "mkv", "webm", "mov", "flv", "ts") or "+" in fid

        if raw_ac is not None:
            has_audio = ac_str.lower() != "none"
        else:
            has_audio = "+" in fid or (
                not has_video and ext.lower() in ("m4a", "mp3", "opus", "ogg", "flac", "wav", "aac", "weba", "webm")
            )

        if not has_video and not has_audio:
            continue

        vc_eff = (
            vc_str
            if (has_video and vc_str and vc_str.lower() != "none")
            else ("avc1" if has_video and ext.lower() == "mp4" else ("auto" if has_video else "none"))
        )
        ac_eff = (
            ac_str
            if (has_audio and ac_str and ac_str.lower() != "none")
            else (
                "mp4a"
                if has_audio and ext.lower() in ("mp4", "m4a")
                else ("opus" if has_audio and ext.lower() == "webm" else ("auto" if has_audio else "none"))
            )
        )

        fmt_note = str(fmt.get("format_note") or "").strip()
        language = str(fmt.get("language") or "").strip()
        has_audio_desc = bool(fmt.get("has_audio_desc")) or ("audiodesc" in fid.lower()) or ("audio description" in fmt_note.lower())

        parsed.append({
            "format_id": fid,
            "ext": ext.lower(),
            "height": height,
            "fps": fps,
            "vcodec": vc_eff,
            "acodec": ac_eff,
            "abr": abr,
            "tbr": tbr,
            "filesize": fsize,
            "is_size_estimated": is_est,
            "has_video": has_video,
            "has_audio": has_audio,
            "format_note": fmt_note,
            "language": language,
            "has_audio_desc": has_audio_desc,
        })

    audio_only = [f for f in parsed if (not f["has_video"]) and f["has_audio"]]
    audio_only.sort(key=lambda f: (f["abr"] or f["tbr"], f["filesize"]), reverse=True)
    best_audio = audio_only[0] if audio_only else None
    best_m4a = next((f for f in audio_only if f["ext"] == "m4a" or "mp4a" in f["acodec"].lower()), best_audio)

    video_all = [f for f in parsed if f["has_video"]]
    video_all.sort(
        key=lambda f: (
            f["height"],
            1 if f["fps"] >= 50 else 0,
            round(f["fps"]),
            1 if f["has_audio"] else 0,
            1 if _is_mp4_vcodec(f["vcodec"]) else 0,
            f["filesize"],
            f["tbr"],
        ),
        reverse=True,
    )

    options: List[Dict[str, Any]] = []

    if mode == "audio" or (mode == "av" and not video_all and audio_only):
        return _build_audio_options(audio_only, best_m4a, best_audio, lbls)

    if mode == "video":
        video_only = [f for f in video_all if not f["has_audio"]]
        v_candidates = video_only or video_all
        top_v = v_candidates[0] if v_candidates else None
        top_v_size = int(top_v["filesize"]) if top_v else 0
        top_v_label = lbls.get("best_video") or "Best Video Only (Muted)"
        top_v_sz = _format_size_short(top_v_size)
        if top_v_sz:
            top_v_label = f"{top_v_label} · {top_v_sz}"
        options.append({
            "label": top_v_label,
            "format_id": "bestvideo/best",
            "vcodec": top_v["vcodec"] if top_v else "avc1",
            "acodec": "none",
            "track_mode": "video",
            "estimated_bytes": top_v_size,
            "is_size_estimated": bool(top_v and top_v.get("is_size_estimated")),
        })
        seen_video = set()
        for f in v_candidates:
            fps_bucket = 60 if f["fps"] >= 50 else (30 if f["fps"] > 0 else 0)
            vc_label = _friendly_vcodec(f["vcodec"]) or f["ext"].upper()
            dedup_key = (f["height"], fps_bucket, vc_label)
            if dedup_key in seen_video:
                continue
            seen_video.add(dedup_key)
            res = _resolution_badge(f["height"]) or (f["ext"].upper() or f["format_id"])
            if f["fps"] >= 50:
                res = f"{res} {int(round(f['fps']))}fps"
            parts = [res]
            if vc_label:
                parts.append(vc_label)
            sz = _format_size_short(f["filesize"])
            if sz:
                parts.append(sz)
            options.append({
                "label": " · ".join(parts),
                "format_id": f["format_id"],
                "vcodec": f["vcodec"],
                "acodec": "none",
                "track_mode": "video",
                "estimated_bytes": f["filesize"],
            })
            if len(options) >= 24:
                break
        return options

    top_av = video_all[0] if video_all else None
    top_av_est = 0
    if top_av:
        top_av_est = int(top_av["filesize"]) + (
            0 if top_av["has_audio"] else int((best_m4a or best_audio or {}).get("filesize", 0))
        )
    top_av_label = lbls.get("best_av") or "Best Video + Audio"
    top_av_sz = _format_size_short(top_av_est)
    if top_av_sz:
        top_av_label = f"{top_av_label} · {top_av_sz}"
    options.append({
        "label": top_av_label,
        "format_id": "bestvideo+bestaudio/best",
        "vcodec": top_av["vcodec"] if top_av else "avc1",
        "acodec": (best_m4a["acodec"] if best_m4a else (best_audio["acodec"] if best_audio else "mp4a")),
        "track_mode": "av",
        "estimated_bytes": top_av_est,
        "is_size_estimated": True,
    })
    seen_av = set()
    for f in video_all:
        fps_bucket = 60 if f["fps"] >= 50 else (30 if f["fps"] > 0 else 0)
        vc_label = _friendly_vcodec(f["vcodec"]) or f["ext"].upper()
        dedup_key = (f["height"], fps_bucket, vc_label)
        if dedup_key in seen_av:
            continue
        seen_av.add(dedup_key)

        fid = f["format_id"]
        if f["has_audio"] or "+" in fid:
            paired_fid = fid
            paired_ac = f["acodec"]
            est_bytes = f["filesize"]
        elif not audio_only:
            paired_fid = f"{fid}+bestaudio/{fid}"
            paired_ac = "auto"
            est_bytes = f["filesize"]
        elif _is_mp4_vcodec(f["vcodec"]):
            paired_fid = f"{fid}+bestaudio[ext=m4a]/{fid}+bestaudio/{fid}"
            paired_ac = best_m4a["acodec"] if best_m4a else "mp4a"
            a_size = int(best_m4a["filesize"]) if best_m4a else 0
            est_bytes = (f["filesize"] + a_size) if f["filesize"] > 0 else 0
        else:
            paired_fid = f"{fid}+bestaudio/{fid}"
            paired_ac = best_audio["acodec"] if best_audio else "opus"
            a_size = int(best_audio["filesize"]) if best_audio else 0
            est_bytes = (f["filesize"] + a_size) if f["filesize"] > 0 else 0

        res = _resolution_badge(f["height"]) or (f["format_id"])
        if f["fps"] >= 50:
            res = f"{res} {int(round(f['fps']))}fps"
        parts = [res]
        if vc_label:
            parts.append(vc_label)
        sz = _format_size_short(est_bytes)
        if sz:
            parts.append(sz)
        options.append({
            "label": " · ".join(parts),
            "format_id": paired_fid,
            "vcodec": f["vcodec"],
            "acodec": paired_ac,
            "track_mode": "av",
            "estimated_bytes": est_bytes,
        })
        if len(options) >= 24:
            break
    return options


class _PanelComboBox(QComboBox):
    """Elided dropdown bypassing QComboBoxPrivateContainer to eliminate auto-scroll and bottom blank gaps."""

    _ROW_HEIGHT = 32
    _ROW_SPACING = 2

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._chevron_color = "#64748B"
        self.setFixedHeight(34)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(8)
        self.setMaxVisibleItems(8)

        self._popup_frame = QFrame(
            self,
            Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint | Qt.WindowType.NoDropShadowWindowHint,
        )
        self._popup_frame.setObjectName("dpComboPopup")
        p_layout = QVBoxLayout(self._popup_frame)
        p_layout.setContentsMargins(4, 4, 4, 4)
        p_layout.setSpacing(0)

        self._popup_list = QListWidget(self._popup_frame)
        self._popup_list.setObjectName("dpComboList")
        self._popup_list.setFrameShape(QFrame.Shape.NoFrame)
        self._popup_list.setAutoScroll(False)
        self._popup_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._popup_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._popup_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self._popup_list.setSpacing(self._ROW_SPACING)
        self._popup_list.itemClicked.connect(self._on_popup_item_clicked)
        p_layout.addWidget(self._popup_list)
        self._popup_frame.hide()

    def popup_window(self) -> QFrame:
        """Return the standalone custom popup container replacing QComboBoxPrivateContainer."""
        return self._popup_frame

    def set_chevron_color(self, color_hex: str) -> None:
        self._chevron_color = str(color_hex or "#64748B")
        self.update()

    def apply_popup_theme(
        self,
        popup_bg: str,
        border_strong: str,
        fg: str,
        hover_bg: str,
        sel_bg: str,
        accent: str,
    ) -> None:
        self._popup_frame.setStyleSheet(
            f"""
            QFrame#dpComboPopup {{
                background-color: {popup_bg};
                border: 1px solid {border_strong};
                border-radius: 8px;
            }}
            QListWidget#dpComboList {{
                background-color: transparent;
                color: {fg};
                border: none;
                outline: none;
                font-family: 'Segoe UI Variable', 'Inter', 'Noto Sans TC', 'Microsoft JhengHei UI', sans-serif;
                font-size: 12px;
            }}
            QListWidget#dpComboList::item {{
                padding: 0 10px;
                border-radius: 6px;
                color: {fg};
            }}
            QListWidget#dpComboList::item:hover {{
                background-color: {hover_bg};
            }}
            QListWidget#dpComboList::item:selected {{
                background-color: {sel_bg};
                color: {accent};
            }}
            """
        )

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        chevron = render_svg_pixmap("chevron_down", self._chevron_color, 11)
        x = max(4, self.width() - 20)
        y = max(0, (self.height() - 11) // 2)
        painter.drawPixmap(QPoint(x, y), chevron)
        painter.end()

    def _on_popup_item_clicked(self, item: QListWidgetItem) -> None:
        row = self._popup_list.row(item)
        if 0 <= row < self.count():
            self.setCurrentIndex(row)
        self.hidePopup()

    def showPopup(self) -> None:
        if self.count() <= 0:
            return
        self._popup_list.clear()
        for idx in range(self.count()):
            item = QListWidgetItem(self.itemText(idx))
            item.setSizeHint(QSize(0, self._ROW_HEIGHT))
            self._popup_list.addItem(item)

        cur_idx = self.currentIndex()
        if 0 <= cur_idx < self._popup_list.count():
            self._popup_list.setCurrentRow(cur_idx)

        need_scroll = self.count() > self.maxVisibleItems()
        self._popup_list.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded if need_scroll else Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

        visible_rows = max(1, min(self.count(), self.maxVisibleItems()))
        list_h = visible_rows * self._ROW_HEIGHT + max(0, visible_rows - 1) * self._ROW_SPACING
        target_w = max(120, self.width())
        target_h = list_h + 10

        top_left = self.mapToGlobal(QPoint(0, 0))
        x = top_left.x()
        y = top_left.y() + self.height() + 4
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            if y + target_h > avail.bottom() and top_left.y() - target_h - 4 >= avail.top():
                y = top_left.y() - target_h - 4
            x = max(avail.left(), min(x, avail.right() - target_w + 1))

        self._popup_frame.setFixedSize(target_w, target_h)
        self._popup_frame.move(x, y)
        self._popup_frame.show()
        self._popup_frame.raise_()
        if need_scroll and 0 <= cur_idx < self._popup_list.count() and cur_idx >= self.maxVisibleItems():
            self._popup_list.scrollToItem(
                self._popup_list.item(cur_idx), QAbstractItemView.ScrollHint.EnsureVisible
            )

    def hidePopup(self) -> None:
        if self._popup_frame.isVisible():
            self._popup_frame.hide()
        super().hidePopup()
