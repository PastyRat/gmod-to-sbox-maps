"""
GMod -> s&box map picker
========================

s&box can load Garry's Mod maps, but it only looks inside the GarrysMod install
folder. Maps you subscribed to on the Workshop are mostly stored somewhere else
(steamapps/workshop/content/4000), so s&box never sees them.

This tool lists every GMod Workshop addon that contains a map and lets you tick
the ones you want in s&box. For each ticked addon it:

  1. Hard-links the addon into  GarrysMod/garrysmod/sbox_maps/
     (a hard link is a second name for the same file: it uses no extra disk
     space, and GMod ignores that folder, so GMod itself is unaffected).
  2. Builds a small "pakfix" addon next to it. Some maps keep prop materials
     only inside the .bsp's built-in pakfile, and s&box shows those as the
     red/black missing texture. The pakfix copies them out so s&box finds them.

Older addons that GMod never unpacked (*_legacy.bin) are unpacked into
sbox_maps instead of linked, so those do take disk space.

Maps s&box can already see (GMod's cache folder) are listed too: ticking those
only builds the pakfix.

Unticking removes the link and pakfix. It never touches your Workshop files.

It never lets the drive drop below 2 GB of free space (KEEP_FREE_BYTES below), and it
asks before changes that copy or unpack a lot of data.

Folders are found automatically through Steam. If that fails, or you want to
use different ones, click "Folders…" to choose them. Your choice is saved in
gmod_map_picker_settings.json next to this script.

Run it:  double-click this file, or  python gmod_map_picker.py
Restart s&box after applying changes, because it only scans content at startup.
"""

import contextlib
import io
import json
import lzma
import os
import queue
import re
import shutil
import struct
import subprocess
import threading
import time
import traceback
import zipfile
import zlib
import base64
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

# ---------------------------------------------------------------------------
# Settings you might want to change
# ---------------------------------------------------------------------------

# Leave as None to find Steam automatically from the registry.
STEAM_PATH_OVERRIDE = None          # e.g. "E:\steam"
# Folder (inside GarrysMod/garrysmod) where s&box-only content is placed.
SBOX_FOLDER_NAME = "sbox_maps"
# Bump this if the pakfix format changes, so old pakfixes get rebuilt.
PAKFIX_VERSION = 3
# Nothing this tool writes may leave less free space than this on the drive.
KEEP_FREE_BYTES = 2 << 30

GMOD_APP_ID = "4000"

# Limits that stop a damaged or booby-trapped Workshop addon from using huge amounts of
# memory or disk. Real addons are far below all of them.
MAX_HEADER_BYTES = 64 << 20        # an addon's title, description and file list
LZMA_MEMLIMIT = 256 << 20          # old-format addons use at most a 32 MB dictionary
MAX_PAK_FILE_BYTES = 256 << 20     # one material/model file inside a map's pakfile
MAX_PAKFIX_BYTES = 2 << 30         # a whole pakfix
MAX_THUMB_BYTES = 8 << 20          # a map's preview picture
LEFTOVER_MIN_AGE = 5 * 60          # seconds a .tmp file must sit untouched before it counts as a leftover

# Full path, so a program called tasklist.exe in the current folder can't run instead.
TASKLIST = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "tasklist.exe")


# ---------------------------------------------------------------------------
# Finding Steam, GMod and the Workshop folders
# ---------------------------------------------------------------------------

def find_steam_path():
    if STEAM_PATH_OVERRIDE:
        return STEAM_PATH_OVERRIDE
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            return os.path.normpath(winreg.QueryValueEx(key, "SteamPath")[0])
    except OSError:
        return None


def _unique_paths(paths):
    """Removes duplicates (ignoring case and slashes) but keeps the original spelling."""
    seen, out = set(), []
    for p in paths:
        key = os.path.normcase(os.path.normpath(p))
        if key not in seen:
            seen.add(key)
            out.append(os.path.normpath(p))
    return out


def auto_detect_paths():
    """Asks Steam where things are. Returns (gmod_dir or None, [workshop dirs]); never raises."""
    steam = find_steam_path()
    if not steam or not os.path.isdir(steam):
        return None, []
    libraries = [steam]
    vdf = os.path.join(steam, "steamapps", "libraryfolders.vdf")
    try:
        with open(vdf, encoding="utf-8", errors="replace") as f:
            for m in re.finditer(r'"path"\s+"([^"]+)"', f.read()):
                libraries.append(m.group(1).replace("\\\\", "\\"))
    except OSError:
        pass

    gmod_dir = None
    workshop_dirs = []
    for lib in _unique_paths(libraries):
        manifest = os.path.join(lib, "steamapps", f"appmanifest_{GMOD_APP_ID}.acf")
        if gmod_dir is None and os.path.exists(manifest):
            with open(manifest, encoding="utf-8", errors="replace") as f:
                m = re.search(r'"installdir"\s+"([^"]+)"', f.read())
            candidate = os.path.join(lib, "steamapps", "common", m.group(1) if m else "GarrysMod")
            if os.path.isdir(candidate):
                gmod_dir = candidate
        ws = os.path.join(lib, "steamapps", "workshop", "content", GMOD_APP_ID)
        if os.path.isdir(ws):
            workshop_dirs.append(ws)
    return gmod_dir, workshop_dirs


# --- Folders chosen by hand (the "Folders…" button) are saved next to this script ---

SETTINGS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gmod_map_picker_settings.json")


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        s = {}
    return {"gmod_dir": s.get("gmod_dir") or "",
            "workshop_dirs": [d for d in s.get("workshop_dirs", []) if d]}


def save_settings(settings):
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)


def normalize_gmod_dir(path):
    """Accepts the GarrysMod install folder, or the 'garrysmod' folder inside it. None if neither."""
    path = os.path.normpath(path)
    if os.path.isdir(os.path.join(path, "garrysmod")):
        return path
    if os.path.basename(path).lower() == "garrysmod" and os.path.exists(os.path.join(path, "garrysmod_dir.vpk")):
        return os.path.dirname(path)
    return None


def _has_workshop_items(path):
    try:
        return any(name.isdigit() and os.path.isdir(os.path.join(path, name)) for name in os.listdir(path))
    except OSError:
        return False


def normalize_workshop_dir(path):
    """Accepts ...\\workshop\\content\\4000 itself, or any folder above it (a Steam library,
    its steamapps folder, ...). None if no GMod Workshop folder is found there."""
    path = os.path.normpath(path)
    if os.path.basename(path) == GMOD_APP_ID or _has_workshop_items(path):
        return path if os.path.isdir(path) else None
    for sub in (["content", GMOD_APP_ID], ["workshop", "content", GMOD_APP_ID],
                ["steamapps", "workshop", "content", GMOD_APP_ID]):
        candidate = os.path.join(path, *sub)
        if os.path.isdir(candidate):
            return candidate
    return None


