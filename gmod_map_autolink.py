"""
GMod -> s&box map auto-linker
=============================

The no-window version of gmod_map_picker.py. It brings EVERY Garry's Mod
Workshop map into s&box in one go:

  * Workshop addons with maps are hard-linked into GarrysMod/garrysmod/sbox_maps
    (no extra disk space; GMod ignores that folder).
  * Old addons GMod never unpacked (*_legacy.bin) are unpacked there instead.
  * Every map gets a "pakfix": a small addon holding the prop materials (and
    their textures) hidden inside the map file, so s&box doesn't show missing
    textures, plus the map's soundscapes (background sounds) if s&box would
    otherwise skip them.

It uses the same file names as gmod_map_picker.py, so you can use the picker
afterwards to remove maps you don't want.

Run it:  double-click this file, or  python gmod_map_autolink.py
"""

import json
import lzma
import os
import re
import shutil
import struct
import zipfile
import zlib
import io
import time

GMOD_APP_ID = "4000"
SBOX_FOLDER_NAME = "sbox_maps"
PAKFIX_VERSION = 3                  # must match gmod_map_picker.py
HEADER_READ_SIZE = 4 * 1024 * 1024  # an addon's file list almost always fits in this


# ---------------------------------------------------------------------------
# Step 1: find Garry's Mod
# ---------------------------------------------------------------------------

def steam_folder_from_registry():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            return winreg.QueryValueEx(key, "SteamPath")[0]
    except OSError:
        return None


def steam_libraries():
    """Every Steam library folder Steam knows about."""
    steam = steam_folder_from_registry()
    if not steam:
        return []
    libraries = [steam]
    try:
        with open(os.path.join(steam, "steamapps", "libraryfolders.vdf"), encoding="utf-8") as f:
            for match in re.finditer(r'"path"\s+"([^"]+)"', f.read()):
                libraries.append(match.group(1).replace("\\\\", "\\"))
    except OSError:
        pass
    return libraries


def gmod_folder_in(library):
    """Returns the GarrysMod folder inside a Steam library, or None if it isn't there."""
    library = os.path.normpath(library)
    if os.path.basename(library).lower() == "steamapps":
        library = os.path.dirname(library)                      # they typed ...\steamapps
    install_name = "GarrysMod"
    manifest = os.path.join(library, "steamapps", f"appmanifest_{GMOD_APP_ID}.acf")
    if os.path.exists(manifest):
        with open(manifest, encoding="utf-8") as f:
            match = re.search(r'"installdir"\s+"([^"]+)"', f.read())
            if match:
                install_name = match.group(1)
    folder = os.path.join(library, "steamapps", "common", install_name)
    return folder if os.path.isdir(os.path.join(folder, "garrysmod")) else None


def ask_for_library():
    print("Couldn't find Garry's Mod automatically.")
    print("Type the Steam library folder Garry's Mod is installed in")
    print(r"(the folder that contains 'steamapps', for example D:\SteamLibrary).")
    print()
    while True:
        answer = input("Library folder (or just press Enter to quit): ").strip().strip('"')
        if not answer:
            return None
        gmod = gmod_folder_in(answer)
        if gmod:
            return gmod
        print("Garry's Mod isn't installed there. Try again.\n")


def find_gmod():
    for library in steam_libraries():
        gmod = gmod_folder_in(library)
        if gmod:
            return gmod
    return ask_for_library()


# ---------------------------------------------------------------------------
# Reading and writing GMA (GMod addon) files
# ---------------------------------------------------------------------------

class NotAnAddon(Exception):
    """Dupes and saves share the Workshop folder with addons."""


def read_text(data, pos):
    end = data.index(b"\0", pos)
    return data[pos:end].decode("utf-8", "replace"), end + 1


