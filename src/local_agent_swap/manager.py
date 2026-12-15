"""Single-slot model lifecycle: on-demand start, agent-safe swap guard, preflight and TTL."""

import asyncio
import logging
import socket
import subprocess
import time
from collections.abc import Callable

import httpx

from . import process, resources
from .config import Config, expand

log = logging.getLogger(__name__)
SWAP_SETTLE_S = 5.0  # drivers free VRAM asynchronously after a kill: re-measure this long
TTL_INTERVAL_S = 0.5

Measure = Callable[[], dict[str, int | None]]


class ProxyError(Exception):
    """An OpenAI-style error response."""

    def __init__(self, status: int, message: str, type: str, code: str, headers=None):
        super().__init__(message)
        self.status, self.message, self.type, self.code = status, message, type, code
        self.headers = headers

    def body(self) -> dict:
        return {"error": {"message": self.message, "type": self.type, "code": self.code}}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Manager:
    def __init__(self, config: Config, measure: Measure | None = None):
        self.cfg = config
        self.measure = measure or (lambda: resources.measure(config.defaults))
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10))
        self.current: str | None = None
        self.state = "idle"  # idle | starting | running | stopping
        self.proc: subprocess.Popen | None = None
        self.port = 0
        self.upstream: str | None = None
        self.in_flight = 0
        self.last_activity = 0.0
        self._lock = asyncio.Lock()
        self._drained = asyncio.Event()
        self._drained.set()

    # --- request accounting -------------------------------------------------

    async def acquire(self, name: str) -> tuple[str, str]:
        """Make `name` the running model and count a request in flight.

        Returns (model_id, upstream base URL). Every successful call needs one release().
        """
        model_id = self.cfg.resolve(name)
        if model_id is None:
            raise ProxyError(404, f"model '{name}' is not configured", "invalid_request_error",
                             "model_not_found")
        if self._ready(model_id):  # fast path, no await between check and count
            return self._enter()
        self._check_conflict(model_id)
        async with self._lock:
            if self._ready(model_id):  # someone else cold-started it while we waited
                return self._enter()
            self._check_conflict(model_id)
            stopped = self.proc is not None
            if stopped:
                await self._drained.wait()  # auto_swap: let running requests finish
                await self._stop()
            await self._preflight(model_id, settle=stopped)
            await self._start(model_id)
            return self._enter()

    def release(self) -> None:
        self.in_flight -= 1
        self.last_activity = time.monotonic()
        if self.in_flight == 0:
            self._drained.set()

    def _enter(self) -> tuple[str, str]:
        self.in_flight += 1
        self._drained.clear()
        return self.current, self.upstream

    def _alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _ready(self, model_id: str) -> bool:
        return self.current == model_id and self.state == "running" and self._alive()

    def _remaining(self, window: float) -> float:
        if self.in_flight:
            return window
        return max(0.0, window - (time.monotonic() - self.last_activity))

    def cooldown_remaining(self) -> float:
        return 0.0 if self.current is None else self._remaining(
            self.cfg.models[self.current].busy_cooldown)

    def ttl_remaining(self) -> float | None:
        ttl = self.current and self.cfg.models[self.current].ttl
        return self._remaining(ttl) if ttl else None

    def _check_conflict(self, wanted: str) -> None:
        """409 instead of yanking a model that an agent is still using."""
        cur = self.current
        if cur is None or cur == wanted or self.state == "stopping":
            return
        policy = self.cfg.models[cur].swap_policy
        remaining = self.cooldown_remaining()
        busy = self.in_flight > 0 or remaining > 0 or self.state == "starting"
        if policy == "reject_always" or (policy == "reject_when_busy" and busy):
            raise ProxyError(
                409,
                f"model '{cur}' is loaded and busy ({self.in_flight} request(s) in flight, "
                f"{remaining:.0f}s busy_cooldown remaining, swap_policy={policy}); "
                f"not swapping to '{wanted}'",
                "conflict_error",
                "model_busy",
                headers={"Retry-After": str(max(1, round(remaining)))},
            )

    # --- lifecycle ----------------------------------------------------------

    async def _preflight(self, model_id: str, settle: bool) -> None:
        m = self.cfg.models[model_id]
        need = {"free_ram_mb": m.min_free_ram_mb, "free_vram_mb": m.min_free_vram_mb}
        if not any(need.values()):
            return
        deadline = time.monotonic() + (SWAP_SETTLE_S if settle else 0)
        while True:
            free = await asyncio.to_thread(self.measure)
            short = []
            for key, required in need.items():
                if not required:
                    continue
                if free.get(key) is None:
                    log.warning("%s unknown, cannot enforce min %s MB", key, required)
                elif free[key] < required:
                    label = "RAM" if key == "free_ram_mb" else "VRAM"
                    short.append(f"{label} free {free[key]} MB < required {required} MB")
            if not short:
                return
            if time.monotonic() >= deadline:
                raise ProxyError(503, f"not enough memory to start '{model_id}': "
                                 + "; ".join(short), "service_unavailable_error",
                                 "insufficient_resources")
            await asyncio.sleep(0.5)

    async def _start(self, model_id: str) -> None:
        m = self.cfg.models[model_id]
        self.current, self.state, self.port = model_id, "starting", _free_port()
        self.upstream = expand(m.proxy, {"PORT": str(self.port)}).rstrip("/")
        try:
            self.proc = await asyncio.to_thread(process.start, m, self.port)
            await self._wait_healthy(model_id)
        except BaseException as e:
            await self._stop()
            if isinstance(e, Exception) and not isinstance(e, ProxyError):
                raise ProxyError(502, f"failed to start '{model_id}': {e}", "server_error",
                                 "model_start_failed") from e
            raise
        self.state, self.last_activity = "running", time.monotonic()
        log.info("model '%s' ready at %s", model_id, self.upstream)

    async def _wait_healthy(self, model_id: str) -> None:
        m = self.cfg.models[model_id]
        if m.check_endpoint == "none":
            return
        url = self.upstream + "/" + m.check_endpoint.lstrip("/")
        deadline = time.monotonic() + m.check_timeout
        while True:
            if (rc := self.proc.poll()) is not None:
                raise ProxyError(502, f"'{model_id}' exited with code {rc} during startup",
                                 "server_error", "model_start_failed")
            try:
                if (await self.client.get(url, timeout=5)).status_code == 200:
                    return
            except httpx.TransportError:
                pass
            if time.monotonic() >= deadline:
                raise ProxyError(504, f"'{model_id}' not healthy after {m.check_timeout}s",
                                 "server_error", "model_start_timeout")
            await asyncio.sleep(0.25)

    async def _stop(self) -> None:
        if self.proc is not None:
            log.info("stopping model '%s'", self.current)
            self.state = "stopping"
            m = self.cfg.models[self.current]
            await asyncio.to_thread(process.stop, self.proc, m.cmd_stop,
                                    self.cfg.server.shutdown_timeout, self.port)
        self.current, self.state, self.proc, self.upstream = None, "idle", None, None

    async def ttl_loop(self) -> None:
        """Unload idle models after their ttl, and clean up crashed ones."""

        def due() -> bool:
            if self.state != "running":
                return False
            if not self._alive():
                return True
            return self.in_flight == 0 and self.ttl_remaining() == 0

        while True:
            await asyncio.sleep(TTL_INTERVAL_S)
            if due():
                async with self._lock:
                    if due():
                        await self._stop()

    async def status(self) -> dict:
        free = await asyncio.to_thread(self.measure)
        return {
            "model": self.current,
            "state": self.state,
            "in_flight": self.in_flight,
            "busy_cooldown_remaining": round(self.cooldown_remaining(), 1),
            "ttl_remaining": None if (t := self.ttl_remaining()) is None else round(t, 1),
            **free,
        }

    async def aclose(self) -> None:
        async with self._lock:
            await self._stop()
        await self.client.aclose()
