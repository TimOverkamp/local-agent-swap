import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from conftest import Mem, alive, backend, chat, run_proxy, wait_for


def test_models_listed_without_starting_anything():
    with run_proxy({"a": backend("a"), "b": backend("b", aliases=["bee"])}) as (client, mgr):
        r = client.get("/v1/models")
        assert r.status_code == 200
        assert [m["id"] for m in r.json()["data"]] == ["a", "b"]
        assert client.get("/health").json() == {"status": "ok"}
        status = client.get("/status").json()
        assert status["state"] == "idle" and status["model"] is None
        assert status["free_vram_mb"] == 24000 and status["free_ram_mb"] == 64000


def test_cold_start_and_alias():
    with run_proxy({"a": backend("a", aliases=["alpha"])}) as (client, mgr):
        r = chat(client, "alpha")
        assert r.status_code == 200
        assert r.json() == {"backend": "a", "model": "alpha", "path": "/v1/chat/completions"}
        status = client.get("/status").json()
        assert status["model"] == "a" and status["state"] == "running"
        assert status["in_flight"] == 0


def test_upstream_model_rewrite():
    with run_proxy({"a": backend("a", upstream_model="real-name")}) as (client, _):
        assert chat(client, "a").json()["model"] == "real-name"


def test_sse_streams_unbuffered():
    with run_proxy({"a": backend("a")}) as (client, _):
        chat(client, "a")  # warm up
        start = time.monotonic()
        with client.stream("POST", "/v1/chat/completions", json={
            "model": "a", "stream": True, "chunks": 4, "delay": 0.4,
        }) as r:
            assert r.headers["content-type"].startswith("text/event-stream")
            events = []
            for line in r.iter_lines():
                if line.startswith("data: "):
                    events.append((time.monotonic() - start, line[6:]))
        assert events[-1][1] == "[DONE]"
        assert [json.loads(e)["i"] for _, e in events[:-1]] == [0, 1, 2, 3]
        assert events[0][0] < 0.4  # first event arrived before the stream finished (~1.6s)


def test_unknown_model_and_missing_model():
    with run_proxy({"a": backend("a")}) as (client, _):
        r = chat(client, "nope")
        assert r.status_code == 404 and r.json()["error"]["code"] == "model_not_found"
        r = client.post("/v1/chat/completions", json={"messages": []})
        assert r.status_code == 400 and r.json()["error"]["code"] == "model_required"


def _stream_in_background(client, model, seconds):
    def run():
        with client.stream("POST", "/v1/chat/completions", json={
            "model": model, "stream": True, "chunks": 1, "delay": seconds,
        }) as r:
            r.read()
    t = threading.Thread(target=run)
    t.start()
    return t


def test_409_while_request_in_flight(tmp_path):
    with run_proxy({"a": backend("a"), "b": backend("b")}) as (client, mgr):
        chat(client, "a")
        t = _stream_in_background(client, "a", 1.5)
        assert wait_for(lambda: mgr.in_flight == 1)
        r = chat(client, "b")
        assert r.status_code == 409
        err = r.json()["error"]
        assert err["type"] == "conflict_error" and err["code"] == "model_busy"
        assert "'a'" in err["message"] and "1 request(s) in flight" in err["message"]
        assert mgr.current == "a"
        t.join()
        assert wait_for(lambda: mgr.in_flight == 0)


def test_409_during_busy_cooldown_then_swap_kills_process_tree(tmp_path):
    pid_file = tmp_path / "child.pid"
    models = {
        "a": backend("a", "--child-pid-file", str(pid_file), busy_cooldown=1),
        "b": backend("b"),
    }
    with run_proxy(models) as (client, mgr):
        assert chat(client, "a").status_code == 200
        leader, child = mgr.proc.pid, int(pid_file.read_text())
        r = chat(client, "b")
        assert r.status_code == 409
        assert "busy_cooldown remaining" in r.json()["error"]["message"]
        assert int(r.headers["retry-after"]) >= 1
        time.sleep(1.2)
        r = chat(client, "b")
        assert r.status_code == 200 and r.json()["backend"] == "b"
        assert not alive(leader) and not alive(child)


def test_reject_always_never_swaps():
    with run_proxy({"a": backend("a", swap_policy="reject_always"), "b": backend("b")}) as (
        client, mgr
    ):
        chat(client, "a")
        assert chat(client, "b").status_code == 409
        assert chat(client, "a").status_code == 200


def test_auto_swap_waits_for_in_flight_then_swaps():
    models = {"a": backend("a", swap_policy="auto_swap", busy_cooldown=60), "b": backend("b")}
    with run_proxy(models) as (client, mgr):
        chat(client, "a")
        t = _stream_in_background(client, "a", 1.0)
        assert wait_for(lambda: mgr.in_flight == 1)
        r = chat(client, "b")
        assert r.status_code == 200 and r.json()["backend"] == "b"
        t.join()


def test_503_when_vram_or_ram_too_low():
    mem = Mem(ram=2000, vram=1000)
    models = {"a": backend("a", min_free_vram_mb=8000), "b": backend("b", min_free_ram_mb=4000)}
    with run_proxy(models, measure=mem) as (client, mgr):
        r = chat(client, "a")
        assert r.status_code == 503
        err = r.json()["error"]
        assert err["code"] == "insufficient_resources"
        assert "VRAM free 1000 MB < required 8000 MB" in err["message"]
        assert "RAM free 2000 MB < required 4000 MB" in chat(client, "b").json()["error"]["message"]
        assert mgr.state == "idle" and mgr.proc is None
        mem.vram = 9000
        assert chat(client, "a").status_code == 200


def test_ttl_unloads_idle_model():
    with run_proxy({"a": backend("a", ttl=1)}) as (client, mgr):
        chat(client, "a")
        proc = mgr.proc
        assert client.get("/status").json()["ttl_remaining"] <= 1
        assert wait_for(lambda: mgr.state == "idle", timeout=5)
        assert proc.poll() is not None
        assert chat(client, "a").status_code == 200  # loads again on demand


def test_parallel_cold_starts_start_once(tmp_path):
    log = tmp_path / "starts.log"
    with run_proxy({"a": backend("a", "--start-log", str(log), "--startup-delay", "0.5")}) as (
        client, _
    ):
        with ThreadPoolExecutor(6) as pool:
            codes = list(pool.map(lambda _: chat(client, "a").status_code, range(6)))
        assert codes == [200] * 6
        assert len(log.read_text().splitlines()) == 1


def test_client_disconnect_releases_slot():
    with run_proxy({"a": backend("a")}) as (client, mgr):
        with client.stream("POST", "/v1/chat/completions", json={
            "model": "a", "stream": True, "chunks": 50, "delay": 0.2,
        }) as r:
            next(r.iter_lines())
            assert mgr.in_flight == 1
        assert wait_for(lambda: mgr.in_flight == 0, timeout=5)


def test_startup_crash_is_502():
    with run_proxy({"a": backend("a", "--exit-code", "3")}) as (client, mgr):
        r = chat(client, "a")
        assert r.status_code == 502 and "exited with code 3" in r.json()["error"]["message"]
        assert mgr.state == "idle"
