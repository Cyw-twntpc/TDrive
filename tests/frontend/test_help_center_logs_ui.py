"""QtWebEngine frontend tests for the Help Center active session Logs tab."""

import json
from pathlib import Path

import pytest
from PySide6.QtCore import QEventLoop, QTimer, QUrl
from PySide6.QtWebEngineCore import QWebEnginePage
from PySide6.QtWidgets import QApplication


class _Eval:
    def __init__(self, page: QWebEnginePage):
        self.page = page

    def eval_json(self, expr: str, timeout_ms: int = 5000):
        out = {"val": None}
        ev = QEventLoop()

        def _cb(res):
            out["val"] = res
            ev.quit()

        self.page.runJavaScript(f"JSON.stringify({expr})", _cb)
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(ev.quit)
        timer.start(timeout_ms)
        ev.exec()
        if not out["val"]:
            raise AssertionError(f"Empty JS result for: {expr!r}")
        return json.loads(out["val"])


@pytest.fixture(scope="module")
def help_ui_env():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    page = QWebEnginePage()
    loaded = {"ok": False}
    ev = QEventLoop()

    def _on_load(ok):
        loaded["ok"] = ok
        ev.quit()

    page.loadFinished.connect(_on_load)
    html_path = str((Path(__file__).resolve().parents[2] / "web" / "index.html").resolve()).replace("\\", "/")
    page.setUrl(QUrl.fromLocalFile(html_path))
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(ev.quit)
    timer.start(10000)
    ev.exec()
    assert loaded["ok"] is True
    evaluator = _Eval(page)
    for _ in range(40):
        app.processEvents()
        if evaluator.eval_json("typeof HelpCenter !== 'undefined' && typeof ApiService !== 'undefined'"):
            break
    yield evaluator
    page.deleteLater()
    app.processEvents()


def test_help_center_logs_tab_filtering_search_and_copy(help_ui_env):
    res = help_ui_env.eval_json(
        """(() => {
            window.__helpLogsRes = null;
            window.__helpLogsDone = false;
            (async () => {
                const origGetLogs = typeof ApiService !== 'undefined' ? ApiService.getSessionLogs : null;
                const origCopy = typeof ApiService !== 'undefined' ? ApiService.copyToClipboard : null;
                const origToastWarn = typeof ToastManager !== 'undefined' ? ToastManager.warning : null;
                const copied = [];
                const warnings = [];
                const requestedLevels = [];
                const sampleEntries = [
                    { timestamp: '12-23 10:00:01', level: 'DEBUG', name: 'core', message: 'debug trace line', exception: '' },
                    { timestamp: '12-23 10:00:02', level: 'INFO', name: 'sync', message: 'sync started ok', exception: '' },
                    { timestamp: '12-23 10:00:03', level: 'ERROR', name: 'net', message: 'timeout error boom', exception: 'Traceback...' },
                ];
                try {
                    ApiService.getSessionLogs = async (level) => {
                        requestedLevels.push(level);
                        const entries = level === 'ALL'
                            ? sampleEntries
                            : sampleEntries.filter((e) => e.level === level);
                        return {
                            success: true,
                            file_name: 'tdrive_test.json.log',
                            level,
                            total_lines: 3,
                            matched_count: entries.length,
                            truncated: false,
                            level_counts: { ALL: 3, DEBUG: 1, INFO: 1, WARNING: 0, ERROR: 1 },
                            entries,
                        };
                    };
                    ApiService.copyToClipboard = async (text) => {
                        copied.push(text);
                        return true;
                    };
                    if (typeof ToastManager !== 'undefined') {
                        ToastManager.warning = (msg) => {
                            warnings.push(String(msg || ''));
                        };
                    }

                    HelpCenter.init();
                    HelpCenter.open('logs');
                    await new Promise((r) => setTimeout(r, 30));

                    const panelHiddenAfterOpen = document.getElementById('help-panel-logs').classList.contains('hidden');
                    const rowsAll = document.querySelectorAll('#help-logs-list .help-log-row').length;

                    // Search inside Logs tab must keep panel visible and narrow rendered rows.
                    const searchInput = document.getElementById('help-search-input');
                    searchInput.value = 'timeout';
                    HelpCenter.filterContent('timeout');
                    const panelHiddenAfterSearch = document.getElementById('help-panel-logs').classList.contains('hidden');
                    const rowsSearched = document.querySelectorAll('#help-logs-list .help-log-row').length;
                    await HelpCenter.handleCopyLogs();

                    // Switch to ERROR level pill.
                    HelpCenter.filterContent('');
                    HelpCenter.setLogLevel('ERROR');
                    await new Promise((r) => setTimeout(r, 30));
                    const rowsError = document.querySelectorAll('#help-logs-list .help-log-row').length;

                    // Copy when zero entries match warns without invoking clipboard.
                    const copyCountBeforeEmpty = copied.length;
                    HelpCenter.filterContent('no-such-log-entry-xyz');
                    await HelpCenter.handleCopyLogs();

                    window.__helpLogsRes = {
                        requestedLevels,
                        panelHiddenAfterOpen,
                        rowsAll,
                        panelHiddenAfterSearch,
                        rowsSearched,
                        copiedText: copied[0] || '',
                        rowsError,
                        copyCountUnchangedOnEmpty: copied.length === copyCountBeforeEmpty,
                        emptyWarningsCount: warnings.length,
                    };
                } catch (err) {
                    window.__helpLogsRes = { error: String(err && err.stack || err) };
                } finally {
                    if (typeof ApiService !== 'undefined') {
                        ApiService.getSessionLogs = origGetLogs;
                        ApiService.copyToClipboard = origCopy;
                    }
                    if (typeof ToastManager !== 'undefined' && origToastWarn) {
                        ToastManager.warning = origToastWarn;
                    }
                    if (typeof HelpCenter !== 'undefined') HelpCenter.close();
                    window.__helpLogsDone = true;
                }
            })();
            return true;
        })()"""
    )
    assert res is True
    done = False
    for _ in range(80):
        done = help_ui_env.eval_json("window.__helpLogsDone")
        if done:
            break
        QApplication.processEvents()
        ev = QEventLoop()
        QTimer.singleShot(25, ev.quit)
        ev.exec()
    assert done is True
    out = help_ui_env.eval_json("window.__helpLogsRes")
    assert out is not None and "error" not in out, f"Unexpected JS result: {out!r}"
    assert out["panelHiddenAfterOpen"] is False
    assert out["rowsAll"] == 3
    assert out["panelHiddenAfterSearch"] is False
    assert out["rowsSearched"] == 1
    assert "timeout error boom" in out["copiedText"]
    assert "Traceback..." in out["copiedText"]
    assert out["rowsError"] == 1
    assert out["copyCountUnchangedOnEmpty"] is True
    assert out["emptyWarningsCount"] == 1
    assert "ALL" in out["requestedLevels"] and "ERROR" in out["requestedLevels"]