def parse_addon_header(data):
    """Reads a GMA header. Returns (description, files) where files maps name -> (offset, size)."""
    if data[:4] != b"GMAD":
        raise NotAnAddon()
    version = data[4]
    pos = 5 + 16                                      # skip version, steam id, timestamp
    if version > 1:
        while True:                                   # list of required content, ends with ""
            text, pos = read_text(data, pos)
            if not text:
                break
    _title, pos = read_text(data, pos)
    description, pos = read_text(data, pos)
    _author, pos = read_text(data, pos)
    pos += 4                                          # addon version

    names_and_sizes = []
    while True:
        (number,) = struct.unpack_from("<I", data, pos)
        pos += 4
        if number == 0:
            break
        name, pos = read_text(data, pos)
        size, _crc = struct.unpack_from("<qI", data, pos)
        pos += 12
        names_and_sizes.append((name.replace("\\", "/").lower(), size))

    files = {}
    offset = pos                                      # file contents follow the list, in order
    for name, size in names_and_sizes:
        files[name] = (offset, size)
        offset += size
    return description, files


def read_addon(path):
    with open(path, "rb") as f:
        data = f.read(HEADER_READ_SIZE)
        try:
            return parse_addon_header(data)
        except (ValueError, struct.error):            # header was bigger than what we read
            f.seek(0)
            return parse_addon_header(f.read())


def read_legacy_addon(path):
    """Old Workshop downloads are LZMA-compressed GMAs; only the start is unpacked to read the list."""
    with open(path, "rb") as f:
        compressed = f.read()
    start = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE).decompress(compressed, max_length=HEADER_READ_SIZE)
    try:
        return parse_addon_header(start)
    except (ValueError, struct.error):
        return parse_addon_header(lzma.decompress(compressed, format=lzma.FORMAT_ALONE))


def maps_in(files):
    return [name[5:-4] for name in files if re.fullmatch(r"maps/[^/]+\.bsp", name)]


def write_addon(path, title, description, files):
    """Writes a GMA. files maps name -> bytes."""
    out = io.BytesIO()
    out.write(b"GMAD" + bytes([3]) + struct.pack("<QQ", 0, int(time.time())) + b"\0")
    for text in (title, description, "gmod_map_picker"):
        out.write(text.encode("utf-8") + b"\0")
    out.write(struct.pack("<i", 1))
    for number, (name, data) in enumerate(files.items(), 1):
        out.write(struct.pack("<I", number) + name.encode("utf-8") + b"\0")
        out.write(struct.pack("<qI", len(data), zlib.crc32(data)))
    out.write(struct.pack("<I", 0))
    for data in files.values():
        out.write(data)
    out.write(struct.pack("<I", zlib.crc32(out.getvalue())))
    with open(path, "wb") as f:
        f.write(out.getvalue())


# ---------------------------------------------------------------------------
# Bringing one addon over
# ---------------------------------------------------------------------------

def link_addon(source, target):
    """Hard-links source to target. Returns True if something changed."""
    if os.path.exists(target):
        if os.path.samefile(source, target):
            return False                              # already linked to this exact file
        os.remove(target)                             # Steam updated the addon: re-link
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)                  # different drive: copy instead
    return True


def unpack_legacy_addon(source, target):
    """Unpacks an old *_legacy.bin addon. Returns True if something changed."""
    with open(source, "rb") as f:
        f.seek(5)
        (unpacked_size,) = struct.unpack("<Q", f.read(8))
    if os.path.exists(target) and os.path.getsize(target) == unpacked_size:
        return False
    decompressor = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE)
    with open(source, "rb") as src, open(target + ".tmp", "wb") as dst:
        while chunk := src.read(1024 * 1024):
            dst.write(decompressor.decompress(chunk))
    os.replace(target + ".tmp", target)
    return True


def map_pakfile(addon_file, bsp_offset):
    """Returns the zip of extra content built into a .bsp map, or None."""
    with open(addon_file, "rb") as f:
        f.seek(bsp_offset)
        header = f.read(8 + 64 * 16)
        if header[:4] != b"VBSP":
            return None
        lump_offset, lump_length = struct.unpack_from("<ii", header, 8 + 40 * 16)   # lump 40 = pakfile
        if lump_length <= 0:
            return None
        f.seek(bsp_offset + lump_offset)
        return zipfile.ZipFile(io.BytesIO(f.read(lump_length)))


