"""File-based IPC client for the REAPER Lua bridge (reaper_mcp_bridge.lua)."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any


try:  # a ToolError's message is shown to the model; other exceptions are masked by the MCP SDK
    from mcp.server.mcpserver.exceptions import ToolError as _ErrorBase
except ImportError:  # bridge used without the MCP SDK
    _ErrorBase = Exception


class ReaperError(_ErrorBase):
    """REAPER (or the bridge) reported an error, or did not answer."""


def default_ipc_dir() -> Path:
    env = os.environ.get("REAPER_MCP_DIR")
    if env:
        return Path(env)
    return Path(tempfile.gettempdir()) / "reaper-mcp"


class ReaperBridge:
    def __init__(self, ipc_dir: str | Path | None = None, timeout: float | None = None):
        self.ipc_dir = Path(ipc_dir) if ipc_dir else default_ipc_dir()
        self.timeout = timeout or float(os.environ.get("REAPER_MCP_TIMEOUT", "15"))
        self.ipc_dir.mkdir(parents=True, exist_ok=True)

    def _write_request(self, cmd: str, params: dict[str, Any]) -> tuple[Path, Path]:
        # Timestamp prefix keeps requests FIFO when the bridge sorts file names.
        req_id = f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}"
        req = self.ipc_dir / f"{req_id}.req.json"
        res = self.ipc_dir / f"{req_id}.res.json"
        tmp = self.ipc_dir / f"{req_id}.req.tmp"
        clean = {k: v for k, v in params.items() if v is not None}
        tmp.write_text(json.dumps({"cmd": cmd, "params": clean}), encoding="utf-8")
        os.replace(tmp, req)
        return req, res

    def _read_response(self, res: Path) -> Any:
        data = json.loads(res.read_text(encoding="utf-8"))
        res.unlink(missing_ok=True)
        if not data.get("ok"):
            raise ReaperError(data.get("error") or "unknown error from REAPER")
        return data.get("result")

    def _timeout_error(self, req: Path) -> ReaperError:
        picked_up = not req.exists()
        req.unlink(missing_ok=True)
        if picked_up:
            return ReaperError(
                "REAPER accepted the request but did not answer in time "
                "(a modal dialog may be open in REAPER, or the operation is long-running)."
            )
        running = (self.ipc_dir / "bridge.json").exists()
        hint = (
            "The bridge status file exists but nothing is answering: REAPER may be busy or "
            "the script was stopped abnormally."
            if running
            else "Is REAPER running with the 'reaper_mcp_bridge.lua' script started? "
            "(Actions > Show action list > run the script; `reaper-mcp install-bridge` "
            "can install it to run at REAPER startup.)"
        )
        return ReaperError(f"No response from REAPER via {self.ipc_dir}. {hint}")

    async def call(self, cmd: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        req, res = self._write_request(cmd, params or {})
        deadline = time.monotonic() + (timeout or self.timeout)
        while time.monotonic() < deadline:
            if res.exists():
                return self._read_response(res)
            await asyncio.sleep(0.01)
        raise self._timeout_error(req)

    def call_sync(self, cmd: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        req, res = self._write_request(cmd, params or {})
        deadline = time.monotonic() + (timeout or self.timeout)
        while time.monotonic() < deadline:
            if res.exists():
                return self._read_response(res)
            time.sleep(0.01)
        raise self._timeout_error(req)
