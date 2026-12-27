#!/usr/bin/env python3
"""
Miyoo Card Tool - share a Miyoo Mini Plus SD card setup without sharing your saves.

  * Create a shareable image (a .zip of the card) with personal data stripped out:
    saves, save states, play history, screenshots and account credentials.
  * Install a shared image onto your own card: your saves are backed up first,
    the image is written, then your saves and credentials are put back.
  * Back up / restore just your saves.

Run with no arguments for the GUI, or use the sub-commands (see --help).
Only the Python 3.8+ standard library is required.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import os
import re
import shutil
import stat
import sys
import threading
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Iterator

TOOL_NAME = "Miyoo Card Tool"
TOOL_VERSION = "1.0.1"
FORMAT_VERSION = 1

IMAGE_MANIFEST = "miyoo-card-image.json"
BACKUP_MANIFEST = "miyoo-saves-backup.json"
PRIVATE_DIR = "_private"  # inside a backup zip: original copies of sanitized files

# --------------------------------------------------------------------------- #
# What counts as what on the card. Paths are relative to the card root, use
# "/" separators, are matched case-insensitively (FAT32), and each segment may
# contain shell wildcards. A rule matches the path itself and everything below.
# --------------------------------------------------------------------------- #

# The user's own data: never put in a shared image, always backed up/restored.
PERSONAL_PATHS = [
    # Onion OS profiles (CurrentProfile, GuestProfile)
    "Saves/*/saves",
    "Saves/*/states",
    "Saves/*/romScreens",            # game-switcher screenshots of your states
    "Saves/*/play_activity",
    "Saves/*/lists/content_history.lpl",
    "Saves/*/lists/content_music_history.lpl",
    "Saves/Common/battery_logs",
    # Stock firmware / plain RetroArch locations
    "RetroArch/.retroarch/saves",
    "RetroArch/.retroarch/states",
    "RetroArch/.retroarch/screenshots",
    "Screenshots",
    # Device-specific secrets (SSH/FTP logins, hotspot passwords)
    ".tmp_update/config/passwd",
    ".tmp_update/config/bftpdauth.conf",
    ".tmp_update/config/hostapd.conf",
    ".tmp_update/config/hotspot_wpa_supplicant.conf",
    "wpa_supplicant.conf",
]

# Files that are part of the setup but contain credentials. In a shared image
# these keys are blanked; on install the recipient's own values are put back.
SANITIZE_FILES = {
    "RetroArch/.retroarch/retroarch.cfg": (
        "cfg",
        ["cheevos_username", "cheevos_password", "cheevos_token",
         "netplay_nickname", "netplay_password", "netplay_spectate_password"],
    ),
    ".tmp_update/config/scraper.json": (
        "json",
        ["screenscraper_username", "screenscraper_password"],
    ),
}

# OS / filesystem junk: never imaged, never backed up, never wiped.
JUNK_NAMES = [
    "System Volume Information", "$RECYCLE.BIN", ".Trashes", ".Spotlight-V100",
    ".fseventsd", ".TemporaryItems", "._*", ".DS_Store", "Thumbs.db", "desktop.ini",
]
JUNK_ROOT = ["FSCK*.REC"]
WIPE_KEEP = ["System Volume Information"]

# Already-compressed formats are stored as-is (compressing them again only wastes time).
STORE_EXTS = {
    ".zip", ".7z", ".rar", ".gz", ".bz2", ".xz", ".chd", ".cso", ".pbp", ".rvz",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp3", ".ogg", ".opus", ".mp4",
    ".mkv", ".avi", ".pk3", ".pak",
}

CARD_MARKERS = [".tmp_update", "miyoo", "RetroArch", "Roms", "Emu"]


class ToolError(Exception):
    """An expected failure with a user-facing message."""


class Cancelled(Exception):
    pass


ProgressFn = Callable[[int, int, str], None]   # (done, total, message)
LogFn = Callable[[str], None]


# --------------------------------------------------------------------------- #
# Path rules
# --------------------------------------------------------------------------- #

def _segments(rel: str) -> list[str]:
    return [s for s in rel.replace("\\", "/").split("/") if s]


def _rule_matches(rule: str, rel: str, prefix_ok: bool) -> bool:
    """True if rel is the rule's path (or below it). With prefix_ok, also true if
    rel is a parent directory of something the rule could match."""
    rs, ps = _segments(rule), _segments(rel)
    n = min(len(rs), len(ps))
    for r, p in zip(rs[:n], ps[:n]):
        if not fnmatch.fnmatchcase(p.lower(), r.lower()):
            return False
    return len(ps) >= len(rs) or prefix_ok


def is_personal(rel: str) -> bool:
    return any(_rule_matches(r, rel, False) for r in PERSONAL_PATHS)


def may_contain_personal(rel_dir: str) -> bool:
    return any(_rule_matches(r, rel_dir, True) for r in PERSONAL_PATHS)


def is_junk(rel: str) -> bool:
    segs = _segments(rel)
    for s in segs:
        if any(fnmatch.fnmatchcase(s.lower(), j.lower()) for j in JUNK_NAMES):
            return True
    if len(segs) == 1 and any(fnmatch.fnmatchcase(segs[0].lower(), j.lower()) for j in JUNK_ROOT):
        return True
    return False


def sanitize_rule(rel: str):
    for path, rule in SANITIZE_FILES.items():
        if path.lower() == rel.lower():
            return rule
    return None


def _cfg_set(text: str, key: str, value: str) -> str:
    pat = re.compile(r'^(\s*' + re.escape(key) + r'\s*=\s*).*$', re.M)
    line = f'{key} = "{value}"'
    return pat.sub(lambda m: line, text) if pat.search(text) else text


def _cfg_get(text: str, key: str):
    m = re.search(r'^\s*' + re.escape(key) + r'\s*=\s*"?(.*?)"?\s*$', text, re.M)
    return m.group(1) if m else None


def sanitize_bytes(data: bytes, rule) -> bytes:
    kind, keys = rule
    if kind == "cfg":
        text = data.decode("utf-8", errors="surrogateescape")
        for k in keys:
            text = _cfg_set(text, k, "")
        return text.encode("utf-8", errors="surrogateescape")
    if kind == "json":
        try:
            obj = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return data
        for k in keys:
            if k in obj:
                obj[k] = ""
        return json.dumps(obj, indent=4).encode("utf-8")
    return data


def merge_private(current: bytes, original: bytes, rule) -> bytes:
    """Copy the credential keys from the user's original file into the new one."""
    kind, keys = rule
    if kind == "cfg":
        cur = current.decode("utf-8", errors="surrogateescape")
        org = original.decode("utf-8", errors="surrogateescape")
        for k in keys:
            v = _cfg_get(org, k)
            if v:
                cur = _cfg_set(cur, k, v)
        return cur.encode("utf-8", errors="surrogateescape")
    if kind == "json":
        try:
            cur = json.loads(current.decode("utf-8"))
            org = json.loads(original.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return current
        for k in keys:
            if org.get(k):
                cur[k] = org[k]
        return json.dumps(cur, indent=4).encode("utf-8")
    return current


# --------------------------------------------------------------------------- #
# Card discovery and checks
# --------------------------------------------------------------------------- #

def _child(path: Path, name: str):
    """Case-insensitive child lookup (cards are FAT32; hosts may not be)."""
    p = path / name
    if p.exists():
        return p
    try:
        for c in path.iterdir():
            if c.name.lower() == name.lower():
                return c
    except OSError:
        pass
    return None


def looks_like_miyoo_card(card: Path) -> bool:
    return sum(1 for m in CARD_MARKERS if _child(card, m)) >= 2


def onion_version(card: Path) -> str | None:
    f = card / ".tmp_update" / "onionVersion" / "version.txt"
    try:
        return f.read_text(encoding="utf-8", errors="replace").strip() or None
    except OSError:
        return None


def describe_card(card: Path) -> str:
    v = onion_version(card)
    if v:
        return f"Onion OS {v}"
    return "Miyoo card" if looks_like_miyoo_card(card) else "not a Miyoo card"


def list_candidate_cards() -> list[tuple[Path, str]]:
    """Return (path, label) for removable drives / mounted volumes."""
    found: list[tuple[Path, str]] = []
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        mask = k32.GetLogicalDrives()
        for i in range(26):
            if not mask & (1 << i):
                continue
            root = f"{chr(65 + i)}:\\"
            if k32.GetDriveTypeW(root) != 2:  # DRIVE_REMOVABLE
                continue
            name = ctypes.create_unicode_buffer(261)
            fs = ctypes.create_unicode_buffer(261)
            if not k32.GetVolumeInformationW(root, name, 261, None, None, None, fs, 261):
                continue  # empty card reader slot
            found.append((Path(root), f"{root} {name.value or '(no label)'} [{fs.value}]"))
    else:
        bases = ["/Volumes"] if sys.platform == "darwin" else [
            f"/media/{os.environ.get('USER', '')}", "/media", f"/run/media/{os.environ.get('USER', '')}", "/mnt"]
        seen = set()
        for b in bases:
            try:
                for c in Path(b).iterdir():
                    if c.is_dir() and c not in seen and looks_like_miyoo_card(c):
                        seen.add(c)
                        found.append((c, f"{c} ({c.name})"))
            except OSError:
                pass
    return found


def check_wipe_allowed(card: Path) -> None:
    card = card.resolve()
    home = Path.home().resolve()
    if card == home or card in home.parents:
        raise ToolError(f"Refusing to erase {card}: it contains your home folder.")
    if os.name == "nt":
        sysdrive = Path(os.environ.get("SystemDrive", "C:") + "\\").resolve()
        if card == sysdrive:
            raise ToolError(f"Refusing to erase {card}: it is the system drive.")
    elif card == Path("/"):
        raise ToolError("Refusing to erase /.")
    if not looks_like_miyoo_card(card):
        raise ToolError(
            f"Refusing to erase {card}: it doesn't look like a Miyoo SD card "
            "(no .tmp_update / Roms / RetroArch folders). Install without erasing instead.")


def _ensure_outside_card(card: Path, out: Path) -> None:
    c, o = card.resolve(), out.resolve()
    if c == o or c in o.parents:
        raise ToolError("Save the file somewhere on your computer, not on the SD card itself.")


# --------------------------------------------------------------------------- #
# Scanning
# --------------------------------------------------------------------------- #

def walk_card(card: Path, cancel: threading.Event | None = None) -> Iterator[tuple[str, Path, os.stat_result]]:
    """Yield (rel_posix, abs_path, stat) for every regular file on the card, skipping junk."""
    for dirpath, dirnames, filenames in os.walk(card):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        rel_dir = Path(dirpath).relative_to(card).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        dirnames[:] = sorted(d for d in dirnames if not is_junk(f"{rel_dir}/{d}".lstrip("/")))
        for f in sorted(filenames):
            rel = f"{rel_dir}/{f}".lstrip("/")
            if is_junk(rel):
                continue
            p = Path(dirpath) / f
            try:
                st = p.stat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                yield rel, p, st


def scan_for_image(card: Path, include_roots_excluded: list[str], cancel=None):
    """Files that belong in a shared image."""
    excluded_roots = {r.lower() for r in include_roots_excluded}
    files = []
    for rel, p, st in walk_card(card, cancel):
        if _segments(rel)[0].lower() in excluded_roots or is_personal(rel):
            continue
        files.append((rel, p, st))
    return files


def scan_personal(card: Path, cancel=None):
    """Files that belong to the user (saves etc.) plus sanitizable originals."""
    personal, private = [], []
    for dirpath, dirnames, filenames in os.walk(card):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        rel_dir = Path(dirpath).relative_to(card).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        # Only descend where personal data can live - avoids walking 40 GB of ROMs.
        keep = []
        for d in sorted(dirnames):
            rd = f"{rel_dir}/{d}".lstrip("/")
            if is_junk(rd):
                continue
            if may_contain_personal(rd) or any(
                    _rule_matches(s, rd, True) for s in SANITIZE_FILES):
                keep.append(d)
        dirnames[:] = keep
        for f in sorted(filenames):
            rel = f"{rel_dir}/{f}".lstrip("/")
            if is_junk(rel):
                continue
            p = Path(dirpath) / f
            if is_personal(rel):
                personal.append((rel, p, p.stat()))
            elif sanitize_rule(rel):
                private.append((rel, p, p.stat()))
    return personal, private


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


# --------------------------------------------------------------------------- #
# Zip helpers
# --------------------------------------------------------------------------- #

def _zip_date(mtime: float) -> tuple:
    """Zip stores 1980-2107; FAT cards often carry garbage dates outside that range."""
    try:
        t = time.localtime(mtime)
    except (OverflowError, ValueError, OSError):  # Windows rejects years past 3000
        return (2107, 12, 31, 23, 59, 58) if mtime > 0 else (1980, 1, 1, 0, 0, 0)
    if t.tm_year < 1980:
        return (1980, 1, 1, 0, 0, 0)
    if t.tm_year > 2107:
        return (2107, 12, 31, 23, 59, 58)
    return tuple(t[:6])


def _io_error(e: OSError, action: str, path: Path) -> ToolError:
    root = Path(path.anchor) if path.anchor else path
    if not root.exists():
        return ToolError(f"The drive {root} disappeared while {action} {path}.\n\n"
                         "The SD card or card reader was disconnected. Reconnect it and try again "
                         "(a different USB port or reader can help).")
    return ToolError(f"Error {action} {path}:\n{e}\n\n"
                     "The card may have a damaged file or filesystem errors. On Windows, run "
                     "'chkdsk X: /f' on the card (X = its drive letter), then try again.")


def _zipinfo(arcname: str, st: os.stat_result, compress: bool) -> zipfile.ZipInfo:
    zi = zipfile.ZipInfo(arcname, date_time=_zip_date(st.st_mtime))
    ext = os.path.splitext(arcname)[1].lower()
    zi.compress_type = zipfile.ZIP_DEFLATED if compress and ext not in STORE_EXTS else zipfile.ZIP_STORED
    zi.external_attr = 0o644 << 16
    zi.file_size = st.st_size
    return zi


def _copy_into_zip(zf: zipfile.ZipFile, src: Path, zi: zipfile.ZipInfo, tick, cancel):
    try:
        fin = open(src, "rb")
    except OSError as e:
        raise _io_error(e, "opening", src) from e
    with fin, zf.open(zi, "w", force_zip64=zi.file_size > 0x7FFF0000) as fout:
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            try:
                buf = fin.read(1 << 20)
            except OSError as e:
                raise _io_error(e, "reading", src) from e
            if not buf:
                break
            fout.write(buf)
            tick(len(buf))


def _safe_target(card: Path, name: str) -> Path:
    p = PurePosixPath(name)
    if p.is_absolute() or ".." in p.parts or (p.parts and ":" in p.parts[0]):
        raise ToolError(f"Unsafe path in archive: {name}")
    return card.joinpath(*p.parts)


def _extract_member(zf: zipfile.ZipFile, zi: zipfile.ZipInfo, dest: Path, tick, cancel):
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            _make_writable(dest)
        fout = open(dest, "wb")
    except OSError as e:
        raise _io_error(e, "creating", dest) from e
    with zf.open(zi) as fin, fout:
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            buf = fin.read(1 << 20)
            if not buf:
                break
            try:
                fout.write(buf)
            except OSError as e:
                raise _io_error(e, "writing", dest) from e
            tick(len(buf))
    try:
        ts = time.mktime(zi.date_time + (0, 0, -1))
        os.utime(dest, (ts, ts))
    except (OverflowError, ValueError, OSError):
        pass


def _make_writable(p: Path):
    try:
        os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass


def read_manifest(zip_path: Path, name: str) -> dict:
    try:
        with zipfile.ZipFile(zip_path) as zf:
            try:
                return json.loads(zf.read(name).decode("utf-8"))
            except KeyError:
                return {}
    except zipfile.BadZipFile:
        raise ToolError(f"{zip_path.name} is not a valid zip file (corrupt or incomplete download?).")


class _Progress:
    def __init__(self, total: int, progress: ProgressFn | None, label: str):
        self.done, self.total, self.cb, self.label = 0, max(total, 1), progress, label
        self._last = 0.0

    def tick(self, n: int, msg: str | None = None):
        self.done += n
        now = time.monotonic()
        if self.cb and (now - self._last > 0.1 or self.done >= self.total):
            self._last = now
            self.cb(self.done, self.total, msg or self.label)

    def set_label(self, label: str):
        self.label = label
        if self.cb:
            self.cb(self.done, self.total, label)


def _noop_log(_msg: str):
    pass


# --------------------------------------------------------------------------- #
# Operations
# --------------------------------------------------------------------------- #

def create_image(card: Path, out: Path, *, include_roms: bool = True, compress: bool = True,
                 note: str = "", progress: ProgressFn | None = None, log: LogFn = _noop_log,
                 cancel: threading.Event | None = None) -> dict:
    card = Path(card)
    if not card.is_dir():
        raise ToolError(f"Card not found: {card}")
    _ensure_outside_card(card, out)
    excluded_roots = [] if include_roms else ["Roms"]
    log("Scanning card...")
    files = scan_for_image(card, excluded_roots, cancel)
    total = sum(st.st_size for _, _, st in files)
    log(f"{len(files)} files, {human(total)} to pack.")

    manifest = {
        "type": "miyoo-card-image",
        "format": FORMAT_VERSION,
        "tool": f"{TOOL_NAME} {TOOL_VERSION}",
        "created": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "onion_version": onion_version(card),
        "file_count": len(files),
        "total_bytes": total,
        "excluded_roots": excluded_roots,
        "note": note,
    }
    prog = _Progress(total, progress, "Packing")
    tmp = out.with_name(out.name + ".part")
    try:
        with zipfile.ZipFile(tmp, "w", allowZip64=True, compresslevel=6) as zf:
            zf.writestr(IMAGE_MANIFEST, json.dumps(manifest, indent=2))
            for rel, p, st in files:
                rule = sanitize_rule(rel)
                if rule:
                    zi = _zipinfo(rel, st, compress)
                    zf.writestr(zi, sanitize_bytes(p.read_bytes(), rule))
                    prog.tick(st.st_size, f"Packing {rel}")
                    log(f"Removed credentials from {rel}")
                    continue
                prog.set_label(f"Packing {rel}")
                _copy_into_zip(zf, p, _zipinfo(rel, st, compress), prog.tick, cancel)
        os.replace(tmp, out)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    log(f"Image written: {out} ({human(out.stat().st_size)})")
    return manifest


def backup_saves(card: Path, out: Path, *, progress: ProgressFn | None = None,
                 log: LogFn = _noop_log, cancel: threading.Event | None = None) -> dict:
    card = Path(card)
    if not card.is_dir():
        raise ToolError(f"Card not found: {card}")
    _ensure_outside_card(card, out)
    log("Looking for saves...")
    personal, private = scan_personal(card, cancel)
    total = sum(st.st_size for _, _, st in personal + private)
    log(f"{len(personal)} save/personal files, {human(total)}.")
    manifest = {
        "type": "miyoo-saves-backup",
        "format": FORMAT_VERSION,
        "tool": f"{TOOL_NAME} {TOOL_VERSION}",
        "created": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "onion_version": onion_version(card),
        "file_count": len(personal),
        "total_bytes": total,
        "private_files": [rel for rel, _, _ in private],
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    prog = _Progress(total, progress, "Backing up")
    tmp = out.with_name(out.name + ".part")
    try:
        with zipfile.ZipFile(tmp, "w", allowZip64=True, compresslevel=6) as zf:
            zf.writestr(BACKUP_MANIFEST, json.dumps(manifest, indent=2))
            for rel, p, st in personal:
                prog.set_label(f"Backing up {rel}")
                _copy_into_zip(zf, p, _zipinfo(rel, st, True), prog.tick, cancel)
            for rel, p, st in private:
                _copy_into_zip(zf, p, _zipinfo(f"{PRIVATE_DIR}/{rel}", st, True), prog.tick, cancel)
        # Verify before anyone relies on it (e.g. before erasing the card).
        with zipfile.ZipFile(tmp) as zf:
            bad = zf.testzip()
            if bad:
                raise ToolError(f"Backup verification failed at {bad}.")
        os.replace(tmp, out)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    log(f"Backup written and verified: {out}")
    return manifest


def restore_saves(card: Path, backup: Path, *, progress: ProgressFn | None = None,
                  log: LogFn = _noop_log, cancel: threading.Event | None = None) -> None:
    card = Path(card)
    m = read_manifest(backup, BACKUP_MANIFEST)
    if m.get("type") != "miyoo-saves-backup":
        raise ToolError(f"{backup.name} is not a saves backup made by this tool.")
    with zipfile.ZipFile(backup) as zf:
        members = [zi for zi in zf.infolist() if not zi.is_dir() and zi.filename != BACKUP_MANIFEST]
        saves = [zi for zi in members if not zi.filename.startswith(PRIVATE_DIR + "/")]
        privs = [zi for zi in members if zi.filename.startswith(PRIVATE_DIR + "/")]
        prog = _Progress(sum(zi.file_size for zi in saves), progress, "Restoring saves")
        for zi in saves:
            prog.set_label(f"Restoring {zi.filename}")
            _extract_member(zf, zi, _safe_target(card, zi.filename), prog.tick, cancel)
        log(f"Restored {len(saves)} save/personal files.")
        for zi in privs:
            rel = zi.filename[len(PRIVATE_DIR) + 1:]
            rule = sanitize_rule(rel)
            target = _safe_target(card, rel)
            if not rule:
                continue
            original = zf.read(zi)
            if target.exists():
                _make_writable(target)
                target.write_bytes(merge_private(target.read_bytes(), original, rule))
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(original)
            log(f"Restored your credentials in {rel}")


def wipe_card(card: Path, keep_roots: Iterable[str] = (), *, log: LogFn = _noop_log,
              cancel: threading.Event | None = None) -> None:
    check_wipe_allowed(card)
    keep = {k.lower() for k in list(keep_roots) + WIPE_KEEP}

    def onerror(func, path, _exc):
        _make_writable(Path(path))
        func(path)

    for child in sorted(card.iterdir()):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        if child.name.lower() in keep:
            log(f"Keeping {child.name}")
            continue
        log(f"Erasing {child.name}")
        try:
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, onerror=onerror)
            else:
                _make_writable(child)
                child.unlink()
        except OSError as e:
            # Leftovers such as FSCK0005.REC can be too corrupt to delete. They are
            # harmless, so don't abandon a half-erased card over one.
            if is_junk(child.name) and card.exists():
                log(f"WARNING: skipped {child.name}, it can't be deleted ({e.strerror or e}). "
                    "The card has filesystem errors: repair it with chkdsk (Windows) or fsck.")
                continue
            raise _io_error(e, "erasing", Path(e.filename or child)) from e


def install_image(card: Path, image: Path, *, backup_to: Path | None, clean: bool,
                  progress: ProgressFn | None = None, log: LogFn = _noop_log,
                  cancel: threading.Event | None = None) -> None:
    """Back up saves -> (erase card) -> extract image -> restore saves."""
    card = Path(card)
    if not card.is_dir():
        raise ToolError(f"Card not found: {card}")
    m = read_manifest(image, IMAGE_MANIFEST)
    if m.get("type") != "miyoo-card-image":
        raise ToolError(f"{image.name} is not a card image made by this tool.")
    if m.get("format", 0) > FORMAT_VERSION:
        raise ToolError("This image was made by a newer version of the tool. Please update.")
    if clean:
        check_wipe_allowed(card)  # fail before doing anything

    # Space check
    usage = shutil.disk_usage(card)
    free = usage.free
    if clean:
        free = usage.total - _bytes_kept_on_wipe(card, m.get("excluded_roots", []))
    need = m.get("total_bytes", 0) + 50 * 1024 * 1024
    if need > free:
        raise ToolError(f"Not enough space on the card: image needs {human(need)}, "
                        f"about {human(free)} would be available.")

    def step(name):
        log(f"== {name} ==")

    if backup_to is not None:
        step("1/4 Backing up your saves")
        backup_saves(card, backup_to, progress=progress, log=log, cancel=cancel)
    if clean:
        step("2/4 Erasing card")
        wipe_card(card, keep_roots=m.get("excluded_roots", []), log=log, cancel=cancel)

    step("3/4 Writing image")
    with zipfile.ZipFile(image) as zf:
        members = [zi for zi in zf.infolist() if not zi.is_dir() and zi.filename != IMAGE_MANIFEST]
        prog = _Progress(sum(zi.file_size for zi in members), progress, "Writing")
        for zi in members:
            prog.set_label(f"Writing {zi.filename}")
            _extract_member(zf, zi, _safe_target(card, zi.filename), prog.tick, cancel)
    log(f"Wrote {len(members)} files.")

    if backup_to is not None:
        step("4/4 Restoring your saves")
        restore_saves(card, backup_to, progress=progress, log=log, cancel=cancel)
    log("Done. Eject the card safely before removing it.")


def _bytes_kept_on_wipe(card: Path, keep_roots: list[str]) -> int:
    keep = {k.lower() for k in keep_roots + WIPE_KEEP}
    total = 0
    for child in card.iterdir():
        if child.name.lower() in keep:
            for dp, _, fns in os.walk(child):
                for f in fns:
                    try:
                        total += os.path.getsize(os.path.join(dp, f))
                    except OSError:
                        pass
    return total


def default_backup_path(card: Path) -> Path:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    return Path.home() / "MiyooCardTool" / "backups" / f"saves-{stamp}.zip"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _cli_progress():
    state = {"last": -1}

    def cb(done, total, _msg):
        pct = int(done * 100 / total)
        if pct != state["last"]:
            state["last"] = pct
            bar = "#" * (pct // 4)
            print(f"\r  [{bar:<25}] {pct:3d}%  {human(done)} / {human(total)}   ", end="", flush=True)
            if pct >= 100:
                print()
    return cb


def _confirm(question: str) -> bool:
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def cli(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="miyoo_card_tool", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="list SD cards that are plugged in")

    p = sub.add_parser("create", help="create a shareable image from a card")
    p.add_argument("card", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--no-roms", action="store_true", help="leave the Roms folder out")
    p.add_argument("--no-compress", action="store_true", help="faster, larger file")
    p.add_argument("--note", default="", help="text shown to people installing the image")
    p.add_argument("--dry-run", action="store_true", help="only report what would be included")

    p = sub.add_parser("install", help="install a shared image onto a card, keeping your saves")
    p.add_argument("card", type=Path)
    p.add_argument("image", type=Path)
    p.add_argument("--clean", action="store_true", help="erase the card before installing (recommended)")
    p.add_argument("--backup", type=Path, help="where to write the saves backup")
    p.add_argument("--no-backup", action="store_true", help="don't back up/restore saves")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")

    p = sub.add_parser("backup", help="back up saves from a card")
    p.add_argument("card", type=Path)
    p.add_argument("out", type=Path, nargs="?")

    p = sub.add_parser("restore", help="restore a saves backup onto a card")
    p.add_argument("card", type=Path)
    p.add_argument("backup", type=Path)

    a = ap.parse_args(argv)
    try:
        if a.cmd == "list":
            cards = list_candidate_cards()
            for path, label in cards:
                print(f"{label}  -  {describe_card(path)}")
            if not cards:
                print("No removable drives found.")
        elif a.cmd == "create":
            if a.dry_run:
                files = scan_for_image(a.card, [] if not a.no_roms else ["Roms"])
                personal, private = scan_personal(a.card)
                print(f"Image would contain {len(files)} files, {human(sum(s.st_size for *_, s in files))}.")
                print(f"Left out as personal: {len(personal)} files, "
                      f"{human(sum(s.st_size for *_, s in personal))}.")
                print("Credentials removed from: " + (", ".join(r for r, *_ in private) or "(none)"))
                return 0
            create_image(a.card, a.out, include_roms=not a.no_roms, compress=not a.no_compress,
                         note=a.note, progress=_cli_progress(), log=print)
        elif a.cmd == "install":
            m = read_manifest(a.image, IMAGE_MANIFEST)
            print(f"Image: {m.get('onion_version') or 'unknown OS version'}, "
                  f"{m.get('file_count')} files, {human(m.get('total_bytes', 0))}, created {m.get('created')}")
            if m.get("note"):
                print(f"Note from creator: {m['note']}")
            backup = None if a.no_backup else (a.backup or default_backup_path(a.card))
            if not a.yes:
                what = "ERASE everything on" if a.clean else "overwrite files on"
                if not _confirm(f"This will {what} {a.card}. Saves backup: {backup or 'NONE'}. Continue?"):
                    return 1
            install_image(a.card, a.image, backup_to=backup, clean=a.clean,
                          progress=_cli_progress(), log=print)
        elif a.cmd == "backup":
            backup_saves(a.card, a.out or default_backup_path(a.card), progress=_cli_progress(), log=print)
        elif a.cmd == "restore":
            restore_saves(a.card, a.backup, progress=_cli_progress(), log=print)
    except ToolError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    return 0


# --------------------------------------------------------------------------- #
# GUI
# --------------------------------------------------------------------------- #

def gui() -> int:
    import queue
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title(f"{TOOL_NAME} {TOOL_VERSION}")
    root.minsize(620, 520)
    events: "queue.Queue[tuple]" = queue.Queue()
    cancel = threading.Event()
    busy = {"on": False}

    frm = ttk.Frame(root, padding=14)
    frm.pack(fill="both", expand=True)

    # Card picker
    ttk.Label(frm, text="SD card", font=("", 10, "bold")).grid(row=0, column=0, sticky="w")
    card_var = tk.StringVar()
    card_info = tk.StringVar()
    card_box = ttk.Combobox(frm, textvariable=card_var, width=48)
    card_box.grid(row=1, column=0, sticky="we", pady=(2, 0))

    def card_path() -> Path:
        v = card_var.get().strip()
        for path, label in getattr(card_box, "_cards", []):
            if v == label:
                return path
        return Path(v)

    def refresh_cards():
        cards = list_candidate_cards()
        card_box._cards = cards
        card_box["values"] = [label for _, label in cards]
        miyoo = [label for p, label in cards if looks_like_miyoo_card(p)]
        if miyoo and not card_var.get():
            card_var.set(miyoo[0])
        update_info()

    def browse_card():
        d = filedialog.askdirectory(title="Choose the SD card (its top folder)")
        if d:
            card_var.set(d)

    def update_info(*_):
        p = card_path()
        if card_var.get() and p.is_dir():
            try:
                u = shutil.disk_usage(p)
                card_info.set(f"{describe_card(p)}  ·  {human(u.used)} used of {human(u.total)}")
            except OSError:
                card_info.set(describe_card(p))
        else:
            card_info.set("Insert the SD card into your computer, then press Refresh.")

    card_var.trace_add("write", update_info)
    btns = ttk.Frame(frm)
    btns.grid(row=1, column=1, padx=(6, 0))
    ttk.Button(btns, text="Refresh", command=refresh_cards).pack(side="left")
    ttk.Button(btns, text="Browse…", command=browse_card).pack(side="left", padx=(4, 0))
    ttk.Label(frm, textvariable=card_info, foreground="#555").grid(row=2, column=0, columnspan=2, sticky="w")

    # Actions
    share = ttk.LabelFrame(frm, text="Share my setup", padding=10)
    share.grid(row=3, column=0, columnspan=2, sticky="we", pady=(14, 0))
    roms_var = tk.BooleanVar(value=True)
    compress_var = tk.BooleanVar(value=True)
    ttk.Label(share, text="Makes a .zip of this card without your saves, play history, screenshots or passwords.",
              wraplength=560).grid(row=0, column=0, columnspan=3, sticky="w")
    ttk.Checkbutton(share, text="Include ROMs", variable=roms_var).grid(row=1, column=0, sticky="w")
    ttk.Checkbutton(share, text="Compress (smaller, slower)", variable=compress_var).grid(row=1, column=1, sticky="w")
    create_btn = ttk.Button(share, text="Create shareable image…")
    create_btn.grid(row=1, column=2, sticky="e")
    share.columnconfigure(1, weight=1)

    inst = ttk.LabelFrame(frm, text="Install a shared setup", padding=10)
    inst.grid(row=4, column=0, columnspan=2, sticky="we", pady=(10, 0))
    keep_var = tk.BooleanVar(value=True)
    clean_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(inst, text="Back up my saves first and put them back afterwards",
                    variable=keep_var).grid(row=0, column=0, sticky="w")
    ttk.Checkbutton(inst, text="Erase the card first (clean install, recommended)",
                    variable=clean_var).grid(row=1, column=0, sticky="w")
    install_btn = ttk.Button(inst, text="Install image…")
    install_btn.grid(row=0, column=1, rowspan=2, sticky="e")
    inst.columnconfigure(0, weight=1)

    saves = ttk.LabelFrame(frm, text="Just my saves", padding=10)
    saves.grid(row=5, column=0, columnspan=2, sticky="we", pady=(10, 0))
    backup_btn = ttk.Button(saves, text="Back up saves…")
    backup_btn.pack(side="left")
    restore_btn = ttk.Button(saves, text="Restore saves…")
    restore_btn.pack(side="left", padx=(6, 0))

    # Progress + log
    status = tk.StringVar(value="Ready.")
    pbar = ttk.Progressbar(frm, maximum=1000)
    pbar.grid(row=6, column=0, sticky="we", pady=(14, 0))
    cancel_btn = ttk.Button(frm, text="Cancel", state="disabled", command=lambda: cancel.set())
    cancel_btn.grid(row=6, column=1, pady=(14, 0), padx=(6, 0))
    ttk.Label(frm, textvariable=status, foreground="#555").grid(row=7, column=0, columnspan=2, sticky="w")
    logbox = tk.Text(frm, height=9, wrap="none", state="disabled", font=("Consolas", 9) if os.name == "nt" else None)
    logbox.grid(row=8, column=0, columnspan=2, sticky="nsew", pady=(6, 0))
    frm.columnconfigure(0, weight=1)
    frm.rowconfigure(8, weight=1)
    action_buttons = [create_btn, install_btn, backup_btn, restore_btn]

    def append_log(msg):
        logbox.configure(state="normal")
        logbox.insert("end", msg + "\n")
        logbox.see("end")
        logbox.configure(state="disabled")

    def run(label, fn, cancellable=True):
        if busy["on"]:
            return
        busy["on"] = True
        cancel.clear()
        for b in action_buttons:
            b.configure(state="disabled")
        cancel_btn.configure(state="normal" if cancellable else "disabled")
        pbar["value"] = 0
        status.set(label + "…")
        append_log(f"--- {label} ---")

        def worker():
            try:
                fn(lambda d, t, m: events.put(("progress", d, t, m)),
                   lambda m: events.put(("log", m)))
                events.put(("done", f"{label}: finished."))
            except Cancelled:
                events.put(("done", f"{label}: cancelled."))
            except ToolError as e:
                events.put(("error", str(e)))
            except Exception as e:  # noqa: BLE001 - show anything unexpected
                events.put(("error", f"{type(e).__name__}: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def pump():
        try:
            while True:
                ev = events.get_nowait()
                if ev[0] == "progress":
                    _, d, t, m = ev
                    pbar["value"] = d * 1000 / max(t, 1)
                    status.set(f"{m[:90]}  ({human(d)} / {human(t)})")
                elif ev[0] == "log":
                    append_log(ev[1])
                else:
                    busy["on"] = False
                    for b in action_buttons:
                        b.configure(state="normal")
                    cancel_btn.configure(state="disabled")
                    if ev[0] == "done":
                        status.set(ev[1])
                        append_log(ev[1])
                        if "cancelled" not in ev[1]:
                            pbar["value"] = 1000
                            messagebox.showinfo(TOOL_NAME, ev[1])
                    else:
                        status.set("Error.")
                        append_log("ERROR: " + ev[1])
                        messagebox.showerror(TOOL_NAME, ev[1])
        except queue.Empty:
            pass
        root.after(80, pump)

    def need_card() -> Path | None:
        p = card_path()
        if not card_var.get().strip() or not p.is_dir():
            messagebox.showwarning(TOOL_NAME, "Choose your SD card first.")
            return None
        return p

    def do_create():
        card = need_card()
        if not card:
            return
        v = (onion_version(card) or "card").split("-")[0]
        out = filedialog.asksaveasfilename(
            title="Save shareable image", defaultextension=".zip",
            initialfile=f"miyoo-setup-{v}-{dt.date.today():%Y%m%d}.zip",
            filetypes=[("Card image", "*.zip")])
        if not out:
            return
        if roms_var.get():
            if not messagebox.askokcancel(
                    TOOL_NAME, "ROMs and BIOS files are included. Only share games you have the "
                    "right to share.\n\nContinue?"):
                return
        run("Create image", lambda pr, lg: create_image(
            card, Path(out), include_roms=roms_var.get(), compress=compress_var.get(),
            progress=pr, log=lg, cancel=cancel))

    def do_install():
        card = need_card()
        if not card:
            return
        img = filedialog.askopenfilename(title="Open shared image", filetypes=[("Card image", "*.zip")])
        if not img:
            return
        try:
            m = read_manifest(Path(img), IMAGE_MANIFEST)
        except ToolError as e:
            messagebox.showerror(TOOL_NAME, str(e))
            return
        if m.get("type") != "miyoo-card-image":
            messagebox.showerror(TOOL_NAME, "That file isn't a card image made with this tool.")
            return
        clean = clean_var.get()
        if clean:
            try:
                check_wipe_allowed(card)
            except ToolError as e:
                messagebox.showerror(TOOL_NAME, str(e))
                return
        backup = None
        if keep_var.get():
            b = filedialog.asksaveasfilename(
                title="Where should your saves backup go?", defaultextension=".zip",
                initialdir=str(default_backup_path(card).parent),
                initialfile=default_backup_path(card).name, filetypes=[("Zip", "*.zip")])
            if not b:
                return
            backup = Path(b)
        lines = [
            f"Image: {m.get('onion_version') or 'unknown OS'} · {m.get('file_count')} files · "
            f"{human(m.get('total_bytes', 0))}",
            f"Created: {m.get('created', '?')}",
        ]
        if m.get("excluded_roots"):
            lines.append(f"Not included (your copy is kept): {', '.join(m['excluded_roots'])}")
        if m.get("note"):
            lines.append(f"\nNote: {m['note']}")
        lines.append("")
        lines.append(f"Card: {card}")
        lines.append("EVERYTHING on the card will be erased first." if clean
                     else "Files on the card will be overwritten.")
        lines.append(f"Saves backup: {backup}" if backup else "Your saves will NOT be backed up!")
        lines.append("\nDon't remove the card until this finishes. Continue?")
        if not messagebox.askyesno(TOOL_NAME, "\n".join(lines), icon="warning"):
            return
        run("Install image", lambda pr, lg: install_image(
            card, Path(img), backup_to=backup, clean=clean, progress=pr, log=lg),
            cancellable=False)

    def do_backup():
        card = need_card()
        if not card:
            return
        out = filedialog.asksaveasfilename(
            title="Save saves backup", defaultextension=".zip",
            initialdir=str(default_backup_path(card).parent),
            initialfile=default_backup_path(card).name, filetypes=[("Zip", "*.zip")])
        if out:
            run("Back up saves", lambda pr, lg: backup_saves(card, Path(out), progress=pr, log=lg, cancel=cancel))

    def do_restore():
        card = need_card()
        if not card:
            return
        b = filedialog.askopenfilename(title="Open saves backup",
                                       initialdir=str(default_backup_path(card).parent),
                                       filetypes=[("Zip", "*.zip")])
        if b and messagebox.askyesno(TOOL_NAME, f"Restore saves from\n{b}\nonto {card}?\n\n"
                                                "Existing saves with the same names will be replaced."):
            run("Restore saves", lambda pr, lg: restore_saves(card, Path(b), progress=pr, log=lg),
                cancellable=False)

    create_btn.configure(command=do_create)
    install_btn.configure(command=do_install)
    backup_btn.configure(command=do_backup)
    restore_btn.configure(command=do_restore)

    def on_close():
        if busy["on"] and not messagebox.askyesno(
                TOOL_NAME, "An operation is still running. Quitting now may leave the card "
                           "half-written. Quit anyway?"):
            return
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    refresh_cards()
    pump()
    root.mainloop()
    return 0


def _attach_windows_console() -> None:
    """A windowed .exe has no stdout. When run from a terminal with arguments,
    borrow that terminal so the CLI can print and prompt."""
    if os.name != "nt" or sys.stdout is not None:
        return
    import ctypes
    if not ctypes.windll.kernel32.AttachConsole(-1):  # ATTACH_PARENT_PROCESS
        ctypes.windll.kernel32.AllocConsole()
    sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace")
    sys.stderr = sys.stdout
    sys.stdin = open("CONIN$", "r", encoding="utf-8", errors="replace")
    print()  # the shell has already printed its prompt; start on a fresh line


def main() -> int:
    if len(sys.argv) > 1:
        _attach_windows_console()
        return cli(sys.argv[1:])
    try:
        import tkinter  # noqa: F401
    except ImportError:
        print("The window needs Tkinter, which this Python doesn't have.\n"
              "Install it (Debian/Ubuntu: sudo apt install python3-tk, Fedora: sudo dnf install "
              "python3-tkinter, Arch: sudo pacman -S tk) or use the command line: --help",
              file=sys.stderr)
        return 1
    return gui()


if __name__ == "__main__":
    sys.exit(main())