def files_to_copy(pak):
    """Picks which files of a map's pakfile go in the pakfix.

    s&box can't find prop materials (materials/models/...) that only exist inside the map.
    Once a material is found outside the map, s&box looks for its textures outside the map too,
    so every texture a copied material names is copied with it. Everything else (decals,
    wall textures) stays in the map, where s&box already finds it."""
    by_name = {item.filename.replace("\\", "/").lower(): item for item in pak.infolist()}
    to_check = [name for name in by_name if name.startswith("materials/models/") and name.endswith(".vmt")]
    picked = {}
    while to_check:
        name = to_check.pop()
        if name in picked:
            continue
        picked[name] = by_name[name]
        if not name.endswith(".vmt"):
            continue
        # A material file is lines like:  "$basetexture" "models/trees/bark"
        text = pak.read(by_name[name]).decode("utf-8", "replace")
        for value in re.findall(r'^\s*"?[$%]?\w+"?\s+"?([^"\r\n{}]+?)"?\s*$', text, re.M):
            value = value.strip().replace("\\", "/").lower()
            for candidate in (value, "materials/" + value, "materials/" + value + ".vtf"):
                if candidate in by_name and not candidate.endswith("/"):
                    to_check.append(candidate)     # a texture or another material it uses
    return picked


def soundscape_file(pak, map_name):
    """s&box only plays a map's soundscapes (background sounds) if a file called
    scripts/soundscapes_<map name>.txt exists. Many maps name theirs differently
    (gm_boreas has soundscapes_boreas.txt), so this makes that file by joining all the
    map's soundscape scripts. Returns (name, contents), or None if it isn't needed."""
    wanted = f"scripts/soundscapes_{map_name}.txt"
    names = [item.filename.replace("\\", "/").lower() for item in pak.infolist()]
    if wanted in names:
        return None                                    # the map already has it
    scripts = [item for item, name in zip(pak.infolist(), names)
               if re.fullmatch(r"scripts/soundscapes_[^/]+\.txt", name)
               and name != "scripts/soundscapes_manifest.txt"]
    if not scripts:
        return None
    return wanted, b"\n".join(pak.read(item) for item in scripts)


def make_pakfix(workshop_id, addon_file, files, target):
    """Copies prop materials (and their textures) out of each map's pakfile into their own addon.
    Returns True if the pakfix was (re)built, False if it was already up to date."""
    info = os.stat(addon_file)
    wanted = {"pakfix_for": workshop_id, "source_size": info.st_size,
              "source_mtime": int(info.st_mtime), "version": PAKFIX_VERSION}
    if os.path.exists(target):
        try:
            if json.loads(read_addon(target)[0]) == wanted:
                return False
        except (ValueError, NotAnAddon):
            pass

    copied = {}
    for name, (offset, _size) in files.items():
        if not re.fullmatch(r"maps/[^/]+\.bsp", name):
            continue
        try:
            pak = map_pakfile(addon_file, offset)
        except zipfile.BadZipFile:
            continue
        if pak is None:
            continue
        for inner, item in files_to_copy(pak).items():
            if inner in files or inner in copied:
                continue                              # the addon already has it outside the map
            try:
                copied[inner] = pak.read(item)
            except Exception:
                pass                                  # an unreadable entry just gets skipped
        soundscape = soundscape_file(pak, name[5:-4])     # "maps/gm_boreas.bsp" -> "gm_boreas"
        if soundscape and soundscape[0] not in files:
            copied[soundscape[0]] = soundscape[1]
    write_addon(target, f"{workshop_id} (s&box pakfix)", json.dumps(wanted), copied)
    return True


# ---------------------------------------------------------------------------
# Main program
# ---------------------------------------------------------------------------

