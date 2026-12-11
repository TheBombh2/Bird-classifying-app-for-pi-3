"""Camera capture and lightweight motion gate."""

from __future__ import annotations

import io
import os
import threading
import time
from pathlib import Path
from typing import Protocol

import numpy as np
from PIL import Image


SHM_LIVE_FRAME = Path("/dev/shm/bird_live.jpg")
SHM_LIVE_HEARTBEAT = Path("/dev/shm/bird_stream_heartbeat")


class _ShmMjpegOutput(io.BufferedIOBase):
    """Receives hardware-encoded MJPEG frames from Picamera2 and publishes to RAM (/dev/shm)."""

    def __init__(self, target: Path = SHM_LIVE_FRAME, heartbeat: Path = SHM_LIVE_HEARTBEAT) -> None:
        self.target = target
        self.tmp = target.with_suffix(".tmp.jpg")
        self.heartbeat = heartbeat
        self._last_write = 0.0
        self._last_hb_check = 0.0
        self._stream_active = False

    def write(self, buf: bytes) -> int:
        now = time.monotonic()
        # Re-check viewer heartbeat every 0.5s
        if now - self._last_hb_check >= 0.5:
            self._last_hb_check = now
            try:
                self._stream_active = (
                    self.heartbeat.is_file() and (time.time() - self.heartbeat.stat().st_mtime) < 5.0
                )
            except OSError:
                self._stream_active = False

        # At ~30fps when a browser is viewing the Live Feed, or ~2fps idle for instant snapshots
        if self._stream_active or (now - self._last_write) >= 0.5:
            try:
                with self.tmp.open("wb") as fh:
                    fh.write(buf)
                os.replace(self.tmp, self.target)
                self._last_write = now
            except OSError:
                pass
        return len(buf)


class CameraSource(Protocol):
    def capture(self) -> np.ndarray: ...
    def close(self) -> None: ...


class PiCameraSource:
    """Raspberry Pi CSI camera via picamera2 with 30fps hardware MJPEG live stream."""

    def __init__(self, width: int = 640, height: int = 480, capture_timeout_s: float = 3.0) -> None:
        from picamera2 import Picamera2
        from picamera2.encoders import MJPEGEncoder
        from picamera2.outputs import FileOutput

        self.width = width
        self.height = height
        self.capture_timeout_s = capture_timeout_s
        self._cam = Picamera2()
        self._recording = False
        # Note: in picamera2/DRM naming, "BGR888" yields [R, G, B] byte order in numpy,
        # matching PIL.Image.fromarray() and Edge Impulse without channel swapping.
        # "lores" YUV420 feeds the VideoCore hardware MJPEG encoder at 30fps simultaneously.
        config = self._cam.create_video_configuration(
            main={"size": (width, height), "format": "BGR888"},
            lores={"size": (width, height), "format": "YUV420"},
            controls={"FrameRate": 30},
        )
        self._cam.configure(config)
        self._mjpeg_out = _ShmMjpegOutput()
        self._cam.start_recording(MJPEGEncoder(), FileOutput(self._mjpeg_out), name="lores")
        self._recording = True

    def capture(self) -> np.ndarray:
        result: list[np.ndarray] = []
        error: list[Exception] = []

        def _grab() -> None:
            try:
                result.append(self._cam.capture_array("main"))
            except Exception as exc:
                error.append(exc)

        t = threading.Thread(target=_grab, daemon=True)
        t.start()
        t.join(timeout=self.capture_timeout_s)
        if t.is_alive():
            raise TimeoutError(
                f"Camera capture timed out after {self.capture_timeout_s:.1f}s "
                "(check CSI ribbon / SUNNY connector / Pi power supply)"
            )
        if error:
            raise error[0]
        frame = result[0] if result else None
        if frame is None or frame.size == 0:
            raise RuntimeError("Camera returned an empty frame")
        return frame

    def close(self) -> None:
        try:
            if self._recording:
                self._cam.stop_recording()
                self._recording = False
            else:
                self._cam.stop()
        finally:
            self._cam.close()


class SimulatedCameraSource:
    """Synthetic camera that produces periodic motion bursts for testing."""

    def __init__(
        self,
        width: int = 320,
        height: int = 240,
        motion_cycle: int = 12,
        motion_burst: int = 5,
    ) -> None:
        self.width = width
        self.height = height
        self.motion_cycle = motion_cycle
        self.motion_burst = motion_burst
        self._idx = 0
        self._rng = np.random.default_rng(42)

    def capture(self) -> np.ndarray:
        frame = np.full((self.height, self.width, 3), 110, dtype=np.uint8)
        phase = self._idx % self.motion_cycle
        if 1 <= phase <= self.motion_burst:
            # Draw a moving bird-like silhouette box across the center
            x0 = 60 + phase * 22
            y0 = 70 + (phase % 2) * 10
            frame[y0 : y0 + 70, x0 : x0 + 90] = [45, 95, 165]
            frame[y0 + 15 : y0 + 45, x0 + 20 : x0 + 60] = [220, 180, 60]
        else:
            # Tiny background noise (below motion threshold)
            noise = self._rng.integers(0, 3, size=(self.height, self.width, 3), dtype=np.uint8)
            frame = frame + noise
        self._idx += 1
        return frame

    def close(self) -> None:
        pass


class MotionGate:
    """Fast downsampled grayscale frame-difference motion detector."""

    def __init__(
        self,
        pixel_diff_threshold: float = 18.0,
        min_changed_ratio: float = 0.015,
        downsample: int = 4,
    ) -> None:
        self.pixel_diff_threshold = pixel_diff_threshold
        self.min_changed_ratio = min_changed_ratio
        self.downsample = max(1, downsample)
        self._prev_gray: np.ndarray | None = None

    def _to_small_gray(self, frame: np.ndarray) -> np.ndarray:
        small = frame[:: self.downsample, :: self.downsample]
        if small.ndim == 3:
            # Fast integer-friendly luma approximation
            return (
                0.299 * small[:, :, 0]
                + 0.587 * small[:, :, 1]
                + 0.114 * small[:, :, 2]
            ).astype(np.float32)
        return small.astype(np.float32)

    def check(self, frame: np.ndarray) -> tuple[bool, float]:
        gray = self._to_small_gray(frame)
        if self._prev_gray is None or self._prev_gray.shape != gray.shape:
            self._prev_gray = gray
            return False, 0.0

        diff = np.abs(gray - self._prev_gray)
        changed_ratio = float(np.mean(diff >= self.pixel_diff_threshold))
        self._prev_gray = gray
        return changed_ratio >= self.min_changed_ratio, changed_ratio


def save_frame_jpeg(frame: np.ndarray, path: str | Path, quality: int = 85) -> str:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(frame).save(str(out), format="JPEG", quality=quality)
    return str(out)
