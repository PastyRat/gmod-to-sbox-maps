# GMod → s&box map picker

Two standalone Python scripts that make Garry's Mod Workshop maps loadable in s&box.

- `gmod_map_picker.py`: tkinter GUI. Lists every GMod Workshop addon that contains a map; tick to add to s&box, untick to remove.
- `gmod_map_autolink.py`: no-GUI version. Adds every map in one go.

Both use only the Python standard library (3.10+, Tk included in the normal Windows installer). Windows only (registry lookup for Steam, hard links, `tasklist.exe`). The user doesn't write Windows apps, which is why this is Python + tkinter rather than a compiled app. Keep it dependency-free and single-file per tool.

## Why it exists (the problem it works around)

s&box's Source mount (`steam/steamapps/common/sbox/mounts/SourceEngine/package.local.source1.dll`) only scans the GarrysMod install folder: `garrysmod_dir.vpk`, `sourceengine/hl2_*_dir.vpk`, and any `.gma`/`.vpk` under `garrysmod/`. It never reads `steamapps/workshop/content/4000`, so newer Workshop downloads are invisible. Older ones work only because GMod unpacked them into `garrysmod/cache/workshop`.

What the tools do for each map addon:

1. **Link**: hard-link the Workshop `.gma` into `GarrysMod/garrysmod/sbox_maps/` (GMod ignores that folder; same drive, so no extra disk space; falls back to a copy if a hard link fails). Old `*_legacy.bin` addons (LZMA) GMod never unpacked are unpacked there instead.
2. **Pakfix**: build `<id>_<name>_pakfix.gma` next to it. Prop materials that exist only inside the BSP's pakfile render as s&box's missing-texture checker (no log error). Brush materials in the pakfile are fine.
3. Maps already in GMod's cache folder (s&box can already see them) only get a pakfix: `<id>_pakfix.gma`.

### Pakfix rules (`PAKFIX_VERSION = 3`), each verified in game

- v2: copy `materials/models/**/*.vmt` **plus every pakfile file those .vmt name** (textures, included .vmt), nothing else, and no `models/`. Once s&box finds a material outside the map, it also looks for that material's textures outside the map, so a .vmt-only copy breaks pakfile-only textures, and copying a decal .vmt without its .vtf breaks the decal. Skip `materials/maps/`.
- v3: soundscapes. s&box only loads a map's pak soundscapes if `scripts/soundscapes_<mapname>.txt` exists or the pak has `sound/` files. The pakfix adds `scripts/soundscapes_<map>.txt` made of all the pak's soundscape scripts joined (duplicate definitions just overwrite).

Bump `PAKFIX_VERSION` whenever pakfix contents change, so existing pakfixes get rebuilt.

## Invariants: keep the two scripts in sync

The scripts are deliberately separate files (no shared module) so each can be downloaded and run alone. Anything that touches files on disk must match between them:

- Folder name `sbox_maps` (`SBOX_FOLDER_NAME`).
- File names: `<id>_<original .gma name>` (link), `<id>_legacy.gma` (unpacked legacy), `<id>_<base>_pakfix.gma`, `<id>_pakfix.gma` (cache maps).
- Pakfix metadata, stored as JSON in the pakfix `.gma` description: `{"pakfix_for", "source_size", "source_mtime", "version"}`. A pakfix is up to date only if this matches exactly.
- `PAKFIX_VERSION` and the pakfix file-selection rules.

The GUI picker must be able to recognise and remove everything the autolinker creates.

## Safety constraints (don't loosen these)

- Never modify or delete anything in the Workshop folder. Only remove files inside `sbox_maps` (`safe_remove` checks the path).
- Never let the drive drop below `KEEP_FREE_BYTES` (2 GB) free; ask before large copies/unpacks.
- Workshop addons are untrusted input: keep the size limits (`MAX_HEADER_BYTES`, `LZMA_MEMLIMIT`, `MAX_PAK_FILE_BYTES`, `MAX_PAKFIX_BYTES`, `MAX_THUMB_BYTES`). Files from inside addons are only ever repacked into new `.gma` files, never extracted to disk by their own names; keep it that way. Never write outside `sbox_maps`.
- Write via `.tmp` files and rename; leftover `.tmp` files older than `LEFTOVER_MIN_AGE` are cleaned up.
- Call `tasklist.exe` by full path; warn if s&box is running (it only scans content at startup).

## Settings

`gmod_map_picker_settings.json` (next to the script, written by the "Folders…" dialog) stores user-chosen GMod/Workshop paths. It's machine-specific and gitignored.

## Testing

There are no automated tests. Check changes with:

```powershell
python -m py_compile gmod_map_picker.py gmod_map_autolink.py
```

Real verification means running the tool, starting s&box, and loading an affected map (e.g. `gm_boreas` was the reference map for pakfix and soundscapes). Say so if a change wasn't checked in game.

## Known s&box limits (not fixable here)

Facepunch's importer (updated often) causes these. Don't try to work around them in this tool:

- Map I/O: outputs are wired only between imported entity types. Not imported: `light`/`light_spot` (named switchable lights), `logic_branch/timer/case/compare`, `math_counter`, `ambient_generic`, `env_shake`, `point_spotlight`, `game_text`, `lua_run`. `!activator`/`!player` targets resolve to nothing.
- Overlays are offset only 1/64 unit, so markings/posters flicker.
