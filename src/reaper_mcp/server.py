"""MCP server that pilots REAPER through the reaper_mcp_bridge.lua ReaScript."""

from __future__ import annotations

import asyncio
import os
import re
import time
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, Field

from . import app, kontakt, xdnd
from .bridge import ReaperBridge, ReaperError

INSTRUCTIONS = """\
Controls the REAPER DAW. REAPER is started automatically by the first tool call that needs it
(or explicitly with start_reaper); quit_reaper closes it.
- Tracks are referenced by 0-based index, by name (case-insensitive, exact or substring), or -1 / "master" for the master track.
- Items are referenced by their 0-based project-wide index as returned by list_items (indices shift when items are added/removed; re-list if unsure).
- FX are referenced by index on the track or by (substring of) name; FX parameters by index or name.
- Times are in seconds; most tools also accept an equivalent *_beats argument in quarter notes (beat 0 = project start).
- Every editing tool creates one undo point, so `undo` reverts the last tool call.
- execute_lua is an escape hatch giving full ReaScript API access when no dedicated tool fits.

Choosing sounds and processing for a job:
- Call list_plugins first. It returns the installed plugins (instruments vs effects, vendor,
  category, a description for stock plugins), saved FX chains, and the instruments of the
  Kontakt libraries. Pick the most suitable ones for the musical goal (genre, role in the mix),
  and say briefly why.
- Plugins load with add_fx. Kontakt library instruments are not plugins: load them with
  load_kontakt_instrument, which loads the .nki into Kontakt by itself (first time: about
  10-60 s while Kontakt loads; afterwards from a snapshot).
"""

mcp = MCPServer("reaper", instructions=INSTRUCTIONS)
_bridge: ReaperBridge | None = None


def bridge() -> ReaperBridge:
    global _bridge
    if _bridge is None:
        _bridge = ReaperBridge()
    return _bridge


def _autostart_enabled() -> bool:
    return os.environ.get("REAPER_MCP_AUTOSTART", "1").lower() not in ("0", "false", "no", "off")


async def call(cmd: str, timeout: float | None = None, **params: Any) -> Any:
    b = bridge()
    if _autostart_enabled():
        pids = app.running_pids()
        # bridge.json outlives a crash, so it only counts where processes can't be listed (pids is None)
        if pids == [] or (pids is None and not (b.ipc_dir / "bridge.json").exists()):
            await app.start(b)
    return await b.call(cmd, params, timeout=timeout)


TrackRef = int | str

_NOTE_RE = re.compile(r"^([A-Ga-g])([#b]?)(-?\d+)$")
_NOTE_BASE = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def note_to_midi(pitch: int | str) -> int:
    """Convert 60 / "60" / "C4" / "F#3" / "Bb2" to a MIDI note number (C4 = 60)."""
    if isinstance(pitch, int):
        return pitch
    s = pitch.strip()
    if s.lstrip("-").isdigit():
        return int(s)
    m = _NOTE_RE.match(s)
    if not m:
        raise ReaperError(f"invalid note '{pitch}' (use a MIDI number or a name like C4, F#3, Bb2)")
    letter, acc, octave = m.groups()
    n = _NOTE_BASE[letter.upper()] + {"#": 1, "b": -1, "": 0}[acc] + (int(octave) + 1) * 12
    if not 0 <= n <= 127:
        raise ReaperError(f"note '{pitch}' is outside the MIDI range")
    return n


class MidiNote(BaseModel):
    pitch: int | str = Field(description="MIDI note number (60 = middle C) or note name like 'C4', 'F#3', 'Bb2'")
    start: float = Field(0.0, description="Start, in beats (quarter notes) relative to the item start")
    length: float = Field(1.0, description="Length in beats (quarter notes)")
    velocity: int = Field(100, ge=1, le=127)
    channel: int = Field(0, ge=0, le=15, description="MIDI channel 0-15")


def _notes(notes: list[MidiNote] | None) -> list[dict[str, Any]] | None:
    if notes is None:
        return None
    return [{**n.model_dump(), "pitch": note_to_midi(n.pitch)} for n in notes]


# --------------------------------------------------------------------------- project


