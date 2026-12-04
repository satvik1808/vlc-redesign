"""Over-the-air updates from the project's GitHub releases.

Flow: ask GitHub for the latest release, compare its tag with ``__version__``, download the
asset for this platform, check it against the ``<asset>.sha256`` file published next to it,
then hand over to the platform's installer and quit:

* Windows (installed with the setup .exe): run the new installer silently; it replaces the
  app and starts it again (see ``IsAutoUpdate`` in packaging/installer.iss).
* macOS (a .app the user can write to): copy the new .app out of the .dmg, then a small
  shell script waits for this process to exit, swaps the bundle and reopens it.
* Anything else (portable zip, running from source, a read-only .app): only point the user
  at the download page.

Networking goes through QtNetwork, so it uses the OS's TLS stack and needs no extra packages.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shlex
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QObject, QStandardPaths, QTimer, QUrl, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from . import __version__

REPO = "satvik1808/vlc-redesign"
FEED_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases/latest"
USER_AGENT = f"VLCRedesign-updater/{__version__}"
# For testing against a local copy of the feed (e.g. http://127.0.0.1:8000/latest.json).
FEED_OVERRIDE = os.environ.get("VLCREDESIGN_UPDATE_FEED", "")
CHECK_INTERVAL_MS = 24 * 3600 * 1000

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"


# -- pure helpers (no Qt event loop needed) ---------------------------------------------
def parse_version(text: str) -> tuple[int, ...] | None:
    """'v0.1.9' -> (0, 1, 9). Returns None for anything that isn't plain dotted numbers."""
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)", (text or "").strip())
    return tuple(int(p) for p in m.group(1).split(".")) if m else None


def is_newer(tag: str, current: str = __version__) -> bool:
    new, cur = parse_version(tag), parse_version(current)
    if new is None or cur is None:
        return False
    width = max(len(new), len(cur))
    return new + (0,) * (width - len(new)) > cur + (0,) * (width - len(cur))


def app_bundle() -> Path | None:
    """The running .app on macOS (frozen builds only)."""
    if not (IS_MAC and getattr(sys, "frozen", False)):
        return None
    for parent in Path(sys.executable).resolve().parents:
        if parent.suffix == ".app":
            return parent
    return None


def install_kind() -> str:
    """'win-installer', 'mac-app', or 'manual' (can only show the download page)."""
    if not getattr(sys, "frozen", False):
        return "manual"
    if IS_WIN:
        # Inno Setup leaves its uninstaller next to the exe; the portable zip has none.
        return "win-installer" if (Path(sys.executable).parent / "unins000.exe").exists() else "manual"
    if IS_MAC:
        app = app_bundle()
        if app is None or "AppTranslocation" in str(app) or str(app).startswith("/Volumes/"):
            return "manual"     # read-only locations: running from the dmg or quarantined
        if not (os.access(app, os.W_OK) and os.access(app.parent, os.W_OK)):
            return "manual"
        return "mac-app"
    return "manual"


def asset_suffix(kind: str) -> str | None:
    if kind == "win-installer":
        return "-setup-win64.exe"
    if kind == "mac-app":
        return f"-macos-{platform.machine()}.dmg"
    return None


def pick_asset(release: dict, kind: str) -> tuple[dict, dict] | None:
    """The (file, checksum) assets for this platform, or None if either is missing."""
    suffix = asset_suffix(kind)
    if not suffix:
        return None
    assets = {a.get("name", ""): a for a in release.get("assets", [])}
    for name, a in assets.items():
        if name.startswith("VLCRedesign-") and name.endswith(suffix) and f"{name}.sha256" in assets:
            return a, assets[f"{name}.sha256"]
    return None


def parse_sha256(text: str, name: str) -> str | None:
    """Reads 'sha256sum' style output ('<hex>  <name>') or a bare hex digest."""
    for line in text.splitlines():
        parts = line.strip().split()
        if not parts or not re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            continue
        if len(parts) == 1 or parts[-1].lstrip("*") == name:
            return parts[0].lower()
    return None


def updates_dir() -> Path:
    d = Path(QStandardPaths.writableLocation(QStandardPaths.CacheLocation)) / "updates"
    d.mkdir(parents=True, exist_ok=True)
    return d


