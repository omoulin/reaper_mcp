"""Starting and stopping the REAPER application itself (outside the Lua bridge)."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from .bridge import ReaperBridge, ReaperError

# Processes we started, so quit can wait for (or kill) exactly them.
_launched: list[subprocess.Popen] = []


def find_executable() -> str:
    """REAPER's executable: $REAPER_EXE, `reaper` on PATH, or the usual install locations."""
    env = os.environ.get("REAPER_EXE")
    if env:
        return env
    on_path = shutil.which("reaper")
    if on_path:
        return on_path
    candidates: list[Path] = []
    if sys.platform == "win32":
        for var in ("ProgramFiles", "ProgramFiles(x86)"):
            if os.environ.get(var):
                candidates.append(Path(os.environ[var]) / "REAPER (x64)" / "reaper.exe")
                candidates.append(Path(os.environ[var]) / "REAPER" / "reaper.exe")
    elif sys.platform == "darwin":
        candidates += [Path("/Applications/REAPER.app/Contents/MacOS/REAPER"),
                       Path("/Applications/REAPER64.app/Contents/MacOS/REAPER")]
    else:
        candidates += [Path("/opt/REAPER/reaper"), Path.home() / "opt" / "REAPER" / "reaper",
                       Path.home() / ".local" / "opt" / "REAPER" / "reaper"]
    for c in candidates:
        if c.exists():
            return str(c)
    raise ReaperError("REAPER executable not found: set REAPER_EXE to its path")


def running_pids() -> list[int] | None:
    """PIDs of running REAPER processes, or None when this platform can't tell."""
    if sys.platform.startswith("linux"):
        pids = []
        for d in Path("/proc").iterdir():
            if not d.name.isdigit():
                continue
            try:
                exe = os.readlink(d / "exe")
            except OSError:
                continue
            if Path(exe).name.lower() == "reaper":
                pids.append(int(d.name))
        return pids
    if sys.platform == "win32":
        try:
            out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq reaper.exe", "/FO", "CSV", "/NH"],
                                 capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        return [int(line.split('","')[1]) for line in out.splitlines() if line.lower().startswith('"reaper.exe"')]
    try:
        out = subprocess.run(["pgrep", "-x", "REAPER"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return [int(p) for p in out.split()]


def wine_conflict() -> str | None:
    """On Linux, a Wine server of another Wine version running on the Wine prefix that Kontakt
    (yabridge) uses, e.g. Native Access started on a newer Wine. Kontakt then fails to start
    ("wine client error: version mismatch"). Returns a message describing it, or None."""
    if not sys.platform.startswith("linux"):
        return None
    ours = shutil.which("wineserver") or (str(Path(shutil.which("wine")).with_name("wineserver"))
                                          if shutil.which("wine") else None)
    if not ours:
        return None
    ours = os.path.realpath(ours)
    prefix = os.path.realpath(os.environ.get("WINEPREFIX", str(Path.home() / ".wine")))
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            exe = os.path.realpath(os.readlink(d / "exe"))
            if Path(exe).name != "wineserver" or exe == ours:
                continue
            env = dict(kv.split("=", 1) for kv in (d / "environ").read_bytes().decode(errors="replace").split("\0")
                       if "=" in kv)
        except OSError:
            continue
        their_prefix = os.path.realpath(env.get("WINEPREFIX", str(Path.home() / ".wine")))
        if their_prefix == prefix:
            users = []
            for q in Path("/proc").iterdir():
                if q.name.isdigit():
                    try:
                        cmd = (q / "cmdline").read_bytes().decode(errors="replace")
                    except OSError:
                        continue
                    if "Native Access" in cmd and "--type=" not in cmd:
                        users.append("Native Access")
            who = " (Native Access is open)" if users else ""
            return (f"another Wine version is running on {prefix}{who}: {exe} (pid {d.name}). Kontakt runs on "
                    f"{ours} and would fail with a Wine version mismatch. Close it first"
                    + (" (closing Native Access shuts it down)." if users else "."))
    return None


def ensure_bridge_installed(resource_path: Path | None = None) -> None:
    """Make sure REAPER starts the bridge script with itself (copies an up-to-date script)."""
    from .install import default_resource_path, install_bridge

    root = resource_path or default_resource_path()
    root.mkdir(parents=True, exist_ok=True)  # first run of REAPER on this machine
    install_bridge(root, startup=True)


async def wait_for_bridge(bridge: ReaperBridge, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        if (bridge.ipc_dir / "bridge.json").exists():
            try:
                return await bridge.call("ping", {}, timeout=3)
            except ReaperError as e:
                last = e
        else:
            import asyncio

            await asyncio.sleep(0.5)
    raise ReaperError(f"REAPER did not answer within {timeout:.0f}s after starting" + (f": {last}" if last else ""))


async def start(bridge: ReaperBridge, project: str | None = None, timeout: float = 90) -> dict:
    """Start REAPER (with the bridge) unless it already answers. Returns ping info + whether it launched."""
    try:
        info = await bridge.call("ping", {}, timeout=2)
        info["launched"] = False
        if project:
            await bridge.call("open_project", {"path": project})
        return info
    except ReaperError:
        pass

    pids = running_pids()
    if pids:
        raise ReaperError(
            f"REAPER is running (pid {', '.join(map(str, pids))}) but the bridge does not answer. "
            "A dialog may be open in REAPER, or the bridge script is not running "
            "(run `reaper-mcp install-bridge --startup` and restart REAPER)."
        )

    conflict = wine_conflict()
    if conflict:
        raise ReaperError(f"Not starting REAPER: {conflict}")
    ensure_bridge_installed()
    (bridge.ipc_dir / "bridge.json").unlink(missing_ok=True)  # stale after a crash
    exe = find_executable()
    args = [exe]
    if sys.platform != "win32" and sys.platform != "darwin":
        args.append("-nosplash")
    # Without a project, start on an empty one rather than whatever REAPER last had open.
    args.append(project if project else "-new")
    env = dict(os.environ, REAPER_MCP_DIR=str(bridge.ipc_dir))  # both sides must agree on the folder
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                    "env": env, "cwd": str(Path.home())}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True  # keep REAPER alive if the MCP server exits
    proc = subprocess.Popen(args, **kwargs)
    _launched.append(proc)
    info = await wait_for_bridge(bridge, timeout)
    info.update(launched=True, pid=proc.pid, executable=exe)
    return info


async def wait_exit(bridge: ReaperBridge, timeout: float) -> bool:
    import asyncio

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pids = running_pids()
        gone = (not pids) if pids is not None else not (bridge.ipc_dir / "bridge.json").exists()
        if gone:
            return True
        await asyncio.sleep(0.5)
    return False


def kill_all() -> list[int]:
    pids = running_pids() or [p.pid for p in _launched if p.poll() is None]
    for pid in pids:
        try:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=10)
            else:
                os.kill(pid, signal.SIGKILL)
        except (OSError, subprocess.SubprocessError):
            pass
    return pids