@mcp.tool()
async def start_reaper(project: str | None = None, timeout_seconds: float = 90) -> dict:
    """Start REAPER (if it isn't running) with the bridge script, and wait until it answers.
    Optionally open a project file. Other tools start REAPER on their own when needed, so this
    is only required to choose the project to open, or to check that start-up works."""
    return await app.start(bridge(), project=project, timeout=timeout_seconds)


@mcp.tool()
async def quit_reaper(
    unsaved: Literal["fail", "save", "discard"] = "fail", force: bool = False, timeout_seconds: float = 30,
) -> dict:
    """Close REAPER. `unsaved` decides what happens to project tabs with unsaved changes:
    "fail" (default) refuses and lists them, "save" saves them first (untitled projects must be
    saved with save_project(path) beforehand), "discard" drops the changes. With force=True,
    REAPER is killed if it doesn't exit in time (or if the bridge doesn't answer)."""
    b = bridge()
    pids = app.running_pids()
    if pids == [] and not (b.ipc_dir / "bridge.json").exists():
        return {"status": "not_running"}
    try:
        result = await b.call("quit", {"unsaved": unsaved}, timeout=30)
    except ReaperError as e:
        if not force or "unsaved changes" in str(e):
            raise
        return {"status": "killed", "pids": app.kill_all(), "reason": str(e)}
    if await app.wait_exit(b, timeout_seconds):
        (b.ipc_dir / "bridge.json").unlink(missing_ok=True)
        return {"status": "quit", **result}
    if force:
        return {"status": "killed", "pids": app.kill_all(), **result}
    raise ReaperError(
        f"REAPER did not exit within {timeout_seconds:.0f}s (a dialog may be open). "
        "Retry with force=True to kill it."
    )


@mcp.tool()
async def get_project_info() -> dict:
    """Get the current project's state: name, path, tempo, time signature, transport state,
    cursor position, loop, track and item counts."""
    return await call("get_project_info")


@mcp.tool()
async def save_project(path: str | None = None) -> dict:
    """Save the project. With `path`, save a copy to that .rpp file. Without it, saves in place
    (if the project was never saved, REAPER opens a Save dialog that the user must answer)."""
    return await call("save_project", path=path, timeout=60)


@mcp.tool()
async def open_project(path: str, discard_changes: bool = False) -> dict:
    """Open an .rpp project file. If `discard_changes` is false and the current project has unsaved
    changes, REAPER asks the user whether to save."""
    return await call("open_project", path=path, discard_changes=discard_changes, timeout=120)


@mcp.tool()
async def new_project(new_tab: bool = True) -> dict:
    """Create a new empty project, in a new project tab by default (no save prompt)."""
    return await call("new_project", new_tab=new_tab, timeout=60)


@mcp.tool()
async def undo() -> dict:
    """Undo the last action in REAPER (each editing tool call is one undo point)."""
    return await call("undo")


@mcp.tool()
async def redo() -> dict:
    """Redo the last undone action."""
    return await call("redo")


# --------------------------------------------------------------------------- transport


@mcp.tool()
async def transport(action: Literal["play", "stop", "pause", "record", "go_to_start", "go_to_end"]) -> dict:
    """Control the transport. Returns the project state afterwards."""
    return await call("transport", action=action)


@mcp.tool()
async def set_cursor(position: float | None = None, position_beats: float | None = None) -> dict:
    """Move the edit cursor (and the play position while playing) to `position` seconds
    or `position_beats` quarter notes."""
    return await call("set_cursor", position=position, position_beats=position_beats)


@mcp.tool()
async def set_loop(
    start: float | None = None,
    end: float | None = None,
    start_beats: float | None = None,
    end_beats: float | None = None,
    enabled: bool | None = None,
) -> dict:
    """Set the loop/time selection (in seconds or beats) and/or turn repeat on or off."""
    return await call("set_loop", start=start, end=end, start_beats=start_beats, end_beats=end_beats, enabled=enabled)


@mcp.tool()
async def set_tempo(bpm: float | None = None, numerator: int | None = None, denominator: int | None = None) -> dict:
    """Set the project tempo (BPM) and/or time signature (e.g. numerator=3, denominator=4)."""
    return await call("set_tempo", bpm=bpm, numerator=numerator, denominator=denominator)


# --------------------------------------------------------------------------- tracks


