"""Database layer for the bird monitoring station (SQLite)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    mode TEXT NOT NULL,
    model_file TEXT,
    code_version TEXT NOT NULL,
    settings TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS visits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    frames INTEGER NOT NULL,
    best_score REAL NOT NULL,
    species TEXT NOT NULL,
    t_in REAL,
    rh_in REAL,
    t_out REAL,
    rh_out REAL,
    image TEXT,
    checked INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (run_id) REFERENCES runs(id)
);

CREATE TABLE IF NOT EXISTS climate (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    t_in REAL,
    rh_in REAL,
    t_out REAL,
    rh_out REAL,
    pressure_hpa REAL,
    FOREIGN KEY (run_id) REFERENCES runs(id)
);

CREATE TABLE IF NOT EXISTS numbers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    frames INTEGER NOT NULL,
    motion INTEGER NOT NULL,
    classified INTEGER NOT NULL,
    visits INTEGER NOT NULL,
    errors INTEGER NOT NULL,
    acquire_avg_ms REAL NOT NULL DEFAULT 0.0,
    acquire_max_ms REAL NOT NULL DEFAULT 0.0,
    gate_avg_ms REAL NOT NULL DEFAULT 0.0,
    gate_max_ms REAL NOT NULL DEFAULT 0.0,
    classify_avg_ms REAL NOT NULL DEFAULT 0.0,
    classify_max_ms REAL NOT NULL DEFAULT 0.0,
    climate_avg_ms REAL NOT NULL DEFAULT 0.0,
    climate_max_ms REAL NOT NULL DEFAULT 0.0,
    store_avg_ms REAL NOT NULL DEFAULT 0.0,
    store_max_ms REAL NOT NULL DEFAULT 0.0,
    cpu_pct REAL,
    soc_temp_c REAL,
    throttled TEXT,
    free_mb REAL,
    FOREIGN KEY (run_id) REFERENCES runs(id)
);

CREATE TABLE IF NOT EXISTS errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    time TEXT NOT NULL,
    state TEXT NOT NULL,
    message TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(id)
);

CREATE TABLE IF NOT EXISTS visit_photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    visit_id INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    score REAL NOT NULL,
    species TEXT NOT NULL,
    image TEXT NOT NULL,
    is_best INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (visit_id) REFERENCES visits(id)
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def get_git_commit(repo_dir: str | Path = ".") -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_dir),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
        return out or "unknown"
    except Exception:
        return "unversioned"


class StationDB:
    """Thin SQLite wrapper for runs, visits, climate, numbers, and errors."""

    def __init__(self, db_path: str | Path = "data/station.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def start_run(
        self,
        mode: str,
        model_file: str | None,
        settings: dict[str, Any],
        code_version: str | None = None,
    ) -> int:
        version = code_version or get_git_commit(os.getcwd())
        cur = self.conn.execute(
            """
            INSERT INTO runs (started_at, mode, model_file, code_version, settings)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                utc_now_iso(),
                mode,
                model_file,
                version,
                json.dumps(settings, sort_keys=True),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def insert_climate(
        self,
        run_id: int,
        t_in: float | None,
        rh_in: float | None = None,
        t_out: float | None = None,
        rh_out: float | None = None,
        pressure_hpa: float | None = None,
        timestamp: str | None = None,
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO climate (run_id, timestamp, t_in, rh_in, t_out, rh_out, pressure_hpa)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                timestamp or utc_now_iso(),
                t_in,
                rh_in,
                t_out,
                rh_out,
                pressure_hpa,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def insert_visit(
        self,
        run_id: int,
        start: str,
        end: str,
        frames: int,
        best_score: float,
        species: str,
        t_in: float | None = None,
        rh_in: float | None = None,
        t_out: float | None = None,
        rh_out: float | None = None,
        image: str | None = None,
        checked: int = 0,
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO visits (
                run_id, start, end, frames, best_score, species,
                t_in, rh_in, t_out, rh_out, image, checked
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                start,
                end,
                frames,
                best_score,
                species,
                t_in,
                rh_in,
                t_out,
                rh_out,
                image,
                checked,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def insert_numbers(
        self,
        run_id: int,
        frames: int,
        motion: int,
        classified: int,
        visits: int,
        errors: int,
        stage_stats: dict[str, tuple[float, float]],
        cpu_pct: float | None,
        soc_temp_c: float | None,
        throttled: str | None,
        free_mb: float | None,
        timestamp: str | None = None,
    ) -> int:
        def stat(name: str) -> tuple[float, float]:
            return stage_stats.get(name, (0.0, 0.0))

        acq_avg, acq_max = stat("acquire")
        gate_avg, gate_max = stat("gate")
        cls_avg, cls_max = stat("classify")
        clm_avg, clm_max = stat("climate")
        str_avg, str_max = stat("store")

        cur = self.conn.execute(
            """
            INSERT INTO numbers (
                run_id, timestamp, frames, motion, classified, visits, errors,
                acquire_avg_ms, acquire_max_ms,
                gate_avg_ms, gate_max_ms,
                classify_avg_ms, classify_max_ms,
                climate_avg_ms, climate_max_ms,
                store_avg_ms, store_max_ms,
                cpu_pct, soc_temp_c, throttled, free_mb
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                timestamp or utc_now_iso(),
                frames,
                motion,
                classified,
                visits,
                errors,
                round(acq_avg, 2),
                round(acq_max, 2),
                round(gate_avg, 2),
                round(gate_max, 2),
                round(cls_avg, 2),
                round(cls_max, 2),
                round(clm_avg, 2),
                round(clm_max, 2),
                round(str_avg, 2),
                round(str_max, 2),
                None if cpu_pct is None else round(cpu_pct, 1),
                None if soc_temp_c is None else round(soc_temp_c, 1),
                throttled,
                None if free_mb is None else round(free_mb, 1),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def insert_visit_photo(
        self,
        visit_id: int,
        timestamp: str,
        score: float,
        species: str,
        image: str,
        is_best: bool = False,
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO visit_photos (visit_id, timestamp, score, species, image, is_best)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (visit_id, timestamp, round(score, 4), species, image, 1 if is_best else 0),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def insert_error(
        self,
        run_id: int,
        state: str,
        message: str,
        timestamp: str | None = None,
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO errors (run_id, time, state, message)
            VALUES (?, ?, ?, ?)
            """,
            (run_id, timestamp or utc_now_iso(), state, message),
        )
        self.conn.commit()
        return int(cur.lastrowid)
