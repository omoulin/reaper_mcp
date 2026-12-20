"""Discover Kontakt libraries and their instruments (.nki) on disk.

Libraries are found from Native Instruments' registry entries (`ContentDir`) and from the
folders Kontakt itself knows (its komplete.db3 database, which holds non-Player libraries added
in Kontakt's browser): in the Wine prefix on Linux ($WINEPREFIX, default ~/.wine), or on Windows.
Extra folders can be given in $KONTAKT_LIBRARY_DIRS (os.pathsep-separated).
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

SNAPSHOT_DIR = "reaper-mcp/Kontakt"  # relative to REAPER's FXChains folder
_SKIP_DIRS = {"samples", "data", "resources", "documentation", "snapshots", "__macosx"}


@dataclass
class Library:
    name: str
    path: Path
    windows_path: str | None = None  # path as seen by Kontakt inside Wine
    company: str | None = None
    version: str | None = None


@dataclass
class Instrument:
    id: str  # "<library>/<subfolders>/<name>", unique
    name: str
    library: str
    category: str  # sub-folder(s) inside the library, e.g. "Marcatos"
    path: Path
    windows_path: str | None

    @property
    def snapshot(self) -> str:
        """Snapshot FX chain path, relative to REAPER's FXChains folder."""
        return self.snapshot_for(None)

    def snapshot_for(self, kontakt_snapshot: str | None) -> str:
        """Saved FX chain for this instrument, optionally with one of its Kontakt snapshots applied."""
        safe = re.sub(r'[<>:"|?*]', "_", self.id)
        suffix = f" [{re.sub(r'[<>:\"/|?*]', '_', kontakt_snapshot)}]" if kontakt_snapshot else ""
        return f"{SNAPSHOT_DIR}/{safe}{suffix}.RfxChain"


def wine_prefix() -> Path:
    return Path(os.environ.get("WINEPREFIX", Path.home() / ".wine"))


def _wine_to_unix(win_path: str, prefix: Path) -> Path:
    p = PureWindowsPath(win_path)
    drive = p.drive.lower()  # "c:"
    root = prefix / "dosdevices" / drive
    if not root.exists():
        root = prefix / f"drive_{drive[0]}"
    return root.joinpath(*p.parts[1:])


def _wine_registry_libraries(prefix: Path) -> list[tuple[str, str, str | None]]:
    """(registry name, ContentDir, ContentVersion) from the Wine prefix's system.reg."""
    reg = prefix / "system.reg"
    if not reg.exists():
        return []
    out: list[tuple[str, str, str | None]] = []
    section: str | None = None
    values: dict[str, str] = {}

    def flush() -> None:
        if section and "ContentDir" in values:
            out.append((section, values["ContentDir"], values.get("ContentVersion")))

    header = re.compile(r"^\[Software\\\\Native Instruments\\\\([^\\\]]+)\]")
    value = re.compile(r'^"([^"]+)"="(.*)"$')
    for line in reg.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("["):
            flush()
            m = header.match(line)
            section, values = (m.group(1) if m else None), {}
        elif section:
            m = value.match(line)
            if m:
                values[m.group(1)] = m.group(2).replace("\\\\", "\\")
    flush()
    return out


def _windows_registry_libraries() -> list[tuple[str, str, str | None]]:
    import winreg  # type: ignore[import-not-found]

    out = []
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Native Instruments", 0, winreg.KEY_READ | view)
        except OSError:
            continue
        i = 0
        while True:
            try:
                name = winreg.EnumKey(root, i)
            except OSError:
                break
            i += 1
            try:
                with winreg.OpenKey(root, name, 0, winreg.KEY_READ | view) as k:
                    content = winreg.QueryValueEx(k, "ContentDir")[0]
                    try:
                        version = winreg.QueryValueEx(k, "ContentVersion")[0]
                    except OSError:
                        version = None
                    out.append((name, content, version))
            except OSError:
                pass
    return out


def _kontakt_databases() -> list[Path]:
    """Kontakt's komplete.db3 files (one per Kontakt version and user), newest version first."""
    if sys.platform == "win32":
        bases = [Path(os.environ["LOCALAPPDATA"])] if os.environ.get("LOCALAPPDATA") else []
    else:
        bases = list((wine_prefix() / "drive_c" / "users").glob("*/AppData/Local"))
    dbs = [db for base in bases for db in base.glob("Native Instruments/Kontakt*/komplete.db3")]
    return sorted(dbs, key=lambda p: p.parent.name, reverse=True)