@mcp.tool()
async def list_tracks() -> dict:
    """List the master track and all tracks with volume, pan, mute/solo/arm, color, folder depth and FX chain."""
    return await call("list_tracks")


@mcp.tool()
async def get_track(track: TrackRef) -> dict:
    """Get details on one track, including its sends and media items."""
    return await call("get_track", track=track)


@mcp.tool()
async def add_track(
    name: str | None = None,
    index: int | None = None,
    volume_db: float | None = None,
    pan: float | None = None,
    color: str | None = None,
    rec_arm: bool | None = None,
    rec_input: Literal["midi_all", "none"] | int | None = None,
    rec_monitor: bool | None = None,
) -> dict:
    """Insert a new track (at the end by default, or at 0-based `index`) and set its properties.
    color is '#RRGGBB'. For a MIDI instrument track: add_track, then add_fx with an instrument,
    and optionally rec_input='midi_all', rec_arm=True, rec_monitor=True to play it live."""
    return await call(
        "add_track", name=name, index=index, volume_db=volume_db, pan=pan, color=color,
        rec_arm=rec_arm, rec_input=rec_input, rec_monitor=rec_monitor,
    )


@mcp.tool()
async def set_track(
    track: TrackRef,
    name: str | None = None,
    volume_db: float | None = None,
    pan: float | None = None,
    mute: bool | None = None,
    solo: bool | None = None,
    rec_arm: bool | None = None,
    rec_input: Literal["midi_all", "none"] | int | None = None,
    rec_monitor: bool | None = None,
    color: str | None = None,
    folder_depth: int | None = None,
    selected: bool | None = None,
) -> dict:
    """Change track properties. Only given fields change. pan is -1 (left) to 1 (right).
    color is '#RRGGBB' ('' to clear). folder_depth: 1 = this track starts a folder,
    0 = normal, -1 = last track in the folder."""
    return await call(
        "set_track", track=track, name=name, volume_db=volume_db, pan=pan, mute=mute, solo=solo,
        rec_arm=rec_arm, rec_input=rec_input, rec_monitor=rec_monitor, color=color,
        folder_depth=folder_depth, selected=selected,
    )


@mcp.tool()
async def delete_track(track: TrackRef) -> dict:
    """Delete a track and everything on it."""
    return await call("delete_track", track=track)


@mcp.tool()
async def add_send(track: TrackRef, dest: TrackRef, volume_db: float | None = None, pan: float | None = None) -> dict:
    """Create a send from `track` to `dest` (e.g. to a reverb bus)."""
    return await call("add_send", track=track, dest=dest, volume_db=volume_db, pan=pan)


# --------------------------------------------------------------------------- FX


# Short descriptions of REAPER's stock plugins, to help pick the right tool for a job.
STOCK_DESCRIPTIONS = {
    "ReaComp": "Compressor (feedback/feed-forward, sidechain, RMS/peak): taming dynamics, glue, sidechain ducking",
    "ReaXcomp": "Multiband compressor: mastering, de-essing, controlling specific frequency ranges",
    "ReaLimit": "Brickwall limiter: final loudness/peak control on master or buses",
    "ReaGate": "Noise gate / expander with sidechain: removing bleed and noise, gated effects",
    "ReaEQ": "Parametric EQ (unlimited bands, shelves, filters): tonal shaping, cutting mud, high-pass",
    "ReaFir": "FFT EQ/dynamics/noise reduction: surgical EQ, noise removal by learned profile",
    "ReaDelay": "Multi-tap delay with tempo sync, filtering and feedback: echoes, slapback, ping-pong",
    "ReaVerbate": "Light algorithmic reverb: quick room/hall ambience",
    "ReaVerb": "Convolution reverb (impulse responses): realistic spaces",
    "ReaPitch": "Pitch shifter: harmonies, octaving, detune",
    "ReaTune": "Tuner and automatic/manual pitch correction",
    "ReaVocode": "Vocoder (needs a modulator/carrier on 4 channels)",
    "ReaVoice": "MIDI-controlled voice/pitch harmonizer",
    "ReaSynth": "Simple subtractive synth (saw/square/triangle/sine): basses, leads, test tones",
    "ReaSamplOmatic5000": "Sampler: one-shot drums, playing an audio file chromatically",
    "ReaControlMIDI": "Sends MIDI CC/program changes, MIDI processing",
    "ReaSurround": "Surround panner",
    "ReaSurroundPan": "Surround panner",
    "ReaStream": "Streams audio/MIDI over the network",
    "ReaInsert": "Routes to external hardware inserts",
    "ReaNINJAM": "Online jamming client",
    "ReaCast": "Internet broadcasting",
    "Kontakt 7": "Native Instruments sampler hosting the Kontakt libraries: realistic orchestral, "
                 "choir, horn, ethnic instruments. Use load_kontakt_instrument to load a library instrument",
    "Kontakt 8": "Native Instruments sampler hosting the Kontakt libraries. Use load_kontakt_instrument",
}