def find_paths(settings=None):
    """Returns (gmod_dir, [workshop content dirs]). Hand-picked folders win over detected ones."""
    settings = settings or load_settings()
    auto_gmod, auto_ws = auto_detect_paths()

    gmod_dir = auto_gmod
    if settings["gmod_dir"]:
        gmod_dir = normalize_gmod_dir(settings["gmod_dir"])
        if gmod_dir is None:
            raise RuntimeError(f"The Garry's Mod folder you chose doesn't look right:\n{settings['gmod_dir']}\n\n"
                               "Click 'Folders…' and choose the GarrysMod folder (the one containing 'garrysmod').")
    if gmod_dir is None:
        raise RuntimeError("Couldn't find Garry's Mod automatically.\n\n"
                           "Click 'Folders…' and choose your GarrysMod folder.")

    if settings["workshop_dirs"]:
        workshop_dirs = [d for d in (normalize_workshop_dir(p) for p in settings["workshop_dirs"]) if d]
    else:
        workshop_dirs = list(auto_ws)
        # GMod's own library usually holds its Workshop downloads, even if Steam couldn't be asked.
        derived = os.path.join(os.path.dirname(os.path.dirname(gmod_dir)), "workshop", "content", GMOD_APP_ID)
        if os.path.isdir(derived):
            workshop_dirs.append(derived)
    return gmod_dir, _unique_paths(workshop_dirs)


# ---------------------------------------------------------------------------
# GMA (GMod addon) files
# ---------------------------------------------------------------------------

class GmaEntry:
    __slots__ = ("name", "size", "offset")

    def __init__(self, name, size, offset):
        self.name, self.size, self.offset = name, size, offset


class GmaInfo:
    def __init__(self, title, description, author, entries):
        self.title = title
        self.description = description
        self.author = author
        self.entries = entries

    @property
    def maps(self):
        return sorted(e.name[5:-4] for e in self.entries if re.fullmatch(r"maps/[^/]+\.bsp", e.name))

    def entry(self, name):
        return next((e for e in self.entries if e.name == name), None)


class _ChunkReader:
    """Reads a GMA header from any source of byte chunks (a file, or an LZMA stream)."""

    def __init__(self, next_chunk):
        self.next_chunk = next_chunk
        self.buf = bytearray()
        self.pos = 0

    def _more(self):
        if len(self.buf) > MAX_HEADER_BYTES:
            raise ValueError("addon header is far too large (damaged file?)")
        chunk = self.next_chunk()
        if not chunk:
            raise EOFError("unexpected end of addon file")
        self.buf += chunk

    def read(self, n):
        while len(self.buf) - self.pos < n:
            self._more()
        out = bytes(self.buf[self.pos:self.pos + n])
        self.pos += n
        return out

    def cstr(self):
        while True:
            end = self.buf.find(0, self.pos)
            if end >= 0:
                s = self.buf[self.pos:end].decode("utf-8", "replace")
                self.pos = end + 1
                return s
            self._more()


class NotAGma(ValueError):
    """Workshop items that aren't addons (dupes, saves) live in the same folder."""


def _parse_gma(reader):
    if reader.read(4) != b"GMAD":
        raise NotAGma("not a GMA file")
    version = reader.read(1)[0]
    reader.read(16)                                   # steam id, timestamp
    if version > 1:
        while reader.cstr():                          # required content list
            pass
    title, description, author = reader.cstr(), reader.cstr(), reader.cstr()
    reader.read(4)                                    # addon version
    raw = []
    while struct.unpack("<I", reader.read(4))[0] != 0:
        name = reader.cstr().replace("\\", "/").lower()
        size, _crc = struct.unpack("<qI", reader.read(12))
        if size < 0:
            raise ValueError(f"negative file size in addon header ({name}): damaged file?")
        raw.append((name, size))
    offset = reader.pos
    entries = []
    for name, size in raw:
        entries.append(GmaEntry(name, size, offset))
        offset += size
    return GmaInfo(title, description, author, entries)


def read_gma(path):
    with open(path, "rb") as f:
        return _parse_gma(_ChunkReader(lambda: f.read(1 << 16)))


def _lzma_chunks(path, max_out=4 << 20):
    """Unpacks an old-format addon in pieces of at most max_out bytes. LZMA can shrink data
    7000:1, so without that limit one step of a booby-trapped file could need gigabytes of RAM."""
    decomp = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE, memlimit=LZMA_MEMLIMIT)
    with open(path, "rb") as f:
        while not decomp.eof:
            raw = b""
            if decomp.needs_input:
                raw = f.read(1 << 20)
                if not raw:
                    raise EOFError("addon file ends too early (damaged, or still downloading?)")
            out = decomp.decompress(raw, max_length=max_out)
            if out:
                yield out


def read_legacy_bin(path):
    """Old Workshop downloads are LZMA-compressed GMAs. Reads just the header."""
    chunks = _lzma_chunks(path)
    return _parse_gma(_ChunkReader(lambda: next(chunks, b"")))


def legacy_unpacked_size(path):
    with open(path, "rb") as f:
        f.seek(5)
        return struct.unpack("<Q", f.read(8))[0]


def read_file_part(path, offset, size):
    with open(path, "rb") as f:
        f.seek(offset)
        return f.read(size)


@contextlib.contextmanager
def new_file(path):
    """Gives a temporary name to write path's new contents to. When the block ends, the finished
    file takes path's place in one step; if anything fails, the half-written file is deleted."""
    tmp = path + ".tmp"
    try:
        yield tmp
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def write_gma(path, title, description, files):
    """Writes a GMA containing files: {path_in_addon: bytes}."""
    crc = 0
    with new_file(path) as tmp, open(tmp, "wb") as f:
        def w(b):
            nonlocal crc
            crc = zlib.crc32(b, crc)
            f.write(b)

        w(b"GMAD" + bytes([3]) + struct.pack("<QQ", 0, int(time.time())) + b"\0")
        for s in (title, description, "gmod_map_picker"):
            w(s.encode("utf-8") + b"\0")
        w(struct.pack("<i", 1))
        for i, (name, data) in enumerate(files.items(), 1):
            w(struct.pack("<I", i) + name.encode("utf-8") + b"\0" + struct.pack("<qI", len(data), zlib.crc32(data)))
        w(struct.pack("<I", 0))
        for data in files.values():
            w(data)
        f.write(struct.pack("<I", crc & 0xFFFFFFFF))


# ---------------------------------------------------------------------------
# Pakfix: copy prop materials out of each map's built-in pakfile
# ---------------------------------------------------------------------------

BSP_HEADER_SIZE = 8 + 64 * 16