def print_title():
    print("=" * 60)
    print("  GMod -> s&box map auto-linker")
    print("  Brings every Garry's Mod Workshop map into s&box")
    print("=" * 60)
    print()


def main():
    print_title()

    gmod = find_gmod()
    if gmod is None:
        return
    garrysmod = os.path.join(gmod, "garrysmod")
    cache_folder = os.path.join(garrysmod, "cache", "workshop")
    workshop_folder = os.path.join(os.path.dirname(os.path.dirname(gmod)), "workshop", "content", GMOD_APP_ID)
    sbox_folder = os.path.join(garrysmod, SBOX_FOLDER_NAME)
    os.makedirs(sbox_folder, exist_ok=True)
    print(f"Garry's Mod: {gmod}")
    print("Working, this can take a minute the first time...\n")

    new_maps, existing_maps, visible_maps, failed = [], [], [], []

    # Addons GMod already unpacked: s&box can see these, they only need a pakfix.
    cached_ids = set()
    for file_name in sorted(os.listdir(cache_folder)) if os.path.isdir(cache_folder) else []:
        workshop_id, extension = os.path.splitext(file_name)
        if extension.lower() != ".gma":
            continue
        cached_ids.add(workshop_id)
        path = os.path.join(cache_folder, file_name)
        try:
            _desc, files = read_addon(path)
            maps = maps_in(files)
            if maps:
                make_pakfix(workshop_id, path, files, os.path.join(sbox_folder, f"{workshop_id}_pakfix.gma"))
                visible_maps += maps
        except NotAnAddon:
            pass
        except Exception as error:
            failed.append(f"{file_name}: {error}")

    # Everything in the Workshop folder that s&box can't see yet.
    workshop_ids = sorted(os.listdir(workshop_folder)) if os.path.isdir(workshop_folder) else []
    for workshop_id in workshop_ids:
        if workshop_id in cached_ids:
            continue
        item_folder = os.path.join(workshop_folder, workshop_id)
        if not os.path.isdir(item_folder):
            continue
        for file_name in os.listdir(item_folder):
            path = os.path.join(item_folder, file_name)
            is_legacy = file_name.lower().endswith("_legacy.bin")
            if not (is_legacy or file_name.lower().endswith(".gma")):
                continue
            try:
                _desc, files = read_legacy_addon(path) if is_legacy else read_addon(path)
                maps = maps_in(files)
                if not maps:
                    continue

                if is_legacy:
                    target = os.path.join(sbox_folder, f"{workshop_id}_legacy.gma")
                    changed = unpack_legacy_addon(path, target)
                    _desc, files = read_addon(target)     # offsets in the unpacked copy
                else:
                    target = os.path.join(sbox_folder, f"{workshop_id}_{file_name}")
                    changed = link_addon(path, target)

                base = os.path.splitext(os.path.basename(target))[0][len(workshop_id) + 1:]
                make_pakfix(workshop_id, target, files, os.path.join(sbox_folder, f"{workshop_id}_{base}_pakfix.gma"))

                if changed:
                    new_maps += maps
                    print(f"  + {', '.join(maps)}")
                else:
                    existing_maps += maps
            except NotAnAddon:
                pass
            except Exception as error:
                failed.append(f"{workshop_id}/{file_name}: {error}")

    total = len(new_maps) + len(existing_maps) + len(visible_maps)
    print()
    print("=" * 60)
    print(f"  Done! {total} maps are ready in s&box.")
    print(f"    {len(new_maps):4} brought over now")
    print(f"    {len(existing_maps):4} were already brought over")
    print(f"    {len(visible_maps):4} s&box could already see (textures fixed)")
    print("=" * 60)
    if failed:
        print(f"\n{len(failed)} addon(s) couldn't be processed:")
        for line in failed:
            print("   " + line)
    print("\nRestart s&box to see the new maps.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"\nSomething went wrong: {error}")
    input("\nPress Enter to close...")
