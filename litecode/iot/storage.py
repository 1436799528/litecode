"""Telemetry storage on SQLite (WAL mode).

Built for speed on weak hardware: one transaction per batch
(``executemany``), ``synchronous=NORMAL``, an index on
(device, metric, ts). Thousands of readings land in milliseconds;
offline Pi agents can queue here and sync later.
"""
from __future__ import annotations

import csv
import sqlite3
import threading
import time
from pathlib import Path

from .models import Reading

_SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     REAL NOT NULL,
    device TEXT NOT NULL,
    metric TEXT NOT NULL,
    value  REAL NOT NULL,
    unit   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_readings_dev_metric_ts
    ON readings(device, metric, ts DESC);
"""


class TelemetryStore:
    def __init__(self, path: str | Path = "iot_telemetry.db"):
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA cache_size=-8192")  # 8 MB page cache
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        self._lock = threading.Lock()

    # -- writes ---------------------------------------------------------
    def add_reading(self, reading: Reading | dict) -> int:
        return self.add_readings([reading])

    def add_readings(self, readings) -> int:
        """Batch-insert readings in ONE transaction (the fast path)."""
        rows = []
        for item in readings:
            r = item if isinstance(item, Reading) else Reading.from_dict(item)
            rows.append((r.ts, r.device, r.metric, r.value, r.unit))
        if not rows:
            return 0
        with self._lock:
            self._conn.executemany(
                "INSERT INTO readings(ts, device, metric, value, unit) "
                "VALUES (?, ?, ?, ?, ?)", rows)
            self._conn.commit()
        return len(rows)

    # -- reads ----------------------------------------------------------
    def latest(self, device: str = "", metric: str = "",
               limit: int = 20) -> list[dict]:
        clauses, params = [], []
        if device:
            clauses.append("device = ?")
            params.append(device)
        if metric:
            clauses.append("metric = ?")
            params.append(metric)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (f"SELECT ts, device, metric, value, unit FROM readings {where} "
               "ORDER BY ts DESC, id DESC LIMIT ?")
        with self._lock:
            rows = self._conn.execute(sql, [*params, int(limit)]).fetchall()
        return [{"ts": ts, "device": d, "metric": m, "value": v, "unit": u}
                for ts, d, m, v, u in rows]

    def count(self, device: str = "", metric: str = "") -> int:
        clauses, params = [], []
        if device:
            clauses.append("device = ?")
            params.append(device)
        if metric:
            clauses.append("metric = ?")
            params.append(metric)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            return int(self._conn.execute(
                f"SELECT COUNT(*) FROM readings {where}", params).fetchone()[0])

    def export_csv(self, output_path: str | Path, limit: int = 100_000) -> int:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        with self._lock, out.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["ts", "device", "metric", "value", "unit"])
            cursor = self._conn.execute(
                "SELECT ts, device, metric, value, unit FROM readings "
                "ORDER BY ts ASC LIMIT ?", (int(limit),))
            for row in cursor:  # streamed, never fully in memory
                writer.writerow(row)
                written += 1
        return written

    def prune(self, older_than_seconds: float) -> int:
        cutoff = time.time() - float(older_than_seconds)
        with self._lock:
            cur = self._conn.execute("DELETE FROM readings WHERE ts < ?", (cutoff,))
            self._conn.commit()
            return int(cur.rowcount)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