# -- network -------------------------------------------------------------------------------
def _request(url: str, accept: str = "application/octet-stream") -> QNetworkRequest:
    req = QNetworkRequest(QUrl(url))
    req.setRawHeader(b"User-Agent", USER_AGENT.encode())
    req.setRawHeader(b"Accept", accept.encode())
    req.setAttribute(QNetworkRequest.RedirectPolicyAttribute,
                     QNetworkRequest.NoLessSafeRedirectPolicy)   # never https -> http
    req.setTransferTimeout(30_000)
    return req


def _allowed(url: str) -> bool:
    u = QUrl(url)
    if u.scheme() == "https":
        return True
    # plain http only for a local test feed
    return bool(FEED_OVERRIDE) and u.scheme() == "http" and u.host() in ("127.0.0.1", "localhost")


class Updater(QObject):
    """Checks for, downloads and installs updates. One instance lives on the main window."""

    available = Signal(dict)          # {"version", "notes", "url", "can_install"}
    up_to_date = Signal()
    check_failed = Signal(str)
    progress = Signal(int, int)       # bytes received, total (0 if unknown)
    ready = Signal(str)               # path of the verified download
    download_failed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.net = QNetworkAccessManager(self)
        self.kind = install_kind()
        self.release: dict | None = None
        self._asset: tuple[dict, dict] | None = None
        self._reply: QNetworkReply | None = None
        self._busy = False
        self._timer = QTimer(self, interval=CHECK_INTERVAL_MS, timeout=self.check)

    # -- check ---------------------------------------------------------------------------
    def start_periodic(self, first_delay_ms: int = 4000) -> None:
        QTimer.singleShot(first_delay_ms, self.check)
        self._timer.start()

    def stop_periodic(self) -> None:
        self._timer.stop()

    def check(self) -> None:
        if self._busy:
            return
        url = FEED_OVERRIDE or FEED_URL
        if not _allowed(url):
            self.check_failed.emit("Update feed must use https")
            return
        reply = self.net.get(_request(url, "application/vnd.github+json"))
        reply.finished.connect(lambda: self._checked(reply))

    def _checked(self, reply: QNetworkReply) -> None:
        reply.deleteLater()
        if reply.error() != QNetworkReply.NoError:
            self.check_failed.emit(reply.errorString())
            return
        try:
            rel = json.loads(bytes(reply.readAll()).decode("utf-8"))
        except ValueError:
            self.check_failed.emit("Could not read the release information")
            return
        if not isinstance(rel, dict) or rel.get("draft") or rel.get("prerelease"):
            self.up_to_date.emit()
            return
        tag = rel.get("tag_name", "")
        if not is_newer(tag):
            self.up_to_date.emit()
            return
        self.release = rel
        self._asset = pick_asset(rel, self.kind)
        self.available.emit({
            "version": ".".join(map(str, parse_version(tag) or ())),
            "notes": rel.get("body") or "",
            "url": rel.get("html_url") or RELEASES_PAGE,
            "can_install": self._asset is not None,
        })

    # -- download + verify ---------------------------------------------------------------
    def download(self) -> None:
        if self._busy or not self._asset:
            return
        asset, sums = self._asset
        for a in (asset, sums):
            if not _allowed(a.get("browser_download_url", "")):
                self.download_failed.emit("Download link must use https")
                return
        self._busy = True
        reply = self.net.get(_request(sums["browser_download_url"]))
        reply.finished.connect(lambda: self._got_sums(reply, asset))

    def _got_sums(self, reply: QNetworkReply, asset: dict) -> None:
        reply.deleteLater()
        if reply.error() != QNetworkReply.NoError:
            return self._fail(reply.errorString())
        name = asset["name"]
        expected = parse_sha256(bytes(reply.readAll()).decode("utf-8", "replace"), name)
        if not expected:
            return self._fail("The release has no checksum for this download")

        target = updates_dir() / name
        part = target.with_name(name + ".part")
        try:
            fh = open(part, "wb")
        except OSError as exc:
            return self._fail(str(exc))
        digest = hashlib.sha256()
        reply = self.net.get(_request(asset["browser_download_url"]))
        reply.setReadBufferSize(1 << 20)
        self._reply = reply

        def pump():
            chunk = bytes(reply.readAll())
            if chunk:
                fh.write(chunk)
                digest.update(chunk)

        def finished():
            pump()
            fh.close()
            reply.deleteLater()
            self._reply = None
            if reply.error() != QNetworkReply.NoError:
                part.unlink(missing_ok=True)
                return self._fail(reply.errorString())
            if digest.hexdigest() != expected:
                part.unlink(missing_ok=True)
                return self._fail("The download didn't match its checksum, so it was discarded")
            os.replace(part, target)
            self._busy = False
            self.ready.emit(str(target))

        reply.readyRead.connect(pump)
        reply.downloadProgress.connect(lambda got, total: self.progress.emit(int(got), max(0, int(total))))
        reply.finished.connect(finished)

    def cancel(self) -> None:
        if self._reply is not None:
            self._reply.abort()

    def _fail(self, msg: str) -> None:
        self._busy = False
        self.download_failed.emit(msg)

    # -- install -------------------------------------------------------------------------
    def install(self, path: str) -> None:
        """Start the platform installer for `path`. The caller should quit the app next.
        Raises OSError / CalledProcessError if it could not be started."""
        if self.kind == "win-installer":
            _install_windows(path)
        elif self.kind == "mac-app":
            _install_mac(path)
        else:
            raise OSError("This copy of the app can't update itself")