def _kontakt_instruments() -> list[kontakt.Instrument]:
    return kontakt.find_instruments()


def _resolve_instrument(ref: str) -> kontakt.Instrument:
    try:
        return kontakt.resolve_instrument(ref, _kontakt_instruments())
    except ValueError as e:
        raise ReaperError(str(e)) from e


async def _resource_path() -> str:
    try:
        return (await call("ping", timeout=3))["resource_path"]
    except ReaperError:
        from .install import default_resource_path

        return str(default_resource_path())


def _snapshot_exists(resource_path: str, inst: kontakt.Instrument) -> bool:
    from pathlib import Path

    return (Path(resource_path) / "FXChains" / inst.snapshot).exists()


@mcp.tool()
async def list_plugins(
    query: str | None = None,
    kind: Literal["instrument", "effect"] | None = None,
    include_jsfx: bool = False,
    include_kontakt: bool = True,
    limit: int = 500,
) -> dict:
    """List what is available for making sound, to choose the right tools for a task:
    - plugins: installed VST/VST3/CLAP/... plugins with format, instrument flag, vendor,
      REAPER category and a description when known (load with add_fx using `name`)
    - fx_chains: saved REAPER FX chains (load with load_fx_chain)
    - kontakt_instruments: instruments of the installed Kontakt libraries (load with
      load_kontakt_instrument using `id`)
    `query` filters by substring (name/vendor/category); `kind` keeps only instruments or effects.
    JSFX (hundreds of small utility scripts) are excluded unless include_jsfx=True."""
    result = await call("list_plugins", query=query, kind=kind, include_jsfx=include_jsfx, limit=limit)
    for p in result.get("plugins", []):
        desc = STOCK_DESCRIPTIONS.get(p.get("short_name", ""))
        if desc:
            p["description"] = desc
    if include_kontakt and kind != "effect":
        res = await _resource_path()
        q = (query or "").lower()
        result["kontakt_instruments"] = [
            {"id": i.id, "library": i.library, "category": i.category, "snapshot_ready": _snapshot_exists(res, i)}
            for i in _kontakt_instruments()
            if not q or q in i.id.lower() or q in "kontakt"
        ]
    return result


@mcp.tool()
async def list_kontakt_instruments(query: str | None = None, library: str | None = None) -> dict:
    """List Kontakt libraries and their instruments (.nki). `query` filters instrument ids by words,
    `library` by library name. snapshot_ready=True means load_kontakt_instrument loads it
    automatically; otherwise the user must load it once in Kontakt (see load_kontakt_instrument)."""
    libs = kontakt.find_libraries()
    if library:
        libs = [lib for lib in libs if library.lower() in lib.name.lower()]
    insts = kontakt.find_instruments(libs)
    if query:
        words = query.lower().split()
        insts = [i for i in insts if all(w in i.id.lower() for w in words)]
    res = await _resource_path()
    return {
        "libraries": [
            {"name": lib.name, "company": lib.company, "version": lib.version, "path": str(lib.path)} for lib in libs
        ],
        "instruments": [
            {
                "id": i.id, "name": i.name, "library": i.library, "category": i.category,
                "file": i.windows_path or str(i.path), "snapshot_ready": _snapshot_exists(res, i),
                **({"kontakt_snapshots": list(snaps)} if (snaps := kontakt.find_snapshots(i)) else {}),
            }
            for i in insts
        ],
    }