def read_bsp_pakfile(f, bsp_offset, bsp_size):
    """Returns the raw pakfile (a zip) embedded in a .bsp, or None if it has none.
    Raises ValueError if the .bsp says its pakfile lies outside the .bsp."""
    if bsp_size < BSP_HEADER_SIZE:
        return None
    f.seek(bsp_offset)
    header = f.read(BSP_HEADER_SIZE)
    if len(header) < BSP_HEADER_SIZE or header[:4] != b"VBSP":
        return None
    lump_offset, lump_length, _ver, _cc = struct.unpack_from("<iiii", header, 8 + 40 * 16)
    if lump_length <= 0:
        return None
    if lump_offset < 0 or lump_offset + lump_length > bsp_size:
        raise ValueError("pakfile position is outside the map file")
    f.seek(bsp_offset + lump_offset)
    return f.read(lump_length)


# A material file's values that might name a texture or another material, e.g.  "$basetexture" "models/x/y"
VMT_VALUE_RE = re.compile(r'^\s*"?[$%]?\w+"?\s+"?([^"\r\n{}]+?)"?\s*$', re.M)


def pakfix_entries(zf):
    """Which files of a map's pakfile go in the pakfix.

    s&box can't find prop materials (materials/models/...) that only exist inside the map, so those
    are copied out. Once a material is found outside the map, s&box also looks for its textures
    outside the map, so every texture (or included material) it names that only exists inside the
    map is copied too. Everything else, decals and wall textures included, stays in the map, where
    s&box already finds it. Tested on gm_boreas: copying materials without their textures broke the
    trees and the decals."""
    by_name = {zi.filename.replace("\\", "/").lower(): zi for zi in zf.infolist()}
    todo = [n for n in by_name if n.startswith("materials/models/") and n.endswith(".vmt")]
    picked = {}
    while todo:
        name = todo.pop()
        if name in picked:
            continue
        picked[name] = by_name[name]
        if not name.endswith(".vmt") or by_name[name].file_size > 64 * 1024:
            continue
        try:
            text = zf.read(by_name[name]).decode("utf-8", "replace")
        except Exception:
            continue
        for m in VMT_VALUE_RE.finditer(text):
            value = m.group(1).strip().replace("\\", "/").lower()
            for candidate in (value, "materials/" + value, "materials/" + value + ".vtf"):
                if candidate in by_name and not candidate.endswith("/"):
                    todo.append(candidate)
    return picked


def soundscape_entry(zf, map_name):
    """s&box only loads a map's soundscapes if a file named scripts/soundscapes_<map>.txt exists
    (or the map ships its own sounds); otherwise it skips them and logs missing .sndscape files.
    Many maps name theirs differently (gm_boreas ships soundscapes_boreas.txt), so this returns that
    file, made from all the soundscape scripts in the map, or None if it isn't needed.
    Soundscapes defined twice are harmless: s&box keeps the last copy."""
    wanted = f"scripts/soundscapes_{map_name}.txt"
    scripts = []
    for zi in zf.infolist():
        name = zi.filename.replace("\\", "/").lower()
        if name == wanted:
            return None                                # the map already has it
        if (re.fullmatch(r"scripts/soundscapes_[^/]+\.txt", name)
                and name != "scripts/soundscapes_manifest.txt" and zi.file_size <= 1024 * 1024):
            scripts.append(zi)
    if not scripts:
        return None
    text = b"\n".join(zf.read(zi) for zi in scripts)
    return wanted, text


def build_pakfix(source_gma, info, out_path, meta, log, cancel=None):
    in_addon = {e.name for e in info.entries}
    files = {}
    total = 0
    problems = too_big = 0
    with open(source_gma, "rb") as f:
        for e in info.entries:
            if not re.fullmatch(r"maps/[^/]+\.bsp", e.name):
                continue
            check_cancel(cancel)
            try:
                pak = read_bsp_pakfile(f, e.offset, e.size)
                if not pak:
                    continue
                zf = zipfile.ZipFile(io.BytesIO(pak))
            except Exception as ex:
                log(f"   {e.name}: pakfile isn't readable, skipped ({ex})")
                problems += 1
                continue
            for name, zi in pakfix_entries(zf).items():
                if name in in_addon or name in files:
                    continue
                # zipfile never unpacks more than an entry's stated size, so checking that
                # size first keeps a booby-trapped pakfile from filling memory or the disk.
                if zi.file_size > MAX_PAK_FILE_BYTES or total + zi.file_size > MAX_PAKFIX_BYTES:
                    too_big += 1
                    continue
                try:
                    files[name] = zf.read(zi)
                    total += len(files[name])
                except Exception:
                    problems += 1
            try:
                soundscape = soundscape_entry(zf, e.name[5:-4])
                if soundscape and soundscape[0] not in in_addon and soundscape[0] not in files:
                    files[soundscape[0]] = soundscape[1]
                    total += len(soundscape[1])
            except Exception:
                problems += 1
    if too_big:
        log(f"   {too_big} file(s) skipped: over the size limit for a pakfix")
        problems += too_big
    ensure_free_space(os.path.dirname(out_path), total + 128 * len(files) + 4096, "write the pakfix")
    write_gma(out_path, f"{info.title} (s&box pakfix)", json.dumps(meta), files)
    return len(files), problems


# ---------------------------------------------------------------------------
# Addons and their state
# ---------------------------------------------------------------------------

KIND_WORKSHOP = "workshop"   # .gma in the Workshop folder: hard-linked
KIND_LEGACY = "legacy"       # _legacy.bin GMod never unpacked: unpacked into sbox_maps
KIND_CACHE = "cache"         # already in garrysmod/cache/workshop: s&box sees it, pakfix only
KIND_ORPHAN = "orphan"       # in sbox_maps, but you're no longer subscribed


class Addon:
    def __init__(self, wid, kind, source, info):
        self.wid = wid
        self.kind = kind
        self.source = source          # .gma / _legacy.bin we read from
        self.info = info
        self.link = None              # our copy/link in sbox_maps
        self.fix = None               # our pakfix in sbox_maps
        self.fix_meta = None
        self.extras = []              # old or duplicate copies of it in sbox_maps, to be deleted
        self.size = os.path.getsize(source)

    @property
    def maps(self):
        return self.info.maps

    @property
    def title(self):
        return self.info.title or self.wid

    def content_path(self):
        """The GMA file s&box ends up reading for this addon."""
        if self.kind in (KIND_CACHE, KIND_ORPHAN):
            return self.source
        return self.link

    # --- state ---------------------------------------------------------------

    def link_ok(self):
        if self.kind in (KIND_CACHE, KIND_ORPHAN):
            return True
        if not self.link or not os.path.exists(self.link):
            return False
        if self.kind == KIND_LEGACY:
            return os.path.getsize(self.link) == legacy_unpacked_size(self.source)
        try:
            if os.path.samefile(self.link, self.source):
                return True
        except OSError:
            pass
        try:
            a, b = os.stat(self.link), os.stat(self.source)   # copied instead of linked
        except OSError:
            return False                                      # deleted while we looked
        return a.st_size == b.st_size and int(a.st_mtime) == int(b.st_mtime)

    def fix_meta_wanted(self, content):
        st = os.stat(content)
        return {"pakfix_for": self.wid, "source_size": st.st_size,
                "source_mtime": int(st.st_mtime), "version": PAKFIX_VERSION}

    def fix_ok(self):
        if not self.fix or not self.fix_meta:
            return False
        content = self.content_path()
        if not content or not os.path.exists(content):
            return False
        return self.fix_meta == self.fix_meta_wanted(content)

    @property
    def active(self):
        """Is this addon currently set up for s&box?"""
        if self.kind in (KIND_CACHE, KIND_ORPHAN):
            return self.fix is not None or bool(self.extras) or self.kind == KIND_ORPHAN
        return self.link is not None

    @property
    def stale(self):
        return self.active and (bool(self.extras) or not (self.link_ok() and self.fix_ok()))

    def status(self):
        if self.kind == KIND_CACHE:
            if not self.active:
                return "Visible, textures not fixed"
            return "Needs update" if self.stale else "Visible, textures fixed"
        if self.kind == KIND_ORPHAN:
            return "Unsubscribed, still in s&box"
        if not self.active:
            return "Not in s&box"
        return "Needs update" if self.stale else "In s&box"


