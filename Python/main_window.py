"""
Main window (MarkdownEditor) for Simple Markdown Editor.
"""

import codecs
import html as _html_mod
import os
import re
import sys
import json
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

import markdown
from markdown.extensions.toc import TocExtension, slugify_unicode

# ── PlantUML command detection ───────────────────────────────────────────────

def _vendor_dir() -> Path:
    """Shared vendor directory — works both in dev and PyInstaller (sys._MEIPASS) builds."""
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "vendor"  # type: ignore[attr-defined]
    return Path(__file__).parent.parent / "vendor"


def _puml_jar_path() -> Path:
    """Return path to bundled plantuml.jar (works in dev and PyInstaller builds)."""
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "plantuml.jar"  # type: ignore[attr-defined]
    return _vendor_dir() / "plantuml.jar"


def _load_versions() -> dict:
    """Load vendor library versions from vendor/VERSIONS.json."""
    try:
        versions_path = _vendor_dir() / "VERSIONS.json"
        import json as _json
        with open(versions_path, encoding="utf-8") as f:
            return _json.load(f)
    except Exception:
        return {}


# ── Encoding / newline handling ──────────────────────────────────────────────

ENCODINGS = [
    ("utf-8",     "UTF-8"),
    ("utf-8-sig", "UTF-8 (BOM付き)"),
    ("shift_jis", "Shift_JIS"),
    ("euc_jp",    "EUC-JP"),
]
_ENCODING_LABELS = dict(ENCODINGS)


def _detect_encoding(raw: bytes, last_used: str = "utf-8"):
    """Guess the encoding of *raw* bytes: BOM → UTF-8 → last-used encoding.

    Returns the encoding name, or None if none of those decode cleanly
    (caller should then ask the user to pick one explicitly).
    """
    if raw.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    for enc in dict.fromkeys(["utf-8", last_used]):
        try:
            raw.decode(enc)
            return enc
        except (UnicodeDecodeError, LookupError):
            continue
    return None


def _detect_newline(text: str) -> str:
    return "CRLF" if "\r\n" in text else "LF"


def _read_text_file(path: str, encoding: str):
    """Read *path* with *encoding*, normalizing line endings to '\\n'.

    Returns (text, newline) where newline is 'LF' or 'CRLF'.
    """
    with open(path, "rb") as f:
        raw = f.read()
    text = raw.decode(encoding, errors="replace")
    newline = _detect_newline(text)
    return text.replace("\r\n", "\n").replace("\r", "\n"), newline


# ── External change detection ────────────────────────────────────────────────

# "notify" = show a banner and let the user reload;
# "auto"   = reload silently when the buffer has no unsaved edits.
_EXTERNAL_CHANGE_ACTION = "notify"


def _apply_external_settings(action: str):
    global _EXTERNAL_CHANGE_ACTION
    _EXTERNAL_CHANGE_ACTION = action if action in ("notify", "auto") else "notify"


