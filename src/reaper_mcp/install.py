"""`reaper-mcp install-bridge`: copy the Lua bridge into REAPER's Scripts folder."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from importlib import resources
from pathlib import Path

SCRIPT_NAME = "reaper_mcp_bridge.lua"
STARTUP_MARKER = "-- reaper-mcp bridge"


def default_resource_path() -> Path:
    if sys.platform == "win32":
        return Path(os.environ["APPDATA"]) / "REAPER"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "REAPER"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "REAPER"


def install(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(prog="reaper-mcp install-bridge", description=__doc__)
    ap.add_argument("--resource-path", type=Path, default=None,
                    help="REAPER resource folder (Options > Show REAPER resource path). Default: %(default)s")
    ap.add_argument("--startup", action="store_true",
                    help="also start the bridge automatically when REAPER starts (Scripts/__startup.lua)")
    args = ap.parse_args(argv)

    root = args.resource_path or default_resource_path()
    if not root.is_dir():
        sys.exit(f"REAPER resource folder not found: {root} (pass --resource-path)")

    dest, startup_msg = install_bridge(root, args.startup)
    print(f"Installed bridge script: {dest}")
    if startup_msg:
        print(startup_msg)
    else:
        print("In REAPER: Actions > Show action list > New action > Load ReaScript..., pick the file "
              "above and run it (or re-run with --startup to launch it automatically).")


def install_bridge(root: Path, startup: bool) -> tuple[Path, str | None]:
    """Copy the bridge script into `root`/Scripts/reaper-mcp; with `startup`, make REAPER run it at start.
    Returns the script path and, with `startup`, a message about __startup.lua."""
    scripts = root / "Scripts" / "reaper-mcp"
    scripts.mkdir(parents=True, exist_ok=True)
    dest = scripts / SCRIPT_NAME
    with resources.as_file(resources.files("reaper_mcp") / SCRIPT_NAME) as src:
        shutil.copyfile(src, dest)
    if not startup:
        return dest, None
    startup_file = root / "Scripts" / "__startup.lua"
    existing = startup_file.read_text(encoding="utf-8") if startup_file.exists() else ""
    if STARTUP_MARKER in existing:
        return dest, f"{startup_file} already starts the bridge"
    line = (f'{STARTUP_MARKER}\n'
            f'dofile(reaper.GetResourcePath() .. "/Scripts/reaper-mcp/{SCRIPT_NAME}")\n')
    with startup_file.open("a", encoding="utf-8") as fh:
        if existing and not existing.endswith("\n"):
            fh.write("\n")
        fh.write(line)
    return dest, f"Added bridge to {startup_file}: it will start with REAPER"
