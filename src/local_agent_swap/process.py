"""Start a model server and stop it together with its whole process tree."""

import logging
import os
import shlex
import signal
import subprocess
import sys

from .config import Command, ModelConfig, expand, expand_cmd

log = logging.getLogger(__name__)
WINDOWS = sys.platform == "win32"


def _argv(cmd: Command) -> Command:
    # Windows: CreateProcess parses the command line itself.
    return cmd if WINDOWS or isinstance(cmd, list) else shlex.split(cmd)


def start(m: ModelConfig, port: int) -> subprocess.Popen:
    port_vars = {"PORT": str(port)}
    cmd = expand_cmd(m.cmd, port_vars)
    log.info("starting: %s", cmd)
    return subprocess.Popen(
        _argv(cmd),
        cwd=m.cwd,
        env={**os.environ, **{k: expand(v, port_vars) for k, v in m.env.items()}},
        # Own process group / session, so the whole tree can be killed at once.
        start_new_session=not WINDOWS,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0,
    )


def _kill_tree(proc: subprocess.Popen, sig: int) -> None:
    if WINDOWS:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        return
    try:
        os.killpg(proc.pid, sig)  # pgid == pid thanks to start_new_session
    except ProcessLookupError:
        pass


def stop(proc: subprocess.Popen, cmd_stop: Command | None, timeout: float, port: int) -> None:
    """Graceful stop (cmd_stop or SIGTERM), then force-kill whatever is left of the tree."""
    if cmd_stop is not None:
        cmd = expand_cmd(cmd_stop, {"PID": str(proc.pid), "PORT": str(port)})
        log.info("stopping with: %s", cmd)
        try:
            subprocess.run(_argv(cmd), timeout=timeout)
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("cmd_stop failed: %s", e)
    elif not WINDOWS:
        _kill_tree(proc, signal.SIGTERM)
    # Windows has no graceful signal for detached console apps: straight to taskkill /T.
    if cmd_stop is not None or not WINDOWS:
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            log.warning("pid %s did not exit within %ss, killing", proc.pid, timeout)
    # Always: children (e.g. server.py -> engine) may outlive the leader and hold VRAM.
    # shortcut: on Windows, children orphaned before taskkill runs are not found; use a Job
    # Object if a backend's leader exits on cmd_stop while its children keep running.
    _kill_tree(proc, getattr(signal, "SIGKILL", signal.SIGTERM))
    proc.wait()
