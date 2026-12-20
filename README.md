# reaper-mcp

An MCP server that lets Claude (or any MCP client) pilot the [REAPER](https://www.reaper.fm) DAW:
tracks, FX and their parameters, MIDI, media items, markers, tempo, transport, rendering, actions,
and arbitrary ReaScript.

```
MCP client ──stdio──> reaper-mcp (Python) ──JSON files──> reaper_mcp_bridge.lua (inside REAPER)
```

REAPER's built-in Lua has no sockets, so the server and REAPER talk through a folder:
the server drops `<id>.req.json` files and the bridge script, running in REAPER's `defer` loop,
executes them and writes `<id>.res.json`. Nothing beyond stock REAPER is needed (tested on 7.86).

## Setup

1. **Install the bridge script into REAPER**

   ```sh
   uv run reaper-mcp install-bridge --startup
   ```

   This copies `reaper_mcp_bridge.lua` to `<REAPER resource path>/Scripts/reaper-mcp/`. With
   `--startup`, it also adds the script to `Scripts/__startup.lua` so it runs every time REAPER
   starts. Without `--startup`, load it once via *Actions → Show action list → New action → Load
   ReaScript…* and run it. It stays running in the background; run it again to stop it.

2. **Register the server with Claude Code**

   ```sh
   claude mcp add reaper -- uv run --directory /path/to/reapermcp reaper-mcp
   ```

   Or with any MCP client config:

   ```json
   { "mcpServers": { "reaper": {
       "command": "uv",
       "args": ["run", "--directory", "/path/to/reapermcp", "reaper-mcp"] } } }
   ```

3. Ask for e.g. *"make a 4-bar C–Am–F–G progression on a ReaSynth track
   at 92 BPM with a reverb send"*. You don't need to start REAPER: the first tool that needs it
   launches it (on an empty project, installing the bridge into `__startup.lua` if missing), and
   `quit_reaper` closes it.

### Configuration

| Env var | Default | Meaning |
|---|---|---|
| `REAPER_MCP_DIR` | `<tmp>/reaper-mcp` | IPC folder. `<tmp>` = `$TMPDIR`, `$TEMP`, `$TMP`, or `/tmp`. |
| `REAPER_MCP_TIMEOUT` | `15` | Seconds to wait for REAPER to answer. |
| `REAPER_MCP_AUTOSTART` | `1` | Start REAPER automatically when a tool needs it and it isn't running (`0` to disable). |
| `REAPER_EXE` | `reaper` on `PATH`, else the usual install folders | REAPER executable used to start it. |

Both sides must agree on the folder. If REAPER is started from a desktop launcher with a different
`TMPDIR` than your MCP client, set `REAPER_MCP_DIR` for both.

## Tools

| Area | Tools |
|---|---|
| Application | `start_reaper`, `quit_reaper` (unsaved changes: fail / save / discard, optional force-kill) |
| Project | `get_project_info`, `save_project`, `open_project`, `new_project`, `undo`, `redo`, `ping` |
| Transport | `transport` (play/stop/pause/record/go_to_start/go_to_end), `set_cursor`, `set_loop`, `set_tempo` |
| Tracks | `list_tracks`, `get_track`, `add_track`, `set_track`, `delete_track`, `add_send` |
| Choosing sounds | `list_plugins` (plugins + FX chains + Kontakt instruments), `list_kontakt_instruments`, `load_kontakt_instrument`, `capture_kontakt_instrument` |
| FX | `add_fx`, `remove_fx`, `set_fx_enabled`, `set_fx_preset`, `get_fx_params`, `set_fx_param`, `show_fx`, `save_fx_chain`, `load_fx_chain` |
| Items / MIDI | `list_items`, `set_item`, `delete_item`, `create_midi_item`, `add_midi_notes`, `get_midi_notes`, `insert_media` |
| Markers | `list_markers`, `add_marker` (marker or region), `delete_marker` |
| Other | `render_project`, `run_action` (numeric or named command IDs), `execute_lua` (full ReaScript API) |

Conventions:
- Tracks are referenced by 0-based index, by name (case-insensitive, exact or substring), or `-1` / `"master"`.
- Times are in seconds, or in quarter notes through the `*_beats` variants.
- MIDI pitches can be numbers or names (`C4` = 60, `F#3`, `Bb2`).
- Each editing call is one REAPER undo point named `MCP: <command>`.

## Choosing plugins and Kontakt instruments

`list_plugins` returns, in one call, everything the model can choose from:

- **Installed plugins**, with format (VST/VST3/CLAP/JS...), instrument or effect, vendor, the category from
  REAPER's FX tags, and a short description for REAPER's stock plugins.
- **Saved FX chains** in REAPER's `FXChains` folder.
- **Kontakt library instruments** (`.nki`). They are found from Native Instruments' registry entries
  and from Kontakt's own database (`komplete.db3`, which lists non-Player libraries added in
  Kontakt's browser, e.g. 8Dio), in the Wine prefix (`$WINEPREFIX`, default `~/.wine`) on Linux with
  yabridge, or on Windows. Add other folders with `KONTAKT_LIBRARY_DIRS` (separated by `:`, or `;` on Windows).

`load_kontakt_instrument(track, "claire oboe lyrical")` puts a library instrument on a track by itself:

1. If a **snapshot** of the instrument exists (`FXChains/reaper-mcp/Kontakt/<library>/<instrument>.RfxChain`),
   Kontakt is added with it already loaded (about 2 s).
2. Otherwise the server adds Kontakt (or reuses an empty Kontakt on the track), opens its window and
   **drops the `.nki` file on Kontakt's rack** with the X11 drag-and-drop protocol (XDND), the way a
   file manager would, but without moving the mouse. It waits until Kontakt's state shows the
   instrument loaded (about 8 s), saves the snapshot for next time and closes the window.

Many instruments ship **Kontakt snapshots** (`.nksn` presets, e.g. organ registrations); they are
listed as `kontakt_snapshots` by `list_kontakt_instruments`. Pass one to load the instrument with it
applied: `load_kontakt_instrument(track, "church organ", kontakt_snapshot="Full")`. It is dropped
on Kontakt the same way and gets its own saved snapshot chain.

Kontakt offers hosts no way to load a file, and its state format is closed, so dropping the
file is what makes this automatic. It needs Linux with Kontakt running through yabridge/Wine,
an X11 or XWayland display, and `xwininfo`. Elsewhere, the tool returns `needs_user`: load the
instrument in the Kontakt window that it opens, then call `capture_kontakt_instrument` to save the
snapshot. Capture again to keep changes made in Kontakt.

| Env var | Meaning |
|---|---|
| `WINEPREFIX` | Wine prefix holding Kontakt and its libraries (default `~/.wine`) |
| `KONTAKT_LIBRARY_DIRS` | Extra library folders to scan for `.nki` |
| `KONTAKT_PLUGIN` | Exact REAPER FX name to use for Kontakt (default: the newest one found) |

## Notes and limitations

- Calls that open a REAPER dialog (saving an untitled project without a path, opening a project
  over unsaved changes, some actions) wait until the dialog is closed and may time out on the MCP side.
- `render_project` uses the project's last render settings for the format. Set the format once in
  REAPER's Render dialog.
- `execute_lua` runs arbitrary code inside REAPER: it is intended for your own local use.