def _kontakt_db_libraries() -> list[tuple[str, str]]:
    """(alias, Windows path) of the content folders registered in Kontakt's database."""
    import sqlite3

    out: list[tuple[str, str]] = []
    for db in _kontakt_databases():
        try:
            con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=2)
            try:
                rows = con.execute(
                    "SELECT alias, path FROM k_content_path WHERE content_type != 1 AND visible != 0"
                ).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            continue
        out += [(alias or PureWindowsPath(path).name, path) for alias, path in rows if path]
    return out


def _nicnt_info(lib_dir: Path) -> tuple[str | None, str | None]:
    for f in lib_dir.glob("*.nicnt"):
        try:
            head = f.read_bytes()[:16384].decode("utf-8", errors="replace")
        except OSError:
            continue
        name = re.search(r"<Name>(.*?)</Name>", head)
        company = re.search(r"<Company>(.*?)</Company>", head)
        return (name.group(1) if name else None, company.group(1) if company else None)
    return None, None


def find_libraries() -> list[Library]:
    found: dict[Path, Library] = {}

    if sys.platform == "win32":
        for reg_name, content, version in _windows_registry_libraries():
            found.setdefault(Path(content), Library(reg_name, Path(content), content, version=version))
    else:
        prefix = wine_prefix()
        for reg_name, content, version in _wine_registry_libraries(prefix):
            path = _wine_to_unix(content, prefix)
            found.setdefault(path, Library(reg_name, path, content, version=version))

    for alias, content in _kontakt_db_libraries():
        path = Path(content) if sys.platform == "win32" else _wine_to_unix(content, wine_prefix())
        found.setdefault(path, Library(alias, path, content))

    for extra in filter(None, os.environ.get("KONTAKT_LIBRARY_DIRS", "").split(os.pathsep)):
        p = Path(extra).expanduser()
        found.setdefault(p, Library(p.name, p))

    libs = []
    for lib in found.values():
        if not lib.path.is_dir():
            continue
        name, company = _nicnt_info(lib.path)
        lib.name = name or lib.name
        lib.company = company
        libs.append(lib)
    return sorted(libs, key=lambda lib: lib.name.lower())


def find_instruments(libraries: list[Library] | None = None) -> list[Instrument]:
    out: list[Instrument] = []
    for lib in libraries if libraries is not None else find_libraries():
        for root, dirs, files in os.walk(lib.path):
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d.lower() not in _SKIP_DIRS)
            for f in sorted(files):
                if not f.lower().endswith(".nki") or f.startswith("._"):  # "._x": macOS metadata
                    continue
                full = Path(root) / f
                rel = full.relative_to(lib.path)
                cat_parts = [p for p in rel.parent.parts if p.lower() != "instruments"]
                win = str(PureWindowsPath(lib.windows_path, *rel.parts)) if lib.windows_path else None
                out.append(Instrument(
                    id="/".join([lib.name, *cat_parts, full.stem]),
                    name=full.stem,
                    library=lib.name,
                    category="/".join(cat_parts),
                    path=full,
                    windows_path=win,
                ))
    return out


def find_snapshots(inst: Instrument) -> dict[str, Path]:
    """Kontakt snapshots (.nksn, e.g. registrations or presets) shipped with a library instrument:
    <library>/Snapshots/<instrument name>/*.nksn. Returns {snapshot name: path}."""
    for parent in inst.path.parents:
        folder = parent / "Snapshots" / inst.name
        if folder.is_dir():
            return {f.stem: f for f in sorted(folder.glob("*.nksn"))}
        if (parent / "Snapshots").is_dir() or any(parent.glob("*.nicnt")):
            break
    return {}


def resolve_instrument(ref: str, instruments: list[Instrument]) -> Instrument:
    """Find an instrument by id, file path, or (unique) case-insensitive name substring."""
    r = ref.strip()
    low = r.lower()
    for inst in instruments:
        if low in (inst.id.lower(), str(inst.path).lower(), (inst.windows_path or "").lower()):
            return inst
    exact = [i for i in instruments if i.name.lower() == low]
    if len(exact) == 1:
        return exact[0]
    words = re.findall(r"\w+", low)
    pats = [re.compile(rf"\b{re.escape(w)}", re.I) for w in words]
    matches = [i for i in instruments if all(p.search(i.id) for p in pats)]
    if not matches:
        raise ValueError(f"no Kontakt instrument matches '{ref}' (see list_kontakt_instruments)")
    if len(matches) > 1:
        # Prefer the instrument whose name has the fewest words beyond the query.
        def extra(i: Instrument) -> int:
            return len(set(re.findall(r"\w+", i.name.lower())) - set(words))
        best = min(extra(i) for i in matches)
        closest = [i for i in matches if extra(i) == best]
        if len(closest) == 1:
            return closest[0]
        matches = closest
    if len(matches) == 1:
        return matches[0]
    names = ", ".join(i.id for i in matches[:10])
    raise ValueError(f"'{ref}' is ambiguous, matches: {names}")