async def _kontakt_plugin_name() -> str:
    import os

    if os.environ.get("KONTAKT_PLUGIN"):
        return os.environ["KONTAKT_PLUGIN"]
    found = (await call("list_plugins", query="kontakt", kind="instrument", include_chains=False))["plugins"]
    if not found:
        raise ReaperError("Kontakt is not in REAPER's plugin list (rescan plugins, or set KONTAKT_PLUGIN)")
    # Prefer the newest version, and VST3 over VST2.
    found.sort(key=lambda p: (p.get("short_name", ""), p.get("format") == "VST3"), reverse=True)
    return found[0]["name"]


async def _find_kontakt_fx(track: TrackRef) -> int | None:
    info = await call("get_track", track=track)
    for fx in info["fx"]:
        if "kontakt" in fx["name"].lower():
            return fx["index"]
    return None


EMPTY_KONTAKT_BYTES = 20000  # an empty Kontakt 7 state is ~8-11 KB; one with an instrument is far bigger


async def _kontakt_state_size(track: TrackRef, fx: int) -> int:
    probe = str(bridge().ipc_dir / "kontakt-state-probe.RfxChain")
    try:
        return (await call("save_fx_chain", track=track, fx=fx, path=probe, timeout=60))["bytes"]
    finally:
        Path(probe).unlink(missing_ok=True)


async def _kontakt_editor_window(track_index: int, timeout: float = 20) -> tuple[dict, dict]:
    """REAPER's FX window for the Kontakt on track `track_index` (0-based) and Kontakt's own
    (Wine) window inside it."""
    deadline = time.monotonic() + timeout
    title = rf"Kontakt.* - Track {track_index + 1}(\s|$)"
    while True:
        for frame in xdnd.find_windows(title):
            inner = xdnd.find_descendants(frame["id"], r"^yabridge plugin$")
            if inner:
                return frame, inner[0]
        if time.monotonic() > deadline:
            raise ReaperError("Kontakt's window did not appear (is Kontakt running through yabridge?)")
        await asyncio.sleep(0.5)


async def _drop_into_kontakt(
    track: TrackRef, fx: int, inst: kontakt.Instrument, timeout: float, file: Path | None = None,
) -> int:
    """Load `inst` into the (empty) Kontakt `fx` on `track` by dropping its .nki (or `file`, e.g.
    one of its .nksn snapshots) on Kontakt's rack. Returns the size of Kontakt's state once loaded."""
    file = file or inst.path
    info = await call("get_track", track=track)
    await call("show_fx", track=track, fx=fx)
    frame, editor = await _kontakt_editor_window(info["index"])
    await asyncio.sleep(1.5)  # let Kontakt finish drawing its editor and register its drop target
    # The Wine window can be larger than what REAPER shows; aim inside the visible part, in the
    # rack area (right of the browser, below the header).
    top = editor["y"]
    bottom = frame["y"] + frame["height"]
    x = frame["x"] + int(frame["width"] * 0.6)
    y = top + int((bottom - top) * 0.55)
    for attempt in range(4):
        try:
            await asyncio.to_thread(xdnd.drop_files, editor["id"], [file], x, y)
            break
        except xdnd.XDNDError as e:
            # A refused drop loads nothing; Kontakt refuses while its editor is still starting up.
            if "refused" not in str(e) or attempt == 3:
                raise ReaperError(f"could not drop {file.name} on Kontakt: {e}") from e
            await asyncio.sleep(2)

    # Kontakt's state grows once the instrument is in; wait until it stops changing.
    deadline = time.monotonic() + timeout
    last = -1
    while time.monotonic() < deadline:
        await asyncio.sleep(1.5)
        size = await _kontakt_state_size(track, fx)
        if size > EMPTY_KONTAKT_BYTES and size == last:
            return size
        last = size
    raise ReaperError(f"Kontakt did not load {inst.name} within {timeout:.0f}s (state is {last} bytes)")


def _can_drop() -> bool:
    import shutil
    import sys

    return sys.platform.startswith("linux") and bool(os.environ.get("DISPLAY")) and bool(shutil.which("xwininfo"))


