"""Unit tests derived directly from the Lab 1 state table."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np

from bmp280 import ClimateReading
from camera import MotionGate
from classifier import ClassificationResult
from database import StationDB
from metrics import SystemMetricsCollector
from report import export_csvs, show_numbers_board, show_visits
from station import BirdStation, State, StationConfig


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class ScriptedSensor:
    def __init__(self, items: list[ClimateReading | Exception]) -> None:
        self._items = list(items)
        self.calls = 0

    def read(self) -> ClimateReading:
        self.calls += 1
        item = self._items[min(self.calls - 1, len(self._items) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    def close(self) -> None:
        pass


class ScriptedCamera:
    def __init__(self, frames: list[np.ndarray | Exception]) -> None:
        self._frames = list(frames)
        self.calls = 0

    def capture(self) -> np.ndarray:
        self.calls += 1
        item = self._frames[min(self.calls - 1, len(self._frames) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    def close(self) -> None:
        pass


class ScriptedClassifier:
    model_name = "test-simulated-ei"

    def __init__(self, results: list[ClassificationResult | Exception]) -> None:
        self._results = list(results)
        self.calls = 0

    def classify(self, frame: np.ndarray) -> ClassificationResult:
        self.calls += 1
        item = self._results[min(self.calls - 1, len(self._results) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    def close(self) -> None:
        pass


class StaticMetrics(SystemMetricsCollector):
    def snapshot(self) -> tuple[float | None, float | None, str | None, float | None]:
        return (12.5, 48.0, "0x0", 512.0)


def make_frame(val: int, bright_box: bool = False) -> np.ndarray:
    img = np.full((64, 64, 3), val, dtype=np.uint8)
    if bright_box:
        img[16:48, 16:48] = 240
    return img


def bird_result(score: float) -> ClassificationResult:
    return ClassificationResult(
        scores={"bird": score, "no_bird": round(1.0 - score, 4)},
        top_label="bird" if score >= 0.5 else "no_bird",
        top_score=score if score >= 0.5 else round(1.0 - score, 4),
    )


class StateMachineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "station.db"
        self.img_dir = self.root / "visits"
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make_station(
        self,
        sensor_items: list[ClimateReading | Exception],
        camera_frames: list[np.ndarray | Exception],
        classifier_results: list[ClassificationResult | Exception],
        **cfg_overrides,
    ) -> BirdStation:
        cfg = StationConfig(
            db_path=str(self.db_path),
            images_dir=str(self.img_dir),
            live_frame_path=str(self.root / "latest.jpg"),
            live_status_path=str(self.root / "live_status.json"),
            settings_path=None,
            frame_interval_s=1.0,
            climate_interval_s=30.0,
            numbers_interval_s=60.0,
            retry_delay_s=2.0,
            visit_end_misses=2,
            **cfg_overrides,
        )
        db = StationDB(self.db_path)
        return BirdStation(
            config=cfg,
            db=db,
            sensor=ScriptedSensor(sensor_items),
            camera=ScriptedCamera(camera_frames),
            classifier=ScriptedClassifier(classifier_results),
            motion_gate=MotionGate(pixel_diff_threshold=15.0, min_changed_ratio=0.05, downsample=2),
            metrics=StaticMetrics(),
            clock=self.clock,
        )

    def test_climate_transition_stores_single_bmp280_reading(self) -> None:
        st = self.make_station(
            sensor_items=[ClimateReading(t_in=22.4, pressure_hpa=1012.3)],
            camera_frames=[make_frame(50)],
            classifier_results=[bird_result(0.1)],
        )
        # IDLE -> CLIMATE -> IDLE
        self.assertEqual(st.step(), State.CLIMATE)
        self.assertEqual(st.step(), State.IDLE)

        row = st.db.conn.execute("SELECT t_in, rh_in, t_out, rh_out, pressure_hpa FROM climate").fetchone()
        self.assertAlmostEqual(row["t_in"], 22.4)
        self.assertIsNone(row["rh_in"])
        self.assertIsNone(row["t_out"])
        self.assertIsNone(row["rh_out"])
        self.assertAlmostEqual(row["pressure_hpa"], 1012.3)
        st.shutdown()

    def test_gate_no_motion_returns_to_idle_without_classifying(self) -> None:
        clf = ScriptedClassifier([bird_result(0.9)])
        cfg = StationConfig(
            db_path=str(self.db_path),
            images_dir=str(self.img_dir),
            live_frame_path=str(self.root / "latest.jpg"),
            live_status_path=str(self.root / "live_status.json"),
            settings_path=None,
            frame_interval_s=1.0,
            climate_interval_s=30.0,
        )
        st = BirdStation(
            config=cfg,
            db=StationDB(self.db_path),
            sensor=ScriptedSensor([ClimateReading(t_in=20.0)]),
            camera=ScriptedCamera([make_frame(50), make_frame(50)]),
            classifier=clf,
            motion_gate=MotionGate(downsample=2),
            metrics=StaticMetrics(),
            clock=self.clock,
        )
        # First handle climate
        self.assertEqual(st.step(), State.CLIMATE)
        self.assertEqual(st.step(), State.IDLE)

        # Frame 1 (baseline -> no motion)
        self.assertEqual(st.step(), State.ACQUIRE)
        self.assertEqual(st.step(), State.GATE)
        self.assertEqual(st.step(), State.IDLE)
        self.assertEqual(clf.calls, 0)

        # Frame 2 (identical -> no motion)
        self.clock.advance(1.0)
        self.assertEqual(st.step(), State.ACQUIRE)
        self.assertEqual(st.step(), State.GATE)
        self.assertEqual(st.step(), State.IDLE)
        self.assertEqual(clf.calls, 0)
        st.shutdown()

    def test_full_visit_lifecycle_and_active_visit_bypasses_motion_gate(self) -> None:
        # Frame 1: baseline, Frame 2: motion (bird 0.80), Frame 3: still image while bird sits (0.94),
        # Frame 4 & 5: bird gone (0.05, 0.04) -> STORE
        st = self.make_station(
            sensor_items=[ClimateReading(t_in=19.8)],
            camera_frames=[
                make_frame(40),
                make_frame(40, bright_box=True),
                make_frame(40, bright_box=True),  # no motion, but visit is active!
                make_frame(40),
                make_frame(40),
            ],
            classifier_results=[
                bird_result(0.80),
                bird_result(0.94),
                bird_result(0.05),
                bird_result(0.04),
            ],
        )
        # Initial climate
        self.assertEqual(st.step(), State.CLIMATE)
        self.assertEqual(st.step(), State.IDLE)

        # Frame 1: baseline -> IDLE
        self.assertEqual(st.step(), State.ACQUIRE)
        self.assertEqual(st.step(), State.GATE)
        self.assertEqual(st.step(), State.IDLE)

        # Frame 2: motion -> CLASSIFY -> DECIDE (visit starts) -> IDLE
        self.clock.advance(1.0)
        self.assertEqual(st.step(), State.ACQUIRE)
        self.assertEqual(st.step(), State.GATE)
        self.assertEqual(st.step(), State.CLASSIFY)
        self.assertEqual(st.step(), State.DECIDE)
        self.assertEqual(st.step(), State.IDLE)
        self.assertIsNotNone(st.active_visit)

        # Frame 3: NO motion, but visit active -> GATE still routes to CLASSIFY!
        self.clock.advance(1.0)
        self.assertEqual(st.step(), State.ACQUIRE)
        self.assertEqual(st.step(), State.GATE)
        self.assertEqual(st.step(), State.CLASSIFY)
        self.assertEqual(st.step(), State.DECIDE)
        self.assertEqual(st.step(), State.IDLE)
        self.assertAlmostEqual(st.active_visit.best_score, 0.94)

        # Frame 4: miss 1 -> stays IDLE
        self.clock.advance(1.0)
        self.assertEqual(st.step(), State.ACQUIRE)
        self.assertEqual(st.step(), State.GATE)
        self.assertEqual(st.step(), State.CLASSIFY)
        self.assertEqual(st.step(), State.DECIDE)
        self.assertEqual(st.step(), State.IDLE)

        # Frame 5: miss 2 -> DECIDE transitions to STORE -> IDLE
        self.clock.advance(1.0)
        self.assertEqual(st.step(), State.ACQUIRE)
        self.assertEqual(st.step(), State.GATE)
        self.assertEqual(st.step(), State.CLASSIFY)
        self.assertEqual(st.step(), State.DECIDE)
        self.assertEqual(st.step(), State.STORE)
        self.assertEqual(st.step(), State.IDLE)

        visit = st.db.conn.execute("SELECT * FROM visits").fetchone()
        self.assertIsNotNone(visit)
        self.assertEqual(visit["frames"], 2)
        self.assertAlmostEqual(visit["best_score"], 0.94, places=3)
        self.assertEqual(visit["species"], "bird")
        self.assertAlmostEqual(visit["t_in"], 19.8)
        self.assertIsNone(visit["rh_in"])
        self.assertTrue(Path(visit["image"]).exists())

        photos = st.db.conn.execute(
            "SELECT * FROM visit_photos WHERE visit_id = ? ORDER BY id ASC", (visit["id"],)
        ).fetchall()
        self.assertEqual(len(photos), 2)
        self.assertEqual(sum(p["is_best"] for p in photos), 1)
        for p in photos:
            self.assertTrue(Path(p["image"]).exists())
        st.shutdown()

    def test_bmp280_failure_logs_error_and_station_runs_on_during_visit(self) -> None:
        st = self.make_station(
            sensor_items=[
                ClimateReading(t_in=21.0),
                OSError("I2C bus timeout"),
                ClimateReading(t_in=21.5),
            ],
            camera_frames=[
                make_frame(40),
                make_frame(40, bright_box=True),
                make_frame(40),
                make_frame(40),
            ],
            classifier_results=[
                bird_result(0.88),
                bird_result(0.05),
                bird_result(0.02),
            ],
        )
        # First climate succeeds
        self.assertEqual(st.step(), State.CLIMATE)
        self.assertEqual(st.step(), State.IDLE)

        # Baseline + start visit
        for _ in range(3):
            st.step()
        self.clock.advance(1.0)
        for _ in range(5):
            st.step()
        self.assertIsNotNone(st.active_visit)

        # 30s passes during visit -> BMP280 fails -> ERROR -> retry -> IDLE (visit preserved!)
        self.clock.advance(30.0)
        self.assertEqual(st.step(), State.CLIMATE)
        self.assertEqual(st.step(), State.ERROR)
        # Still in ERROR before retry_delay_s elapses
        self.clock.advance(1.0)
        self.assertEqual(st.step(), State.ERROR)
        # After retry_delay_s -> back to IDLE
        self.clock.advance(1.5)
        self.assertEqual(st.step(), State.IDLE)
        self.assertIsNotNone(st.active_visit)

        err = st.db.conn.execute("SELECT state, message FROM errors").fetchone()
        self.assertEqual(err["state"], "CLIMATE")
        self.assertIn("I2C bus timeout", err["message"])
        st.shutdown()

    def test_report_export_produces_all_csvs(self) -> None:
        st = self.make_station(
            sensor_items=[ClimateReading(t_in=20.5)],
            camera_frames=[make_frame(30)],
            classifier_results=[bird_result(0.1)],
        )
        st.step()  # CLIMATE
        st.step()  # IDLE
        st.shutdown()

        out_dir = self.root / "results"
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            export_csvs(conn, str(out_dir))
            show_numbers_board(conn)
            show_visits(conn, 5)
        finally:
            conn.close()

        for name in ("runs", "visits", "climate", "numbers", "errors"):
            self.assertTrue((out_dir / f"{name}.csv").exists())

    def test_record_visits_off_saves_no_visits_and_no_photos(self) -> None:
        st = self.make_station(
            sensor_items=[ClimateReading(t_in=20.0)],
            camera_frames=[
                make_frame(40),
                make_frame(40, bright_box=True),
                make_frame(40),
                make_frame(40),
            ],
            classifier_results=[
                bird_result(0.91),
                bird_result(0.05),
                bird_result(0.02),
            ],
            record_visits=False,
        )
        # Climate
        self.assertEqual(st.step(), State.CLIMATE)
        self.assertEqual(st.step(), State.IDLE)
        # Baseline
        for _ in range(3):
            st.step()
        # Bird frame -> DECIDE ignores visit because record_visits=False
        self.clock.advance(1.0)
        for _ in range(5):
            st.step()
        self.assertIsNone(st.active_visit)
        self.assertEqual(st.db.conn.execute("SELECT COUNT(*) FROM visits").fetchone()[0], 0)
        self.assertEqual(st.db.conn.execute("SELECT COUNT(*) FROM visit_photos").fetchone()[0], 0)
        self.assertFalse(self.img_dir.exists())
        st.shutdown()


if __name__ == "__main__":
    unittest.main()