def _file_stamp(path: str):
    """Return (mtime_ns, size) for *path*, or None if it cannot be stat'ed.

    Used to tell "someone else changed the file" from "we just wrote it
    ourselves", which is more reliable than a flag because QFileSystemWatcher
    delivers its signal asynchronously, after the save call has returned.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


_REMOTE_ROOT_CACHE: dict[str, bool] = {}


# Where macOS mounts network file systems: Finder's "Connect to Server" under
# /Volumes, the automounter under /net and /Network. Paths elsewhere are taken
# as local without a system call.
_MAC_MOUNT_PARENTS = ("/Volumes/", "/net/", "/Network/", "/private/var/automount/")
_MNT_LOCAL = 0x00001000   # <sys/mount.h>: file system is stored locally
_MAC_STATFS = None        # (function, struct type), or False if unavailable


def _mac_statfs():
    """libc statfs() for macOS through ctypes, built on first use."""
    global _MAC_STATFS
    if _MAC_STATFS is not None:
        return _MAC_STATFS
    try:
        import ctypes
        import ctypes.util
        import platform

        class StatFS(ctypes.Structure):   # struct statfs, 64-bit inode layout
            _fields_ = [
                ("f_bsize", ctypes.c_uint32), ("f_iosize", ctypes.c_int32),
                ("f_blocks", ctypes.c_uint64), ("f_bfree", ctypes.c_uint64),
                ("f_bavail", ctypes.c_uint64), ("f_files", ctypes.c_uint64),
                ("f_ffree", ctypes.c_uint64), ("f_fsid", ctypes.c_int32 * 2),
                ("f_owner", ctypes.c_uint32), ("f_type", ctypes.c_uint32),
                ("f_flags", ctypes.c_uint32), ("f_fssubtype", ctypes.c_uint32),
                ("f_fstypename", ctypes.c_char * 16),
                ("f_mntonname", ctypes.c_char * 1024),
                ("f_mntfromname", ctypes.c_char * 1024),
                ("f_flags_ext", ctypes.c_uint32), ("f_reserved", ctypes.c_uint32 * 7),
            ]

        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        # On Intel the 64-bit-inode variant has its own symbol; on Apple
        # silicon plain statfs already uses that layout.
        fn = getattr(libc, "statfs$INODE64", None) \
            if platform.machine() == "x86_64" else None
        _MAC_STATFS = (fn or libc.statfs, StatFS)
    except Exception:
        _MAC_STATFS = False
    return _MAC_STATFS


def _is_remote_path_mac(p: str) -> bool:
    parent = next((m for m in _MAC_MOUNT_PARENTS if p.startswith(m)), None)
    if parent is None:
        return False
    # The mount point is the first component below the parent folder.
    key = parent + p[len(parent):].split("/", 1)[0]
    if key in _REMOTE_ROOT_CACHE:
        return _REMOTE_ROOT_CACHE[key]
    api = _mac_statfs()
    if not api:
        return False
    import ctypes
    fn, StatFS = api
    st = StatFS()
    if fn(os.fsencode(key), ctypes.byref(st)) != 0:
        return False   # not mounted (yet): ask again next time
    remote = not (st.f_flags & _MNT_LOCAL)
    _REMOTE_ROOT_CACHE[key] = remote
    return remote


def _is_remote_path(path: str) -> bool:
    """True if *path* lives on a network share.

    Windows: UNC path or mapped network drive. macOS: a volume mounted under
    /Volumes, /net or /Network whose file system is not local (SMB, NFS,
    WebDAV, AFP). Always False on other platforms.

    QFileSystemWatcher relies on OS change notifications that are not delivered
    reliably over SMB, and registering watches there costs network round trips,
    so remote paths are polled (see EditorTab.checkExternalChange) instead of
    watched.
    """
    if sys.platform == "darwin":
        try:
            return _is_remote_path_mac(os.path.abspath(path))
        except (OSError, ValueError):
            return False
    if os.name != "nt":
        return False
    try:
        p = os.path.abspath(path)
    except OSError:
        return False
    if p.startswith("\\\\"):
        return True
    drive = os.path.splitdrive(p)[0]
    if len(drive) != 2 or not drive.endswith(":"):
        return False
    key = drive.upper()
    if key in _REMOTE_ROOT_CACHE:
        return _REMOTE_ROOT_CACHE[key]
    try:
        import ctypes
        DRIVE_REMOTE = 4
        remote = ctypes.windll.kernel32.GetDriveTypeW(key + "\\") == DRIVE_REMOTE
    except Exception:
        remote = False
    _REMOTE_ROOT_CACHE[key] = remote
    return remote


_JVM_MEM          = "1g"
_PUML_SIZE        = 32768
_PUML_RENDER_MODE = "auto"   # "auto" | "manual"
_PNG_DEFAULT_SCALE = 2       # 1 | 2 | 4 | 8

# Seconds to wait for one PlantUML run: JVM start-up plus the first diagram,
# then extra time for each further diagram rendered in the same batch.
# Rendering runs off the GUI thread (see _PumlRenderer), so a long wait no
# longer freezes the window.
_PUML_STARTUP_TIMEOUT     = 20
_PUML_PER_DIAGRAM_TIMEOUT = 10

# Separator PlantUML writes after each diagram with -pipedelimitor, so that a
# single JVM run can render every diagram of a document.
_PUML_DELIM = "@@SME-PLANTUML-END@@"
_PUML_ARGS  = ["-tsvg", "-pipe", "-charset", "UTF-8"]


def _jvm_opts() -> list[str]:
    return [f"-Xmx{_JVM_MEM}", f"-DPLANTUML_LIMIT_SIZE={_PUML_SIZE}"]


def _apply_puml_settings(mem: str, size: int, render_mode: str = "auto", png_scale: int = 2):
    global _JVM_MEM, _PUML_SIZE, _PUML_RENDER_MODE, _PNG_DEFAULT_SCALE
    global _PUML_CANDIDATES
    _JVM_MEM = mem
    _PUML_SIZE = size
    _PUML_RENDER_MODE = render_mode
    _PNG_DEFAULT_SCALE = png_scale
    _PUML_CANDIDATES = _make_puml_candidates()
    _puml_reset_detection()


def _make_puml_candidates() -> list[list[str]]:
    jar = str(_puml_jar_path())
    def j(java: str, jar_path: str) -> list[str]:
        return [java] + _jvm_opts() + ["-jar", jar_path]
    candidates = [["plantuml"], ["plantuml.sh"]]
    # JAVA_HOME is an explicit choice, so it goes before whatever "java" is on
    # PATH (on macOS /usr/bin/java is a stub that exists even without a JDK).
    java_home = os.environ.get("JAVA_HOME")
    if java_home:
        java_exe = "java.exe" if os.name == "nt" else "java"
        candidates.append(j(str(Path(java_home) / "bin" / java_exe), jar))
    candidates += [
        j("java", jar),
        j("/opt/homebrew/opt/openjdk/bin/java", jar),
        j("/usr/local/opt/openjdk/bin/java",    jar),
        j("java", "/usr/local/opt/plantuml/libexec/plantuml.jar"),
        j("java", "/opt/homebrew/opt/plantuml/libexec/plantuml.jar"),
        j("java", "/usr/share/plantuml/plantuml.jar"),
        j("java", "/usr/share/java/plantuml.jar"),
        j("java", "/usr/local/share/plantuml/plantuml.jar"),
    ]
    return candidates


_PUML_CANDIDATES: list[list[str]] = _make_puml_candidates()
# Detection state. Only the GUI thread changes these (see _PumlRenderer._onDone);
# the worker thread receives copies.
_PUML_CMD = None        # type: list[str] | None   — working command, once found
_PUML_FAIL_HTML = None  # type: str | None         — error shown until re-detection
_PUML_GEN = 0           # bumped on reset, so results of an older run are not trusted
_PUML_CACHE = {}      # {normalized_src: svg_or_error_html}
_PUML_CACHE_MAX = 50


def _puml_reset_detection():
    """Forget the detected command and any failure, so the next render detects again."""
    global _PUML_CMD, _PUML_FAIL_HTML, _PUML_GEN
    _PUML_CMD = None
    _PUML_FAIL_HTML = None
    _PUML_GEN += 1


def _normalize_puml(code: str) -> str:
    src = code.strip()
    if not src.startswith("@start"):
        src = f"@startuml\n{src}\n@enduml"
    return src


def _puml_cache_put(src: str, value: str):
    if src not in _PUML_CACHE and len(_PUML_CACHE) >= _PUML_CACHE_MAX:
        _PUML_CACHE.pop(next(iter(_PUML_CACHE)))
    _PUML_CACHE[src] = value


class _PumlFailure(Exception):
    """A PlantUML command could not produce SVG; str() is the reason shown to the user."""


def _puml_candidate_problem(cmd: list[str]):
    """Why *cmd* cannot run here (str), or None if its files exist."""
    if shutil.which(cmd[0]) is None:
        return f"実行ファイルが見つかりません: {cmd[0]}"
    if "-jar" in cmd:
        jar = cmd[cmd.index("-jar") + 1]
        if not Path(jar).is_file():
            return f"jar が見つかりません: {jar}"
    return None


def _puml_exec(cmd: list[str], srcs: list[str], delimited: bool) -> str:
    """Run *cmd* once on *srcs* and return its stdout (contains at least one <svg>)."""
    args = cmd + _PUML_ARGS + (["-pipedelimitor", _PUML_DELIM] if delimited else [])
    timeout = _PUML_STARTUP_TIMEOUT + _PUML_PER_DIAGRAM_TIMEOUT * (len(srcs) - 1)
    try:
        r = subprocess.run(
            args, input=("\n".join(srcs) + "\n").encode("utf-8"),
            capture_output=True, timeout=timeout,
            # The windowed (no-console) Windows build would otherwise flash a
            # console window for every java.exe / plantuml.bat it starts.
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired:
        raise _PumlFailure(f"{timeout} 秒以内に応答がありませんでした（タイムアウト）")
    except OSError as e:
        raise _PumlFailure(f"起動できませんでした: {e}")
    out = r.stdout.decode("utf-8", errors="replace")
    # A diagram with a syntax error still yields an SVG (an error image) with
    # a non-zero exit code, so success is judged by the output, not the code.
    if "<svg" not in out:
        err = r.stderr.decode("utf-8", errors="replace").strip()[:500]
        raise _PumlFailure(
            f"終了コード {r.returncode} で SVG が出力されませんでした"
            + (f"\n{err}" if err else "")
        )
    return out


def _puml_clean_svg(svg: str) -> str:
    svg = re.sub(r'<\?xml[^>]*\?>', '', svg)
    svg = re.sub(r'<!DOCTYPE[^>]*>', '', svg)
    return svg.strip()


def _puml_render_with(cmd: list[str], srcs: list[str]) -> dict:
    """Render every source in one JVM run; {src: svg}. Raises _PumlFailure."""
    parts = _puml_exec(cmd, srcs, delimited=True).split(_PUML_DELIM)
    if len(parts) == len(srcs) + 1:   # one part per diagram + trailing newline
        return {s: _puml_clean_svg(p) for s, p in zip(srcs, parts)}
    # A source holding several @startuml blocks, or a PlantUML too old for
    # -pipedelimitor, breaks the one-part-per-source mapping: render one by one.
    return {s: _puml_clean_svg(_puml_exec(cmd, [s], delimited=False)) for s in srcs}


def _puml_cmd_text(cmd: list[str]) -> str:
    return " ".join(cmd)


def _puml_reason_html(reason: str) -> str:
    # No raw newlines: a blank line could end Python-Markdown's raw-HTML block.
    return _html_mod.escape(reason.strip()).replace("\n", "<br>")


_PUML_INSTALL_HINT = (
    "インストール: <code>brew install plantuml</code> (macOS) / "
    "<code>sudo apt install plantuml</code> (Ubuntu) / "
    "Java をインストールして JAVA_HOME を設定 (Windows)<br>"
    "手動モードでは「▶ Render」ボタンで再検出します。"
)


def _puml_detect_failed_html(report: list[tuple[list[str], str, bool]]) -> str:
    """Error box listing every candidate and why it did not work.

    *report* holds (cmd, reason, was_run) per candidate.
    """
    ran     = [(c, r) for c, r, was_run in report if was_run]
    skipped = [(c, r) for c, r, was_run in report if not was_run]
    out = ['<div class="plantuml-error">⚠ PlantUML を実行できませんでした。<br>']
    if ran:
        out.append("実行したが失敗した候補:<ul>")
        for c, r in ran:
            out.append(f"<li><code>{_html_mod.escape(_puml_cmd_text(c))}</code><br>"
                       f"{_puml_reason_html(r)}</li>")
        out.append("</ul>")
    else:
        out.append("Java / PlantUML が見つかりませんでした。<br>")
    if skipped:
        out.append(f"<details><summary>見つからずスキップした候補 ({len(skipped)})</summary><ul>")
        for c, r in skipped:
            out.append(f"<li><code>{_html_mod.escape(_puml_cmd_text(c))}</code> — "
                       f"{_puml_reason_html(r)}</li>")
        out.append("</ul></details>")
    out.append(_PUML_INSTALL_HINT + "</div>")
    return "".join(out)


def _puml_run_failed_html(cmd: list[str], reason: str) -> str:
    return (
        '<div class="plantuml-error">⚠ PlantUML の実行に失敗しました。<br>'
        f"<code>{_html_mod.escape(_puml_cmd_text(cmd))}</code><br>"
        f"{_puml_reason_html(reason)}<br>{_PUML_INSTALL_HINT}</div>"
    )


def _puml_work(srcs: list[str], known_cmd, candidates: list[list[str]]):
    """Render *srcs* (runs on a worker thread; touches no globals).

    Returns (results {src: svg}, cmd or None, fail_html or None). Detection
    is the first render itself: each candidate is tried on the real diagrams
    until one produces SVG, so no separate probe JVM is started.
    """
    if known_cmd is not None:
        try:
            return _puml_render_with(known_cmd, srcs), known_cmd, None
        except _PumlFailure as e:
            return {}, None, _puml_run_failed_html(known_cmd, str(e))
    report = []
    for cmd in candidates:
        problem = _puml_candidate_problem(cmd)
        if problem:
            report.append((cmd, problem, False))
            continue
        # Run the full path which() found: on Windows, subprocess only adds
        # ".exe" to a bare name, so "plantuml" would miss plantuml.bat/.cmd.
        cmd = [shutil.which(cmd[0])] + cmd[1:]
        try:
            return _puml_render_with(cmd, srcs), cmd, None
        except _PumlFailure as e:
            report.append((cmd, str(e), True))
    return {}, None, _puml_detect_failed_html(report)


# ── Qt imports ────────────────────────────────────────────────────────────────

from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QSplitter, QTabWidget,
    QVBoxLayout, QHBoxLayout, QFileDialog, QLabel,
    QMessageBox, QSizePolicy, QToolBar,
    QToolButton, QMenu, QListWidget, QListWidgetItem, QDockWidget,
    QTreeView, QDialog, QFormLayout, QComboBox,
    QDialogButtonBox, QStyledItemDelegate, QLineEdit, QInputDialog,
    QPushButton,
)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWebEngineCore import (
    QWebEngineSettings, QWebEnginePage, QWebEngineDownloadRequest, QWebEngineProfile,
)
from PySide6.QtCore import (
    Qt, QTimer, QUrl, QMarginsF, Signal, QSettings, QStandardPaths,
    QFileSystemWatcher, QSize, QEvent, QObject, QEventLoop,
)
from PySide6.QtGui import (
    QKeySequence, QTextCursor,
    QAction, QPageLayout, QPageSize,
    QStandardItemModel, QStandardItem, QPen,
)
from PySide6.QtPrintSupport import QPrinter, QPrintDialog

from themes import DARK, LIGHT
from preview_html import _shell_html
from editor_widget import CodeEditor
from search_dialog import SearchDialog


# ── PlantUML background renderer ─────────────────────────────────────────────

class _PumlRenderer(QObject):
    """Runs PlantUML on a worker thread, one batch at a time.

    Tabs call request() with the diagram sources they lack; finished results
    land in _PUML_CACHE and `updated` tells tabs to redraw from the cache.
    Results are keyed by source, so a result for text that has since been
    edited is harmless: it just sits in the cache.
    """

    updated = Signal(object)   # set of sources whose state changed
    _done = Signal(object)     # worker thread → GUI thread

    def __init__(self):
        super().__init__()
        self._busy = False
        self._inflight: set[str] = set()
        self._pending: dict[int, list[str]] = {}   # requester key → its latest missing sources
        self._done.connect(self._onDone, Qt.ConnectionType.QueuedConnection)

    def isQueued(self, src: str) -> bool:
        return src in self._inflight or any(src in v for v in self._pending.values())

    def request(self, key: int, srcs: list[str]):
        """Replace requester *key*'s pending sources with *srcs*.

        Replacing (not adding) drops the intermediate states typed while a
        batch was running, so only the latest text gets rendered.
        """
        srcs = [s for s in dict.fromkeys(srcs)
                if s not in _PUML_CACHE and s not in self._inflight]
        if srcs:
            self._pending[key] = srcs
        else:
            self._pending.pop(key, None)
        self._startNext()

    def cancel(self, key: int):
        self._pending.pop(key, None)

    def _startNext(self):
        if self._busy or not self._pending:
            return
        srcs = [s for s in dict.fromkeys(s for v in self._pending.values() for s in v)
                if s not in _PUML_CACHE]
        self._pending.clear()
        if not srcs:
            return
        if _PUML_FAIL_HTML is not None:
            # Detection already failed: wait for the user to ask for a retry.
            self.updated.emit(set(srcs))
            return
        self._busy = True
        self._inflight = set(srcs)
        args = (srcs, _PUML_CMD, [list(c) for c in _PUML_CANDIDATES], _PUML_GEN)
        threading.Thread(target=self._work, args=args, daemon=True).start()

    def _work(self, srcs, known_cmd, candidates, gen):
        try:
            outcome = _puml_work(srcs, known_cmd, candidates)
        except Exception as e:   # never leave the renderer stuck in _busy
            outcome = ({}, None, _puml_run_failed_html(
                known_cmd or ["plantuml"], f"予期しないエラー: {e!r}"))
        self._done.emit((srcs, gen, outcome))

    def _onDone(self, payload):
        global _PUML_CMD, _PUML_FAIL_HTML
        srcs, gen, (results, cmd, fail_html) = payload
        self._busy = False
        self._inflight = set()
        if gen == _PUML_GEN:
            _PUML_CMD, _PUML_FAIL_HTML = cmd, fail_html
        for s, svg in results.items():
            _puml_cache_put(s, svg)
        self.updated.emit(set(srcs))
        self._startNext()


_PUML_RENDERER = None   # type: _PumlRenderer | None


def _puml_renderer() -> _PumlRenderer:
    """The shared renderer, created on first use (on the GUI thread)."""
    global _PUML_RENDERER
    if _PUML_RENDERER is None:
        _PUML_RENDERER = _PumlRenderer()
    return _PUML_RENDERER


# ── Branch arrow SVGs ─────────────────────────────────────────────────────────

_ARROW_DIR: str | None = None
_ARROW_CACHE: dict[str, tuple[str, str]] = {}


def _branch_arrow_paths(color: str) -> tuple[str, str]:
    """Write right/down arrow SVGs to a temp dir and return their paths.
    Results are cached per color so files are created only once.
    """
    global _ARROW_DIR
    if _ARROW_DIR is None:
        _ARROW_DIR = tempfile.mkdtemp(prefix="sme_arrows_")
    if color in _ARROW_CACHE:
        return _ARROW_CACHE[color]
    safe = color.lstrip("#")
    right_path = os.path.join(_ARROW_DIR, f"r_{safe}.svg")
    down_path  = os.path.join(_ARROW_DIR, f"d_{safe}.svg")
    with open(right_path, "w", encoding="utf-8") as f:
        f.write(f"<svg xmlns='http://www.w3.org/2000/svg' width='8' height='8'>"
                f"<polygon points='2,1 6,4 2,7' fill='{color}'/></svg>")
    with open(down_path, "w", encoding="utf-8") as f:
        f.write(f"<svg xmlns='http://www.w3.org/2000/svg' width='8' height='8'>"
                f"<polygon points='1,2 7,2 4,6' fill='{color}'/></svg>")
    _ARROW_CACHE[color] = (right_path, down_path)
    return right_path, down_path


# ── Preview page (intercepts link navigation) ─────────────────────────────────

class _PreviewPage(QWebEnginePage):
    """QWebEnginePage that intercepts link clicks in the markdown preview.

    * http/https links  → open in the system browser
    * file:// .md links → ask the main window to open the file in a tab
    * file:// other     → allow (images, etc.)
    * file not found    → recover the preview instead of showing an error page
    """

    def __init__(self, tab: 'EditorTab', parent=None):
        super().__init__(parent)
        self._tab = tab

    def acceptNavigationRequest(self, url: QUrl, nav_type, is_main_frame: bool) -> bool:
        NT = QWebEnginePage.NavigationType
        # Always allow our programmatic loads and reloads
        if nav_type in (NT.NavigationTypeTyped, NT.NavigationTypeReload,
                        NT.NavigationTypeBackForward):
            return True
        # Let sub-frame navigations (iframes, etc.) through unchanged
        if not is_main_frame:
            return True

        scheme = url.scheme()

        # ── External links ──────────────────────────────────────────────────
        if scheme in ('http', 'https'):
            import webbrowser
            webbrowser.open(url.toString())
            return False

        # ── Local file links ────────────────────────────────────────────────
        if scheme == 'file':
            local_path = url.toLocalFile()
            p = Path(local_path)

            # Anchor links within the same temp file → allow scroll.
            # Use resolve() because /tmp may be a symlink (e.g. macOS /private/tmp).
            if self._tab._tmp_html and p.resolve() == Path(self._tab._tmp_html).resolve():
                return True

            # If the resolved path doesn't exist, try re-resolving the
            # relative portion against the current editor file's directory.
            if not p.exists() and self._tab._file and self._tab._tmp_html:
                tmp_dir = Path(self._tab._tmp_html).parent
                try:
                    rel = p.relative_to(tmp_dir)
                    candidate = Path(self._tab._file).parent / rel
                    if candidate.exists():
                        p = candidate
                except ValueError:
                    pass

            if p.exists():
                if p.suffix.lower() in ('.md', '.markdown', '.txt'):
                    # Open the linked file in the editor
                    win = self._tab.window()
                    if hasattr(win, '_openOrSwitchToFile'):
                        path_str = str(p)
                        QTimer.singleShot(0, lambda: win._openOrSwitchToFile(path_str))
                    return False
                # Other local files (images, etc.) → let the browser handle
                return True

            # File not found — recover by re-rendering current content
            QTimer.singleShot(0, self._tab._updatePreview)
            return False

        # Block any other unknown schemes
        return False


# ── Outline panel ─────────────────────────────────────────────────────────────

class OutlinePanel(QWidget):
    """Heading outline panel — shows H1/H2/H3 as a clickable list."""

    jumpTo = Signal(int)  # 0-based line number

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        lbl = QLabel("OUTLINE")
        lbl.setObjectName("pane-label")
        lbl.setFixedHeight(18)
        lay.addWidget(lbl)

        self._list = QListWidget()
        self._list.setObjectName("outline-list")
        self._list.setFrameShape(QListWidget.Shape.NoFrame)
        self._list.itemClicked.connect(self._onItemClicked)
        lay.addWidget(self._list)

    def refresh(self, text: str):
        self._list.clear()
        for lineno, line in enumerate(text.splitlines()):
            m = re.match(r'^(#{1,3})\s+(.+)$', line)
            if not m:
                continue
            level = len(m.group(1))
            title = m.group(2).strip()
            item = QListWidgetItem("  " * (level - 1) + title)
            item.setData(Qt.ItemDataRole.UserRole, lineno)
            f = item.font()
            f.setBold(level == 1)
            item.setFont(f)
            self._list.addItem(item)

    def _onItemClicked(self, item: QListWidgetItem):
        self.jumpTo.emit(item.data(Qt.ItemDataRole.UserRole))


class _EditorRowWidget(QWidget):
    """One row in the OPEN EDITORS list: a label plus a close (✕) button."""

    activateRequested = Signal()
    closeRequested = Signal()

    def __init__(self, title: str, tooltip: str, parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 0, 2, 0)
        lay.setSpacing(2)

        self._label = QLabel(title)
        self._label.setObjectName("open-editor-label")
        self._label.setToolTip(tooltip)
        self._label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        lay.addWidget(self._label, 1)

        close_btn = QToolButton()
        close_btn.setText("✕")
        close_btn.setObjectName("open-editor-close-btn")
        close_btn.setToolTip("閉じる")
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.closeRequested)
        lay.addWidget(close_btn)

    def setCurrent(self, is_current: bool):
        f = self._label.font()
        f.setBold(is_current)
        self._label.setFont(f)
        self._label.setStyleSheet("color: #fff;" if is_current else "")

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.activateRequested.emit()
        super().mousePressEvent(event)


class OpenEditorsPanel(QWidget):
    """VSCode-style list of every open tab, so a file stays identifiable
    (full path on hover, disambiguated by parent folder) even when many
    tabs are open and the tab bar itself has no room to show that. Each
    row also has a close button so a file can be closed directly from here."""

    activateTab = Signal(int)  # tab index
    closeTab = Signal(int)     # tab index

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        lbl = QLabel("OPEN EDITORS")
        lbl.setObjectName("pane-label")
        lbl.setFixedHeight(18)
        lay.addWidget(lbl)

        self._list = QListWidget()
        self._list.setObjectName("open-editors-list")
        self._list.setFrameShape(QListWidget.Shape.NoFrame)
        lay.addWidget(self._list)

    def refresh(self, entries: list[tuple[str, str]], current_index: int):
        """entries: (display_title, tooltip_text) per tab, in tab order."""
        self._list.clear()
        for i, (title, tooltip) in enumerate(entries):
            item = QListWidgetItem()
            item.setSizeHint(QSize(0, 22))
            self._list.addItem(item)
            row = _EditorRowWidget(title, tooltip)
            row.setCurrent(i == current_index)
            row.activateRequested.connect(lambda i=i: self.activateTab.emit(i))
            row.closeRequested.connect(lambda i=i: self.closeTab.emit(i))
            self._list.setItemWidget(item, row)
        if 0 <= current_index < self._list.count():
            self._list.setCurrentRow(current_index)


# ── File tree panel ───────────────────────────────────────────────────────────

_MARKDOWN_EXTS = frozenset({".md", ".markdown", ".txt"})
_SEP_DATA = "__sep__"
_PLACEHOLDER_DATA = "__placeholder__"
_IS_DIR_ROLE = Qt.ItemDataRole.UserRole + 1
# State of a root folder while it is being read: None once its contents are
# shown, "pending" while the worker thread reads it, "error" if it could not be
# read (e.g. a network share that is not connected).
_ROOT_STATE_ROLE = Qt.ItemDataRole.UserRole + 2
_ROOT_SLOW_MS = 300        # show "connecting…" only if reading takes longer
_ROOT_TIMEOUT_MS = 15000   # give up waiting and show the root as unreachable


def _display_name(path: str) -> str:
    """Last component of *path*, or the path itself for a drive/share root."""
    return os.path.basename(path.rstrip("\\/")) or path


class _SepDelegate(QStyledItemDelegate):
    """Draws a thin horizontal rule for separator items."""

    def paint(self, painter, option, index):
        if index.data(Qt.ItemDataRole.UserRole) == _SEP_DATA:
            painter.save()
            color = option.palette.mid().color()
            painter.setPen(QPen(color, 1))
            y = option.rect.center().y()
            painter.drawLine(option.rect.left() + 8, y, option.rect.right() - 8, y)
            painter.restore()
        else:
            super().paint(painter, option, index)

    def sizeHint(self, option, index):
        if index.data(Qt.ItemDataRole.UserRole) == _SEP_DATA:
            return QSize(0, 9)
        return super().sizeHint(option, index)


class FileTreePanel(QWidget):
    """File tree panel — shows .md/.markdown/.txt files across multiple root folders."""

    openFile = Signal(str)
    requestOpenFolder = Signal()
    rootsChanged = Signal()          # a root folder was added or removed
    bookmarkToggled = Signal(str)    # add/remove this folder from the bookmarks
    _scanDone = Signal(object)       # worker thread → GUI thread

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # Header: "FILES" label + folder-open button
        header = QWidget()
        header.setObjectName("pane-header")
        header.setFixedHeight(18)
        hl = QHBoxLayout(header)
        hl.setContentsMargins(14, 1, 4, 1)
        hl.setSpacing(4)
        files_lbl = QLabel("FILES")
        files_lbl.setObjectName("pane-label-files")
        open_btn = QToolButton()
        open_btn.setText("📂")
        open_btn.setObjectName("pane-open-btn")
        open_btn.setToolTip("フォルダを追加")
        open_btn.clicked.connect(self.requestOpenFolder)
        self._bookmark_btn = QToolButton()
        self._bookmark_btn.setText("★")
        self._bookmark_btn.setObjectName("pane-open-btn")
        self._bookmark_btn.setToolTip("ブックマーク")
        self._bookmark_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._bookmark_btn.hide()   # shown once setBookmarkMenu() gives it a menu
        hl.addWidget(files_lbl)
        hl.addStretch()
        hl.addWidget(self._bookmark_btn)
        hl.addWidget(open_btn)
        lay.addWidget(header)

        self._model = QStandardItemModel()
        self._tree = QTreeView()
        self._tree.setObjectName("file-tree")
        self._tree.setModel(self._model)
        self._tree.setFrameShape(QTreeView.Shape.NoFrame)
        self._tree.setHeaderHidden(True)
        self._tree.setAnimated(False)
        self._tree.setIndentation(16)
        self._tree.clicked.connect(self._onClicked)
        self._tree.expanded.connect(self._onExpanded)
        self._tree.collapsed.connect(self._onCollapsed)
        self._tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(self._onContextMenu)
        self._tree.setItemDelegate(_SepDelegate(self._tree))
        lay.addWidget(self._tree)

        self._roots: list[str] = []
        self._path_to_item: dict[str, QStandardItem] = {}
        self._visible_dot_entries: set[str] = set()
        self._bookmarked: set[str] = set()
        # Root folders are read on a worker thread (see _scanRoot). Each read
        # gets a generation number so a late result for a root that has since
        # been removed or re-read is dropped.
        self._root_gen: dict[str, int] = {}
        self._gen_counter = 0
        self._scanDone.connect(self._onRootScanned, Qt.ConnectionType.QueuedConnection)
        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self._onDirectoryChanged)
        # A single burst of file operations makes the OS emit many
        # directoryChanged signals; re-scanning the tree on each one blocks the
        # GUI thread with one stat per entry, which is painfully slow on a
        # network share. Collect the paths and rescan once.
        self._pending_dirs: set[str] = set()
        self._rescan_timer = QTimer(self, singleShot=True, interval=400)
        self._rescan_timer.timeout.connect(self._rescanPending)

    # ── Public API ────────────────────────────────────────────────────────────

    def setVisibleDotEntries(self, names: list[str]):
        """Set dot-prefixed file/folder names (e.g. '.obsidian') to show despite the leading dot."""
        self._visible_dot_entries = set(names)
        self._refreshAll()

    def roots(self) -> list[str]:
        """Root folders in display order, including ones not reachable now."""
        return list(self._roots)

    def setBookmarkMenu(self, menu: QMenu):
        self._bookmark_btn.setMenu(menu)
        self._bookmark_btn.show()

    def setBookmarkedPaths(self, paths: list[str]):
        """Folders offered as "remove from bookmarks" in the context menu."""
        self._bookmarked = set(paths)

    def addRootPath(self, path: str) -> bool:
        """Add a folder as a new root node. Returns True if added.

        The folder is read on a worker thread, so a slow or disconnected
        network share does not freeze the window: the root shows at once and
        fills in when the read finishes, or is marked unreachable. Nothing
        here touches the file system — abspath() instead of resolve() for the
        same reason.
        """
        sp = os.path.abspath(path)
        if sp in self._roots:
            self.revealRoot(sp)
            return False
        if self._roots:
            self._model.appendRow(self._makeSeparatorItem())
        self._roots.append(sp)
        item = QStandardItem(self._folderLabel(_display_name(sp), True, expanded=False))
        item.setData(sp, Qt.ItemDataRole.UserRole)
        item.setData(False, _IS_DIR_ROLE)   # True once its contents are shown
        item.setToolTip(sp)
        item.setEditable(False)
        font = item.font()
        font.setBold(True)
        item.setFont(font)
        self._model.appendRow(item)
        self._scanRoot(sp, item)
        self.rootsChanged.emit()
        return True

    def retryRoot(self, path: str):
        """Read a root folder again (after it was unreachable)."""
        item = self._rootItem(path)
        if item is not None:
            item.removeRows(0, item.rowCount())
            self._scanRoot(path, item)

    def revealRoot(self, path: str):
        item = self._rootItem(path)
        if item is not None:
            index = self._model.indexFromItem(item)
            self._tree.setCurrentIndex(index)
            self._tree.scrollTo(index)

    def setRootPath(self, path: str):
        """Clear all roots and show a single folder (backward-compat for auto-root)."""
        self._clearAll()
        self.addRootPath(path)

    def removeRootPath(self, path: str):
        """Remove a root folder from the tree."""
        sp = os.path.abspath(path)
        if sp not in self._roots:
            return

        root_row = -1
        for row in range(self._model.rowCount()):
            item = self._model.item(row)
            if item and item.data(Qt.ItemDataRole.UserRole) == sp:
                root_row = row
                break
        if root_row >= 0:
            if root_row > 0 and self._isSepRow(root_row - 1):
                self._model.removeRow(root_row - 1)
                root_row -= 1
            self._model.removeRow(root_row)
            if self._isSepRow(0):
                self._model.removeRow(0)

        self._roots.remove(sp)
        prefix = sp + os.sep
        stale_keys = [k for k in self._path_to_item if k == sp or k.startswith(prefix)]
        for k in stale_keys:
            del self._path_to_item[k]
        stale_watched = [w for w in (self._watcher.directories() or [])
                         if w == sp or w.startswith(prefix)]
        if stale_watched:
            self._watcher.removePaths(stale_watched)
        self._root_gen.pop(sp, None)
        self.rootsChanged.emit()

    # ── Internal ──────────────────────────────────────────────────────────────

    def _rootItem(self, sp: str) -> QStandardItem | None:
        for row in range(self._model.rowCount()):
            item = self._model.item(row)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == sp:
                return item
        return None

    def _scanRoot(self, sp: str, item: QStandardItem):
        self._gen_counter += 1
        gen = self._gen_counter
        self._root_gen[sp] = gen
        item.setData("pending", _ROOT_STATE_ROLE)
        QTimer.singleShot(_ROOT_SLOW_MS, self, lambda: self._onRootSlow(sp, gen))
        QTimer.singleShot(_ROOT_TIMEOUT_MS, self, lambda: self._onRootTimeout(sp, gen))
        threading.Thread(target=self._scanWorker, args=(sp, gen), daemon=True).start()

    def _scanWorker(self, sp: str, gen: int):
        # Runs on a worker thread: anything here may block on the network.
        try:
            _is_remote_path(sp)   # fills the cache that _populateDir consults
            with os.scandir(sp) as it:
                result = [(e.name, e.is_dir()) for e in it]
        except OSError as e:
            result = e.strerror or str(e)
        except Exception as e:   # never leave the root stuck in "pending"
            result = repr(e)
        try:
            self._scanDone.emit((sp, gen, result))
        except RuntimeError:
            pass   # the panel was destroyed while the read was blocked

    def _currentRoot(self, sp: str, gen: int) -> QStandardItem | None:
        if self._root_gen.get(sp) != gen:
            return None
        return self._rootItem(sp)

    def _onRootSlow(self, sp: str, gen: int):
        item = self._currentRoot(sp, gen)
        if item is not None and item.data(_ROOT_STATE_ROLE) == "pending":
            item.setText(f"⏳  {_display_name(sp)}  （接続中…）")

    def _onRootTimeout(self, sp: str, gen: int):
        item = self._currentRoot(sp, gen)
        if item is not None and item.data(_ROOT_STATE_ROLE) == "pending":
            self._setRootError(item, sp, "応答がありません")

    def _setRootError(self, item: QStandardItem, sp: str, reason: str):
        item.setData("error", _ROOT_STATE_ROLE)
        item.setData(False, _IS_DIR_ROLE)
        item.removeRows(0, item.rowCount())
        item.setText(f"⚠  {_display_name(sp)}  （接続できません）")
        item.setToolTip(f"{sp}\n{reason}\n右クリック →「再接続」で再試行できます")

    def _onRootScanned(self, payload):
        sp, gen, result = payload
        # A result that arrives after the timeout still counts, as long as the
        # root was not removed or re-read meanwhile.
        item = self._currentRoot(sp, gen)
        if item is None:
            return
        if isinstance(result, str):
            self._setRootError(item, sp, result)
            return
        item.setData(None, _ROOT_STATE_ROLE)
        item.setData(True, _IS_DIR_ROLE)
        item.setText(self._folderLabel(_display_name(sp), True, expanded=False))
        item.setToolTip(sp)
        self._populateDir(item, Path(sp), entries=result)
        self._tree.expand(self._model.indexFromItem(item))

    def _makeSeparatorItem(self) -> QStandardItem:
        item = QStandardItem()
        item.setData(_SEP_DATA, Qt.ItemDataRole.UserRole)
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        return item

    def _isSepRow(self, row: int) -> bool:
        if row < 0 or row >= self._model.rowCount():
            return False
        item = self._model.item(row)
        return item is not None and item.data(Qt.ItemDataRole.UserRole) == _SEP_DATA

    def _clearAll(self):
        self._model.clear()
        self._roots.clear()
        self._root_gen.clear()
        self._path_to_item.clear()
        watched = self._watcher.directories()
        if watched:
            self._watcher.removePaths(watched)

    def _makeItem(self, path: Path, is_dir: bool | None = None) -> QStandardItem:
        # is_dir is passed in by callers that already know it (os.scandir gives
        # it for free); querying it again would cost another round trip.
        if is_dir is None:
            is_dir = path.is_dir()
        item = QStandardItem(self._folderLabel(path.name, is_dir, expanded=False))
        item.setData(str(path), Qt.ItemDataRole.UserRole)
        item.setData(is_dir, _IS_DIR_ROLE)
        item.setEditable(False)
        if is_dir:
            # Bold weight + a folder icon (📁/📂 depending on expanded state) make
            # folders read clearly apart from files, which low text-color contrast
            # alone did not achieve.
            font = item.font()
            font.setBold(True)
            item.setFont(font)
        return item

    @staticmethod
    def _folderLabel(name: str, is_dir: bool, expanded: bool) -> str:
        if not is_dir:
            return name
        return f"{'📂' if expanded else '📁'}  {name}"

    def _populateDir(self, item: QStandardItem, path: Path,
                     entries: list[tuple[str, bool]] | None = None):
        """Fill *item* with the contents of *path*.

        *entries* is the (name, is_dir) listing when the caller already read
        it (a root folder, read on a worker thread); otherwise it is read here.
        """
        sp = str(path)
        self._path_to_item[sp] = item
        # Network shares do not deliver change notifications reliably, and each
        # watch costs a round trip — refresh those from the context menu instead.
        if not _is_remote_path(sp):
            self._watcher.addPath(sp)
        item.removeRows(0, item.rowCount())
        if entries is None:
            try:
                # os.scandir caches the directory-entry type, so is_dir() below
                # needs no extra stat call per entry (Path.iterdir() does).
                with os.scandir(sp) as it:
                    entries = [(e.name, e.is_dir()) for e in it]
            except OSError:
                return
        entries.sort(key=lambda e: (not e[1], e[0].lower()))
        for name, is_dir in entries:
            if name.startswith('.') and name not in self._visible_dot_entries:
                continue
            entry = path / name
            if is_dir:
                child = self._makeItem(entry, is_dir=True)
                placeholder = QStandardItem()
                placeholder.setData(_PLACEHOLDER_DATA, Qt.ItemDataRole.UserRole)
                placeholder.setFlags(Qt.ItemFlag.NoItemFlags)
                child.appendRow(placeholder)
                item.appendRow(child)
            elif entry.suffix.lower() in _MARKDOWN_EXTS:
                child = self._makeItem(entry, is_dir=False)
                item.appendRow(child)

    def _onExpanded(self, index):
        item = self._model.itemFromIndex(index)
        if item is None:
            return
        self._setFolderExpanded(item, True)
        if item.rowCount() != 1:
            return
        first_child = item.child(0)
        if first_child and first_child.data(Qt.ItemDataRole.UserRole) == _PLACEHOLDER_DATA:
            path = Path(item.data(Qt.ItemDataRole.UserRole))
            self._populateDir(item, path)

    def _onCollapsed(self, index):
        item = self._model.itemFromIndex(index)
        if item is not None:
            self._setFolderExpanded(item, False)

    def _setFolderExpanded(self, item: QStandardItem, expanded: bool):
        if not item.data(_IS_DIR_ROLE):
            return
        path = Path(item.data(Qt.ItemDataRole.UserRole))
        item.setText(self._folderLabel(path.name, True, expanded))

    def _capturedExpandedPaths(self, item: QStandardItem) -> set[str]:
        """Collect paths of currently expanded descendant folders under item."""
        expanded: set[str] = set()

        def walk(parent: QStandardItem):
            for row in range(parent.rowCount()):
                child = parent.child(row)
                if child is None:
                    continue
                data = child.data(Qt.ItemDataRole.UserRole)
                if data in (None, _PLACEHOLDER_DATA, _SEP_DATA):
                    continue
                if self._tree.isExpanded(self._model.indexFromItem(child)):
                    expanded.add(data)
                    walk(child)

        walk(item)
        return expanded

    def _restoreExpandedPaths(self, item: QStandardItem, expanded: set[str]):
        """Re-populate and re-expand descendant folders captured by _capturedExpandedPaths."""
        if not expanded:
            return
        for row in range(item.rowCount()):
            child = item.child(row)
            if child is None:
                continue
            data = child.data(Qt.ItemDataRole.UserRole)
            if data in expanded:
                self._populateDir(child, Path(data))
                self._tree.expand(self._model.indexFromItem(child))
                self._restoreExpandedPaths(child, expanded)

    def _refreshAll(self):
        """Re-populate every root tree (e.g. after the dot-entry visibility setting changes)."""
        for row in range(self._model.rowCount()):
            item = self._model.item(row)
            if item is None or item.data(Qt.ItemDataRole.UserRole) == _SEP_DATA:
                continue
            if item.data(_ROOT_STATE_ROLE) is not None:
                continue   # still being read, or unreachable
            path = item.data(Qt.ItemDataRole.UserRole)
            was_expanded = self._tree.isExpanded(self._model.indexFromItem(item))
            expanded = self._capturedExpandedPaths(item)
            self._populateDir(item, Path(path))
            self._restoreExpandedPaths(item, expanded)
            if was_expanded:
                self._tree.expand(self._model.indexFromItem(item))

    def _onDirectoryChanged(self, path: str):
        self._pending_dirs.add(path)
        self._rescan_timer.start()

    def _rescanPending(self):
        pending, self._pending_dirs = self._pending_dirs, set()
        for path in pending:
            self.refreshPath(path)

    def refreshPath(self, path: str):
        """Re-scan one folder node, keeping its expanded sub-folders expanded."""
        item = self._path_to_item.get(path)
        if item is None:
            return
        expanded = self._capturedExpandedPaths(item)
        self._populateDir(item, Path(path))
        self._restoreExpandedPaths(item, expanded)
        if path in self._roots:
            self._tree.expand(self._model.indexFromItem(item))

    def _onClicked(self, index):
        path = index.data(Qt.ItemDataRole.UserRole)
        if index.data(_ROOT_STATE_ROLE) is not None:
            return   # a root still being read, or unreachable: no stat on it
        if path and path != _SEP_DATA and Path(path).is_file():
            self.openFile.emit(path)

    def _onContextMenu(self, pos):
        index = self._tree.indexAt(pos)
        menu = QMenu(self)
        if not index.isValid():
            open_act = menu.addAction("📂  フォルダを開く...")
            chosen = menu.exec(self._tree.viewport().mapToGlobal(pos))
            if chosen == open_act:
                self.requestOpenFolder.emit()
            return
        path = index.data(Qt.ItemDataRole.UserRole)
        if not path or path in (_SEP_DATA, _PLACEHOLDER_DATA):
            return
        state = index.data(_ROOT_STATE_ROLE)
        is_root = path in self._roots
        copy_act = menu.addAction("📋  パスをコピー")
        # Remote folders are not watched (see _populateDir), so an explicit
        # refresh is the only way to pick up changes made on the server.
        refresh_act = menu.addAction("🔄  更新" if state is None else "🔄  再接続")
        bookmark_act = None
        if is_root or index.data(_IS_DIR_ROLE):
            menu.addSeparator()
            bookmark_act = menu.addAction(
                "☆  ブックマークから外す" if path in self._bookmarked
                else "★  ブックマークに追加")
        remove_act = None
        if is_root:
            menu.addSeparator()
            remove_act = menu.addAction("フォルダをツリーから削除")
        menu.addSeparator()
        open_act = menu.addAction("📂  フォルダを開く...")
        chosen = menu.exec(self._tree.viewport().mapToGlobal(pos))
        if chosen == copy_act:
            QApplication.clipboard().setText(path)
        elif chosen is not None and chosen == refresh_act:
            if state is not None:
                self.retryRoot(path)
            else:
                self.refreshPath(path if path in self._path_to_item
                                 else str(Path(path).parent))
        elif chosen is not None and chosen == bookmark_act:
            self.bookmarkToggled.emit(path)
        elif chosen is not None and chosen == remove_act:
            self.removeRootPath(path)
        elif chosen is not None and chosen == open_act:
            self.requestOpenFolder.emit()


_RECENT_MAX = 10


def _bookmark_label(path: str) -> str:
    """Display text for a bookmarked folder: its name, then where it is."""
    parent = os.path.dirname(path.rstrip("\\/"))
    return f"{_display_name(path)}    —  {parent}" if parent else path


class BookmarkDialog(QDialog):
    """Reorder and remove bookmarked folders."""

    def __init__(self, paths: list[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle("ブックマークを編集")
        self.resize(560, 320)
        lay = QHBoxLayout(self)
        self._list = QListWidget()
        for p in paths:
            item = QListWidgetItem(_bookmark_label(p))
            item.setToolTip(p)
            item.setData(Qt.ItemDataRole.UserRole, p)
            self._list.addItem(item)
        self._list.setCurrentRow(0)
        lay.addWidget(self._list, 1)

        side = QVBoxLayout()
        for label, cb in (("上へ", lambda: self._move(-1)),
                          ("下へ", lambda: self._move(1)),
                          ("削除", self._remove)):
            btn = QPushButton(label)
            btn.clicked.connect(cb)
            side.addWidget(btn)
        side.addStretch()
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            Qt.Orientation.Vertical)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        side.addWidget(buttons)
        lay.addLayout(side)

    def _move(self, step: int):
        row = self._list.currentRow()
        dest = row + step
        if row < 0 or not 0 <= dest < self._list.count():
            return
        self._list.insertItem(dest, self._list.takeItem(row))
        self._list.setCurrentRow(dest)

    def _remove(self):
        row = self._list.currentRow()
        if row >= 0:
            self._list.takeItem(row)

    def paths(self) -> list[str]:
        return [self._list.item(i).data(Qt.ItemDataRole.UserRole)
                for i in range(self._list.count())]

# External-change polling: normal cadence, and the backoff used while a
# network file's server does not answer. A remote file's stat() runs on a
# worker thread (a dead SMB server can block it for minutes, which froze the
# whole window when it ran on the GUI thread); one that has not returned after
# _EXTCHECK_OFFLINE_MS marks the tab offline.
_EXTCHECK_INTERVAL_MS = 3000
_EXTCHECK_SLOW_INTERVAL_MS = 30000
_EXTCHECK_OFFLINE_MS = 5000

# Before reading or writing a network file, ask its server for a stat() and
# wait at most this long, so a dead server makes us show a dialog instead of
# freezing the window inside open().
_PROBE_TIMEOUT_MS = 2500
_PROBE_POLL_MS = 50
_probes: dict[str, threading.Event] = {}   # path → set when its stat() returns
_probes_lock = threading.Lock()


def _share_responds(path: str) -> bool:
    """True unless *path* is on a network share whose server does not answer.

    The stat() runs on a worker thread; meanwhile this waits in a local event
    loop that keeps painting and timers going but holds back user input, so
    the window neither freezes nor lets a second save start. A stat() that
    errors quickly (file not there yet, access denied) still counts as an
    answer: the real open() reports that error. At most one probe per path is
    in flight, so retrying against a dead server does not pile up threads.

    The wait cursor is Windows-only: on macOS 27.2.1 + Qt 6.11,
    setOverrideCursor(WaitCursor) crashed inside CoreGraphics
    (QImage::toCGImage -> CGImageCreate); see commit 01515e0.
    """
    if not _is_remote_path(path):
        return True
    with _probes_lock:
        done = _probes.get(path)
        if done is None:
            done = threading.Event()
            _probes[path] = done

            def work(ev=done):
                try:
                    os.stat(path)
                except OSError:
                    pass
                finally:
                    with _probes_lock:
                        _probes.pop(path, None)
                    ev.set()

            threading.Thread(target=work, daemon=True).start()
    if done.wait(_PROBE_POLL_MS / 1000):
        return True
    loop = QEventLoop()
    deadline = QTimer(singleShot=True, interval=_PROBE_TIMEOUT_MS - _PROBE_POLL_MS)
    deadline.timeout.connect(loop.quit)
    poll = QTimer(interval=_PROBE_POLL_MS)
    poll.timeout.connect(lambda: done.is_set() and loop.quit())
    deadline.start()
    poll.start()
    wait_cursor = os.name == "nt"
    if wait_cursor:
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    try:
        loop.exec(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
    finally:
        if wait_cursor:
            QApplication.restoreOverrideCursor()
        poll.stop()
        deadline.stop()
    return done.is_set()

_DEFAULT_MD = """\
# Simple Markdown Editor

