#!/usr/bin/env python3
"""Bird monitoring station implemented as an explicit 8-state machine.

States (matching Lab 1 state table):
  IDLE     -> frame interval elapsed   -> ACQUIRE
  IDLE     -> climate interval elapsed -> CLIMATE
  CLIMATE  -> values stored            -> IDLE
  ACQUIRE  -> image ok                 -> GATE
  GATE     -> motion or visit active   -> CLASSIFY
  GATE     -> no motion                -> IDLE
  CLASSIFY -> score                    -> DECIDE
  DECIDE   -> visit ended              -> STORE
  DECIDE   -> visit ongoing / no bird  -> IDLE
  STORE    -> row written              -> IDLE
  any      -> error                    -> ERROR
  ERROR    -> retry time elapsed       -> IDLE
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable

import numpy as np

from bmp280 import BMP280Sensor, ClimateReading, ClimateSensor, SimulatedBMP280
from camera import (
    CameraSource,
    MotionGate,
    PiCameraSource,
    SimulatedCameraSource,
    save_frame_jpeg,
)
from classifier import (
    ClassificationResult,
    Classifier,
    EdgeImpulseClassifier,
    SimulatedClassifier,
)
from database import StationDB, utc_now_iso
from metrics import StageTimerStats, SystemMetricsCollector


log = logging.getLogger("bird_station")


class State(str, Enum):
    IDLE = "IDLE"
    ACQUIRE = "ACQUIRE"
    CLIMATE = "CLIMATE"
    GATE = "GATE"
    CLASSIFY = "CLASSIFY"
    DECIDE = "DECIDE"
    STORE = "STORE"
    ERROR = "ERROR"


@dataclass
class StationConfig:
    mode: str = "simulated"  # "simulated" or "real"
    model_file: str | None = None
    db_path: str = "data/station.db"
    images_dir: str = "data/visits"
    live_frame_path: str | None = "data/latest.jpg"
    live_status_path: str | None = "data/live_status.json"
    settings_path: str | None = "data/settings.json"
    record_visits: bool = True
    frame_interval_s: float = 0.5
    climate_interval_s: float = 30.0
    numbers_interval_s: float = 60.0
    retry_delay_s: float = 2.0
    bird_threshold: float = 0.60
    visit_end_misses: int = 2
    motion_pixel_diff: float = 18.0
    motion_min_ratio: float = 0.015
    max_store_retries: int = 2
    max_photos_per_visit: int = 12

    def to_dict(self) -> dict:
        return {
            "frame_interval_s": self.frame_interval_s,
            "climate_interval_s": self.climate_interval_s,
            "numbers_interval_s": self.numbers_interval_s,
            "retry_delay_s": self.retry_delay_s,
            "bird_threshold": self.bird_threshold,
            "visit_end_misses": self.visit_end_misses,
            "motion_pixel_diff": self.motion_pixel_diff,
            "motion_min_ratio": self.motion_min_ratio,
            "sensor": "1x BMP280 (temperature only; rh=NULL)",
        }


@dataclass
class VisitPhotoSample:
    timestamp_iso: str
    score: float
    species: str
    frame: np.ndarray


@dataclass
class ActiveVisit:
    start_iso: str
    last_seen_iso: str
    frames: int
    best_score: float
    species: str
    best_frame: np.ndarray | None
    photos: list[VisitPhotoSample] = field(default_factory=list)
    consecutive_misses: int = 0
    store_attempts: int = 0


class BirdStation:
    """Non-blocking state machine orchestrating camera, motion gate, ML, BMP280, and DB."""

    def __init__(
        self,
        config: StationConfig,
        db: StationDB,
        sensor: ClimateSensor,
        camera: CameraSource,
        classifier: Classifier,
        motion_gate: MotionGate | None = None,
        metrics: SystemMetricsCollector | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.db = db
        self.sensor = sensor
        self.camera = camera
        self.classifier = classifier
        self.motion_gate = motion_gate or MotionGate(
            pixel_diff_threshold=config.motion_pixel_diff,
            min_changed_ratio=config.motion_min_ratio,
        )
        self.metrics = metrics or SystemMetricsCollector()
        self.clock = clock

        self.run_id = self.db.start_run(
            mode=config.mode,
            model_file=config.model_file or getattr(classifier, "model_name", None),
            settings=config.to_dict(),
        )

        self.state: State = State.IDLE
        now = self.clock()
        # Trigger first climate read immediately on startup
        self.next_climate_at: float = now
        self.next_frame_at: float = now
        self.next_numbers_at: float = now + config.numbers_interval_s
        self.retry_at: float = 0.0

        # Transient per-step state
        self.current_frame: np.ndarray | None = None
        self.current_result: ClassificationResult | None = None
        self.last_climate: ClimateReading | None = None
        self.active_visit: ActiveVisit | None = None
        self.pending_store_visit: ActiveVisit | None = None
        self.last_motion: bool = False
        self.last_motion_ratio: float = 0.0
        self.last_bird_score: float | None = None
        self.last_label: str | None = None
        self.last_frame_iso: str | None = None
        self._settings_mtime: float = -1.0

        # Per-minute counters for the `numbers` table
        self.stage_stats = StageTimerStats()
        self.minute_frames = 0
        self.minute_motion = 0
        self.minute_classified = 0
        self.minute_visits = 0
        self.minute_errors = 0

        self._sync_runtime_settings()

    def _sync_runtime_settings(self) -> None:
        """Hot-reload dashboard settings (e.g. save_visit_photos toggle) without restarting."""
        if not self.config.settings_path:
            return
        p = Path(self.config.settings_path)
        if not p.is_file():
            return
        try:
            mtime = p.stat().st_mtime
            if mtime == self._settings_mtime:
                return
            data = json.loads(p.read_text(encoding="utf-8"))
            if "record_visits" in data:
                self.config.record_visits = bool(data["record_visits"])
            elif "save_visit_photos" in data:
                self.config.record_visits = bool(data["save_visit_photos"])
            if not self.config.record_visits:
                # Immediately discard any in-flight visit when recording is toggled OFF
                self.active_visit = None
                self.pending_store_visit = None
            if "max_photos_per_visit" in data:
                self.config.max_photos_per_visit = max(1, min(30, int(data["max_photos_per_visit"])))
            if "bird_threshold" in data:
                self.config.bird_threshold = max(0.05, min(0.99, float(data["bird_threshold"])))
            self._settings_mtime = mtime
            log.info(
                "Reloaded settings: record_visits=%s max_photos=%d threshold=%.2f",
                self.config.record_visits,
                self.config.max_photos_per_visit,
                self.config.bird_threshold,
            )
        except Exception as exc:
            log.debug("Failed to reload settings.json: %s", exc)

    def _publish_live_frame(self, frame: np.ndarray) -> None:
        if not self.config.live_frame_path:
            return
        try:
            target = Path(self.config.live_frame_path)
            tmp = target.with_suffix(".tmp.jpg")
            save_frame_jpeg(frame, tmp, quality=75)
            os.replace(tmp, target)
            self.last_frame_iso = utc_now_iso()
        except Exception as exc:
            log.debug("Failed to publish live frame: %s", exc)

    def _publish_live_status(self) -> None:
        if not self.config.live_status_path:
            return
        try:
            target = Path(self.config.live_status_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".tmp.json")
            payload = {
                "run_id": self.run_id,
                "mode": self.config.mode,
                "state": self.state.value,
                "updated_at": utc_now_iso(),
                "last_frame_at": self.last_frame_iso,
                "frame_interval_s": self.config.frame_interval_s,
                "motion": self.last_motion,
                "motion_ratio": round(self.last_motion_ratio, 4),
                "visit_active": self.active_visit is not None,
                "visit_frames": self.active_visit.frames if self.active_visit else 0,
                "last_label": self.last_label,
                "last_bird_score": self.last_bird_score,
                "record_visits": self.config.record_visits,
                "t_in": None if self.last_climate is None else self.last_climate.t_in,
                "pressure_hpa": None if self.last_climate is None else self.last_climate.pressure_hpa,
            }
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, target)
        except Exception as exc:
            log.debug("Failed to publish live status: %s", exc)

    def _enter_error(self, failed_state: State, exc: Exception) -> None:
        self.minute_errors += 1
        msg = f"{type(exc).__name__}: {exc}"
        log.error("Error in state %s: %s", failed_state.value, msg)
        try:
            self.db.insert_error(self.run_id, failed_state.value, msg)
        except Exception as db_exc:
            log.error("Failed to record error in DB: %s", db_exc)
        self.retry_at = self.clock() + self.config.retry_delay_s
        self.state = State.ERROR

    def _flush_numbers_if_due(self, now: float) -> None:
        if now < self.next_numbers_at:
            return
        cpu_pct, soc_temp_c, throttled, free_mb = self.metrics.snapshot()
        try:
            self.db.insert_numbers(
                run_id=self.run_id,
                frames=self.minute_frames,
                motion=self.minute_motion,
                classified=self.minute_classified,
                visits=self.minute_visits,
                errors=self.minute_errors,
                stage_stats=self.stage_stats.summary(),
                cpu_pct=cpu_pct,
                soc_temp_c=soc_temp_c,
                throttled=throttled,
                free_mb=free_mb,
            )
            log.info(
                "Minute numbers: frames=%d motion=%d classified=%d visits=%d errors=%d cpu=%s%% soc=%sC",
                self.minute_frames,
                self.minute_motion,
                self.minute_classified,
                self.minute_visits,
                self.minute_errors,
                cpu_pct,
                soc_temp_c,
            )
        except Exception as exc:
            log.error("Failed to flush numbers row: %s", exc)
        finally:
            self.minute_frames = 0
            self.minute_motion = 0
            self.minute_classified = 0
            self.minute_visits = 0
            self.minute_errors = 0
            self.stage_stats.reset()
            self.next_numbers_at = now + self.config.numbers_interval_s

    def step(self) -> State:
        """Execute exactly one non-blocking state transition and return the new state."""
        now = self.clock()

        if self.state == State.IDLE:
            self._sync_runtime_settings()
            self._flush_numbers_if_due(now)
            # If a visit failed to store earlier, retry storing it when back in IDLE
            if self.pending_store_visit is not None:
                self.state = State.STORE
                return self.state
            if now >= self.next_climate_at:
                self.state = State.CLIMATE
            elif now >= self.next_frame_at:
                self.state = State.ACQUIRE
            return self.state

        if self.state == State.CLIMATE:
            t0 = self.clock()
            self.next_climate_at = now + self.config.climate_interval_s
            try:
                reading = self.sensor.read()
                self.db.insert_climate(
                    run_id=self.run_id,
                    t_in=reading.t_in,
                    rh_in=reading.rh_in,
                    t_out=reading.t_out,
                    rh_out=reading.rh_out,
                    pressure_hpa=reading.pressure_hpa,
                )
                self.last_climate = reading
                elapsed_ms = (self.clock() - t0) * 1000.0
                self.stage_stats.record("climate", elapsed_ms)
                log.info(
                    "CLIMATE stored: t_in=%s C pressure=%s hPa (%.1f ms)",
                    reading.t_in,
                    reading.pressure_hpa,
                    elapsed_ms,
                )
                self.state = State.IDLE
            except Exception as exc:
                self.stage_stats.record("climate", (self.clock() - t0) * 1000.0)
                self._enter_error(State.CLIMATE, exc)
            return self.state

        if self.state == State.ACQUIRE:
            t0 = self.clock()
            self.next_frame_at = now + self.config.frame_interval_s
            try:
                frame = self.camera.capture()
                if frame is None or frame.size == 0:
                    raise RuntimeError("Empty frame from camera")
                self.current_frame = frame
                self._publish_live_frame(frame)
                self.minute_frames += 1
                self.stage_stats.record("acquire", (self.clock() - t0) * 1000.0)
                self.state = State.GATE
            except Exception as exc:
                self.stage_stats.record("acquire", (self.clock() - t0) * 1000.0)
                self._enter_error(State.ACQUIRE, exc)
            return self.state

        if self.state == State.GATE:
            t0 = self.clock()
            try:
                assert self.current_frame is not None
                has_motion, ratio = self.motion_gate.check(self.current_frame)
                self.last_motion = has_motion
                self.last_motion_ratio = ratio
                if has_motion:
                    self.minute_motion += 1
                self.stage_stats.record("gate", (self.clock() - t0) * 1000.0)
                if has_motion or self.active_visit is not None:
                    log.debug(
                        "GATE -> CLASSIFY (motion=%s ratio=%.4f visit_active=%s)",
                        has_motion,
                        ratio,
                        self.active_visit is not None,
                    )
                    self.state = State.CLASSIFY
                else:
                    self.current_frame = None
                    self.state = State.IDLE
                self._publish_live_status()
            except Exception as exc:
                self.stage_stats.record("gate", (self.clock() - t0) * 1000.0)
                self._enter_error(State.GATE, exc)
            return self.state

        if self.state == State.CLASSIFY:
            t0 = self.clock()
            try:
                assert self.current_frame is not None
                self.current_result = self.classifier.classify(self.current_frame)
                self.last_bird_score = round(self.current_result.bird_score, 4)
                self.last_label = self.current_result.top_label
                self.minute_classified += 1
                self.stage_stats.record("classify", (self.clock() - t0) * 1000.0)
                self.state = State.DECIDE
                self._publish_live_status()
            except Exception as exc:
                self.stage_stats.record("classify", (self.clock() - t0) * 1000.0)
                self._enter_error(State.CLASSIFY, exc)
            return self.state

        if self.state == State.DECIDE:
            try:
                assert self.current_result is not None
                bird_score = self.current_result.bird_score
                is_bird = bird_score >= self.config.bird_threshold
                species = (
                    self.current_result.top_label
                    if self.current_result.top_label.lower() != "no_bird"
                    else "bird"
                )
                now_iso = utc_now_iso()

                if not self.config.record_visits:
                    # Recording is toggled OFF: do not start/save visits or photos
                    self.active_visit = None
                    self.current_frame = None
                    self.current_result = None
                    self.state = State.IDLE
                    self._publish_live_status()
                    return self.state

                if is_bird:
                    frame_copy = None if self.current_frame is None else self.current_frame.copy()
                    if self.active_visit is None:
                        photos = (
                            [VisitPhotoSample(now_iso, bird_score, species, frame_copy)]
                            if frame_copy is not None
                            else []
                        )
                        self.active_visit = ActiveVisit(
                            start_iso=now_iso,
                            last_seen_iso=now_iso,
                            frames=1,
                            best_score=bird_score,
                            species=species,
                            best_frame=frame_copy,
                            photos=photos,
                        )
                        log.info(
                            "Visit started: species=%s score=%.3f",
                            species,
                            bird_score,
                        )
                    else:
                        self.active_visit.frames += 1
                        self.active_visit.last_seen_iso = now_iso
                        self.active_visit.consecutive_misses = 0
                        if frame_copy is not None:
                            if len(self.active_visit.photos) < self.config.max_photos_per_visit:
                                self.active_visit.photos.append(
                                    VisitPhotoSample(now_iso, bird_score, species, frame_copy)
                                )
                            elif bird_score > self.active_visit.best_score:
                                # Keep best frame even if visit exceeds max_photos_per_visit
                                self.active_visit.photos[-1] = VisitPhotoSample(
                                    now_iso, bird_score, species, frame_copy
                                )
                        if bird_score > self.active_visit.best_score:
                            self.active_visit.best_score = bird_score
                            self.active_visit.species = species
                            if frame_copy is not None:
                                self.active_visit.best_frame = frame_copy
                    self.current_frame = None
                    self.current_result = None
                    self.state = State.IDLE
                elif self.active_visit is not None:
                    self.active_visit.consecutive_misses += 1
                    self.current_frame = None
                    self.current_result = None
                    if self.active_visit.consecutive_misses >= self.config.visit_end_misses:
                        self.pending_store_visit = self.active_visit
                        self.active_visit = None
                        self.state = State.STORE
                    else:
                        self.state = State.IDLE
                else:
                    self.current_frame = None
                    self.current_result = None
                    self.state = State.IDLE
            except Exception as exc:
                self._enter_error(State.DECIDE, exc)
            return self.state

        if self.state == State.STORE:
            t0 = self.clock()
            visit = self.pending_store_visit
            if visit is None:
                self.state = State.IDLE
                return self.state
            try:
                self._sync_runtime_settings()
                if not self.config.record_visits:
                    self.pending_store_visit = None
                    self.state = State.IDLE
                    return self.state

                visit.store_attempts += 1
                ts_slug = visit.start_iso.replace(":", "").replace("-", "").replace(".", "_")
                saved_photos: list[tuple[VisitPhotoSample, str, bool]] = []
                image_path: str | None = None

                if visit.photos:
                    best_idx = max(range(len(visit.photos)), key=lambda i: visit.photos[i].score)
                    for idx, sample in enumerate(visit.photos, start=1):
                        photo_path = save_frame_jpeg(
                            sample.frame,
                            Path(self.config.images_dir)
                            / f"visit_r{self.run_id}_{ts_slug}_{idx:02d}.jpg",
                        )
                        is_best = (idx - 1) == best_idx
                        if is_best:
                            image_path = photo_path
                        saved_photos.append((sample, photo_path, is_best))
                elif visit.best_frame is not None:
                    image_path = save_frame_jpeg(
                        visit.best_frame,
                        Path(self.config.images_dir) / f"visit_r{self.run_id}_{ts_slug}.jpg",
                    )

                climate = self.last_climate
                visit_id = self.db.insert_visit(
                    run_id=self.run_id,
                    start=visit.start_iso,
                    end=visit.last_seen_iso,
                    frames=visit.frames,
                    best_score=round(visit.best_score, 4),
                    species=visit.species,
                    t_in=None if climate is None else climate.t_in,
                    rh_in=None if climate is None else climate.rh_in,
                    t_out=None if climate is None else climate.t_out,
                    rh_out=None if climate is None else climate.rh_out,
                    image=image_path,
                    checked=0,
                )
                for sample, photo_path, is_best in saved_photos:
                    self.db.insert_visit_photo(
                        visit_id=visit_id,
                        timestamp=sample.timestamp_iso,
                        score=sample.score,
                        species=sample.species,
                        image=photo_path,
                        is_best=is_best,
                    )
                self.minute_visits += 1
                self.pending_store_visit = None
                elapsed_ms = (self.clock() - t0) * 1000.0
                self.stage_stats.record("store", elapsed_ms)
                log.info(
                    "STORE visit: species=%s frames=%d best=%.3f t_in=%s image=%s (%.1f ms)",
                    visit.species,
                    visit.frames,
                    visit.best_score,
                    None if climate is None else climate.t_in,
                    image_path,
                    elapsed_ms,
                )
                self.state = State.IDLE
            except Exception as exc:
                self.stage_stats.record("store", (self.clock() - t0) * 1000.0)
                if visit.store_attempts >= self.config.max_store_retries:
                    log.error(
                        "Dropping visit after %d failed store attempts",
                        visit.store_attempts,
                    )
                    self.pending_store_visit = None
                self._enter_error(State.STORE, exc)
            return self.state

        if self.state == State.ERROR:
            if now >= self.retry_at:
                self.state = State.IDLE
            return self.state

        return self.state

    def next_wakeup_delay(self) -> float:
        """How long the main loop may sleep without delaying any state transition."""
        now = self.clock()
        if self.state == State.IDLE:
            next_due = min(self.next_climate_at, self.next_frame_at, self.next_numbers_at)
            if self.pending_store_visit is not None:
                return 0.0
            return max(0.0, min(0.05, next_due - now))
        if self.state == State.ERROR:
            return max(0.0, min(0.05, self.retry_at - now))
        return 0.0

    def shutdown(self) -> None:
        """Flush any active visit and partial minute metrics cleanly on exit."""
        if self.active_visit is not None and self.pending_store_visit is None:
            self.pending_store_visit = self.active_visit
            self.active_visit = None
            self.state = State.STORE
            self.step()
        # Flush final numbers snapshot so short runs always appear on report.py
        if (
            self.minute_frames
            or self.minute_motion
            or self.minute_classified
            or self.minute_visits
            or self.minute_errors
            or self.stage_stats.samples
        ):
            self.next_numbers_at = self.clock()
            self._flush_numbers_if_due(self.clock())
        self.camera.close()
        self.sensor.close()
        self.classifier.close()
        self.db.close()


def build_station(args: argparse.Namespace) -> BirdStation:
    config = StationConfig(
        mode=args.mode,
        model_file=args.model,
        db_path=args.db,
        images_dir=args.images_dir,
        frame_interval_s=args.frame_interval,
        climate_interval_s=args.climate_interval,
        numbers_interval_s=args.numbers_interval,
        retry_delay_s=args.retry_delay,
        bird_threshold=args.bird_threshold,
        visit_end_misses=args.visit_end_misses,
    )

    db = StationDB(config.db_path)

    # Sensor: 1x BMP280 (real I2C by default, or simulated if --sim-sensor)
    if args.sim_sensor:
        sensor: ClimateSensor = SimulatedBMP280(fail_every=args.sim_sensor_fail_every)
    else:
        addr = int(args.bmp_addr, 16) if args.bmp_addr else None
        sensor = BMP280Sensor(bus_num=1, address=addr)

    # Camera: picamera2 by default, or simulated if --sim-camera
    if args.sim_camera:
        camera: CameraSource = SimulatedCameraSource()
    else:
        camera = PiCameraSource(width=args.width, height=args.height)

    # Classifier: simulated Edge Impulse interface (Lab 1) or real .eim model
    if args.mode == "real":
        if not args.model:
            raise SystemExit("--model <path/to/model.eim> is required in --mode real")
        classifier: Classifier = EdgeImpulseClassifier(args.model)
    else:
        classifier = SimulatedClassifier()

    return BirdStation(
        config=config,
        db=db,
        sensor=sensor,
        camera=camera,
        classifier=classifier,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Raspberry Pi Bird Monitoring Station")
    p.add_argument("--mode", choices=["simulated", "real"], default="simulated")
    p.add_argument("--model", default=None, help="Path to Edge Impulse .eim model (for --mode real)")
    p.add_argument("--db", default="data/station.db", help="SQLite database path")
    p.add_argument("--images-dir", default="data/visits", help="Directory for saved visit JPEGs")
    p.add_argument("--frame-interval", type=float, default=0.5, help="Seconds between frames")
    p.add_argument("--climate-interval", type=float, default=30.0, help="Seconds between BMP280 reads")
    p.add_argument("--numbers-interval", type=float, default=60.0, help="Seconds between numbers rows")
    p.add_argument("--retry-delay", type=float, default=2.0, help="Seconds to wait in ERROR state")
    p.add_argument("--bird-threshold", type=float, default=0.60, help="Minimum bird score")
    p.add_argument("--visit-end-misses", type=int, default=2, help="Consecutive non-bird frames to end visit")
    p.add_argument("--width", type=int, default=640, help="Camera width")
    p.add_argument("--height", type=int, default=480, help="Camera height")
    p.add_argument("--bmp-addr", default=None, help="Optional BMP280 hex address (0x76 or 0x77)")
    p.add_argument("--sim-sensor", action="store_true", help="Use simulated BMP280 sensor")
    p.add_argument("--sim-sensor-fail-every", type=int, default=0, help="Fail simulated sensor every N reads")
    p.add_argument("--sim-camera", action="store_true", help="Use simulated camera frames")
    p.add_argument("--duration", type=float, default=0.0, help="Stop automatically after N seconds (0 = forever)")
    p.add_argument("--verbose", action="store_true", help="Enable debug logging")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    station = build_station(args)
    running = True

    def handle_stop(signum: int, _frame: object) -> None:
        nonlocal running
        log.info("Received signal %d, shutting down cleanly...", signum)
        running = False

    signal.signal(signal.SIGINT, handle_stop)
    signal.signal(signal.SIGTERM, handle_stop)

    started = time.monotonic()
    log.info(
        "Station started (run_id=%d, mode=%s, db=%s)",
        station.run_id,
        args.mode,
        args.db,
    )

    try:
        while running:
            if args.duration > 0 and (time.monotonic() - started) >= args.duration:
                log.info("Reached duration %.1fs, stopping...", args.duration)
                break
            station.step()
            delay = station.next_wakeup_delay()
            if delay > 0:
                time.sleep(delay)
    finally:
        station.shutdown()
        log.info("Station stopped.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
