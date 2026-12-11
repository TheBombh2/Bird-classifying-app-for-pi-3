#!/usr/bin/env python3
"""Inspect and export data/station.db.

Usage (from Lab 1 slide):
  python3 report.py                    # numbers board: one line per run
  python3 report.py --visits 10        # the last 10 visits
  python3 report.py --export results   # CSV files for the repository
  python3 report.py --errors 10        # the last 10 errors
"""

from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
from pathlib import Path


TABLES = ("runs", "visits", "climate", "numbers", "errors")


def fmt(val: object, digits: int = 1) -> str:
    if val is None:
        return "-"
    if isinstance(val, float):
        return f"{val:.{digits}f}"
    return str(val)


def print_table(headers: list[str], rows: list[list[str]]) -> None:
    if not rows:
        print("(no rows)")
        return
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    header_line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    print(header_line)
    print("-" * len(header_line))
    for row in rows:
        print("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))


def show_numbers_board(conn: sqlite3.Connection) -> None:
    cur = conn.execute(
        """
        SELECT
            r.id AS run_id,
            substr(r.started_at, 1, 19) AS started_at,
            r.mode,
            r.code_version,
            COALESCE(SUM(n.frames), 0) AS frames,
            COALESCE(SUM(n.motion), 0) AS motion,
            COALESCE(SUM(n.classified), 0) AS classified,
            (SELECT COUNT(*) FROM visits v WHERE v.run_id = r.id) AS visits,
            (SELECT COUNT(*) FROM climate c WHERE c.run_id = r.id) AS climate_rows,
            (SELECT COUNT(*) FROM errors e WHERE e.run_id = r.id) AS errors,
            AVG(n.classify_avg_ms) AS cls_avg_ms,
            MAX(n.classify_max_ms) AS cls_max_ms,
            AVG(n.cpu_pct) AS cpu_pct,
            MAX(n.soc_temp_c) AS max_soc_c
        FROM runs r
        LEFT JOIN numbers n ON n.run_id = r.id
        GROUP BY r.id
        ORDER BY r.id ASC
        """
    )
    headers = [
        "run",
        "started_at",
        "mode",
        "commit",
        "frames",
        "motion",
        "cls",
        "visits",
        "clim",
        "err",
        "cls_avg",
        "cls_max",
        "cpu%",
        "socC",
    ]
    rows = [
        [
            str(r["run_id"]),
            str(r["started_at"]),
            str(r["mode"]),
            str(r["code_version"]),
            str(r["frames"]),
            str(r["motion"]),
            str(r["classified"]),
            str(r["visits"]),
            str(r["climate_rows"]),
            str(r["errors"]),
            fmt(r["cls_avg_ms"], 1),
            fmt(r["cls_max_ms"], 1),
            fmt(r["cpu_pct"], 1),
            fmt(r["max_soc_c"], 1),
        ]
        for r in cur.fetchall()
    ]
    print_table(headers, rows)


def show_visits(conn: sqlite3.Connection, limit: int) -> None:
    cur = conn.execute(
        """
        SELECT id, run_id, substr(start, 1, 19) AS start, substr(end, 1, 19) AS end,
               frames, best_score, species, t_in, rh_in, image, checked
        FROM visits
        ORDER BY id DESC
        LIMIT ?
        """,
        (limit,),
    )
    headers = [
        "id",
        "run",
        "start",
        "end",
        "frames",
        "best_score",
        "species",
        "t_in",
        "rh_in",
        "checked",
        "image",
    ]
    rows = [
        [
            str(r["id"]),
            str(r["run_id"]),
            str(r["start"]),
            str(r["end"]),
            str(r["frames"]),
            fmt(r["best_score"], 3),
            str(r["species"]),
            fmt(r["t_in"], 2),
            fmt(r["rh_in"], 1),
            str(r["checked"]),
            fmt(r["image"]),
        ]
        for r in cur.fetchall()
    ]
    print_table(headers, rows)


def show_errors(conn: sqlite3.Connection, limit: int) -> None:
    cur = conn.execute(
        """
        SELECT id, run_id, substr(time, 1, 19) AS time, state, message
        FROM errors
        ORDER BY id DESC
        LIMIT ?
        """,
        (limit,),
    )
    headers = ["id", "run", "time", "state", "message"]
    rows = [
        [
            str(r["id"]),
            str(r["run_id"]),
            str(r["time"]),
            str(r["state"]),
            str(r["message"]),
        ]
        for r in cur.fetchall()
    ]
    print_table(headers, rows)


def export_csvs(conn: sqlite3.Connection, out_dir: str) -> None:
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    for table in TABLES:
        cur = conn.execute(f"SELECT * FROM {table} ORDER BY id ASC")
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
        csv_path = target / f"{table}.csv"
        with csv_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(cols)
            for row in rows:
                writer.writerow([row[c] for c in cols])
        print(f"Exported {len(rows):4d} rows -> {csv_path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report and export bird station data")
    parser.add_argument("--db", default="data/station.db", help="Path to SQLite DB")
    parser.add_argument("--visits", type=int, default=0, help="Show last N visits")
    parser.add_argument("--errors", type=int, default=0, help="Show last N errors")
    parser.add_argument("--export", metavar="DIR", help="Export all tables to CSV files in DIR")
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"Database not found: {db_path}", file=sys.stderr)
        return 1

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        if args.export:
            export_csvs(conn, args.export)
        elif args.visits > 0:
            show_visits(conn, args.visits)
        elif args.errors > 0:
            show_errors(conn, args.errors)
        else:
            show_numbers_board(conn)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
