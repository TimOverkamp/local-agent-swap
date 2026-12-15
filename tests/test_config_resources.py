import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from local_agent_swap import resources
from local_agent_swap.config import Config, load_config

EXAMPLES = sorted(Path(__file__).parent.parent.joinpath("examples").glob("*.yaml"))


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_examples_are_valid(path):
    assert load_config(path).models


def test_env_var_selects_config(tmp_path, monkeypatch):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("models: {m: {cmd: x}}")
    monkeypatch.setenv("LOCAL_AGENT_SWAP_CONFIG", str(cfg))
    assert list(load_config().models) == ["m"]


def test_defaults_inheritance_and_macros():
    cfg = Config.model_validate({
        "server": {"health_check_timeout": 42},
        "defaults": {"ttl": 300, "busy_cooldown": 90, "min_free_vram_mb": 1000},
        "macros": {"BIN": "/opt/llama", "M": "/models"},
        "models": {
            "a": {"cmd": "${BIN}/server --port ${PORT} -m ${M}/${MODEL_ID}.gguf",
                  "cmd_stop": ["kill", "${PID}"], "ttl": 0, "aliases": ["x"],
                  "env": {"HOME_DIR": "${M}"}},
        },
    })
    m = cfg.models["a"]
    assert m.cmd == "/opt/llama/server --port ${PORT} -m /models/a.gguf"
    assert m.cmd_stop == ["kill", "${PID}"]
    assert m.env == {"HOME_DIR": "/models"}
    assert (m.ttl, m.busy_cooldown, m.min_free_vram_mb, m.swap_policy) == (
        0, 90, 1000, "reject_when_busy")
    assert m.check_timeout == 42
    assert cfg.resolve("x") == "a" and cfg.resolve("a") == "a" and cfg.resolve("y") is None


@pytest.mark.parametrize("bad", [
    {"models": {"a": {"cmd": "run ${NOPE}"}}},
    {"models": {"a": {"cmd": "run ${PID}"}}},
    {"models": {"a": {"cmd": "x", "aliases": ["b"]}, "b": {"cmd": "y"}}},
    {"macros": {"PORT": "1"}, "models": {"a": {"cmd": "x"}}},
    {"models": {"a": {"cmd": "x", "swap_policy": "yolo"}}},
    {"models": {"a": {"cmd": "x", "typo_field": 1}}},
    {"models": {}},
])
def test_invalid_configs(bad):
    with pytest.raises(ValidationError):
        Config.model_validate(bad)


def test_free_ram_is_measured_on_this_platform():
    if sys.platform in ("linux", "win32"):
        assert resources.free_ram_mb() > 0


def test_sysfs_amdgpu_vram(tmp_path, monkeypatch):
    gib = 1024**3
    for card, total, used in [("card0", 1, 0), ("card1", 24, 4)]:  # iGPU + dGPU
        dev = tmp_path / card / "device"
        dev.mkdir(parents=True)
        (dev / "mem_info_vram_total").write_text(str(total * gib))
        (dev / "mem_info_vram_used").write_text(str(used * gib))
    monkeypatch.setattr(resources, "SYSFS_DRM", str(tmp_path))
    monkeypatch.setattr(resources.sys, "platform", "linux")
    assert resources.gpu_sysfs() == (24 * 1024, 4 * 1024)
    assert resources.free_vram_mb() == 20 * 1024
    assert resources.free_vram_mb(total_vram_mb=16 * 1024) == 12 * 1024


def test_windows_vram_parsing():
    assert resources.parse_windows_vram("25753026560;4294967296\n") == (24560, 4096)
    assert resources.parse_windows_vram("2.575302656E+10;0") == (24560, 0)
    assert resources.parse_windows_vram(";4294967296\n") == (None, 4096)  # no registry total
    assert resources.parse_windows_vram("25753026560;\n") is None  # no usage counter
    assert resources.parse_windows_vram("") is None


@pytest.mark.skipif(sys.platform != "win32", reason="runs the real PowerShell probe")
def test_windows_vram_probe_runs():
    # The script itself must run cleanly; CI runners may have no GPU counters to report.
    out = resources._run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                          resources.WINDOWS_VRAM_PS])
    assert out is not None
    gpu = resources.parse_windows_vram(out)
    if gpu is not None:
        total, used = gpu
        assert used >= 0 and (total is None or total > 0)


def test_windows_vram_uses_total_override(monkeypatch):
    monkeypatch.setattr(resources.sys, "platform", "win32")
    monkeypatch.setattr(resources, "gpu_windows", lambda: (None, 4096))
    assert resources.free_vram_mb() is None
    assert resources.free_vram_mb(total_vram_mb=24576) == 20480


def test_vram_probe_cmd():
    assert resources.free_vram_mb(probe_cmd=[sys.executable, "-c", "print('free: 4096')"]) == 4096
    assert resources.free_vram_mb(probe_cmd=[sys.executable, "-c", "raise SystemExit(1)"]) is None
