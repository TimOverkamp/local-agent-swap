import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn

from local_agent_swap import manager
from local_agent_swap.config import Config
from local_agent_swap.proxy import create_app

FAKE = str(Path(__file__).with_name("fake_backend.py"))


def backend(name: str, *extra: str, **settings) -> dict:
    """Model config running tests/fake_backend.py."""
    return {"cmd": [sys.executable, FAKE, "--port", "${PORT}", "--name", name, *extra],
            **settings}


class Mem:
    """Injectable resource probe."""

    def __init__(self, ram=64000, vram=24000):
        self.ram, self.vram = ram, vram

    def __call__(self):
        return {"free_ram_mb": self.ram, "free_vram_mb": self.vram}


def wait_for(cond, timeout=10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


def alive(pid: int) -> bool:
    if sys.platform == "win32":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                             capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"  # zombies are dead
    except FileNotFoundError:
        return False


@pytest.fixture(autouse=True)
def fast_settle(monkeypatch):
    monkeypatch.setattr(manager, "SWAP_SETTLE_S", 0.5)
    monkeypatch.setattr(manager, "TTL_INTERVAL_S", 0.1)


@contextmanager
def run_proxy(models: dict, measure=None, **defaults):
    config = Config.model_validate({
        "server": {"health_check_timeout": 20, "shutdown_timeout": 5},
        "defaults": {"busy_cooldown": 0, **defaults},
        "models": models,
    })
    app = create_app(config, measure or Mem())
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    assert wait_for(lambda: server.started)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
            yield client, app.state.manager
    finally:
        server.should_exit = True
        thread.join(30)


def chat(client: httpx.Client, model: str, **body) -> httpx.Response:
    return client.post("/v1/chat/completions", json={"model": model, "messages": [], **body})