PAKFIX_RE = re.compile(r"^(\d+)_.*pakfix\.gma$", re.I)
LINK_RE = re.compile(r"^(\d+)_.+\.gma$", re.I)
TMP_RE = re.compile(r"^\d+_.+\.gma\.tmp$", re.I)     # half-written file from an interrupted run


def _read_fix_meta(path):
    try:
        return json.loads(read_gma(path).description or "null")
    except Exception:
        return None


def scan(progress, settings=None):
    gmod_dir, workshop_dirs = find_paths(settings)
    garrysmod = os.path.join(gmod_dir, "garrysmod")
    sbox_dir = os.path.join(garrysmod, SBOX_FOLDER_NAME)
    cache_dir = os.path.join(garrysmod, "cache", "workshop")
    errors = []

    candidates = []                                   # (wid, kind, path)
    cached_ids = set()
    if os.path.isdir(cache_dir):
        for name in os.listdir(cache_dir):
            if name.lower().endswith(".gma"):
                wid = os.path.splitext(name)[0]
                cached_ids.add(wid)
                candidates.append((wid, KIND_CACHE, os.path.join(cache_dir, name)))
    for ws in workshop_dirs:
        for wid in os.listdir(ws):
            folder = os.path.join(ws, wid)
            if not os.path.isdir(folder) or wid in cached_ids:
                continue
            for name in os.listdir(folder):
                low = name.lower()
                if low.endswith(".gma"):
                    candidates.append((wid, KIND_WORKSHOP, os.path.join(folder, name)))
                elif low.endswith("_legacy.bin"):
                    candidates.append((wid, KIND_LEGACY, os.path.join(folder, name)))

    addons = {}
    for i, (wid, kind, path) in enumerate(candidates):
        if i % 20 == 0:
            progress(f"Reading addons… {i}/{len(candidates)}")
        try:
            info = read_legacy_bin(path) if kind == KIND_LEGACY else read_gma(path)
        except NotAGma:
            continue                                  # dupes and saves share the Workshop folder
        except Exception as ex:
            errors.append(f"{path}: {ex}")
            continue
        if info.maps and wid not in addons:
            addons[wid] = Addon(wid, kind, path, info)

    # What's already in sbox_maps?
    leftovers = []                                    # (path, size) of files only worth deleting
    if os.path.isdir(sbox_dir):
        links, fixes = [], []
        for name in sorted(os.listdir(sbox_dir)):
            path = os.path.join(sbox_dir, name)
            if not os.path.isfile(path):
                continue
            if TMP_RE.match(name):
                leftovers.append((path, os.path.getsize(path)))
            elif m := PAKFIX_RE.match(name):
                fixes.append((m.group(1), path))
            elif m := LINK_RE.match(name):
                links.append((m.group(1), path))

        for wid, path in links:
            a = addons.get(wid)
            if a is None:                             # no longer subscribed, or its folder isn't scanned
                try:
                    o = Addon(wid, KIND_ORPHAN, path, read_gma(path))
                except Exception as ex:
                    errors.append(f"{path}: {ex}")
                    continue
                if o.maps:
                    o.link = path
                    addons[wid] = o
            elif a.kind == KIND_CACHE or a.link is not None:
                # s&box already sees a cache addon, and an addon needs only one copy here:
                # any other copy is left over from before and would load the map twice.
                a.extras.append(path)
            else:
                a.link = path

        seen_ids = {wid for wid, _kind, _path in candidates}
        for wid, path in fixes:
            a = addons.get(wid)
            if a is None:
                # Our pakfix for an addon that's gone completely is useless. Anything else is left alone.
                meta = _read_fix_meta(path)
                if wid not in seen_ids and isinstance(meta, dict) and meta.get("pakfix_for") == wid:
                    leftovers.append((path, os.path.getsize(path)))
            elif a.fix is not None:
                a.extras.append(path)                 # a second pakfix for the same addon
            else:
                a.fix, a.fix_meta = path, _read_fix_meta(path)

    return gmod_dir, sbox_dir, list(addons.values()), errors, workshop_dirs, leftovers


# ---------------------------------------------------------------------------
# Applying changes
# ---------------------------------------------------------------------------

def safe_remove(path, sbox_dir):
    """Deletes a file, but only ever inside sbox_maps."""
    if path and os.path.exists(path):
        if os.path.normcase(os.path.dirname(os.path.abspath(path))) != os.path.normcase(os.path.abspath(sbox_dir)):
            raise RuntimeError(f"refusing to delete outside {SBOX_FOLDER_NAME}: {path}")
        os.remove(path)


def ensure_free_space(folder, needed, what):
    free = shutil.disk_usage(folder).free
    if free - needed < KEEP_FREE_BYTES:
        raise RuntimeError(f"not enough disk space to {what}: it needs {human_size(needed)}, "
                           f"{human_size(free)} is free, and this tool always leaves "
                           f"{human_size(KEEP_FREE_BYTES)} free")


class Cancelled(Exception):
    """The window was closed while changes were being applied."""


def check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise Cancelled()


def copy_file(src, dst, cancel=None):
    with open(src, "rb") as i, open(dst, "wb") as o:
        while chunk := i.read(8 << 20):
            check_cancel(cancel)
            o.write(chunk)
    shutil.copystat(src, dst)        # same size and time is how link_ok recognises an up-to-date copy


def remove_leftover(path, sbox_dir, log):
    try:
        age = time.time() - os.path.getmtime(path)
    except OSError:
        return                                        # already gone
    if path.lower().endswith(".tmp") and age < LEFTOVER_MIN_AGE:
        log(f"   kept {os.path.basename(path)}: it changed in the last few minutes, "
            "so another copy of this tool may still be writing it")
        return
    safe_remove(path, sbox_dir)
    log(f"   deleted leftover {os.path.basename(path)}")