@mcp.tool()
async def load_kontakt_instrument(
    track: TrackRef, instrument: str, kontakt_snapshot: str | None = None, timeout_seconds: float = 120,
) -> dict:
    """Load a Kontakt library instrument on a track. `instrument` is an id from
    list_kontakt_instruments, or words from its name (e.g. 'irish harp', 'claire oboe lyrical').
    `kontakt_snapshot` picks one of the instrument's Kontakt snapshots (presets such as an organ
    registration, listed by list_kontakt_instruments), e.g. 'Full'.

    - If a snapshot of that instrument exists, Kontakt is added with it already loaded.
    - Otherwise the server loads it itself: it adds Kontakt to the track (or reuses an empty
      Kontakt there), drops the .nki file on Kontakt's window (Linux, Kontakt via yabridge/Wine),
      waits until it has loaded, saves a snapshot for next time and closes the window.
    - Where dropping isn't possible, status is "needs_user": the user loads the .nki in the open
      Kontakt window, then call capture_kontakt_instrument."""
    inst = _resolve_instrument(instrument)
    conflict = app.wine_conflict()
    if conflict:
        raise ReaperError(f"Kontakt can't start now: {conflict}")
    drop_file, chain = inst.path, inst.snapshot
    if kontakt_snapshot:
        snaps = kontakt.find_snapshots(inst)
        match = {k.lower(): k for k in snaps}.get(kontakt_snapshot.lower())
        if not match:
            raise ReaperError(f"{inst.name} has no Kontakt snapshot '{kontakt_snapshot}' "
                              f"(available: {', '.join(snaps) or 'none'})")
        drop_file, chain = snaps[match], inst.snapshot_for(match)
    res = await _resource_path()
    if (Path(res) / "FXChains" / chain).exists():
        loaded = await call("load_fx_chain", track=track, path=chain, timeout=180)
        return {"status": "loaded", "source": "snapshot", "instrument": inst.id,
                "kontakt_snapshot": kontakt_snapshot, "fx": loaded["added"]}

    fx = await _find_kontakt_fx(track)
    if fx is not None and await _kontakt_state_size(track, fx) > EMPTY_KONTAKT_BYTES:
        fx = None  # that Kontakt already holds an instrument: use a new instance
    if fx is None:
        added = await call("add_fx", track=track, name=await _kontakt_plugin_name(), timeout=120)
        fx = added["index"]

    if _can_drop():
        size = await _drop_into_kontakt(track, fx, inst, timeout_seconds, drop_file)
        saved = await call("save_fx_chain", track=track, fx=fx, path=chain, timeout=60)
        await call("show_fx", track=track, fx=fx, show=False)
        return {"status": "loaded", "source": drop_file.suffix.lstrip("."), "instrument": inst.id,
                "kontakt_snapshot": kontakt_snapshot, "fx_index": fx, "state_bytes": size,
                "snapshot": saved["path"]}

    await call("show_fx", track=track, fx=fx)
    return {
        "status": "needs_user",
        "instrument": inst.id,
        "fx_index": fx,
        "file": inst.windows_path or str(inst.path),
        "message": (
            f"Kontakt is open on the track. Load '{inst.name}' from the {inst.library} library "
            f"(Kontakt Browser > Libraries, or Files: {inst.windows_path or inst.path}). "
            "Once it has finished loading, call capture_kontakt_instrument so it loads automatically next time."
        ),
    }


@mcp.tool()
async def capture_kontakt_instrument(track: TrackRef, instrument: str, fx: int | str | None = None) -> dict:
    """Save the current state of the Kontakt instance on `track` as the snapshot for `instrument`,
    after the user has loaded it by hand (see load_kontakt_instrument). From then on,
    load_kontakt_instrument loads it on any track without user help. Re-capturing overwrites
    the snapshot, which also saves any tweaks made in Kontakt."""
    inst = _resolve_instrument(instrument)
    if fx is None:
        fx = await _find_kontakt_fx(track)
        if fx is None:
            raise ReaperError("no Kontakt FX on that track")
    saved = await call("save_fx_chain", track=track, fx=fx, path=inst.snapshot, timeout=60)
    result = {"instrument": inst.id, "snapshot": saved["path"], "bytes": saved["bytes"]}
    if saved["bytes"] < EMPTY_KONTAKT_BYTES:
        result["warning"] = (
            "The saved Kontakt state is very small: Kontakt looks empty. Make sure the instrument "
            "finished loading, then capture again."
        )
    return result