Welcome to the **Simple Markdown Editor** — Python/PySide6 edition.

## Features

- Live **preview** with syntax highlighting
- *Italic*, **bold**, ~~strikethrough~~, `inline code`
- Tables, blockquotes, code blocks, Mermaid diagrams
- Light / Dark theme

## Code Example

```python
def greet(name: str) -> str:
    return f"Hello, {name}!"

print(greet("World"))
```

## Table

| Feature   | Status |
|-----------|--------|
| Preview   | ✅     |
| Themes    | ✅     |
| Search    | ✅     |
| Mermaid   | ✅     |
| PlantUML  | ✅     |

## Mermaid Diagram

```mermaid
graph TD
  A[Open file] --> B{Edit}
  B --> C[Save]
  B --> D[Preview]
```

## PlantUML Diagram

```plantuml
@startuml
actor User
User -> Editor : Open file
Editor -> Preview : Render Markdown
Preview --> User : Show result
@enduml
```

> Start writing — preview updates automatically.
"""


# ── EditorTab ─────────────────────────────────────────────────────────────────

class ClickableLabel(QLabel):
    """A QLabel that emits ``clicked`` on left click (used for status-bar menus)."""

    clicked = Signal()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class _ExternalChangeBar(QWidget):
    """Banner shown at the top of a tab when the file changed on disk.

    Replacing the buffer without asking used to throw away unsaved edits and
    the undo history, so the change is only applied when the user says so.
    """

    reloadRequested = Signal()
    dismissed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("external-change-bar")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 3, 6, 3)
        lay.setSpacing(8)

        self._label = QLabel()
        self._label.setObjectName("external-change-label")
        lay.addWidget(self._label, 1)

        reload_btn = QPushButton("🔄  再読み込み")
        reload_btn.setObjectName("external-change-reload")
        reload_btn.clicked.connect(self.reloadRequested)
        lay.addWidget(reload_btn)

        close_btn = QToolButton()
        close_btn.setText("✕")
        close_btn.setObjectName("external-change-close")
        close_btn.setToolTip("この通知を閉じる")
        close_btn.clicked.connect(self.dismissed)
        lay.addWidget(close_btn)

        self.hide()

    def notify(self, modified: bool):
        self._label.setText(
            "⚠  このファイルは他のエディタで変更されました。"
            + ("未保存の変更は再読み込みで破棄されます。" if modified
               else "再読み込みすると最新の内容になります。")
        )
        self.show()


class EditorTab(QWidget):
    """A single editor + preview pane that lives inside a QTabWidget tab."""

    titleChanged = Signal(str)      # emitted when filename or modified-flag changes
    externalChanged = Signal(str)   # emitted with the path when disk content differs
    reloaded = Signal(str)          # emitted with the path after a successful reload
    offlineChanged = Signal(bool)   # a network file's server stopped / resumed answering
    savedAs = Signal(str)           # saved under a new path chosen in the offline dialog
    _statDone = Signal(object)      # worker thread → GUI thread: (token, path, stamp)

    def __init__(self, dark=False, font_size=14, parent=None):
        super().__init__(parent)
        self._dark = dark
        self._file = None         # str | None
        self._modified = False
        self._encoding = "utf-8"  # one of ENCODINGS keys
        self._newline = "LF"      # "LF" | "CRLF"
        self._font_size = font_size
        self._tmp_html = None     # str | None  (temp file for preview)
        self._page_ready = False  # True once the shell page has finished loading
        self._pending_force_puml = False  # manual PlantUML render requested while loading
        self._puml_shown = {}     # {block index: svg} last diagram shown, kept while re-rendering
        self._puml_waiting = set()  # sources requested from the renderer, not yet back
        self._search_dlg = None   # SearchDialog | None
        self._saving = False      # True while we are writing the file ourselves
        self._disk_stamp = None   # (mtime_ns, size) of the content we last read/wrote
        self._watch_enabled = False   # False for network paths — polled instead
        self._stat_busy = False   # a background stat() of a network file is running
        self._stat_token = 0      # bumped whenever _disk_stamp is set by us
        self._offline = False     # the network file's server is not answering

        self._preview_timer = QTimer(singleShot=True, interval=300)
        self._preview_timer.timeout.connect(self._updatePreview)

        self._watcher = QFileSystemWatcher()
        self._watcher.fileChanged.connect(self._onExternalFileChange)
        self._statDone.connect(self._onStatDone)

        _puml_renderer().updated.connect(self._onPumlUpdated)

        self._buildUI()

    # ── UI

    def _buildUI(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self._change_bar = _ExternalChangeBar(self)
        self._change_bar.reloadRequested.connect(self.reloadFromDisk)
        self._change_bar.dismissed.connect(self._change_bar.hide)
        lay.addWidget(self._change_bar)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)

        # Editor side
        ep = QWidget()
        el = QVBoxLayout(ep)
        el.setContentsMargins(0, 0, 0, 0)
        el.setSpacing(0)
        lbl_e = QLabel("EDITOR")
        lbl_e.setObjectName("pane-label")
        lbl_e.setFixedHeight(18)
        self.editor = CodeEditor()
        self.editor.textChanged.connect(self._onTextChanged)
        el.addWidget(lbl_e)
        el.addWidget(self.editor)

        # Preview side
        pp = QWidget()
        pl = QVBoxLayout(pp)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.setSpacing(0)
        lbl_p = QLabel("PREVIEW")
        lbl_p.setObjectName("pane-label")
        lbl_p.setFixedHeight(18)
        self.preview = QWebEngineView()
        page = _PreviewPage(self, self.preview)
        self.preview.setPage(page)
        self.preview.settings().setAttribute(
            QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True
        )
        # The shell page loads vendor/mermaid.min.js through a file:// URL.
        # Qt WebEngine 6.140 (PySide6 6.12) silently refuses that script once
        # the attribute above is set on the page, unless this one is set too —
        # although its default is already True. Mermaid then never renders.
        self.preview.settings().setAttribute(
            QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, True
        )
        self.preview.page().featurePermissionRequested.connect(self._grantPermission)
        # Connected once here; _onPageLoaded ignores loads other than the shell.
        self.preview.loadFinished.connect(self._onPageLoaded)
        pl.addWidget(lbl_p)
        pl.addWidget(self.preview)

        self.splitter.addWidget(ep)
        self.splitter.addWidget(pp)
        self.splitter.setSizes([640, 640])
        lay.addWidget(self.splitter)

        # Scroll sync: editor → preview (one-directional)
        self.editor.verticalScrollBar().valueChanged.connect(self._syncScroll)

    # ── title

    def tabTitle(self) -> str:
        name = Path(self._file).name if self._file else "untitled.md"
        return name + (" ●" if self._modified else "")

    def _refreshTitle(self):
        self.titleChanged.emit(self.tabTitle())

    # ── text change

    def _onTextChanged(self):
        # Only signal on the clean → modified transition: the title text does
        # not change afterwards, and each emission rebuilds the OPEN EDITORS
        # list for every tab, which used to run on every keystroke.
        was_modified = self._modified
        self._modified = True
        if not was_modified:
            self._refreshTitle()
        if _PUML_RENDER_MODE == "auto":
            text = self.editor.toPlainText()
            has_uncached_puml = bool(re.search(r'```plantuml\n', text)) and any(
                _normalize_puml(m.group(1)) not in _PUML_CACHE
                for m in re.finditer(r'```plantuml\n(.*?)```', text, re.DOTALL)
            )
            self._preview_timer.start(800 if has_uncached_puml else 300)
        else:
            self._preview_timer.start(300)

    # ── Markdown → HTML

    def _mdToHtml(self, text: str, force_puml: bool = False):
        """Return (html, missing): *missing* lists PlantUML sources to render.

        Never runs PlantUML itself: diagrams come from _PUML_CACHE, and those
        not there yet show a placeholder (or the previous diagram, dimmed)
        until _PumlRenderer delivers them.
        """
        text = re.sub(r'~~(.+?)~~', r'<del>\1</del>', text)

        # Auto-inject markdown="1" on <details> so the md_in_html extension
        # (bundled in markdown.extensions.extra) processes Markdown inside,
        # e.g. tables, lists, code blocks.
        text = re.sub(
            r'<details(?![^>]*\bmarkdown=)([^>]*)>',
            r'<details\1 markdown="1">',
            text,
        )

        def mermaid_block(m):
            code = m.group(1).strip()
            import html as _html
            attr = _html.escape(code, quote=True)
            return f'\n<div class="mermaid" data-src="{attr}">{code}</div>\n'
        text = re.sub(r'```mermaid\n(.*?)```', mermaid_block, text, flags=re.DOTALL)

        missing: list[str] = []
        shown: dict[int, str] = {}
        renderer = _puml_renderer()
        block_no = iter(range(1 << 30))

        def plantuml_block(m):
            idx = next(block_no)
            src = _normalize_puml(m.group(1))
            if src in _PUML_CACHE:
                shown[idx] = _PUML_CACHE[src]
                return f'\n<div class="plantuml">{shown[idx]}</div>\n'
            wanted = (_PUML_RENDER_MODE == "auto" or force_puml
                      or renderer.isQueued(src))
            if not wanted:
                return '\n<div class="plantuml-pending">⏸ PlantUML — ツールバーの「▶ Render」ボタンを押して図を生成</div>\n'
            if _PUML_FAIL_HTML is not None:
                return f'\n<div class="plantuml">{_PUML_FAIL_HTML}</div>\n'
            missing.append(src)
            prev = self._puml_shown.get(idx)
            if prev is not None:
                shown[idx] = prev   # keep showing it until the new one arrives
                return f'\n<div class="plantuml plantuml-stale">{prev}</div>\n'
            return '\n<div class="plantuml-pending">⏳ PlantUML をレンダリング中…</div>\n'
        text = re.sub(r'```plantuml\n(.*?)```', plantuml_block, text, flags=re.DOTALL)
        self._puml_shown = shown

        html = markdown.markdown(
            text,
            extensions=[
                'markdown.extensions.extra',
                'markdown.extensions.codehilite',
                'markdown.extensions.nl2br',
                TocExtension(permalink=False, slugify=slugify_unicode),
            ],
            extension_configs={
                'codehilite': {
                    'css_class': 'codehilite',
                    'linenums': False,
                    'guess_lang': False,
                },
            },
        )
        return html, missing

    # ── preview

    def reloadPreview(self):
        """Write shell HTML to a temp file and load via file://."""
        t = DARK if self._dark else LIGHT
        html = _shell_html(t, self._dark, _PNG_DEFAULT_SCALE)
        if self._tmp_html is None:
            fd, path = tempfile.mkstemp(suffix='.html', prefix='md_preview_')
            os.close(fd)
            self._tmp_html = path
        with open(self._tmp_html, 'w', encoding='utf-8') as f:
            f.write(html)
        self._page_ready = False
        self.preview.load(QUrl.fromLocalFile(self._tmp_html))

    def _onPageLoaded(self, ok: bool):
        if self._page_ready:
            return  # not a shell load we are waiting for
        if ok:
            self._page_ready = True
            force_puml, self._pending_force_puml = self._pending_force_puml, False
            self._updatePreview(force_puml=force_puml)
        else:
            # Navigation error — reload the shell and re-render current content
            QTimer.singleShot(0, self.reloadPreview)

    def _updatePreview(self, force_puml: bool = False):
        # Until the shell has loaded, #content and the helper functions do not
        # exist yet; _onPageLoaded renders the then-current text, so skipping
        # here loses nothing and avoids a wasted Markdown conversion.
        if not self._page_ready:
            self._pending_force_puml |= force_puml
            return
        body_html, missing = self._mdToHtml(self.editor.toPlainText(), force_puml=force_puml)
        self._puml_waiting = set(missing)
        if missing:
            _puml_renderer().request(id(self), missing)
        else:
            _puml_renderer().cancel(id(self))
        js_string = json.dumps(body_html)
        self.preview.page().runJavaScript(f"""\
var _sy = window.scrollY;
document.getElementById('content').innerHTML = {js_string};
window.scrollTo(0, _sy);
document.querySelectorAll('.plantuml').forEach((el, idx) => {{
    addDiagramActions(el, idx);
}});
autoInjectElk();
if (typeof mermaid !== 'undefined') {{
    mermaid.run({{ nodes: document.querySelectorAll('.mermaid') }})
        .then(() => {{
            document.querySelectorAll('.mermaid').forEach((el, idx) => {{
                addDiagramActions(el, idx);
            }});
            window.scrollTo(0, _sy);
        }});
}}
""")

    def _onPumlUpdated(self, srcs):
        """A PlantUML batch finished: redraw if it covered a diagram we wait for."""
        if self._puml_waiting & srcs:
            self._updatePreview()

    # ── scroll sync

    def _syncScroll(self, _value=None):
        """Sync preview scroll position to match the editor (proportional)."""
        sb = self.editor.verticalScrollBar()
        maximum = sb.maximum()
        ratio = (sb.value() / maximum) if maximum > 0 else 0.0
        self.preview.page().runJavaScript(
            f"(function(){{var h=document.body.scrollHeight-window.innerHeight;"
            f"if(h>0)window.scrollTo(0,{ratio:.6f}*h);}})();"
        )

    # ── theme / font size

    def applyTheme(self, dark: bool):
        self._dark = dark
        self.editor.applyTheme(dark)
        self.reloadPreview()

    def applyFontSize(self, size: int):
        self._font_size = size
        font = self.editor.font()
        font.setPointSize(size)
        self.editor.setFont(font)
        self.editor.setTabStopDistance(
            self.editor.fontMetrics().horizontalAdvance(" ") * 2
        )
        self.preview.page().runJavaScript(f"applyFontSize({size});")

    # ── file operations

    def loadFile(self, path: str, encoding: str = None) -> bool:
        while not _share_responds(path):
            if not self._askUnreachable(path, "開け", allow_save_as=False):
                return False
        try:
            if encoding is None:
                with open(path, 'rb') as f:
                    raw = f.read()
                encoding = _detect_encoding(raw, last_used=self._encoding)
                if encoding is None:
                    encoding = self._promptEncodingChoice(path)
            content, newline = _read_text_file(path, encoding)
        except OSError as e:
            # A dropped network share raises here; showing it beats an
            # unhandled exception inside a Qt slot.
            QMessageBox.warning(
                self, "読み込みエラー",
                f"「{Path(path).name}」を読み込めませんでした。\n\n{e}",
            )
            return False
        self._encoding = encoding
        self._newline = newline
        if self._file and self._file in self._watcher.files():
            self._watcher.removePath(self._file)
        self._file = path
        self._modified = False
        self.editor.setPlainText(content)
        self._modified = False
        self._recordDiskStamp()
        self._change_bar.hide()
        self._refreshTitle()
        return True

    def _promptEncodingChoice(self, path: str) -> str:
        """Ask the user for the file's encoding when auto-detection fails."""
        labels = [label for _, label in ENCODINGS]
        keys = [key for key, _ in ENCODINGS]
        item, ok = QInputDialog.getItem(
            self, "文字コードを選択",
            f"「{Path(path).name}」の文字コードを自動判定できませんでした。\n"
            f"文字コードを選択してください。",
            labels, 0, False,
        )
        return keys[labels.index(item)] if ok else "utf-8"

    def saveFile(self) -> bool:
        """Save to current path. Returns False if no path is set or saving failed."""
        if not self._file:
            return False
        text = self.editor.toPlainText()
        if self._newline == "CRLF":
            text = text.replace("\n", "\r\n")
        try:
            data = text.encode(self._encoding)
        except UnicodeEncodeError as e:
            QMessageBox.warning(
                self, "保存エラー",
                f"現在の文字コード（{_ENCODING_LABELS.get(self._encoding, self._encoding)}）"
                f"では保存できない文字が含まれています。\n"
                f"文字コードを UTF-8 に変更するか、該当の文字を編集してください。\n\n"
                f"詳細: {e}",
            )
            return False
        while not _share_responds(self._file):
            self._setOffline(True)
            answer = self._askUnreachable(self._file, "保存でき", allow_save_as=True)
            if answer == "save_as":
                return self._saveAsLocal()
            if not answer:
                return False
        self._saving = True
        try:
            with open(self._file, 'wb') as f:
                f.write(data)
        except OSError as e:
            self._saving = False
            QMessageBox.warning(
                self, "保存エラー",
                f"「{Path(self._file).name}」を保存できませんでした。\n\n{e}",
            )
            return False
        # Record what we just wrote before clearing the flag: the watcher's
        # signal arrives later, through the event loop, so the flag alone
        # cannot tell our own save apart from someone else's.
        # Some editors replace the file (unlink + create), so the watch is
        # re-armed here; re-evaluating _watch_enabled also arms it after
        # "Save As", where the tab gets a path for the first time.
        self._recordDiskStamp()
        self._saving = False
        self._modified = False
        self._change_bar.hide()
        self._refreshTitle()
        return True

    # ── external change detection / reload

    def _ensureWatched(self):
        """(Re-)register the current file with the watcher.

        Qt drops the watch when a file is removed, which is what an editor
        doing an atomic save (write temp + rename) looks like, so the watch has
        to be re-armed or no further change is ever reported.
        """
        if not self._file or not self._watch_enabled:
            return
        if self._file not in self._watcher.files():
            self._watcher.addPath(self._file)

    def _askUnreachable(self, path: str, verb: str, allow_save_as: bool):
        """Tell the user the share does not answer. Returns "retry" (truthy),
        "save_as" (only when *allow_save_as*), or "" for cancel."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("接続先が応答しません")
        box.setText(f"接続先が応答しないため、「{Path(path).name}」を{verb}ません。")
        box.setInformativeText(
            "ネットワークや共有先のコンピューターの状態を確認してください。"
            + ("\n編集内容は「別の場所に保存」でローカルに残せます。" if allow_save_as else ""))
        retry = box.addButton("再試行", QMessageBox.ButtonRole.AcceptRole)
        save_as = (box.addButton("別の場所に保存…", QMessageBox.ButtonRole.ActionRole)
                   if allow_save_as else None)
        cancel = box.addButton("キャンセル", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(retry)
        box.setEscapeButton(cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked is retry:
            return "retry"
        if save_as is not None and clicked is save_as:
            return "save_as"
        return ""

    def _saveAsLocal(self) -> bool:
        """Save under a new path, the dialog starting in a local folder.

        Starting next to the current file would make the file dialog itself
        hang on the share that does not answer.
        """
        docs = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.DocumentsLocation)
        default = str(Path(docs) / Path(self._file).name)
        path, _ = QFileDialog.getSaveFileName(
            self, "別の場所に保存", default,
            "Markdown Files (*.md *.markdown);;Text Files (*.txt);;All Files (*)",
        )
        if not path:
            return False
        old = self._file
        self._file = path
        if not self.saveFile():
            self._file = old
            return False
        self.savedAs.emit(path)
        return True

    def _recordDiskStamp(self):
        """Note the stamp of what we just read or wrote, and arm the watcher.

        Bumping the token discards a background stat() that started before
        this point: its stamp is older than ours and would look like an
        external change.
        """
        self._stat_token += 1
        self._setOffline(False)
        self._disk_stamp = _file_stamp(self._file)
        self._watch_enabled = not _is_remote_path(self._file)
        self._ensureWatched()

    def checkExternalChange(self):
        """Poll the file's stamp and report a change. Costs a single stat().

        A local file is stat'ed here. A network file is stat'ed on a worker
        thread, because a server that went away (shut down, unplugged) can
        block the call for minutes; the result arrives in _onStatDone. At most
        one such stat() per tab is in flight, so a dead server never piles up
        threads.
        """
        if not self._file or self._saving:
            return
        if self._watch_enabled:
            self._applyStamp(_file_stamp(self._file))
            return
        if self._stat_busy:
            return
        self._stat_busy = True
        token, path = self._stat_token, self._file
        QTimer.singleShot(_EXTCHECK_OFFLINE_MS, self,
                          lambda: self._onStatSlow(token))
        threading.Thread(target=self._statWorker, args=(token, path),
                         daemon=True).start()

    def _statWorker(self, token: int, path: str):
        # Runs on a worker thread: may block for as long as the share hangs.
        stamp = _file_stamp(path)
        try:
            self._statDone.emit((token, path, stamp))
        except RuntimeError:
            pass   # the tab was closed while the call was blocked

    def _onStatSlow(self, token: int):
        if self._stat_busy and token == self._stat_token:
            self._setOffline(True)

    def _onStatDone(self, result):
        token, path, stamp = result
        self._stat_busy = False
        if token != self._stat_token or path != self._file:
            return   # we saved / reloaded / switched files meanwhile
        if stamp is not None:
            self._setOffline(False)
        self._applyStamp(stamp)

    def _setOffline(self, offline: bool):
        if self._offline != offline:
            self._offline = offline
            self.offlineChanged.emit(offline)

    def _applyStamp(self, stamp):
        if stamp is None:
            # Deleted, or the share is offline — keep the buffer as it is.
            return
        self._ensureWatched()
        if self._disk_stamp is None:
            self._disk_stamp = stamp
            return
        if stamp == self._disk_stamp:
            return
        self._disk_stamp = stamp
        self._onExternalChangeDetected()

    def _onExternalFileChange(self, path: str):
        if path != self._file:
            return
        # Verify against the stamp rather than trusting the signal: it also
        # fires for our own saves and for truncate-then-write sequences.
        self.checkExternalChange()

    def _onExternalChangeDetected(self):
        if _EXTERNAL_CHANGE_ACTION == "auto" and not self._modified:
            self.reloadFromDisk()
            return
        self._change_bar.notify(self._modified)
        self.externalChanged.emit(self._file)

    def reloadFromDisk(self, encoding: str = None) -> bool:
        """Re-read the current file, keeping the cursor and scroll position."""
        if not self._file:
            return False
        enc = encoding or self._encoding
        while not _share_responds(self._file):
            self._setOffline(True)
            if not self._askUnreachable(self._file, "再読み込みでき", allow_save_as=False):
                return False
        try:
            content, newline = _read_text_file(self._file, enc)
        except OSError as e:
            QMessageBox.warning(
                self, "再読み込みエラー",
                f"「{Path(self._file).name}」を読み込めませんでした。\n\n{e}",
            )
            return False

        cursor = self.editor.textCursor()
        line, col = cursor.blockNumber(), cursor.columnNumber()
        scroll = self.editor.verticalScrollBar().value()

        self._encoding = enc
        self._newline = newline
        self.editor.setPlainText(content)
        self._modified = False

        doc = self.editor.document()
        block = doc.findBlockByNumber(min(line, doc.blockCount() - 1))
        c = self.editor.textCursor()
        c.setPosition(block.position() + min(col, max(block.length() - 1, 0)))
        self.editor.setTextCursor(c)
        # The scrollbar range is only valid once the new document is laid out.
        QTimer.singleShot(0, lambda: self.editor.verticalScrollBar().setValue(
            min(scroll, self.editor.verticalScrollBar().maximum())))

        self._recordDiskStamp()
        self._change_bar.hide()
        self._refreshTitle()
        self.reloaded.emit(self._file)
        return True

    # ── insert

    def insert(self, kind: str):
        c = self.editor.textCursor()
        sel = c.selectedText()

        def wrap(w, placeholder):
            text = sel if sel else placeholder
            c.insertText(f"{w}{text}{w}")
            if not sel:
                pos = c.position()
                c.setPosition(pos - len(w) - len(text))
                c.setPosition(pos - len(w), QTextCursor.MoveMode.KeepAnchor)
                self.editor.setTextCursor(c)

        def prefix(p):
            c.movePosition(QTextCursor.MoveOperation.StartOfLine)
            c.insertText(p)

        if kind == "heading1":      prefix("# ")
        elif kind == "heading2":    prefix("## ")
        elif kind == "heading3":    prefix("### ")
        elif kind == "bold":        wrap("**", "太字")
        elif kind == "italic":      wrap("*",  "斜体")
        elif kind == "strikethrough": wrap("~~", "テキスト")
        elif kind == "inlinecode":  wrap("`",  "code")
        elif kind == "ul":          prefix("- ")
        elif kind == "ol":          prefix("1. ")
        elif kind == "blockquote":  prefix("> ")
        elif kind == "hr":          c.insertText("\n---\n")
        elif kind == "link":
            if sel:
                c.insertText(f"[{sel}](https://example.com)")
            else:
                c.insertText("[リンクテキスト](https://example.com)")
        elif kind == "codeblock":
            body = sel if sel else "code"
            c.insertText(f"```\n{body}\n```")
        elif kind == "mermaid":
            c.insertText("```mermaid\ngraph TD\n  A[Start] --> B[End]\n```")
        elif kind == "plantuml":
            c.insertText("```plantuml\nA -> B : Hello\nB --> A : World\n```")
        elif kind == "table":
            c.insertText(
                "| 列1 | 列2 | 列3 |\n"
                "|-----|-----|-----|\n"
                "| セル | セル | セル |\n"
            )
        self.editor.setFocus()

    # ── table format

    def formatTable(self):
        """Align the Markdown table that contains the cursor."""
        doc = self.editor.document()
        cursor = self.editor.textCursor()

        # Walk backward to the first row of the table
        b = cursor.block()
        while b.isValid() and re.match(r'^\s*\|', b.text()):
            b = b.previous()
        start_block = b.next() if b.isValid() and not re.match(r'^\s*\|', b.text()) else b

        if not start_block.isValid() or not re.match(r'^\s*\|', start_block.text()):
            return  # cursor is not inside a table

        # Walk forward to the last row of the table
        b = start_block
        while b.isValid() and re.match(r'^\s*\|', b.text()):
            b = b.next()
        end_block = b.previous()

        if start_block.blockNumber() > end_block.blockNumber():
            return

        # Collect raw rows
        rows, b = [], start_block
        while b.isValid() and b.blockNumber() <= end_block.blockNumber():
            rows.append(b.text())
            b = b.next()

        def parse_row(line: str):
            line = line.strip()
            if line.startswith('|'):
                line = line[1:]
            if line.endswith('|'):
                line = line[:-1]
            return [cell.strip() for cell in line.split('|')]

        parsed = [parse_row(r) for r in rows]
        num_cols = max(len(r) for r in parsed)
        for r in parsed:
            while len(r) < num_cols:
                r.append('')

        # Detect separator row (index 1) and compute column widths
        def is_sep_cell(s: str) -> bool:
            return bool(re.match(r'^:?-+:?$', s)) or s == ''

        sep_idx = 1 if len(parsed) > 1 and all(is_sep_cell(c) for c in parsed[1]) else -1

        col_widths = [3] * num_cols  # minimum 3 chars
        for ri, r in enumerate(parsed):
            for ci, cell in enumerate(r):
                if ri == sep_idx:
                    continue
                col_widths[ci] = max(col_widths[ci], len(cell))

        # Rebuild rows with padding
        new_rows = []
        for ri, r in enumerate(parsed):
            cells = []
            for ci, cell in enumerate(r):
                w = col_widths[ci]
                if ri == sep_idx:
                    c_str = cell if cell else '-' * w
                    if c_str.startswith(':') and c_str.endswith(':'):
                        cells.append(':' + '-' * (w - 2) + ':')
                    elif c_str.startswith(':'):
                        cells.append(':' + '-' * (w - 1))
                    elif c_str.endswith(':'):
                        cells.append('-' * (w - 1) + ':')
                    else:
                        cells.append('-' * w)
                else:
                    cells.append(cell.ljust(w))
            new_rows.append('| ' + ' | '.join(cells) + ' |')

        # Replace the table text in the document
        tc = self.editor.textCursor()
        tc.setPosition(start_block.position())
        tc.setPosition(
            end_block.position() + end_block.length() - 1,
            QTextCursor.MoveMode.KeepAnchor,
        )
        tc.insertText('\n'.join(new_rows))
        self.editor.setTextCursor(tc)
        self.editor.setFocus()

    # ── search

    def showSearch(self):
        if self._search_dlg is None:
            self._search_dlg = SearchDialog(self.editor, self.preview, self)
        self._search_dlg.popup()

    # ── permissions

    def _grantPermission(self, url, feature):
        self.preview.page().setFeaturePermission(
            url, feature, QWebEnginePage.PermissionPolicy.PermissionGrantedByUser
        )

    # ── cleanup

    def cleanup(self):
        self._preview_timer.stop()
        renderer = _puml_renderer()
        renderer.cancel(id(self))
        try:
            renderer.updated.disconnect(self._onPumlUpdated)
        except (RuntimeError, TypeError):
            pass
        self._stat_token += 1   # a stat() still blocked on a share is ignored
        watched = self._watcher.files()
        if watched:
            self._watcher.removePaths(watched)
        if self._tmp_html and os.path.exists(self._tmp_html):
            os.unlink(self._tmp_html)
        self._tmp_html = None


# ── MarkdownEditor ────────────────────────────────────────────────────────────

class MarkdownEditor(QMainWindow):
    def __init__(self, initial_file=None):  # type: (str | None) -> None
        super().__init__()
        self._dark = False
        self._font_size = 14
        config_dir = Path(QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.AppConfigLocation))
        config_dir.mkdir(parents=True, exist_ok=True)
        self._settings = QSettings(
            str(config_dir / "settings.ini"), QSettings.Format.IniFormat)
        self._last_dir = self._settings.value("last_dir", str(Path.home()))
        self._recent_files: list[str] = json.loads(
            self._settings.value("recent_files", "[]")
        )
        self._visible_dot_entries: list[str] = json.loads(
            self._settings.value("visible_dot_entries", "[]")
        )
        self._bookmarks: list[str] = json.loads(
            self._settings.value("bookmarks", "[]")
        )
        # Root folders of the file tree from the last session. They are read
        # only when the tree is first shown (see _showFileTree), so a hidden
        # tree never reaches out to a network share at start-up.
        self._restore_roots: list[str] = json.loads(
            self._settings.value("tree_roots", "[]")
        )
        tree_visible = self._settings.value("tree_visible", False, type=bool)
        # Manual rendering is the default on Windows, where JVM start-up is
        # slow. Rendering no longer blocks the GUI thread (see _PumlRenderer),
        # but auto mode still starts a JVM after each pause in typing.
        _apply_puml_settings(
            self._settings.value("puml_jvm_mem",      "1g"),
            int(self._settings.value("puml_limit_size", 32768)),
            self._settings.value("puml_render_mode",
                                 "manual" if os.name == "nt" else "auto"),
            int(self._settings.value("png_default_scale", 2)),
        )
        _apply_external_settings(
            self._settings.value("external_change_action", "notify"))

        self._outline_timer = QTimer(singleShot=True, interval=300)
        # Saved roots replace the tree's follow-the-current-file behaviour,
        # just as a folder opened by hand does.
        self._folder_manually_set = bool(self._restore_roots)

        # Polling backstop for external changes: QFileSystemWatcher misses them
        # on network shares, and a single stat() per tick is cheap.
        self._extcheck_timer = QTimer(self, interval=_EXTCHECK_INTERVAL_MS)
        self._extcheck_timer.timeout.connect(self._checkExternalChanges)
        self._extcheck_timer.start()

        self._initUI()
        self._applyTheme()  # also calls reloadPreview on the first tab
        self.setAcceptDrops(True)

        # All previews share the default profile, so connect once per window —
        # a per-tab connection opened one save dialog per open tab.
        QWebEngineProfile.defaultProfile().downloadRequested.connect(
            self._onDownloadRequested)

        if initial_file and Path(initial_file).exists():
            self._loadFileIntoTab(self._curTab(), initial_file)
        if tree_visible:
            # After the window is up, so the folders are read behind it.
            QTimer.singleShot(0, self._showFileTree)
        # else the first tab already has _DEFAULT_MD

    # ── Drag & Drop

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            urls = event.mimeData().urls()
            if any(u.isLocalFile() for u in urls):
                event.acceptProposedAction()
                return
        event.ignore()

    def dropEvent(self, event):
        for url in event.mimeData().urls():
            if url.isLocalFile():
                path = url.toLocalFile()
                p = Path(path)
                if p.is_file():
                    self._setLastDir(str(p.parent))
                    self._openOrSwitchToFile(path)
        event.acceptProposedAction()

    # ── UI construction

    def _initUI(self):
        self.setWindowTitle("Markdown Editor")
        self.resize(1280, 800)

        central = QWidget()
        self.setCentralWidget(central)
        vbox = QVBoxLayout(central)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)

        self._buildToolbar()

        # Outline dock (left side, hidden by default)
        self._outline = OutlinePanel()
        self._outline.jumpTo.connect(self._jumpToLine)
        self._outline_dock = QDockWidget(self)
        self._outline_dock.setObjectName("outline-dock")
        self._outline_dock.setTitleBarWidget(QWidget(self._outline_dock))  # hide title bar
        self._outline_dock.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea
        )
        self._outline_dock.setWidget(self._outline)
        self._outline_dock.setMinimumWidth(180)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self._outline_dock)
        self._outline_dock.hide()
        self._outline_timer.timeout.connect(self._updateOutline)

        # File tree dock (left side, hidden by default) — an "OPEN EDITORS"
        # list sits above the folder tree, VSCode-style, so it stays clear
        # which files are open even when many tabs are open at once.
        self._open_editors = OpenEditorsPanel()
        self._open_editors.activateTab.connect(self._activateOpenEditor)
        self._open_editors.closeTab.connect(self._closeTab)

        self._file_tree = FileTreePanel()
        self._file_tree.setVisibleDotEntries(self._visible_dot_entries)
        self._file_tree.openFile.connect(self._openOrSwitchToFile)
        self._file_tree.requestOpenFolder.connect(self._openFolder)
        self._file_tree.rootsChanged.connect(self._saveTreeRoots)
        self._file_tree.bookmarkToggled.connect(self._toggleBookmark)
        self._file_tree.setBookmarkedPaths(self._bookmarks)
        self._file_tree.setBookmarkMenu(self._bookmark_menu)   # built by _buildToolbar

        sidebar_splitter = QSplitter(Qt.Orientation.Vertical)
        sidebar_splitter.addWidget(self._open_editors)
        sidebar_splitter.addWidget(self._file_tree)
        sidebar_splitter.setStretchFactor(0, 0)
        sidebar_splitter.setStretchFactor(1, 1)
        sidebar_splitter.setSizes([120, 400])

        self._file_tree_dock = QDockWidget(self)
        self._file_tree_dock.setObjectName("filetree-dock")
        self._file_tree_dock.setTitleBarWidget(QWidget(self._file_tree_dock))
        self._file_tree_dock.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea
        )
        self._file_tree_dock.setWidget(sidebar_splitter)
        self._file_tree_dock.setMinimumWidth(200)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self._file_tree_dock)
        self._file_tree_dock.hide()

        # Tab widget
        self.tabs = QTabWidget()
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.setObjectName("editor-tabs")
        self.tabs.tabBar().setExpanding(False)
        self.tabs.tabCloseRequested.connect(self._closeTab)
        self.tabs.currentChanged.connect(self._onTabChanged)
        self.tabs.tabBar().tabMoved.connect(lambda *_: self._refreshOpenEditors())

        # "+" new-tab button at the right corner of the tab bar
        new_tab_btn = QToolButton()
        new_tab_btn.setText("+")
        new_tab_btn.setToolTip("新しいタブ (Ctrl+T)")
        new_tab_btn.clicked.connect(self._newTab)
        new_tab_btn.setObjectName("new-tab-btn")
        self.tabs.setCornerWidget(new_tab_btn, Qt.Corner.TopRightCorner)

        vbox.addWidget(self.tabs)
        self._buildStatusBar()

        # Add the first tab (with welcome text)
        self._addTab(initial_content=_DEFAULT_MD)

    def _buildToolbar(self):
        tb1 = QToolBar("ファイルツールバー")
        tb1.setMovable(False)
        tb1.setObjectName("main-tb")
        self.addToolBar(tb1)

        def act(tb, label, tip, cb, shortcut=None):
            a = QAction(label, self)
            a.setToolTip(tip)
            a.triggered.connect(cb)
            if shortcut:
                a.setShortcut(QKeySequence(shortcut))
            tb.addAction(a)
            return a

        # File menu
        file_menu = QMenu(self)
        file_menu.addAction("📄  New Tab",   self._newTab).setShortcut(QKeySequence("Ctrl+T"))
        file_menu.addAction("📂  Open",      self._openFile).setShortcut(QKeySequence("Ctrl+O"))
        file_menu.addAction("📁  フォルダを開く", self._openFolder).setShortcut(QKeySequence("Ctrl+Shift+K"))
        # Recent files submenu — populated dynamically when the menu opens
        self._recent_menu = QMenu("🕐  最近使ったファイル", file_menu)
        file_menu.addMenu(self._recent_menu)
        self._recent_menu.aboutToShow.connect(self._buildRecentMenu)
        # Bookmarked folders — also offered by the ★ button above the file tree
        self._bookmark_menu = QMenu("★  ブックマーク", file_menu)
        self._bookmark_menu.setToolTipsVisible(True)
        file_menu.addMenu(self._bookmark_menu)
        self._bookmark_menu.aboutToShow.connect(self._buildBookmarkMenu)
        file_menu.addSeparator()
        self._reloadMenuAct = QAction("🔄  再読み込み", self)
        self._reloadMenuAct.setShortcuts([QKeySequence("F5"), QKeySequence("Ctrl+R")])
        self._reloadMenuAct.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        self._reloadMenuAct.triggered.connect(self._reloadCurrentFile)
        self.addAction(self._reloadMenuAct)  # keep the shortcut alive while the menu is closed
        file_menu.addAction(self._reloadMenuAct)
        file_menu.addSeparator()
        file_menu.addAction("💾  Save",      self._saveFile).setShortcut(QKeySequence("Ctrl+S"))
        file_menu.addAction("💾  Save As…",  self._saveFileAs)
        file_menu.addSeparator()
        file_menu.addAction("📋  パスをコピー", self._copyFilePath).setShortcut(QKeySequence("Ctrl+Shift+C"))
        file_menu.addSeparator()
        file_menu.addAction("📑  Export PDF…", self._exportPdf).setShortcut(QKeySequence("Ctrl+Shift+E"))
        file_menu.addAction("🖨  Print…",      self._printDoc).setShortcut(QKeySequence("Ctrl+P"))
        file_menu.addSeparator()
        file_menu.addAction("✖  Close Tab",  self._closeCurrentTab).setShortcut(QKeySequence("Ctrl+W"))
        file_menu.addSeparator()
        file_menu.addAction("⚙  Settings…",  self._showSettings)

        self._file_btn = QToolButton()
        self._file_btn.setText("File ▾")
        self._file_btn.setObjectName("file-btn")
        self._file_btn.setMenu(file_menu)
        self._file_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        tb1.addWidget(self._file_btn)

        tb1.addSeparator()
        # No shortcut here: reload_act above already owns F5 / Ctrl+R
        # application-wide, and a second action with the same key would make
        # the shortcut ambiguous.
        self._reloadAct = act(tb1, "🔄", "再読み込み (F5)", self._reloadCurrentFile)

        tb1.addSeparator()
        self._themeAct = act(tb1, "☀", "テーマ切り替え", self._toggleTheme)
        act(tb1, "🔍", "検索・置換 (Ctrl+F)", self._showSearch, "Ctrl+F")
        self._outlineAct = act(tb1, "≡", "アウトライン (Ctrl+Shift+O)", self._toggleOutline, "Ctrl+Shift+O")
        self._filetreeAct = act(tb1, "📁", "ファイルツリー (Ctrl+Shift+F)", self._toggleFileTree, "Ctrl+Shift+F")

        tb1.addSeparator()
        act(tb1, "A−", "文字を小さく", self._fontSizeDown)
        self._fontSizeLabel = QLabel(f"{self._font_size}px")
        self._fontSizeLabel.setObjectName("font-size-label")
        self._fontSizeLabel.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._fontSizeLabel.setFixedWidth(36)
        tb1.addWidget(self._fontSizeLabel)
        act(tb1, "A+", "文字を大きく", self._fontSizeUp)

        # ── 2nd row: edit actions
        self.addToolBarBreak(Qt.ToolBarArea.TopToolBarArea)
        tb2 = QToolBar("編集ツールバー")
        tb2.setMovable(False)
        tb2.setObjectName("edit-tb")
        self.addToolBar(tb2)

        act(tb2, "H1", "見出し 1",              lambda: self._insert("heading1"))
        act(tb2, "H2", "見出し 2",              lambda: self._insert("heading2"))
        act(tb2, "H3", "見出し 3",              lambda: self._insert("heading3"))
        tb2.addSeparator()
        act(tb2, "B",        "太字 (Ctrl+B)",   lambda: self._insert("bold"),      "Ctrl+B")
        act(tb2, "I",        "斜体 (Ctrl+I)",   lambda: self._insert("italic"),    "Ctrl+I")
        act(tb2, "~~",       "打ち消し線",       lambda: self._insert("strikethrough"))
        act(tb2, "`",        "インラインコード", lambda: self._insert("inlinecode"))
        tb2.addSeparator()
        act(tb2, "• List",   "箇条書き",         lambda: self._insert("ul"))
        act(tb2, "1. List",  "番号付きリスト",   lambda: self._insert("ol"))
        act(tb2, "> Quote",  "引用",             lambda: self._insert("blockquote"))
        act(tb2, "``` Code", "コードブロック",   lambda: self._insert("codeblock"))
        act(tb2, "Mermaid",  "Mermaid ダイアグラム",  lambda: self._insert("mermaid"))
        act(tb2, "PlantUML", "PlantUML ダイアグラム", lambda: self._insert("plantuml"))
        tb2.addSeparator()
        self._puml_render_btn = act(tb2, "▶ Render", "PlantUML を今すぐレンダリング (手動モード)", self._renderPuml)
        self._puml_render_btn.setVisible(_PUML_RENDER_MODE == "manual")
        tb2.addSeparator()
        act(tb2, "Table",    "テーブル",                    lambda: self._insert("table"))
        act(tb2, "≡T",      "テーブル整形 (Ctrl+Shift+T)", self._formatTable, "Ctrl+Shift+T")
        act(tb2, "Link",     "リンク (Ctrl+K)",             lambda: self._insert("link"), "Ctrl+K")
        act(tb2, "---",      "水平線",                      lambda: self._insert("hr"))

    def _buildStatusBar(self):
        sb = self.statusBar()
        sb.setObjectName("statusbar")
        self._lnColLbl = QLabel("Ln 1, Col 1")
        self._wordsLbl = QLabel("0 words")
        self._charsLbl = QLabel("0 chars")
        self._encodingLbl = ClickableLabel(_ENCODING_LABELS["utf-8"])
        self._encodingLbl.setCursor(Qt.CursorShape.PointingHandCursor)
        self._encodingLbl.setToolTip("クリックして文字コードを変更")
        self._encodingLbl.clicked.connect(self._showEncodingMenu)
        self._newlineLbl = ClickableLabel("LF")
        self._newlineLbl.setCursor(Qt.CursorShape.PointingHandCursor)
        self._newlineLbl.setToolTip("クリックして改行コードを変更")
        self._newlineLbl.clicked.connect(self._showNewlineMenu)
        versions = _load_versions()
        mermaid_ver = versions.get("mermaid", "?")
        plantuml_ver = versions.get("plantuml", "?")
        elk_ver = versions.get("elkjs", "?")
        import PySide6
        py_ver = ".".join(str(v) for v in sys.version_info[:3])
        ps6_ver = PySide6.__version__
        ver_badge = QLabel(f"mermaid v{mermaid_ver}  |  elkjs v{elk_ver}  |  plantuml v{plantuml_ver}")
        ver_badge.setObjectName("ver-badge")
        ver_badge.setToolTip(
            f"Python {py_ver}  |  PySide6 {ps6_ver}\n"
            f"mermaid {mermaid_ver}  |  elkjs {elk_ver}  |  plantuml {plantuml_ver}"
        )
        app_badge = QLabel("● Standalone")
        app_badge.setObjectName("app-badge")
        sb.addWidget(self._lnColLbl)
        sb.addWidget(QLabel("|"))
        sb.addWidget(self._wordsLbl)
        sb.addWidget(QLabel("|"))
        sb.addWidget(self._charsLbl)
        sb.addWidget(QLabel("|"))
        sb.addWidget(self._encodingLbl)
        sb.addWidget(QLabel("|"))
        sb.addWidget(self._newlineLbl)
        sb.addPermanentWidget(ver_badge)
        sb.addPermanentWidget(app_badge)

    # ── PlantUML manual render

    def _renderPuml(self):
        if _PUML_FAIL_HTML is not None:
            _puml_reset_detection()   # last detection failed: look for PlantUML again
        _PUML_CACHE.clear()
        tab = self._curTab()
        if tab:
            tab._updatePreview(force_puml=True)

    # ── Settings dialog

    def _showSettings(self):
        MEM_OPTIONS  = ["512m", "1g", "2g", "4g"]
        SIZE_OPTIONS = [4096, 8192, 16384, 32768, 65536]

        dlg = QDialog(self)
        dlg.setWindowTitle("Settings")
        dlg.setMinimumWidth(320)
        form = QFormLayout(dlg)

        mem_box = QComboBox()
        mem_box.addItems(MEM_OPTIONS)
        mem_box.setCurrentText(_JVM_MEM if _JVM_MEM in MEM_OPTIONS else "1g")
        form.addRow("JVM ヒープメモリ (-Xmx):", mem_box)

        size_box = QComboBox()
        for s in SIZE_OPTIONS:
            size_box.addItem(str(s), s)
        cur_idx = size_box.findData(_PUML_SIZE)
        if cur_idx >= 0:
            size_box.setCurrentIndex(cur_idx)
        form.addRow("図サイズ上限 (px):", size_box)

        mode_box = QComboBox()
        mode_box.addItem("自動（編集時に自動レンダリング）", "auto")
        mode_box.addItem("手動（▶ Render ボタン押下時のみ）", "manual")
        cur_mode_idx = mode_box.findData(_PUML_RENDER_MODE)
        if cur_mode_idx >= 0:
            mode_box.setCurrentIndex(cur_mode_idx)
        form.addRow("レンダリングモード:", mode_box)

        png_box = QComboBox()
        for label, val in [("1×（等倍）", 1), ("2×（デフォルト）", 2), ("4×（高解像度）", 4), ("8×（最高解像度）", 8)]:
            png_box.addItem(label, val)
        cur_png_idx = png_box.findData(_PNG_DEFAULT_SCALE)
        if cur_png_idx >= 0:
            png_box.setCurrentIndex(cur_png_idx)
        form.addRow("PNG デフォルト解像度:", png_box)

        ext_box = QComboBox()
        ext_box.addItem("通知のみ（バナーから再読み込み）", "notify")
        ext_box.addItem("自動で再読み込み（未変更のときだけ）", "auto")
        cur_ext_idx = ext_box.findData(_EXTERNAL_CHANGE_ACTION)
        if cur_ext_idx >= 0:
            ext_box.setCurrentIndex(cur_ext_idx)
        ext_box.setToolTip(
            "他のエディタでファイルが変更されたときの動作。\n"
            "未保存の変更があるときは、どちらの設定でも自動上書きはしません。")
        form.addRow("外部変更時の動作:", ext_box)

        dot_edit = QLineEdit(", ".join(self._visible_dot_entries))
        dot_edit.setPlaceholderText(".obsidian, .templates")
        dot_edit.setToolTip("ファイルツリーに表示する「.」始まりのフォルダ／ファイル名（カンマ区切り）")
        form.addRow("表示するドット項目:", dot_edit)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        form.addRow(btns)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        mem       = mem_box.currentText()
        size      = size_box.currentData()
        mode      = mode_box.currentData()
        png_scale = png_box.currentData()
        _apply_puml_settings(mem, size, mode, png_scale)
        self._settings.setValue("puml_jvm_mem",      mem)
        self._settings.setValue("puml_limit_size",   size)
        self._settings.setValue("puml_render_mode",  mode)
        self._settings.setValue("png_default_scale", png_scale)
        ext_action = ext_box.currentData()
        _apply_external_settings(ext_action)
        self._settings.setValue("external_change_action", ext_action)
        self._visible_dot_entries = [
            n if n.startswith('.') else f".{n}"
            for n in (s.strip() for s in dot_edit.text().split(","))
            if n.strip()
        ]
        self._settings.setValue("visible_dot_entries", json.dumps(self._visible_dot_entries))
        self._file_tree.setVisibleDotEntries(self._visible_dot_entries)
        self._puml_render_btn.setVisible(mode == "manual")
        # Update the JS global in all open tabs without reloading the page
        for i in range(self.tabs.count()):
            tab = self.tabs.widget(i)
            tab.preview.page().runJavaScript(f"window._defaultPngScale = {png_scale};")

    # ── Tab management

    def _curTab(self):
        return self.tabs.currentWidget()  # type: EditorTab

    def _addTab(self, file_path=None, initial_content=None):
        """Create a new EditorTab, add it to the tab widget, and return it."""
        tab = EditorTab(dark=self._dark, font_size=self._font_size)
        tab.titleChanged.connect(lambda title, t=tab: self._onTabTitleChanged(t, title))
        tab.externalChanged.connect(self._onTabExternalChanged)
        tab.reloaded.connect(self._onTabReloaded)
        tab.offlineChanged.connect(
            lambda offline, t=tab: self._onTabOfflineChanged(t, offline))
        tab.savedAs.connect(self._onTabSavedAs)
        tab.editor.cursorPositionChanged.connect(self._updateStatus)
        tab.editor.textChanged.connect(self._updateStatus)
        tab.editor.textChanged.connect(lambda t=tab: self._onTabTextChanged(t))

        if file_path:
            idx = self.tabs.addTab(tab, Path(file_path).name)
            self.tabs.setCurrentIndex(idx)
            tab.applyTheme(self._dark)
            self._loadFileIntoTab(tab, file_path)
        else:
            idx = self.tabs.addTab(tab, "untitled.md")
            self.tabs.setCurrentIndex(idx)
            tab.applyTheme(self._dark)
            if initial_content:
                tab.editor.setPlainText(initial_content)
                tab._modified = False

        self._refreshOpenEditors()
        return tab

    def _activateOpenEditor(self, idx: int):
        self.tabs.setCurrentIndex(idx)

    def _refreshOpenEditors(self):
        """Rebuild the OPEN EDITORS list to match the current tabs."""
        n = self.tabs.count()
        names = [
            Path(self.tabs.widget(i)._file).name if self.tabs.widget(i)._file else "untitled.md"
            for i in range(n)
        ]
        dup_names = {name for name in names if names.count(name) > 1}

        entries = []
        for i in range(n):
            tab = self.tabs.widget(i)
            title = tab.tabTitle()
            # Paths are already absolute when the tab is opened; resolve() here
            # would hit the filesystem once per tab on every refresh.
            if names[i] in dup_names and tab._file:
                title += f"  —  {Path(tab._file).parent.name}"
            tooltip = tab._file or "未保存のファイル"
            entries.append((title, tooltip))
        self._open_editors.refresh(entries, self.tabs.currentIndex())

    def _onTabTitleChanged(self, tab, title):
        idx = self.tabs.indexOf(tab)
        if idx >= 0:
            self.tabs.setTabText(idx, title)
        if tab is self._curTab():
            self.setWindowTitle(f"Markdown Editor — {title}")
            self._updateReloadAction()
        self._refreshOpenEditors()

    def _updateReloadAction(self):
        """Reload only makes sense once the tab is backed by a file on disk."""
        enabled = bool(self._curTab() and self._curTab()._file)
        self._reloadAct.setEnabled(enabled)
        self._reloadMenuAct.setEnabled(enabled)

    def _onTabChanged(self, idx):
        tab = self.tabs.widget(idx)
        if tab:
            # Only the active tab is polled, so catch up on switching to one.
            tab.checkExternalChange()
            self._updateExtcheckInterval()
            self.setWindowTitle(f"Markdown Editor — {tab.tabTitle()}")
            self._updateReloadAction()
            self._updateStatus()
            self._updateOutline()
            self._updateFileTreeRoot()
            self._refreshOpenEditors()

    def _newTab(self):
        self._addTab()

    def _closeTab(self, idx):
        tab = self.tabs.widget(idx)
        if not self._confirmDiscard(tab):
            return
        tab.cleanup()
        self.tabs.removeTab(idx)
        # removeTab() only detaches the page; without this the tab — and its
        # QWebEngineView renderer process (~200 MB) — lives until app exit.
        tab.deleteLater()
        if self.tabs.count() == 0:
            self._addTab()  # always keep at least one tab; refreshes the list itself
        else:
            self._refreshOpenEditors()

    def _closeCurrentTab(self):
        self._closeTab(self.tabs.currentIndex())

    # ── File operations

    def _loadFileIntoTab(self, tab, path: str):
        """Load *path* into *tab*, seeding auto-detection with the last-used encoding."""
        tab._encoding = self._settings.value("last_encoding", "utf-8")
        tab.loadFile(path)
        self._settings.setValue("last_encoding", tab._encoding)

    def _openOrSwitchToFile(self, path: str):
        """Open *path* in the editor, reusing an existing tab if already open."""
        # abspath/normcase instead of resolve(): comparing open tabs must not
        # cost a filesystem round trip per tab (symlinks to the same file are
        # treated as different files, which is the cheaper trade-off here).
        abs_path = os.path.abspath(path)
        key = os.path.normcase(abs_path)
        # Check if any tab already has this file open
        for i in range(self.tabs.count()):
            tab = self.tabs.widget(i)
            if tab and tab._file and os.path.normcase(os.path.abspath(tab._file)) == key:
                self.tabs.setCurrentIndex(i)
                self._addRecentFile(abs_path)
                return
        # Reuse current tab if empty and unmodified
        cur = self._curTab()
        if cur and cur._file is None and not cur._modified \
                and not cur.editor.toPlainText().strip():
            self._loadFileIntoTab(cur, abs_path)
            cur.applyTheme(self._dark)
        else:
            self._addTab(file_path=abs_path)
        self._addRecentFile(abs_path)

    def _setLastDir(self, path: str):
        self._last_dir = path
        self._settings.setValue("last_dir", path)

    def _openFile(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "ファイルを開く", self._last_dir,
            "Markdown Files (*.md *.markdown);;Text Files (*.txt);;All Files (*)",
        )
        for path in paths:
            self._setLastDir(str(Path(path).parent))
            self._addRecentFile(path)
            # Reuse current tab if it is empty and unmodified
            tab = self._curTab()
            if tab and tab._file is None and not tab._modified \
                    and not tab.editor.toPlainText().strip():
                self._loadFileIntoTab(tab, path)
                tab.applyTheme(self._dark)
            else:
                self._addTab(file_path=path)

    def _saveFile(self):
        tab = self._curTab()
        if not tab:
            return
        if not tab._file:
            self._saveFileAs()
            return
        tab.saveFile()
        self.setWindowTitle(f"Markdown Editor — {tab.tabTitle()}")

    def _reloadCurrentFile(self):
        """Re-read the active tab's file from disk (F5 / Ctrl+R)."""
        tab = self._curTab()
        if not tab:
            return
        if not tab._file:
            self.statusBar().showMessage("保存されていないファイルは再読み込みできません", 3000)
            return
        if tab._modified:
            r = QMessageBox.question(
                self, "確認",
                f"「{Path(tab._file).name}」の未保存の変更は破棄されます。\n"
                f"ディスクの内容で再読み込みしますか？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if r != QMessageBox.StandardButton.Yes:
                return
        if tab.reloadFromDisk():
            self._updateStatus()
            self._updateOutline()

    def _checkExternalChanges(self):
        """Poll the active tab for an out-of-band change to its file."""
        tab = self._curTab()
        if not tab:
            return
        tab.checkExternalChange()
        self._updateExtcheckInterval()

    def _updateExtcheckInterval(self):
        # While the active tab's server is not answering, retry less often.
        tab = self._curTab()
        interval = (_EXTCHECK_SLOW_INTERVAL_MS if tab and tab._offline
                    else _EXTCHECK_INTERVAL_MS)
        if self._extcheck_timer.interval() != interval:
            self._extcheck_timer.setInterval(interval)

    def _onTabSavedAs(self, path: str):
        self._setLastDir(str(Path(path).parent))
        self._addRecentFile(path)
        self.statusBar().showMessage(f"別の場所に保存しました: {path}", 8000)

    def _onTabOfflineChanged(self, tab, offline: bool):
        if tab is self._curTab():
            self._updateExtcheckInterval()
        name = Path(tab._file).name if tab._file else ""
        if offline:
            self.statusBar().showMessage(
                f"接続先が応答しません: {name} — 編集内容は保持しています", 10000)
        else:
            self.statusBar().showMessage(f"接続が回復しました: {name}", 5000)

    def _onTabExternalChanged(self, path: str):
        self.statusBar().showMessage(
            f"外部で変更されました: {Path(path).name} — F5 で再読み込み", 8000)

    def _onTabReloaded(self, path: str):
        self.statusBar().showMessage(f"再読み込みしました: {Path(path).name}", 3000)
        self._updateStatus()
        self._updateOutline()

    def changeEvent(self, event):
        # Returning to the window is the moment the user is most likely to care
        # whether the file changed while they were away.
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            QTimer.singleShot(0, self._checkExternalChanges)
        super().changeEvent(event)

    def _saveFileAs(self):
        tab = self._curTab()
        if not tab:
            return
        default = tab._file or str(Path(self._last_dir) / "untitled.md")
        path, _ = QFileDialog.getSaveFileName(
            self, "名前を付けて保存", default,
            "Markdown Files (*.md *.markdown);;Text Files (*.txt);;All Files (*)",
        )
        if path:
            self._setLastDir(str(Path(path).parent))
            self._addRecentFile(path)
            tab._file = path
            tab.saveFile()
            self.setWindowTitle(f"Markdown Editor — {tab.tabTitle()}")

    def _copyFilePath(self):
        tab = self._curTab()
        if not tab or not tab._file:
            self.statusBar().showMessage("ファイルが保存されていません", 3000)
            return
        QApplication.clipboard().setText(tab._file)
        self.statusBar().showMessage(f"パスをコピーしました: {tab._file}", 3000)

    def _exportPdf(self):
        tab = self._curTab()
        if not tab:
            return
        stem = Path(tab._file).stem if tab._file else "document"
        default = str(Path(self._last_dir) / f"{stem}.pdf")
        path, _ = QFileDialog.getSaveFileName(
            self, "PDF として保存", default, "PDF Files (*.pdf)"
        )
        if not path:
            return
        self._setLastDir(str(Path(path).parent))
        layout = QPageLayout(
            QPageSize(QPageSize.PageSizeId.A4),
            QPageLayout.Orientation.Portrait,
            QMarginsF(15, 15, 15, 15),
        )

        # JS: scaleSvg() が SVG 要素に付けた width/height 属性を一時的に除去。
        # @media print の max-width: 100% が確実に効くようにする。
        _JS_STRIP = (
            "document.querySelectorAll('.mermaid svg, .plantuml svg').forEach(svg => {"
            "  svg.dataset.pw = svg.getAttribute('width') || '';"
            "  svg.dataset.ph = svg.getAttribute('height') || '';"
            "  svg.removeAttribute('width');"
            "  svg.removeAttribute('height');"
            "});"
        )
        _JS_RESTORE = (
            "document.querySelectorAll('.mermaid svg, .plantuml svg').forEach(svg => {"
            "  if (svg.dataset.pw) svg.setAttribute('width',  svg.dataset.pw);"
            "  if (svg.dataset.ph) svg.setAttribute('height', svg.dataset.ph);"
            "});"
        )

        page = tab.preview.page()

        def _do_print(_=None):
            def _on_pdf(data: bytes):
                with open(path, "wb") as f:
                    f.write(data)
                page.runJavaScript(_JS_RESTORE)
            page.printToPdf(_on_pdf, layout)

        page.runJavaScript(_JS_STRIP, _do_print)

    def _printDoc(self):
        tab = self._curTab()
        if not tab:
            return
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        dialog = QPrintDialog(printer, self)
        if dialog.exec() != QPrintDialog.DialogCode.Accepted:
            return

        _JS_STRIP = (
            "document.querySelectorAll('.mermaid svg, .plantuml svg').forEach(svg => {"
            "  svg.dataset.pw = svg.getAttribute('width') || '';"
            "  svg.dataset.ph = svg.getAttribute('height') || '';"
            "  svg.removeAttribute('width');"
            "  svg.removeAttribute('height');"
            "});"
        )
        _JS_RESTORE = (
            "document.querySelectorAll('.mermaid svg, .plantuml svg').forEach(svg => {"
            "  if (svg.dataset.pw) svg.setAttribute('width',  svg.dataset.pw);"
            "  if (svg.dataset.ph) svg.setAttribute('height', svg.dataset.ph);"
            "});"
        )

        page = tab.preview.page()

        def _do_print(_=None):
            def _on_done(success: bool):
                page.runJavaScript(_JS_RESTORE)
                if not success:
                    QMessageBox.warning(self, "印刷エラー", "印刷中にエラーが発生しました。")
            page.print(printer, _on_done)

        page.runJavaScript(_JS_STRIP, _do_print)

    def _confirmDiscard(self, tab) -> bool:
        if not tab._modified:
            return True
        name = Path(tab._file).name if tab._file else "untitled.md"
        r = QMessageBox.question(
            self, "確認", f"「{name}」の変更を保存しますか？",
            QMessageBox.StandardButton.Save |
            QMessageBox.StandardButton.Discard |
            QMessageBox.StandardButton.Cancel,
        )
        if r == QMessageBox.StandardButton.Save:
            # Close only once the text is safely on disk: a failed save (e.g.
            # the share stopped answering) or a cancelled dialog keeps the tab
            # open, where it used to be closed and the edits lost.
            if tab._file:
                return tab.saveFile()
            path, _ = QFileDialog.getSaveFileName(
                self, "名前を付けて保存", "untitled.md",
                "Markdown Files (*.md *.markdown);;All Files (*)",
            )
            if not path:
                return False
            tab._file = path
            if tab.saveFile():
                return True
            tab._file = None
            return False
        return r == QMessageBox.StandardButton.Discard

    # ── Status bar

    def _updateStatus(self):
        tab = self._curTab()
        if not tab:
            return
        cursor = tab.editor.textCursor()
        ln  = cursor.blockNumber() + 1
        col = cursor.columnNumber() + 1
        text = tab.editor.toPlainText()
        words = len(text.split()) if text.strip() else 0
        self._lnColLbl.setText(f"Ln {ln}, Col {col}")
        self._wordsLbl.setText(f"{words} words")
        self._charsLbl.setText(f"{len(text)} chars")
        self._encodingLbl.setText(_ENCODING_LABELS.get(tab._encoding, tab._encoding))
        self._newlineLbl.setText(tab._newline)

    # ── Encoding / newline

    def _showEncodingMenu(self):
        tab = self._curTab()
        if not tab:
            return
        menu = QMenu(self)
        for key, label in ENCODINGS:
            a = menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(tab._encoding == key)
            a.triggered.connect(lambda checked, k=key: self._setEncoding(k))
        if tab._file:
            menu.addSeparator()
            reload_menu = menu.addMenu("このエンコードで再読み込み")
            for key, label in ENCODINGS:
                reload_menu.addAction(label, lambda k=key: self._reloadWithEncoding(k))
        menu.exec(self._encodingLbl.mapToGlobal(self._encodingLbl.rect().bottomLeft()))

    def _setEncoding(self, encoding: str):
        tab = self._curTab()
        if not tab:
            return
        tab._encoding = encoding
        tab._modified = True
        self._settings.setValue("last_encoding", encoding)
        tab._refreshTitle()
        self._updateStatus()

    def _reloadWithEncoding(self, encoding: str):
        tab = self._curTab()
        if not tab or not tab._file:
            return
        if tab._modified:
            r = QMessageBox.question(
                self, "確認",
                "保存されていない変更は破棄されますが、指定した文字コードで再読み込みしますか？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if r != QMessageBox.StandardButton.Yes:
                return
        if tab.reloadFromDisk(encoding=encoding):
            self._settings.setValue("last_encoding", encoding)
        self._updateStatus()

    def _showNewlineMenu(self):
        tab = self._curTab()
        if not tab:
            return
        menu = QMenu(self)
        for key, label in (("LF", "LF (Unix)"), ("CRLF", "CRLF (Windows)")):
            a = menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(tab._newline == key)
            a.triggered.connect(lambda checked, k=key: self._setNewline(k))
        menu.exec(self._newlineLbl.mapToGlobal(self._newlineLbl.rect().bottomLeft()))

    def _setNewline(self, newline: str):
        tab = self._curTab()
        if not tab:
            return
        tab._newline = newline
        tab._modified = True
        tab._refreshTitle()
        self._updateStatus()

    # ── Outline

    def _toggleOutline(self):
        if self._outline_dock.isVisible():
            self._outline_dock.hide()
        else:
            self._outline_dock.show()
            self._updateOutline()

    def _updateOutline(self):
        if not self._outline_dock.isVisible():
            return
        tab = self._curTab()
        if tab:
            self._outline.refresh(tab.editor.toPlainText())

    def _onTabTextChanged(self, tab):
        if tab is self._curTab() and self._outline_dock.isVisible():
            self._outline_timer.start()

    def _jumpToLine(self, lineno: int):
        tab = self._curTab()
        if not tab:
            return
        block = tab.editor.document().findBlockByLineNumber(lineno)
        cursor = tab.editor.textCursor()
        cursor.setPosition(block.position())
        tab.editor.setTextCursor(cursor)
        tab.editor.setFocus()

    # ── Insert / search

    def _insert(self, kind: str):
        tab = self._curTab()
        if tab:
            tab.insert(kind)

    def _showSearch(self):
        tab = self._curTab()
        if tab:
            tab.showSearch()

    def _formatTable(self):
        tab = self._curTab()
        if tab:
            tab.formatTable()

    # ── Recent files

    def _addRecentFile(self, path: str):
        path = os.path.abspath(path)
        if path in self._recent_files:
            self._recent_files.remove(path)
        self._recent_files.insert(0, path)
        self._recent_files = self._recent_files[:_RECENT_MAX]
        self._settings.setValue("recent_files", json.dumps(self._recent_files))

    def _clearRecentFiles(self):
        self._recent_files.clear()
        self._settings.setValue("recent_files", "[]")

    def _buildRecentMenu(self):
        self._recent_menu.clear()
        # A network path is listed without checking: exists() on a share whose
        # server is down blocks the GUI thread. Opening it reports the error.
        valid = [p for p in self._recent_files
                 if _is_remote_path(p) or Path(p).exists()]
        if not valid:
            a = self._recent_menu.addAction("(なし)")
            a.setEnabled(False)
            return
        for path in valid:
            name = Path(path).name
            a = self._recent_menu.addAction(name)
            a.setToolTip(path)
            a.triggered.connect(lambda checked, p=path: self._openOrSwitchToFile(p))
        self._recent_menu.addSeparator()
        self._recent_menu.addAction("履歴をクリア", self._clearRecentFiles)

    # ── File tree

    def _toggleFileTree(self):
        if self._file_tree_dock.isVisible():
            self._file_tree_dock.hide()
        else:
            self._showFileTree()

    def _showFileTree(self):
        self._file_tree_dock.show()
        if self._restore_roots:
            roots, self._restore_roots = self._restore_roots, []
            for root in roots:
                self._file_tree.addRootPath(root)
        self._updateFileTreeRoot()

    def _saveTreeRoots(self):
        # Only folders the user chose are kept: the automatic root that follows
        # the current file is not. Until the saved roots are restored, the tree
        # does not hold them yet, so saving then would lose them.
        if self._folder_manually_set and not self._restore_roots:
            self._settings.setValue("tree_roots", json.dumps(self._file_tree.roots()))

    def _updateFileTreeRoot(self):
        if not self._file_tree_dock.isVisible():
            return
        if self._folder_manually_set:
            return
        tab = self._curTab()
        if tab and tab._file:
            self._file_tree.setRootPath(str(Path(tab._file).parent))

    def _openFolder(self):
        folder = QFileDialog.getExistingDirectory(
            self, "フォルダを追加", self._last_dir
        )
        if folder:
            self._folder_manually_set = True
            self._setLastDir(folder)
            self._showFileTree()   # restores saved roots first, keeping their order
            self._file_tree.addRootPath(folder)

    # ── Bookmarks

    def _setBookmarks(self, paths: list[str]):
        self._bookmarks = paths
        self._settings.setValue("bookmarks", json.dumps(paths))
        self._file_tree.setBookmarkedPaths(paths)

    def _toggleBookmark(self, path: str):
        path = os.path.abspath(path)
        if path in self._bookmarks:
            self._setBookmarks([p for p in self._bookmarks if p != path])
        else:
            self._setBookmarks(self._bookmarks + [path])

    def _addBookmarkByDialog(self):
        folder = QFileDialog.getExistingDirectory(
            self, "ブックマークするフォルダ", self._last_dir)
        if folder:
            folder = os.path.abspath(folder)
            if folder not in self._bookmarks:
                self._setBookmarks(self._bookmarks + [folder])

    def _openBookmark(self, path: str):
        self._folder_manually_set = True
        self._showFileTree()
        self._file_tree.addRootPath(path)   # already a root: just scrolls to it

    def _buildBookmarkMenu(self):
        # Built from the saved list alone: listing must not touch a share that
        # may be disconnected. An unreachable folder shows up in the tree.
        m = self._bookmark_menu
        m.clear()
        for path in self._bookmarks:
            a = m.addAction(_bookmark_label(path).replace("&", "&&"))  # not a mnemonic
            a.setToolTip(path)
            a.triggered.connect(lambda checked=False, p=path: self._openBookmark(p))
        if not self._bookmarks:
            m.addAction("(なし)").setEnabled(False)
        m.addSeparator()
        m.addAction("★  フォルダをブックマーク…", self._addBookmarkByDialog)
        edit = m.addAction("ブックマークを編集…", self._editBookmarks)
        edit.setEnabled(bool(self._bookmarks))

    def _editBookmarks(self):
        dlg = BookmarkDialog(self._bookmarks, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._setBookmarks(dlg.paths())

    # ── Theme / font size

    def _toggleTheme(self):
        self._dark = not self._dark
        self._applyTheme()

    def _applyTheme(self):
        t = DARK if self._dark else LIGHT
        self._themeAct.setText("🌙" if self._dark else "☀")

        # Apply to all tabs
        for i in range(self.tabs.count()):
            self.tabs.widget(i).applyTheme(self._dark)

        r_arrow, d_arrow = _branch_arrow_paths(t["text"])
        r_arrow = r_arrow.replace("\\", "/")
        d_arrow = d_arrow.replace("\\", "/")

        self.setStyleSheet(f"""
            QMainWindow, QWidget {{ background: {t["bg"]}; color: {t["text"]}; }}
            QToolBar#main-tb, QToolBar#edit-tb {{
                background: {t["toolbar_bg"]};
                border-bottom: 1px solid {t["border"]};
                padding: 4px 6px; spacing: 2px;
            }}
            QToolBar#main-tb QToolButton, QToolBar#edit-tb QToolButton {{
                background: transparent; color: {t["text"]};
                border: none; border-radius: 4px; padding: 4px 9px;
                font-family: 'JetBrains Mono', 'Consolas', 'Menlo', monospace;
                font-size: 11px; font-weight: 500;
            }}
            QToolBar#main-tb QToolButton:hover, QToolBar#edit-tb QToolButton:hover {{
                background: {t["surface2"]}; color: {t["accent"]};
            }}
            /* The rules above set an explicit color, which Qt would otherwise
               keep for disabled buttons too — dim them so the state is visible. */
            QToolBar#main-tb QToolButton:disabled, QToolBar#edit-tb QToolButton:disabled {{
                background: transparent; color: {t["gutter"]};
            }}
            QToolBar#main-tb QToolButton#file-btn {{
                background: {"#1e3550" if self._dark else "#ddeeff"};
                color:      {"#7ab8f5" if self._dark else "#1a5a9a"};
                border: 1px solid {"#3a6090" if self._dark else "#7ab0de"};
                border-radius: 4px;
            }}
            QToolBar#main-tb QToolButton#file-btn:hover,
            QToolBar#main-tb QToolButton#file-btn:pressed {{
                background: #2a72c0; color: #ffffff; border-color: #2a72c0;
            }}
            QMenu {{
                background: {t["surface"]}; color: {t["text"]};
                border: 1px solid {t["border"]}; border-radius: 4px; padding: 4px 0;
            }}
            QMenu::item {{ padding: 6px 24px 6px 12px; font-size: 12px; }}
            QMenu::item:selected {{ background: #2a72c0; color: #fff; border-radius: 3px; }}
            QMenu::separator {{ height: 1px; background: {t["border"]}; margin: 3px 8px; }}
            QTabWidget#editor-tabs::pane {{ border: none; }}
            QTabWidget#editor-tabs > QTabBar {{
                background: {t["surface2"]};
                border-bottom: 1px solid {t["border"]};
            }}
            QTabWidget#editor-tabs > QTabBar::tab {{
                background: {t["surface2"]}; color: {t["text2"]};
                border: 1px solid {t["border"]}; border-bottom: none;
                padding: 5px 14px; margin-right: 1px;
                font-family: 'JetBrains Mono', monospace; font-size: 11px;
            }}
            QTabWidget#editor-tabs > QTabBar::tab:selected {{
                background: {t["surface"]}; color: {t["text"]};
                border-bottom: 1px solid {t["surface"]};
            }}
            QTabWidget#editor-tabs > QTabBar::tab:hover:!selected {{
                color: {t["accent"]};
            }}
            QToolButton#new-tab-btn {{
                background: transparent; color: {t["text2"]};
                border: none; padding: 4px 8px; font-size: 14px;
            }}
            QToolButton#new-tab-btn:hover {{ color: {t["accent"]}; }}
            QLabel#pane-label {{
                font-size: 10px; font-weight: 600; letter-spacing: 0.08em;
                text-transform: uppercase;
                color: {t["text2"]}; background: {t["surface2"]};
                border-bottom: 1px solid {t["border"]}; padding: 1px 14px;
                max-height: 18px;
            }}
            QLabel#font-size-label {{
                font-family: 'JetBrains Mono', monospace;
                font-size: 11px; color: {t["text2"]};
            }}
            QStatusBar#statusbar QLabel#ver-badge {{
                background: #3a5a3a; color: #c8e6c8;
                font-size: 10px; padding: 2px 8px; border-radius: 10px;
            }}
            QStatusBar#statusbar QLabel#app-badge {{
                background: #2a5a8a; color: #fff;
                font-size: 10px; padding: 2px 8px; border-radius: 10px;
            }}
            QStatusBar#statusbar {{
                background: {t["status_bg"]}; border-top: 1px solid {t["border"]};
                font-family: 'JetBrains Mono', monospace; font-size: 10px;
                color: {t["text2"]};
            }}
            QStatusBar#statusbar QLabel {{
                color: {t["text2"]}; font-family: 'JetBrains Mono', monospace;
                font-size: 10px; padding: 0 4px;
            }}
            QSplitter::handle {{ background: {t["border"]}; width: 1px; }}
            QDockWidget#outline-dock, QDockWidget#filetree-dock {{ border: none; }}
            QWidget#pane-header {{
                background: {t["surface2"]};
                border-bottom: 1px solid {t["border"]};
            }}
            QLabel#pane-label-files {{
                font-size: 10px; font-weight: 600; letter-spacing: 0.08em;
                color: {t["text2"]}; background: transparent;
            }}
            QToolButton#pane-open-btn {{
                background: transparent; color: {t["text2"]};
                border: none; padding: 0 2px; font-size: 11px;
            }}
            QToolButton#pane-open-btn:hover {{ color: {t["accent"]}; }}
            QToolButton#pane-open-btn::menu-indicator {{ image: none; width: 0; }}
            QTreeView#file-tree {{
                background: {t["surface"]}; color: {t["text"]};
                border: none; outline: none;
                font-family: 'JetBrains Mono', 'Consolas', 'Menlo', monospace;
                font-size: 11px;
            }}
            QTreeView#file-tree::item {{
                padding: 2px 4px; border-radius: 3px;
            }}
            QTreeView#file-tree::item:selected {{
                background: {t["accent"]}; color: #fff;
            }}
            QTreeView#file-tree::item:hover:!selected {{
                background: {t["surface2"]}; color: {t["accent"]};
            }}
            QTreeView#file-tree::branch {{
                background: {t["surface"]};
            }}
            QTreeView#file-tree::branch:has-children:!has-siblings:closed,
            QTreeView#file-tree::branch:closed:has-children:has-siblings {{
                image: url("{r_arrow}");
            }}
            QTreeView#file-tree::branch:open:has-children:!has-siblings,
            QTreeView#file-tree::branch:open:has-children:has-siblings {{
                image: url("{d_arrow}");
            }}
            QListWidget#outline-list {{
                background: {t["surface"]}; color: {t["text"]};
                border: none; outline: none;
                font-family: 'JetBrains Mono', 'Consolas', 'Menlo', monospace;
                font-size: 11px;
            }}
            QListWidget#outline-list::item {{
                padding: 3px 10px; border-radius: 3px;
            }}
            QListWidget#outline-list::item:selected {{
                background: {t["accent"]}; color: #fff;
            }}
            QListWidget#outline-list::item:hover:!selected {{
                background: {t["surface2"]}; color: {t["accent"]};
            }}
            QListWidget#open-editors-list {{
                background: {t["surface"]}; color: {t["text"]};
                border: none; outline: none;
                font-family: 'JetBrains Mono', 'Consolas', 'Menlo', monospace;
                font-size: 11px;
            }}
            QListWidget#open-editors-list::item {{
                padding: 3px 10px; border-radius: 3px;
            }}
            QListWidget#open-editors-list::item:selected {{
                background: {t["accent"]}; color: #fff;
            }}
            QListWidget#open-editors-list::item:hover:!selected {{
                background: {t["surface2"]}; color: {t["accent"]};
            }}
            QLabel#open-editor-label {{ background: transparent; color: {t["text"]}; }}
            QToolButton#open-editor-close-btn {{
                background: transparent; color: {t["text2"]};
                border: none; padding: 0 2px; font-size: 10px;
            }}
            QToolButton#open-editor-close-btn:hover {{ color: {t["accent"]}; }}
            QDialog {{ background: {t["surface"]}; color: {t["text"]}; }}
            QLineEdit {{
                background: {t["surface2"]}; color: {t["text"]};
                border: 1px solid {t["border"]}; border-radius: 4px; padding: 4px 8px;
            }}
            QLineEdit:focus {{ border-color: {t["accent"]}; }}
            QPushButton {{
                background: {t["surface2"]}; color: {t["text"]};
                border: 1px solid {t["border"]}; border-radius: 4px; padding: 4px 10px;
            }}
            QPushButton:hover {{ background: {t["accent_bg"]}; color: {t["accent"]}; }}
            QCheckBox {{ color: {t["text2"]}; }}
            QWidget#external-change-bar {{
                background: {"#4a3a1e" if self._dark else "#fff4d6"};
                border-bottom: 1px solid {"#7a6030" if self._dark else "#e0c078"};
            }}
            QLabel#external-change-label {{
                background: transparent;
                color: {"#f0d090" if self._dark else "#7a5a10"};
                font-size: 11px;
            }}
            QPushButton#external-change-reload {{
                background: #2a72c0; color: #fff; border: none;
                border-radius: 4px; padding: 3px 10px; font-size: 11px;
            }}
            QPushButton#external-change-reload:hover {{ background: #3a86d8; }}
            QToolButton#external-change-close {{
                background: transparent; border: none;
                color: {"#f0d090" if self._dark else "#7a5a10"};
                padding: 0 4px; font-size: 11px;
            }}
        """)

    def _fontSizeUp(self):
        if self._font_size < 32:
            self._font_size += 1
            self._applyFontSize()

    def _fontSizeDown(self):
        if self._font_size > 8:
            self._font_size -= 1
            self._applyFontSize()

    def _applyFontSize(self):
        self._fontSizeLabel.setText(f"{self._font_size}px")
        for i in range(self.tabs.count()):
            self.tabs.widget(i).applyFontSize(self._font_size)

    # ── Downloads (diagram SVG export from any preview)

    def _onDownloadRequested(self, download: QWebEngineDownloadRequest):
        suggested = download.suggestedFileName() or "diagram.svg"
        path, _ = QFileDialog.getSaveFileName(self, "保存", suggested)
        if path:
            download.setDownloadDirectory(str(Path(path).parent))
            download.setDownloadFileName(Path(path).name)
            download.accept()
        else:
            download.cancel()

    # ── Window close

    def closeEvent(self, event):
        for i in range(self.tabs.count()):
            if not self._confirmDiscard(self.tabs.widget(i)):
                event.ignore()
                return
        self._extcheck_timer.stop()
        self._settings.setValue("tree_visible", self._file_tree_dock.isVisible())
        for i in range(self.tabs.count()):
            self.tabs.widget(i).cleanup()
        event.accept()