def setup_addon(a, sbox_dir, log, cancel=None):
    """Puts the addon in place for s&box. Returns a note if a hard link wasn't possible and the
    addon was copied instead (using disk space), else None."""
    os.makedirs(sbox_dir, exist_ok=True)
    note = None

    for path in a.extras:                             # s&box would load these old copies too
        safe_remove(path, sbox_dir)
        log(f"   deleted old copy {os.path.basename(path)}")
    a.extras = []

    if a.kind == KIND_WORKSHOP and not a.link_ok():
        target = os.path.join(sbox_dir, f"{a.wid}_{os.path.basename(a.source)}")
        safe_remove(a.link, sbox_dir)
        a.link = None
        safe_remove(target, sbox_dir)
        try:
            os.link(a.source, target)
            log(f"   linked {os.path.basename(target)}")
        except OSError as ex:
            ensure_free_space(sbox_dir, a.size, "copy it (a hard link isn't possible here)")
            with new_file(target) as tmp:
                copy_file(a.source, tmp, cancel)
            note = f"{a.title}: copied, {human_size(a.size)} (a hard link wasn't possible: {ex.strerror or ex})"
            log(f"   copied {os.path.basename(target)} (hard link not possible, uses disk space)")
        a.link = target

    if a.kind == KIND_LEGACY and not a.link_ok():
        target = os.path.join(sbox_dir, f"{a.wid}_legacy.gma")
        needed = legacy_unpacked_size(a.source)
        if needed >= 1 << 40:
            raise RuntimeError("the addon doesn't say how big it is unpacked (damaged file?)")
        ensure_free_space(sbox_dir, needed, "unpack it")
        safe_remove(a.link, sbox_dir)
        a.link = None
        with new_file(target) as tmp:
            written = 0
            with open(tmp, "wb") as out:
                for chunk in _lzma_chunks(a.source):
                    check_cancel(cancel)
                    out.write(chunk)
                    written += len(chunk)
            if written != needed:
                raise ValueError(f"unpacked {written} bytes but the addon says {needed} (damaged file?)")
        a.link = target
        log(f"   unpacked {os.path.basename(target)} ({human_size(needed)})")

    content = a.content_path()
    if not a.fix_ok():
        info = read_gma(content)                      # offsets of the copy s&box reads
        if a.kind == KIND_CACHE:
            target = os.path.join(sbox_dir, f"{a.wid}_pakfix.gma")
        else:
            base = os.path.splitext(os.path.basename(content))[0]
            if base.startswith(a.wid + "_"):
                base = base[len(a.wid) + 1:]
            target = os.path.join(sbox_dir, f"{a.wid}_{base}_pakfix.gma")
        if a.fix and os.path.normcase(a.fix) != os.path.normcase(target):
            safe_remove(a.fix, sbox_dir)
        meta = a.fix_meta_wanted(content)
        count, problems = build_pakfix(content, info, target, meta, log, cancel)
        a.fix, a.fix_meta = target, meta
        log(f"   pakfix: {count} prop material/texture files" + (f" ({problems} unreadable, skipped)" if problems else ""))
    return note


def remove_addon(a, sbox_dir, log):
    for path in a.extras:
        safe_remove(path, sbox_dir)
    a.extras = []
    if a.kind != KIND_CACHE:                          # for an orphan, link is its only copy in sbox_maps
        safe_remove(a.link, sbox_dir)
        a.link = None
    safe_remove(a.fix, sbox_dir)
    a.fix = None
    log("   removed")


def planned_disk_use(jobs, sbox_dir):
    """Estimates what applying jobs adds to sbox_maps' drive.
    Returns ([bytes per addon that must be copied], [bytes per addon that must be unpacked])."""
    here = sbox_dir if os.path.isdir(sbox_dir) else os.path.dirname(sbox_dir)
    drive = os.stat(here).st_dev
    copies, unpacks = [], []
    for a, action in jobs:
        if action == "remove" or a.link_ok():
            continue
        if a.kind == KIND_WORKSHOP and os.stat(a.source).st_dev != drive:
            copies.append(a.size)                     # hard links can't cross drives
        elif a.kind == KIND_LEGACY:
            unpacks.append(legacy_unpacked_size(a.source))
    return copies, unpacks