@mcp.tool()
async def save_fx_chain(track: TrackRef, path: str, fx: int | str | None = None) -> dict:
    """Save a track's FX (all, or only `fx`) with their complete state as a REAPER .RfxChain file.
    `path` is relative to REAPER's FXChains folder unless absolute."""
    return await call("save_fx_chain", track=track, fx=fx, path=path, timeout=60)


@mcp.tool()
async def load_fx_chain(track: TrackRef, path: str) -> dict:
    """Append the FX of a .RfxChain file (from list_plugins' fx_chains, or a path) to a track's FX chain."""
    return await call("load_fx_chain", track=track, path=path, timeout=180)


@mcp.tool()
async def show_fx(track: TrackRef, fx: int | str, show: bool = True) -> dict:
    """Open (or close) an FX's plugin window in REAPER, e.g. so the user can tweak or load something."""
    return await call("show_fx", track=track, fx=fx, show=show)


@mcp.tool()
async def add_fx(track: TrackRef, name: str, input_fx: bool = False, preset: str | None = None) -> dict:
    """Add a plugin to the end of a track's FX chain, e.g. 'ReaEQ', 'ReaComp', 'ReaVerbate',
    'ReaSynth', or a `name` from list_plugins. input_fx=True adds it to the record-input FX chain."""
    return await call("add_fx", track=track, name=name, input_fx=input_fx, preset=preset, timeout=60)


@mcp.tool()
async def remove_fx(track: TrackRef, fx: int | str) -> dict:
    """Remove an FX from a track's chain."""
    return await call("remove_fx", track=track, fx=fx)


@mcp.tool()
async def set_fx_enabled(track: TrackRef, fx: int | str, enabled: bool) -> dict:
    """Bypass (enabled=False) or enable an FX."""
    return await call("set_fx_enabled", track=track, fx=fx, enabled=enabled)


@mcp.tool()
async def set_fx_preset(track: TrackRef, fx: int | str, preset: str) -> dict:
    """Load a named preset on an FX."""
    return await call("set_fx_preset", track=track, fx=fx, preset=preset)


@mcp.tool()
async def get_fx_params(track: TrackRef, fx: int | str, filter: str | None = None, limit: int = 500) -> dict:
    """List an FX's parameters with raw value, min/max, normalized value (0-1) and the value as shown
    in the plugin UI (formatted). `filter` matches parameter names (substring)."""
    return await call("get_fx_params", track=track, fx=fx, filter=filter, limit=limit)


@mcp.tool()
async def set_fx_param(track: TrackRef, fx: int | str, param: int | str, value: float, normalized: bool = True) -> dict:
    """Set an FX parameter. By default `value` is normalized 0-1; set normalized=False to use the
    plugin's raw value range (see min/max from get_fx_params). Returns the parameter's new state,
    including the formatted value, so you can adjust until the display reads what you want."""
    return await call("set_fx_param", track=track, fx=fx, param=param, value=value, normalized=normalized)


# --------------------------------------------------------------------------- items / MIDI


@mcp.tool()
async def list_items(track: TrackRef | None = None) -> list:
    """List media items in the project (or on one track) with their project-wide index,
    position/length in seconds and beats, take name, and MIDI/audio info."""
    return await call("list_items", track=track)


@mcp.tool()
async def set_item(
    item: int,
    position: float | None = None,
    position_beats: float | None = None,
    length: float | None = None,
    length_beats: float | None = None,
    track: TrackRef | None = None,
    mute: bool | None = None,
    volume_db: float | None = None,
    name: str | None = None,
) -> dict:
    """Move, resize, mute, rename or move an item to another track."""
    return await call(
        "set_item", item=item, position=position, position_beats=position_beats, length=length,
        length_beats=length_beats, track=track, mute=mute, volume_db=volume_db, name=name,
    )


@mcp.tool()
async def delete_item(item: int) -> dict:
    """Delete a media item (by project-wide index from list_items)."""
    return await call("delete_item", item=item)


