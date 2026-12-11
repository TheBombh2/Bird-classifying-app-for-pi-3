"""Zero-dependency Raspberry Pi health & stage timing metrics."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class StageTimerStats:
    """Tracks per-stage execution times (ms) over a 1-minute window."""

    samples: dict[str, list[float]] = field(default_factory=dict)

    def record(self, stage: str, elapsed_ms: float) -> None:
        self.samples.setdefault(stage, []).append(elapsed_ms)

    def summary(self) -> dict[str, tuple[float, float]]:
        out: dict[str, tuple[float, float]] = {}
        for stage, vals in self.samples.items():
            if vals:
                out[stage] = (sum(vals) / len(vals), max(vals))
        return out

    def reset(self) -> None:
        self.samples.clear()


class SystemMetricsCollector:
    """Reads CPU %, SoC temperature, throttle flags, and free RAM on Linux/Pi."""

    def __init__(self) -> None:
        self._prev_cpu: tuple[int, int] | None = self._read_proc_stat()

    @staticmethod
    def _read_proc_stat() -> tuple[int, int] | None:
        p = Path("/proc/stat")
        if not p.exists():
            return None
        try:
            line = p.read_text().splitlines()[0]
            parts = [int(x) for x in line.split()[1:]]
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
            total = sum(parts)
            return idle, total
        except Exception:
            return None

    def read_cpu_pct(self) -> float | None:
        cur = self._read_proc_stat()
        if cur is None:
            return None
        if self._prev_cpu is None:
            self._prev_cpu = cur
            return 0.0
        idle_delta = cur[0] - self._prev_cpu[0]
        total_delta = cur[1] - self._prev_cpu[1]
        self._prev_cpu = cur
        if total_delta <= 0:
            return 0.0
        return max(0.0, min(100.0, 100.0 * (1.0 - idle_delta / total_delta)))

    @staticmethod
    def read_soc_temp_c() -> float | None:
        p = Path("/sys/class/thermal/thermal_zone0/temp")
        if not p.exists():
            return None
        try:
            return int(p.read_text().strip()) / 1000.0
        except Exception:
            return None

    @staticmethod
    def read_throttled() -> str | None:
        try:
            out = subprocess.check_output(
                ["vcgencmd", "get_throttled"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.5,
            ).strip()
            if "=" in out:
                return out.split("=", 1)[1].strip()
            return out
        except Exception:
            return None

    @staticmethod
    def read_free_mb() -> float | None:
        p = Path("/proc/meminfo")
        if not p.exists():
            return None
        try:
            for line in p.read_text().splitlines():
                if line.startswith("MemAvailable:"):
                    kb = int(line.split()[1])
                    return kb / 1024.0
        except Exception:
            return None
        return None

    def snapshot(self) -> tuple[float | None, float | None, str | None, float | None]:
        return (
            self.read_cpu_pct(),
            self.read_soc_temp_c(),
            self.read_throttled(),
            self.read_free_mb(),
        )
