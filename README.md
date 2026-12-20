# GMod → s&box map picker

s&box can load Garry's Mod maps, but it only looks inside the GarrysMod install folder. Maps you subscribe to on the Workshop are stored somewhere else (`steamapps/workshop/content/4000`), so most of them never show up in s&box.

These scripts fix that:

- **`gmod_map_picker.py`**: a small window listing every GMod Workshop addon that contains a map. Tick the ones you want in s&box and click **Apply changes**. Untick to remove them.
- **`gmod_map_autolink.py`**: Adds every Workshop map installed.

## What it does

For each map addon you pick:

1. **Hard-links** the addon into `GarrysMod/garrysmod/sbox_maps/`. A hard link is a second name for the same file, so it uses no extra disk space, and GMod ignores that folder.
2. **Builds a "pakfix"** addon next to it. Some maps keep prop materials only inside the map file, and s&box shows those as a missing texture. The pakfix copies those materials and their textures out so s&box finds them. It also adds the map's soundscapes (background sounds) when s&box would otherwise skip them.

It never changes your Workshop files.

## Requirements

- Windows (Not tested on Linux), with Garry's Mod installed
- Python 3.10 or newer

## Use

```
python gmod_map_picker.py
```

or double-click the file. Folders are found automatically through Steam; if that fails, click **Folders…** to choose them.

**Restart s&box afterwards.** It only scans content at startup.

## Known s&box limitations

These come from s&box's map importer, not this tool:

- Some map logic doesn't work. (teleporters, buttons etc)
- Decals and overlays (road markings, posters) may flicker.

Made with Claude