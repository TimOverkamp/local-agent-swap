"""Free RAM / VRAM measurement without heavy dependencies.

All functions return MiB, or None when the value cannot be measured.
"""

import ctypes
import glob
import logging
import re
import shutil
import subprocess
import sys

from .config import Command, Defaults

log = logging.getLogger(__name__)
MIB = 1024 * 1024
SYSFS_DRM = "/sys/class/drm"

# Registry total (64-bit, unlike WMI AdapterRAM) and perf-counter VRAM usage, both in bytes.
# The CIM class names are not localized, unlike Get-Counter paths.
# Usage is max(DedicatedUsage, TotalCommitted - SharedUsage): WDDM pages the VRAM of an idle
# process out to system RAM (seen with Vulkan llama.cpp / Ollama on AMD ~40 s after the last
# request). DedicatedUsage then drops to ~0 although the allocations still exist and are paged
# back in on the next request. They stay in TotalCommitted, which also holds the allocations
# that live in system memory (SharedUsage).
WINDOWS_VRAM_PS = r"""
$cls = 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}'
$u = (Get-CimInstance Win32_PerfRawData_GPUPerformanceCounters_GPUAdapterMemory `
      -ErrorAction SilentlyContinue | ForEach-Object {
        [math]::Max([double]$_.DedicatedUsage, [double]$_.TotalCommitted - [double]$_.SharedUsage)
      } | Measure-Object -Maximum).Maximum
$t = (Get-ItemProperty "$cls\0*" -ErrorAction SilentlyContinue |
      ForEach-Object { $_.'HardwareInformation.qwMemorySize' } |
      Where-Object { $_ -is [long] } | Measure-Object -Maximum).Maximum
"$t;$u"
"""


def free_ram_mb() -> int | None:
    if sys.platform == "win32":
        u32, u64 = ctypes.c_ulong, ctypes.c_ulonglong

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", u32), ("dwMemoryLoad", u32)] + [
                (n, u64)
                for n in (
                    "ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile",
                    "ullTotalVirtual", "ullAvailVirtual", "ullAvailExtendedVirtual",
                )
            ]

        stat = MEMORYSTATUSEX(dwLength=ctypes.sizeof(MEMORYSTATUSEX))
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return stat.ullAvailPhys // MIB
        return None
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


def _run(cmd: Command, timeout: float = 15) -> str | None:
    try:
        out = subprocess.run(
            cmd, shell=isinstance(cmd, str), capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("probe %r failed: %s", cmd, e)
        return None
    if out.returncode != 0:
        log.warning("probe %r exited with %s: %s", cmd, out.returncode, out.stderr.strip())
        return None
    return out.stdout


def _numbers(text: str | None) -> list[float]:
    return [float(x) for x in re.findall(r"\d+(?:\.\d+)?", text or "")]


def gpu_sysfs() -> tuple[int, int] | None:
    """(total, used) MiB of the largest amdgpu card, from sysfs."""
    cards = []
    for total_path in glob.glob(f"{SYSFS_DRM}/card[0-9]*/device/mem_info_vram_total"):
        try:
            with open(total_path) as t, open(total_path.replace("_total", "_used")) as u:
                cards.append((int(t.read()) // MIB, int(u.read()) // MIB))
        except (OSError, ValueError):
            continue
    return max(cards, default=None)


def gpu_nvidia_smi() -> tuple[int, int] | None:
    if not shutil.which("nvidia-smi"):
        return None
    out = _run(["nvidia-smi", "--query-gpu=memory.total,memory.used",
                "--format=csv,noheader,nounits"])
    cards = []
    for line in (out or "").splitlines():
        nums = _numbers(line)
        if len(nums) == 2:
            cards.append((int(nums[0]), int(nums[1])))
    return max(cards, default=None)


def parse_windows_vram(out: str | None) -> tuple[int | None, int] | None:
    """Parse WINDOWS_VRAM_PS output "<total bytes>;<used bytes>" (total may be empty)."""
    total, _, used = (out or "").strip().partition(";")
    if not used:
        return None
    return (int(float(total)) // MIB if total else None), int(float(used)) // MIB


def gpu_windows() -> tuple[int | None, int] | None:
    return parse_windows_vram(
        _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", WINDOWS_VRAM_PS])
    )


def free_vram_mb(total_vram_mb: int | None = None, probe_cmd: Command | None = None) -> int | None:
    if probe_cmd:
        nums = _numbers(_run(probe_cmd))
        return int(nums[0]) if nums else None
    # shortcut: picks the GPU with the largest VRAM (Windows: largest total, highest usage);
    # multi-dGPU setups that pin a model to a smaller card should use vram_probe_cmd.
    if sys.platform == "win32":
        gpu = gpu_windows()
    else:
        gpu = gpu_sysfs() or gpu_nvidia_smi()
    if gpu is None:
        return None
    total, used = gpu
    total = total_vram_mb or total
    return None if total is None else max(0, total - used)


def measure(defaults: Defaults) -> dict[str, int | None]:
    return {
        "free_ram_mb": free_ram_mb(),
        "free_vram_mb": free_vram_mb(defaults.total_vram_mb, defaults.vram_probe_cmd),
    }
