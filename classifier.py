"""Classifier interface compatible with Edge Impulse (.eim) and simulated mode."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np
from PIL import Image, ImageOps


@dataclass(frozen=True)
class ClassificationResult:
    scores: dict[str, float]
    top_label: str
    top_score: float

    @property
    def bird_score(self) -> float:
        if "bird" in self.scores:
            return float(self.scores["bird"])
        # If multi-species model later, take highest non-"no_bird" score
        bird_scores = [
            float(v) for k, v in self.scores.items() if k.lower() != "no_bird"
        ]
        return max(bird_scores) if bird_scores else 0.0


class Classifier(Protocol):
    model_name: str
    def classify(self, frame: np.ndarray) -> ClassificationResult: ...
    def close(self) -> None: ...


class SimulatedClassifier:
    """Drop-in Edge Impulse-compatible simulated classifier for Lab 1 & testing.

    Returns high 'bird' scores during bursts so full visits can be exercised
    deterministically without needing a live bird in front of the camera.
    """

    def __init__(
        self,
        model_name: str = "simulated-ei-bird-v1",
        bird_frames_per_visit: int = 3,
        gap_frames: int = 2,
    ) -> None:
        self.model_name = model_name
        self.bird_frames_per_visit = bird_frames_per_visit
        self.gap_frames = gap_frames
        self._calls = 0

    def classify(self, frame: np.ndarray) -> ClassificationResult:
        cycle = self.bird_frames_per_visit + self.gap_frames
        pos = self._calls % cycle
        self._calls += 1

        if pos < self.bird_frames_per_visit:
            # Peak score in the middle of the visit
            bird_prob = round(min(0.97, 0.78 + 0.07 * pos), 4)
        else:
            bird_prob = 0.08

        no_bird_prob = round(1.0 - bird_prob, 4)
        scores = {"bird": bird_prob, "no_bird": no_bird_prob}
        top_label = "bird" if bird_prob >= no_bird_prob else "no_bird"
        return ClassificationResult(
            scores=scores,
            top_label=top_label,
            top_score=scores[top_label],
        )

    def close(self) -> None:
        pass


class EdgeImpulseClassifier:
    """Zero-dependency native runner for an Edge Impulse Linux (.eim) executable.

    Communicates directly with the .eim binary over its Unix domain socket JSON-RPC
    protocol (no pip install of edge_impulse_linux or OpenCV required).
    """

    def __init__(self, model_path: str, timeout_s: float = 5.0) -> None:
        self.model_path = str(Path(model_path).resolve())
        self.model_name = Path(self.model_path).name
        self.timeout_s = timeout_s
        self._tmpdir: str | None = None
        self._proc: subprocess.Popen | None = None
        self._sock: socket.socket | None = None
        self._rx_buf = bytearray()
        self._req_id = 0

        self.input_width = 96
        self.input_height = 96
        self.channel_count = 3
        self.resize_mode = "fit-shortest"
        self.labels: list[str] = []

        self._start()

    def _start(self) -> None:
        if not os.path.isfile(self.model_path):
            raise FileNotFoundError(f"Edge Impulse model not found: {self.model_path}")
        if not os.access(self.model_path, os.X_OK):
            os.chmod(self.model_path, 0o755)

        self._tmpdir = tempfile.mkdtemp(prefix="ei-runner-")
        sock_path = os.path.join(self._tmpdir, "runner.sock")
        self._proc = subprocess.Popen(
            [self.model_path, sock_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

        deadline = time.monotonic() + self.timeout_s
        while time.monotonic() < deadline:
            if os.path.exists(sock_path):
                break
            if self._proc.poll() is not None:
                err = self._proc.stderr.read().decode(errors="replace") if self._proc.stderr else ""
                raise RuntimeError(f".eim exited immediately (code {self._proc.returncode}): {err}")
            time.sleep(0.05)

        if not os.path.exists(sock_path):
            self.close()
            raise TimeoutError(f"Timed out waiting for .eim socket: {sock_path}")

        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.settimeout(self.timeout_s)
        self._sock.connect(sock_path)

        hello = self._rpc({"hello": 1})
        if not hello.get("success"):
            self.close()
            raise RuntimeError(f".eim hello failed: {hello}")

        params = hello.get("model_parameters", {})
        self.input_width = int(params.get("image_input_width", 96))
        self.input_height = int(params.get("image_input_height", 96))
        self.channel_count = int(params.get("image_channel_count", 3))
        self.resize_mode = str(params.get("image_resize_mode", "fit-shortest"))
        self.labels = [str(x) for x in params.get("labels", [])]

    def _rpc(self, payload: dict) -> dict:
        assert self._sock is not None
        self._req_id += 1
        msg = dict(payload)
        msg["id"] = self._req_id
        self._sock.sendall((json.dumps(msg) + "\n").encode("utf-8"))

        # .eim responses are null-terminated ("\n\x00") JSON lines
        while True:
            nul_idx = self._rx_buf.find(b"\x00")
            if nul_idx != -1:
                raw = bytes(self._rx_buf[:nul_idx])
                del self._rx_buf[: nul_idx + 1]
                text = raw.strip().decode("utf-8")
                if text:
                    return json.loads(text)
                continue

            chunk = self._sock.recv(8192)
            if not chunk:
                raise ConnectionError("Edge Impulse .eim runner closed the socket unexpectedly")
            self._rx_buf.extend(chunk)

    def _prepare_features(self, frame: np.ndarray) -> list[int]:
        mode = "RGB" if self.channel_count == 3 else "L"
        img = Image.fromarray(frame).convert(mode)
        size = (self.input_width, self.input_height)
        if img.size != size:
            if self.resize_mode == "fit-shortest":
                img = ImageOps.fit(img, size, method=Image.BILINEAR)
            else:
                img = img.resize(size, Image.BILINEAR)

        arr = np.asarray(img, dtype=np.uint32)
        if self.channel_count == 3:
            return ((arr[:, :, 0] << 16) | (arr[:, :, 1] << 8) | arr[:, :, 2]).ravel().tolist()
        return ((arr << 16) | (arr << 8) | arr).ravel().tolist()

    def classify(self, frame: np.ndarray) -> ClassificationResult:
        features = self._prepare_features(frame)
        res = self._rpc({"classify": features})
        if not res.get("success"):
            raise RuntimeError(f"Edge Impulse classify error: {res.get('error', res)}")

        classification = res.get("result", {}).get("classification", {})
        if not classification:
            raise RuntimeError(f"Edge Impulse returned no classification scores: {res}")

        scores = {str(k): float(v) for k, v in classification.items()}
        top_label = max(scores, key=scores.get)
        return ClassificationResult(
            scores=scores,
            top_label=top_label,
            top_score=scores[top_label],
        )

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        if self._tmpdir is not None:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = None
