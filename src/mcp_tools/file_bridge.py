"""File bridge for server-host <-> console-VM deployments.

When the grandMA2 console runs inside a VM (e.g. Parallels on macOS) while
the MCP server runs on the host, files exported by the console land inside
the VM and are NOT directly reachable from the server process. This module
transparently pulls/pushes those files with ``prlctl exec`` through the
Parallels ``\\Mac`` share.

Configuration (environment variables):
    GMA2_VM_NAME          Parallels VM name, e.g. "Windows 11".
                          Unset/empty -> bridge disabled: server and console
                          share one filesystem and direct paths apply.
    GMA2_BRIDGE_DIR       Host-side staging directory (default:
                          ~/Downloads/gma2_mcp). Must live under a folder the
                          VM sees as \\\\Mac\\Downloads (default pairing).
    GMA2_BRIDGE_VM_SHARE  VM-side path of the host share (default:
                          \\\\Mac\\Downloads).

Public helpers (async, used by the import/export tools):
    read_console_file(vm_path)   -> file text (utf-8-sig), local or bridged
    write_console_file(vm_path, content)
    remove_console_file(vm_path) -> best effort

The "vm_path" is always the path on the CONSOLE's filesystem (i.e. inside
_GMA2_DATA_ROOT). When that path exists locally it is used directly
(no bridge needed); otherwise the bridge transfers it.
"""

from __future__ import annotations

import asyncio
import contextlib
import ntpath
import os
import shutil

# Host folder shared with the VM as \\Mac\Downloads (Parallels default).
_HOST_DOWNLOADS = os.path.expanduser("~/Downloads")
_DEFAULT_STAGING = os.path.join(_HOST_DOWNLOADS, "gma2_mcp")
_DEFAULT_VM_SHARE = r"\\Mac\Downloads"

_PRLCTL_TIMEOUT = 120.0
# MA2 writes export files a few seconds after the telnet prompt returns; a
# single immediate pull can race that write. Retry the pull a few times.
_PULL_RETRIES = 4
_PULL_RETRY_DELAY = 1.5  # seconds between attempts (~4.5 s worst-case wait)


def bridge_enabled() -> bool:
    """True when a VM name is configured and prlctl is available."""
    if not os.environ.get("GMA2_VM_NAME", "").strip():
        return False
    return shutil.which("prlctl") is not None


def _staging_dir() -> str:
    return os.environ.get("GMA2_BRIDGE_DIR", _DEFAULT_STAGING).strip() or _DEFAULT_STAGING


def _vm_share() -> str:
    return os.environ.get("GMA2_BRIDGE_VM_SHARE", _DEFAULT_VM_SHARE).strip() or _DEFAULT_VM_SHARE


def _vm_path(path: str) -> str:
    """Normalize a console-side path for cmd.exe (backslashes only).

    os.path.join on a POSIX host produces mixed separators
    (C:\\...\\folder/file.xml) which cmd.exe cannot resolve.
    """
    return path.replace("/", "\\")


def _win_basename(path: str) -> str:
    """Basename of a Windows path regardless of the host OS.

    POSIX os.path.basename does not treat backslash as a separator, so on
    macOS it would return the WHOLE Windows path as the "filename".
    """
    return ntpath.basename(path.replace("/", "\\"))


def _vm_share_path_for(host_path: str) -> str | None:
    """Map a host path under the shared ~/Downloads to its \\\\Mac\\\\ equivalent.

    The share root is ~/Downloads (seen by the VM as \\\\Mac\\Downloads), so
    the relative part must be computed against the SHARE ROOT, not against
    the staging dir — otherwise files land at the share root instead of in
    the staging subfolder.
    """
    if not host_path.startswith(_HOST_DOWNLOADS + os.sep):
        return None
    rel = os.path.relpath(host_path, _HOST_DOWNLOADS)
    return _vm_share().rstrip("\\") + "\\" + rel.replace("/", "\\")


