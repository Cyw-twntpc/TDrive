"""JSON state persistence store for WebBrowserWorkspace tabs and bookmarks."""

import json
import logging
from pathlib import Path
from typing import Any, Dict, List

logger = logging.getLogger(__name__)


class BrowserStateStore:
    """Persist and restore browser bookmarks, open tab URLs/titles, and active index safely."""

    def __init__(self, state_path: Path):
        self.state_path = Path(state_path)

    def load(self) -> Dict[str, Any]:
        """Load persisted browser state, falling back cleanly on missing or corrupt JSON."""
        result: Dict[str, Any] = {"bookmarks": [], "tabs": [], "active_index": 0}
        if not self.state_path.is_file():
            return result
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if isinstance(data.get("bookmarks"), list):
                    result["bookmarks"] = [b for b in data["bookmarks"] if isinstance(b, dict)]
                result["tabs"] = [t for t in (data.get("tabs") or []) if isinstance(t, dict)]
                result["active_index"] = int(data.get("active_index") or 0)
        except Exception as exc:
            logger.debug("Ignoring corrupt browser_state.json (%s): %s", self.state_path, exc)
        return result

    def save(self, bookmarks: List[Dict[str, str]], tabs: List[Dict[str, Any]], active_index: int) -> bool:
        """Persist browser bookmarks and open tabs cleanly to disk."""
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "bookmarks": list(bookmarks or []),
                "active_index": max(0, int(active_index or 0)),
                "tabs": [{"url": t.get("url") or "", "title": t.get("title") or "New Tab"} for t in (tabs or [])],
            }
            self.state_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            return True
        except Exception as exc:
            logger.debug("Saving browser_state.json skipped (%s): %s", self.state_path, exc)
            return False