@mcp.tool()
async def create_midi_item(
    track: TrackRef,
    start_beats: float | None = None,
    start: float | None = None,
    length_beats: float = 4.0,
    notes: list[MidiNote] | None = None,
    name: str | None = None,
) -> dict:
    """Create a MIDI item on a track, starting at `start_beats` (quarter notes from project start)
    or `start` seconds (default: edit cursor), `length_beats` long, filled with `notes`.
    Note start/length are in beats relative to the item start. In 4/4, one bar = 4 beats,
    so bar N starts at beat (N-1)*4."""
    return await call(
        "create_midi_item", track=track, start_beats=start_beats, start=start,
        length_beats=length_beats, notes=_notes(notes), name=name,
    )


@mcp.tool()
async def add_midi_notes(item: int, notes: list[MidiNote], clear: bool = False) -> dict:
    """Add notes to an existing MIDI item (note start is in beats relative to the item start).
    clear=True removes the item's existing notes first."""
    return await call("add_midi_notes", item=item, notes=_notes(notes), clear=clear)


@mcp.tool()
async def get_midi_notes(item: int) -> dict:
    """Read the notes of a MIDI item (start/length in beats relative to the item start)."""
    return await call("get_midi_notes", item=item)


@mcp.tool()
async def insert_media(track: TrackRef, path: str, position: float | None = None, position_beats: float | None = None) -> dict:
    """Insert an audio/MIDI/video file on a track at `position` seconds or `position_beats`
    (default: edit cursor)."""
    return await call("insert_media", track=track, path=path, position=position, position_beats=position_beats, timeout=60)


# --------------------------------------------------------------------------- markers


@mcp.tool()
async def list_markers() -> list:
    """List project markers and regions."""
    return await call("list_markers")


@mcp.tool()
async def add_marker(
    name: str = "",
    position: float | None = None,
    position_beats: float | None = None,
    end: float | None = None,
    end_beats: float | None = None,
    color: str | None = None,
) -> dict:
    """Add a marker at a position (default: edit cursor). Give `end`/`end_beats` to create a region instead."""
    return await call(
        "add_marker", name=name, position=position, position_beats=position_beats,
        end=end, end_beats=end_beats, color=color,
    )


@mcp.tool()
async def delete_marker(number: int, is_region: bool = False) -> dict:
    """Delete a marker or region by its displayed number (from list_markers)."""
    return await call("delete_marker", number=number, is_region=is_region)


# --------------------------------------------------------------------------- render / actions / lua


@mcp.tool()
async def render_project(
    directory: str | None = None,
    filename: str | None = None,
    bounds: Literal["project", "time_selection", "all_regions", "selected_items", "custom"] | None = None,
    overwrite: bool = False,
    timeout_seconds: float = 600,
) -> dict:
    """Render (bounce) the project using the project's most recent render settings (format etc.
    are configured in REAPER's Render dialog). Optionally override the output directory, the file
    name pattern (without extension, wildcards like $project allowed) and the render bounds.
    Blocks until rendering finishes. If an output file already exists, the call fails unless
    overwrite=True, which replaces it."""
    return await call(
        "render", directory=directory, filename=filename, bounds=bounds, overwrite=overwrite,
        timeout=timeout_seconds,
    )


@mcp.tool()
async def run_action(command: int | str, section: Literal["main", "midi_editor"] = "main") -> dict:
    """Run a REAPER action by numeric command ID (e.g. 40044 = Transport: Play/stop) or by named
    command ID for extensions and scripts (e.g. '_SWS_ABOUT', '_RS1234...')."""
    return await call("run_action", command=command, section=section, timeout=60)


@mcp.tool()
async def execute_lua(code: str, timeout_seconds: float = 30) -> dict:
    """Execute Lua code inside REAPER with full ReaScript API access (`reaper.*`). Use `return`
    to send back a value (tables become JSON) and `print(...)` to capture text output.
    Runs inside one undo block. Example: `return reaper.CountSelectedTracks(0)`."""
    return await call("eval_lua", code=code, timeout=timeout_seconds)


@mcp.tool()
async def ping() -> dict:
    """Check that REAPER and the bridge script are reachable."""
    return await call("ping", timeout=5)


def main() -> None:
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "install-bridge":
        from .install import install

        install(sys.argv[2:])
        return
    mcp.run()


if __name__ == "__main__":
    main()