async def _prlctl(cmd: str, timeout: float = _PRLCTL_TIMEOUT) -> str:
    """Run ``prlctl exec <vm> cmd /c <cmd>`` and return stdout."""
    vm = os.environ.get("GMA2_VM_NAME", "").strip()
    if not shutil.which("prlctl"):
        raise RuntimeError("prlctl not found on PATH — cannot bridge files from the VM")
    proc = await asyncio.create_subprocess_exec(
        "prlctl", "exec", vm, "cmd", "/c", cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        raise RuntimeError(
            f"prlctl timed out after {timeout}s: {cmd[:120]}"
        ) from None
    if proc.returncode != 0:
        raise RuntimeError(
            f"prlctl failed (rc={proc.returncode}): "
            f"{(err or out).decode(errors='replace')[:300]}"
        )
    return out.decode(errors="replace")


async def pull_file(vm_path: str, filename: str | None = None) -> str:
    """Copy vm_path from the VM into the local staging dir. Returns local path."""
    staging = _staging_dir()
    name = filename or _win_basename(vm_path)
    os.makedirs(staging, exist_ok=True)
    vm_dst = _vm_share_path_for(os.path.join(staging, name))
    if vm_dst is None:
        raise RuntimeError(
            f"Staging dir ({staging}) must live under {_HOST_DOWNLOADS} "
            "for the VM share to reach it"
        )
    await _prlctl(f'copy /y "{_vm_path(vm_path)}" "{vm_dst}"')
    return os.path.join(staging, name)


async def push_file(local_path: str, vm_path: str) -> None:
    """Copy a staged local file into the VM at vm_path."""
    vm_src = _vm_share_path_for(local_path)
    if vm_src is None:
        raise RuntimeError(
            f"{local_path} is not under the shared folder — cannot push to the VM"
        )
    await _prlctl(f'copy /y "{vm_src}" "{_vm_path(vm_path)}"')


async def read_console_file(vm_path: str) -> str:
    """Read a console-side file as text (utf-8-sig). Local first, then bridge."""
    if os.path.exists(vm_path):
        with open(vm_path, encoding="utf-8-sig") as fh:
            return fh.read()
    if not bridge_enabled():
        raise FileNotFoundError(vm_path)
    # MA2 writes the export file a few seconds AFTER the telnet prompt returns,
    # so a single immediate pull can race the write. Retry a few times.
    last_err: Exception | None = None
    for _ in range(_PULL_RETRIES):
        try:
            local = await pull_file(vm_path)
            break
        except (FileNotFoundError, RuntimeError) as exc:
            last_err = exc
            await asyncio.sleep(_PULL_RETRY_DELAY)
    else:
        raise last_err  # type: ignore[misc]
    try:
        with open(local, encoding="utf-8-sig") as fh:
            return fh.read()
    finally:
        with contextlib.suppress(OSError):
            os.remove(local)


async def write_console_file(vm_path: str, content: str) -> None:
    """Write text to a console-side file. Direct when local, staged+pushed otherwise."""
    parent = os.path.dirname(vm_path)
    if parent and os.path.isdir(parent):
        with open(vm_path, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
        return
    if not bridge_enabled():
        raise FileNotFoundError(vm_path)
    staging = _staging_dir()
    os.makedirs(staging, exist_ok=True)
    local = os.path.join(staging, _win_basename(vm_path))
    with open(local, "w", encoding="utf-8", newline="") as fh:
        fh.write(content)
    try:
        await push_file(local, vm_path)
    finally:
        with contextlib.suppress(OSError):
            os.remove(local)


async def remove_console_file(vm_path: str) -> None:
    """Best-effort removal on the console filesystem (local or VM)."""
    if os.path.exists(vm_path):
        with contextlib.suppress(OSError):
            os.remove(vm_path)
        return
    if bridge_enabled():
        with contextlib.suppress(Exception):
            await _prlctl(f'del /q "{_vm_path(vm_path)}"')