def sbox_running():
    try:
        out = subprocess.run([TASKLIST, "/FO", "CSV", "/NH"], capture_output=True, text=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.lower()
        return any(name in out for name in ('"sbox.exe"', '"sbox-dev.exe"', '"sbox-standalone.exe"'))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Window
# ---------------------------------------------------------------------------

FILTERS = ["All map addons", "Not in s&box", "In s&box or visible", "Needs update",
           "Textures not fixed", "Pending changes"]
TICK, UNTICK = "☑", "☐"


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024


class App:
    def __init__(self, root):
        self.root = root
        root.title("GMod → s&box map picker")
        root.geometry("1280x720")
        root.minsize(900, 450)
        self.q = queue.Queue()
        self.addons = []
        self.by_id = {}
        self.want = {}
        self.sbox_dir = None
        self.leftovers = []
        self.busy = False
        self.applying = False
        self.cancel = None
        self.close_when_done = False
        self.closed = False
        self.sort_col, self.sort_rev = "title", False
        self.thumb = None
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        top = ttk.Frame(root, padding=(8, 8, 8, 4))
        top.pack(fill="x")
        ttk.Label(top, text="Search:").pack(side="left")
        self.search = tk.StringVar()
        ttk.Entry(top, textvariable=self.search, width=28).pack(side="left", padx=(4, 12))
        self.search.trace_add("write", lambda *_: self.refresh_list())
        ttk.Label(top, text="Show:").pack(side="left")
        self.filter = tk.StringVar(value=FILTERS[0])
        cb = ttk.Combobox(top, textvariable=self.filter, values=FILTERS, state="readonly", width=22)
        cb.pack(side="left", padx=(4, 12))
        cb.bind("<<ComboboxSelected>>", lambda _: self.refresh_list())
        ttk.Button(top, text="Tick all shown", command=lambda: self.set_shown(True)).pack(side="left", padx=2)
        ttk.Button(top, text="Untick all shown", command=lambda: self.set_shown(False)).pack(side="left", padx=2)
        self.rescan_btn = ttk.Button(top, text="Rescan", command=self.start_scan)
        self.rescan_btn.pack(side="right")
        self.folders_btn = ttk.Button(top, text="Folders…", command=self.choose_folders)
        self.folders_btn.pack(side="right", padx=6)
        self.settings = load_settings()

        # Packed before the list so they always keep their space at the bottom.
        self.statusbar = ttk.Label(root, text="", relief="sunken", anchor="w", padding=(6, 2))
        self.statusbar.pack(fill="x", side="bottom")
        bottom = ttk.Frame(root, padding=8)
        bottom.pack(fill="x", side="bottom")
        self.summary = ttk.Label(bottom, text="")
        self.summary.pack(side="left")
        self.apply_btn = ttk.Button(bottom, text="Apply changes", command=self.apply)
        self.apply_btn.pack(side="right")
        ttk.Button(bottom, text="Open sbox_maps folder", command=self.open_folder).pack(side="right", padx=6)

        body = ttk.PanedWindow(root, orient="horizontal")
        body.pack(fill="both", expand=True, padx=8)
        self.body = body
        left = ttk.Frame(body)
        body.add(left, weight=3)
        cols = ("maps", "title", "id", "size", "status")
        self.tree = ttk.Treeview(left, columns=cols, show="tree headings", selectmode="extended")
        self.tree.heading("#0", text="Use")
        self.tree.column("#0", width=46, stretch=False, anchor="center")
        for col, text, width in (("maps", "Map(s)", 200), ("title", "Addon", 220), ("id", "Workshop ID", 95),
                                 ("size", "Size", 75), ("status", "Status", 260)):
            self.tree.heading(col, text=text, command=lambda c=col: self.sort_by(c))
            self.tree.column(col, width=width, anchor="e" if col == "size" else "w")
        sb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.tree.bind("<Button-1>", self.on_click)
        self.tree.bind("<space>", lambda _: self.toggle(self.tree.selection()) or "break")
        self.tree.tag_configure("pending", background="#fff4cc")

        right = ttk.Frame(body, padding=(8, 0, 0, 0))
        body.add(right, weight=2)
        self.thumb_label = ttk.Label(right, text="", anchor="center")
        self.thumb_label.pack(fill="x", pady=(0, 6))
        self.details = tk.Text(right, wrap="word", height=20, relief="flat", font="TkDefaultFont",
                               background=root.cget("background"))
        self.details.pack(fill="both", expand=True)
        self.details.configure(state="disabled")

        # Give the list most of the width; the details side only needs room for a 256px preview.
        # (Done once the window is on screen; before that its width isn't known.)
        root.after(150, lambda: body.sashpos(0, max(500, body.winfo_width() - 340)))

        root.after(100, self.poll)
        self.start_scan()

    # --- background work ----------------------------------------------------

    def run_bg(self, work, done):
        self.busy = True
        for b in (self.rescan_btn, self.apply_btn, self.folders_btn):
            b.configure(state="disabled")

        def runner():
            try:
                result = work(lambda msg: self.q.put(("status", msg)))
                self.q.put(("done", (done, result, None)))
            except Exception as ex:
                traceback.print_exc()
                self.q.put(("done", (done, None, ex)))
        threading.Thread(target=runner, daemon=True).start()

    def poll(self):
        try:
            while not self.closed:
                kind, payload = self.q.get_nowait()
                if kind == "status":
                    self.statusbar.configure(text=payload)
                else:
                    done, result, error = payload
                    self.busy = False
                    for b in (self.rescan_btn, self.apply_btn, self.folders_btn):
                        b.configure(state="normal")
                    done(result, error)
        except queue.Empty:
            pass
        if not self.closed:
            self.root.after(100, self.poll)

    def close(self):
        self.closed = True
        self.root.destroy()

    def on_close(self):
        if not self.applying or self.close_when_done:     # a second click closes right away
            self.close()
            return
        if messagebox.askyesno("Changes are being applied",
                               "Stop applying changes and close?\n\nThe addon being worked on now is stopped "
                               "and any half-written file is deleted. Addons already done stay done."):
            self.close_when_done = True
            self.cancel.set()
            self.statusbar.configure(text="Stopping…")

    # --- scanning -----------------------------------------------------------

    def start_scan(self):
        if not self.busy:
            self.statusbar.configure(text="Scanning…")
            settings = dict(self.settings)
            self.run_bg(lambda progress: scan(progress, settings), self.scan_done)

    def scan_done(self, result, error):
        if error:
            # Forget the old list so nothing gets applied to folders that are no longer chosen.
            self.addons, self.by_id, self.want, self.sbox_dir, self.leftovers = [], {}, {}, None, []
            self.refresh_list()
            self.statusbar.configure(text="Scan failed.")
            if messagebox.askyesno("Scan failed", f"{error}\n\nChoose the folders now?"):
                self.choose_folders()
            return
        gmod_dir, self.sbox_dir, self.addons, errors, workshop_dirs, self.leftovers = result
        self.by_id = {a.wid: a for a in self.addons}
        self.want = {a.wid: a.active for a in self.addons}
        self.map_owners = {}
        for a in self.addons:
            for m in a.maps:
                self.map_owners.setdefault(m, []).append(a.wid)
        self.refresh_list()
        manual = " (chosen by hand)" if self.settings["gmod_dir"] or self.settings["workshop_dirs"] else ""
        msg = (f"Found {len(self.addons)} map addons. GMod: {gmod_dir}   "
               f"Workshop folders: {len(workshop_dirs)}{manual}")
        if not workshop_dirs:
            msg += "   (no Workshop folder found: use Folders… to add one)"
        if errors:
            msg += f"   ({len(errors)} addon files couldn't be read)"
            print("Unreadable addons:\n  " + "\n  ".join(errors))
        self.statusbar.configure(text=msg)

    # --- list ---------------------------------------------------------------

    def pending(self, a):
        if self.want[a.wid] != a.active:
            return "add" if self.want[a.wid] else "remove"
        if self.want[a.wid] and a.stale:
            return "update"
        return None

    def shown_addons(self):
        text = self.search.get().strip().lower()
        f = self.filter.get()
        out = []
        for a in self.addons:
            if text and text not in a.title.lower() and text not in a.wid and not any(text in m for m in a.maps):
                continue
            st = a.status()
            if f == "Not in s&box" and st != "Not in s&box":
                continue
            if f == "In s&box or visible" and st not in ("In s&box", "Visible, textures fixed",
                                                         "Visible, textures not fixed", "Needs update",
                                                         "Unsubscribed, still in s&box"):
                continue
            if f == "Needs update" and st != "Needs update":
                continue
            if f == "Textures not fixed" and st != "Visible, textures not fixed":
                continue
            if f == "Pending changes" and not self.pending(a):
                continue
            out.append(a)
        key = {"maps": lambda a: ", ".join(a.maps).lower(), "title": lambda a: a.title.lower(),
               "id": lambda a: int(a.wid), "size": lambda a: a.size, "status": lambda a: a.status()}[self.sort_col]
        return sorted(out, key=key, reverse=self.sort_rev)

    def refresh_list(self):
        selected = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        for a in self.shown_addons():
            maps = a.maps[0] if len(a.maps) == 1 else f"{a.maps[0]} (+{len(a.maps) - 1} more)"
            p = self.pending(a)
            status = a.status() + {"add": "  → will add", "remove": "  → will remove",
                                   "update": "  → will update", None: ""}[p]
            self.tree.insert("", "end", iid=a.wid, text=TICK if self.want[a.wid] else UNTICK,
                             values=(maps, a.title, a.wid, human_size(a.size), status),
                             tags=("pending",) if p else ())
        keep = [i for i in selected if self.tree.exists(i)]
        if keep:
            self.tree.selection_set(keep)
        counts = {"add": 0, "remove": 0, "update": 0}
        for a in self.addons:
            p = self.pending(a)
            if p:
                counts[p] += 1
        text = f"Pending: {counts['add']} to add, {counts['remove']} to remove, {counts['update']} to update"
        if self.leftovers:
            size = human_size(sum(s for _p, s in self.leftovers))
            text += f", {len(self.leftovers)} leftover file(s) to clean up ({size})"
        self.summary.configure(text=text)

    def sort_by(self, col):
        self.sort_rev = not self.sort_rev if self.sort_col == col else False
        self.sort_col = col
        self.refresh_list()

    def on_click(self, event):
        if self.tree.identify_region(event.x, event.y) in ("tree", "cell") and self.tree.identify_column(event.x) == "#0":
            row = self.tree.identify_row(event.y)
            if row:
                self.toggle([row])
                return "break"

    def toggle(self, rows):
        if self.busy or not rows:
            return
        new = not all(self.want[r] for r in rows)
        for r in rows:
            self.want[r] = new
        self.refresh_list()

    def set_shown(self, value):
        if self.busy:
            return
        for a in self.shown_addons():
            self.want[a.wid] = value
        self.refresh_list()

    # --- details ------------------------------------------------------------

    def on_select(self, _event=None):
        sel = self.tree.selection()
        if not sel:
            return
        a = self.by_id[sel[0]]
        self.show_thumbnail(a)
        lines = [a.title, ""]
        lines.append(f"Workshop: https://steamcommunity.com/sharedfiles/filedetails/?id={a.wid}")
        if a.info.author and a.info.author != "Author Name":
            lines.append(f"Author: {a.info.author}")
        lines.append(f"Size: {human_size(a.size)}")
        lines.append(f"Status: {a.status()}")
        lines.append("")
        lines.append("Maps:")
        for m in a.maps:
            others = [w for w in self.map_owners.get(m, []) if w != a.wid]
            lines.append(f"  • {m}" + (f"   (also in addon {', '.join(others)}: they'd clash)" if others else ""))
        lines.append("")
        # Only legacy addons have an unpacked size; reading it from other files is meaningless and
        # fails if the file was just deleted (an orphan being removed).
        legacy_size = human_size(legacy_unpacked_size(a.source)) if a.kind == KIND_LEGACY else ""
        lines.append({
            KIND_WORKSHOP: "Stored in the Workshop folder, which s&box doesn't scan. Ticking hard-links it "
                           "into sbox_maps (no extra disk space).",
            KIND_LEGACY: "An old-format addon GMod never unpacked. Ticking unpacks it into sbox_maps "
                         f"(uses about {legacy_size}).",
            KIND_CACHE: "Already in GMod's cache folder, so s&box can see it. Ticking only adds the pakfix "
                        "so props whose materials live inside the map file aren't missing textures.",
            KIND_ORPHAN: "You're no longer subscribed to this addon, but its copy in sbox_maps still works. "
                         "Untick to delete that copy (and free the space it uses).",
        }[a.kind])
        if a.stale:
            if a.extras:
                lines.append("\nNeeds update: an old or duplicate copy of this addon is in sbox_maps, so s&box "
                             "would load the map twice. Applying deletes it:\n  "
                             + "\n  ".join(os.path.basename(p) for p in a.extras))
            elif not a.link_ok():
                lines.append("\nNeeds update: Steam has updated this addon since it was linked.")
            elif not a.fix_ok():
                lines.append("\nNeeds update: the pakfix is missing or was built from an older version.")
        lines.append(f"\nSource file: {a.source}")
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", "\n".join(lines))
        self.details.configure(state="disabled")

    def show_thumbnail(self, a):
        self.thumb = None
        self.thumb_label.configure(image="", text="(no preview)")
        if a.kind == KIND_LEGACY and not a.link:
            self.thumb_label.configure(text="(preview available after unpacking)")
            return
        path = a.content_path() if a.kind != KIND_LEGACY else a.link
        for m in a.maps:
            e = a.info.entry(f"maps/thumb/{m}.png")
            if e is None or e.size > MAX_THUMB_BYTES:
                continue
            try:
                data = read_file_part(path, e.offset, e.size)
                img = tk.PhotoImage(data=base64.b64encode(data))
                factor = max(1, -(-max(img.width(), img.height()) // 256))
                if factor > 1:
                    img = img.subsample(factor)
                elif img.width() <= 128:
                    img = img.zoom(2)
                self.thumb = img
                self.thumb_label.configure(image=img, text="")
                return
            except Exception:
                continue

    # --- applying -----------------------------------------------------------

    def apply(self):
        if self.busy:
            return
        jobs = [(a, self.pending(a)) for a in self.addons if self.pending(a)]
        leftovers = list(self.leftovers)
        if not jobs and not leftovers:
            messagebox.showinfo("Nothing to do", "No changes to apply.")
            return
        if sbox_running():
            if not messagebox.askokcancel(
                    "s&box is running",
                    "s&box is running. Changes only show up after restarting it, and removing an addon "
                    "can fail while s&box has it open.\n\nContinue anyway?"):
                return
        sbox_dir = self.sbox_dir
        if not self.confirm_disk_use(jobs, sbox_dir):
            return
        cancel = self.cancel = threading.Event()
        self.applying, self.close_when_done = True, False

        def work(progress):
            failures, notes = [], []

            def log(msg):
                print(msg)
            if leftovers:
                progress("Cleaning up leftover files…")
                log("clean up leftover files")
                for path, _size in leftovers:
                    try:
                        remove_leftover(path, sbox_dir, log)
                    except Exception as ex:
                        failures.append(f"{os.path.basename(path)}: {ex}")
                        log(f"   FAILED: {ex}")
            for i, (a, action) in enumerate(jobs, 1):
                if cancel.is_set():
                    break
                progress(f"{i}/{len(jobs)}: {action} {a.title}…")
                log(f"{action}: {a.title} ({a.wid})")
                try:
                    if action == "remove":
                        remove_addon(a, sbox_dir, log)
                    else:
                        note = setup_addon(a, sbox_dir, log, cancel)
                        if note:
                            notes.append(note)
                except Cancelled:
                    log("   stopped (window closed)")
                    break
                except Exception as ex:
                    failures.append(f"{a.title}: {ex}")
                    log(f"   FAILED: {ex}")
            return failures, notes

        def done(result, error):
            self.applying = False
            if self.close_when_done:
                self.close()
                return
            failures, notes = result or ([], [])
            extra = ""
            if notes:
                extra = ("\n\nThese were copied instead of linked, so they use disk space:\n"
                         + "\n".join(notes[:10]) + ("\n…" if len(notes) > 10 else ""))
            if error:
                messagebox.showerror("Apply failed", str(error))
            elif failures:
                messagebox.showwarning("Some changes failed",
                                       "\n".join(failures[:15]) + ("\n…" if len(failures) > 15 else "") + extra)
            else:
                messagebox.showinfo("Done", f"Applied {len(jobs)} change(s).\nRestart s&box to see them." + extra)
            self.start_scan()
        self.run_bg(work, done)

    def confirm_disk_use(self, jobs, sbox_dir):
        """Asks first when applying would copy addons, use a lot of space, or not fit."""
        try:
            copies, unpacks = planned_disk_use(jobs, sbox_dir)
            free = shutil.disk_usage(os.path.dirname(sbox_dir)).free
        except OSError:
            return True                               # each step still checks free space itself
        need = sum(copies) + sum(unpacks)
        fits = free - need >= KEEP_FREE_BYTES
        if not copies and need < (1 << 30) and fits:
            return True
        drive = os.path.splitdrive(sbox_dir)[0] or "the Garry's Mod drive"
        lines = []
        if copies:
            lines.append(f"• {len(copies)} addon(s) are on a different drive from Garry's Mod, so they must be "
                         f"copied instead of linked: {human_size(sum(copies))}")
        if unpacks:
            lines.append(f"• {len(unpacks)} old-format addon(s) must be unpacked: {human_size(sum(unpacks))}")
        msg = (f"These changes use about {human_size(need)} of disk space on {drive}\n\n" + "\n".join(lines)
               + f"\n\nFree space there now: {human_size(free)}.")
        if not fits:
            msg += (f"\n\nThat's more than can be spared: this tool always leaves {human_size(KEEP_FREE_BYTES)} "
                    "free, so some of these changes will fail.")
        return messagebox.askokcancel("Disk space", msg + "\n\nContinue?")

    def choose_folders(self):
        if self.busy:
            return
        dialog = FoldersDialog(self.root, self.settings)
        self.root.wait_window(dialog)
        if dialog.result is not None:
            self.settings = dialog.result
            save_settings(self.settings)
            self.start_scan()

    def open_folder(self):
        if self.sbox_dir:
            os.makedirs(self.sbox_dir, exist_ok=True)
            os.startfile(self.sbox_dir)


class FoldersDialog(tk.Toplevel):
    """Lets you choose the GMod and Workshop folders by hand. Empty means 'find automatically'."""

    def __init__(self, parent, settings):
        super().__init__(parent)
        self.title("Folders")
        self.transient(parent)
        self.resizable(True, False)
        self.result = None
        self.auto_gmod, self.auto_ws = auto_detect_paths()
        pad = {"padx": 10, "pady": 4}

        # --- Garry's Mod folder ---
        ttk.Label(self, text="Garry's Mod folder", font=("TkDefaultFont", 10, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w", padx=10, pady=(10, 2))
        self.gmod = tk.StringVar(value=settings["gmod_dir"])
        ttk.Entry(self, textvariable=self.gmod, width=70).grid(row=1, column=0, sticky="we", **pad)
        ttk.Button(self, text="Browse…", command=self.browse_gmod).grid(row=1, column=1, **pad)
        ttk.Button(self, text="Automatic", command=lambda: self.gmod.set("")).grid(row=1, column=2, **pad)
        ttk.Label(self, foreground="#555", text="Leave empty to find it automatically. "
                  f"Found automatically: {self.auto_gmod or 'nothing'}").grid(
            row=2, column=0, columnspan=3, sticky="w", padx=10)

        # --- Workshop folders ---
        ttk.Label(self, text="Workshop folders", font=("TkDefaultFont", 10, "bold")).grid(
            row=3, column=0, columnspan=3, sticky="w", padx=10, pady=(14, 2))
        self.ws_list = tk.Listbox(self, height=5)
        self.ws_list.grid(row=4, column=0, rowspan=2, sticky="nsew", **pad)
        for d in settings["workshop_dirs"]:
            self.ws_list.insert("end", d)
        ttk.Button(self, text="Add…", command=self.add_workshop).grid(row=4, column=1, sticky="n", **pad)
        ttk.Button(self, text="Remove", command=self.remove_workshop).grid(row=4, column=2, sticky="n", **pad)
        auto = "\n".join(f"    {d}" for d in self.auto_ws) or "    nothing"
        ttk.Label(self, foreground="#555", justify="left",
                  text="Leave the list empty to use the folders found automatically:\n" + auto +
                       "\nIf you add folders, only those are scanned.").grid(
            row=6, column=0, columnspan=3, sticky="w", padx=10)

        # --- buttons ---
        buttons = ttk.Frame(self)
        buttons.grid(row=7, column=0, columnspan=3, sticky="e", padx=10, pady=12)
        ttk.Button(buttons, text="Reset all to automatic", command=self.reset).pack(side="left", padx=4)
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="left", padx=4)
        ttk.Button(buttons, text="Save and rescan", command=self.save).pack(side="left", padx=4)
        self.columnconfigure(0, weight=1)

        self.grab_set()
        self.geometry(f"+{parent.winfo_rootx() + 80}+{parent.winfo_rooty() + 60}")

    def browse_gmod(self):
        start = self.gmod.get() or self.auto_gmod or os.path.expanduser("~")
        path = filedialog.askdirectory(parent=self, title="Choose your GarrysMod folder", initialdir=start)
        if not path:
            return
        found = normalize_gmod_dir(path)
        if found is None:
            messagebox.showerror("Not a Garry's Mod folder",
                                 "That folder doesn't contain Garry's Mod.\n\nChoose the GarrysMod folder: "
                                 "the one that contains the 'garrysmod' folder, usually\n"
                                 "...\\steamapps\\common\\GarrysMod", parent=self)
            return
        self.gmod.set(found)

    def add_workshop(self):
        start = (self.auto_ws[0] if self.auto_ws else None) or os.path.expanduser("~")
        path = filedialog.askdirectory(parent=self, title="Choose a GMod Workshop folder", initialdir=start)
        if not path:
            return
        found = normalize_workshop_dir(path)
        if found is None:
            messagebox.showerror("No Workshop folder there",
                                 "Couldn't find GMod Workshop downloads in that folder.\n\nChoose the folder "
                                 "...\\steamapps\\workshop\\content\\4000, or the Steam library that contains it.",
                                 parent=self)
            return
        if os.path.normcase(found) not in (os.path.normcase(d) for d in self.ws_list.get(0, "end")):
            self.ws_list.insert("end", found)

    def remove_workshop(self):
        for i in reversed(self.ws_list.curselection()):
            self.ws_list.delete(i)

    def reset(self):
        self.gmod.set("")
        self.ws_list.delete(0, "end")

    def save(self):
        gmod = self.gmod.get().strip()
        if gmod:
            found = normalize_gmod_dir(gmod)
            if found is None:
                messagebox.showerror("Not a Garry's Mod folder",
                                     f"This doesn't look like a Garry's Mod folder:\n{gmod}", parent=self)
                return
            gmod = found
        self.result = {"gmod_dir": gmod, "workshop_dirs": list(self.ws_list.get(0, "end"))}
        self.destroy()


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