def _install_windows(installer: str) -> None:
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    subprocess.Popen(
        [installer, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS",
         "/autoupdate=1"],
        creationflags=flags, close_fds=True,
    )


MAC_SWAP_SCRIPT = r"""#!/bin/bash
# Written by VLC Redesign's updater: swap in the new .app once the old one has quit.
pid={pid}; new={new}; dest={dest}; log={log}
exec >>"$log" 2>&1
echo "== $(date) updating $dest"
for _ in $(seq 1 300); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
if kill -0 "$pid" 2>/dev/null; then echo "app did not quit; giving up"; exit 1; fi
rm -rf "$dest.new" "$dest.old"
ditto "$new" "$dest.new" || {{ echo "copy failed"; rm -rf "$dest.new"; exit 1; }}
xattr -dr com.apple.quarantine "$dest.new" 2>/dev/null
if mv "$dest" "$dest.old" && mv "$dest.new" "$dest"; then
    rm -rf "$dest.old" "$new"
    echo "updated"
else
    echo "swap failed; restoring"
    [ -d "$dest" ] || mv "$dest.old" "$dest"
    rm -rf "$dest.new"
fi
open "$dest"
"""


def _install_mac(dmg: str) -> None:
    dest = app_bundle()
    if dest is None:
        raise OSError("Couldn't find the running app")
    work = updates_dir()
    staged = work / "VLCRedesign.app"
    mount = work / "mnt"
    subprocess.run(["rm", "-rf", str(staged)], check=True)
    mount.mkdir(exist_ok=True)
    subprocess.run(["hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen",
                    "-mountpoint", str(mount), dmg], check=True, capture_output=True)
    try:
        src = mount / "VLCRedesign.app"
        if not src.is_dir():
            raise OSError("The disk image doesn't contain VLCRedesign.app")
        subprocess.run(["ditto", str(src), str(staged)], check=True, capture_output=True)
    finally:
        subprocess.run(["hdiutil", "detach", "-quiet", str(mount)], capture_output=True)
    # refuse anything whose signature is broken (catches a truncated / tampered copy)
    subprocess.run(["codesign", "--verify", "--deep", str(staged)], check=True, capture_output=True)

    script = work / "swap.sh"
    script.write_text(MAC_SWAP_SCRIPT.format(
        pid=os.getpid(), new=shlex.quote(str(staged)), dest=shlex.quote(str(dest)),
        log=shlex.quote(str(work / "update.log"))))
    os.chmod(script, 0o755)
    subprocess.Popen(["/bin/bash", str(script)], start_new_session=True, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    Path(dmg).unlink(missing_ok=True)
