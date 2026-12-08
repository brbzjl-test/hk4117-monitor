"""Persistent settings, history, and alarm records for temperature monitoring."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import threading
import time
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from .region import MeasurementRegion


@dataclass(frozen=True)
class MonitorConfig:
    mode: str = "automatic"
    sample_interval_minutes: float = 30.0
    sample_duration_seconds: int = 60
    instant_alarm_c: float = 38.0
    danger_alarm_c: float = 37.0
    danger_consecutive_count: int = 2
    monitoring_enabled: bool = True
    measurement_region: Optional[MeasurementRegion] = None
    region_revision: int = 0

    @classmethod
    def from_dict(cls, raw: dict) -> "MonitorConfig":
        try:
            config = cls(
                mode=str(raw.get("mode", "automatic")),
                sample_interval_minutes=float(raw.get("sample_interval_minutes", 30.0)),
                sample_duration_seconds=int(raw.get("sample_duration_seconds", 60)),
                instant_alarm_c=float(raw.get("instant_alarm_c", 38.0)),
                danger_alarm_c=float(raw.get("danger_alarm_c", 37.0)),
                danger_consecutive_count=int(raw.get("danger_consecutive_count", 2)),
                monitoring_enabled=bool(raw.get("monitoring_enabled", True)),
                measurement_region=MeasurementRegion.from_dict(raw.get("measurement_region")),
                region_revision=int(raw.get("region_revision", 0)),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("设置中包含无效数字") from exc
        config.validate()
        return config

    def validate(self) -> None:
        if self.mode not in ("manual", "automatic"):
            raise ValueError("运行模式必须是手动测量或自动监测")
        if not 1 <= self.sample_interval_minutes <= 1_440:
            raise ValueError("采样间隔必须为 1–1440 分钟")
        if not 5 <= self.sample_duration_seconds <= 600:
            raise ValueError("单次采样时长必须为 5–600 秒")
        if self.sample_duration_seconds >= self.sample_interval_minutes * 60:
            raise ValueError("单次采样时长必须短于采样间隔")
        if not -20 <= self.danger_alarm_c <= 200:
            raise ValueError("危险温度必须在 -20–200°C")
        if not -20 <= self.instant_alarm_c <= 200:
            raise ValueError("最高报警温度必须在 -20–200°C")
        if self.instant_alarm_c < self.danger_alarm_c:
            raise ValueError("最高报警温度不能低于连续危险温度")
        if not 2 <= self.danger_consecutive_count <= 10:
            raise ValueError("连续危险次数必须为 2–10")
        if self.region_revision < 0:
            raise ValueError("测温范围版本无效")

    def to_dict(self) -> dict:
        return asdict(self)


class ConfigStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._config = self._load()

    def _load(self) -> MonitorConfig:
        if not self.path.exists():
            return MonitorConfig()
        try:
            return MonitorConfig.from_dict(json.loads(self.path.read_text("utf-8")))
        except (OSError, json.JSONDecodeError, ValueError):
            return MonitorConfig()

    def get(self) -> MonitorConfig:
        with self._lock:
            return self._config

    def save(self, config: MonitorConfig) -> None:
        config.validate()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(config.to_dict(), ensure_ascii=False, indent=2) + "\n", "utf-8"
        )
        temporary.replace(self.path)
        with self._lock:
            self._config = config


class HistoryStore:
    _SAMPLE_SELECT = """SELECT samples.*, sample_images.captured_at AS image_captured_at
                        FROM samples LEFT JOIN sample_images
                        ON sample_images.sample_id = samples.id"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _initialize(self) -> None:
        with self._connect() as db:
            db.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at REAL NOT NULL,
                    ended_at REAL NOT NULL,
                    average_max REAL NOT NULL,
                    peak_max REAL NOT NULL,
                    frame_count INTEGER NOT NULL,
                    capture_mode TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS samples_ended_at ON samples(ended_at);
                CREATE TABLE IF NOT EXISTS sample_images (
                    sample_id INTEGER PRIMARY KEY REFERENCES samples(id) ON DELETE CASCADE,
                    captured_at REAL NOT NULL,
                    png BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS alarms (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    level TEXT NOT NULL,
                    temperature REAL NOT NULL,
                    reason TEXT NOT NULL,
                    acknowledged_at REAL
                );
                CREATE INDEX IF NOT EXISTS alarms_created_at ON alarms(created_at);
                """
            )
            columns = {row["name"] for row in db.execute("PRAGMA table_info(samples)")}
            if "measurement_region" not in columns:
                db.execute("ALTER TABLE samples ADD COLUMN measurement_region TEXT")
            if "region_revision" not in columns:
                db.execute("ALTER TABLE samples ADD COLUMN region_revision INTEGER NOT NULL DEFAULT 0")

    @staticmethod
    def image_filename(sample_id: int, captured_at: float) -> str:
        stamp = datetime.fromtimestamp(captured_at).strftime("%Y-%m-%d_%H-%M-%S")
        return f"hk4117_{stamp}_sample-{sample_id}.png"

    @staticmethod
    def _sample(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "started_at": row["started_at"],
            "ended_at": row["ended_at"],
            "average_max": row["average_max"],
            "peak_max": row["peak_max"],
            "frame_count": row["frame_count"],
            "capture_mode": row["capture_mode"],
            "measurement_region": json.loads(row["measurement_region"]) if row["measurement_region"] else None,
            "region_revision": row["region_revision"],
            "image_captured_at": row["image_captured_at"],
            "image_filename": (
                HistoryStore.image_filename(row["id"], row["image_captured_at"])
                if row["image_captured_at"] is not None else None
            ),
            "image_url": (
                f'/api/history/{row["id"]}/first-frame.png'
                if row["image_captured_at"] is not None else None
            ),
        }

    def add_sample(
        self,
        *,
        started_at: float,
        ended_at: float,
        average_max: float,
        peak_max: float,
        frame_count: int,
        capture_mode: str,
        first_frame_png: Optional[bytes] = None,
        first_frame_at: Optional[float] = None,
        measurement_region: Optional[MeasurementRegion] = None,
        region_revision: int = 0,
    ) -> dict:
        if (first_frame_png is None) != (first_frame_at is None):
            raise ValueError("首帧照片和拍摄时间必须一起提供")
        with self._connect() as db:
            cursor = db.execute(
                """INSERT INTO samples
                   (started_at, ended_at, average_max, peak_max, frame_count, capture_mode,
                    measurement_region, region_revision)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (started_at, ended_at, average_max, peak_max, frame_count, capture_mode,
                 json.dumps(measurement_region.to_dict()) if measurement_region else None, region_revision),
            )
            sample_id = cursor.lastrowid
            if first_frame_png is not None:
                db.execute(
                    "INSERT INTO sample_images (sample_id, captured_at, png) VALUES (?, ?, ?)",
                    (sample_id, first_frame_at, first_frame_png),
                )
            row = db.execute(
                self._SAMPLE_SELECT + " WHERE samples.id = ?", (sample_id,)
            ).fetchone()
        return self._sample(row)

    def query_samples(self, start: float, end: float, limit: int = 10_000) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                self._SAMPLE_SELECT + """ WHERE ended_at >= ? AND ended_at <= ?
                   ORDER BY ended_at ASC LIMIT ?""",
                (start, end, limit),
            ).fetchall()
        return [self._sample(row) for row in rows]

    def latest_sample(self) -> Optional[dict]:
        with self._connect() as db:
            row = db.execute(self._SAMPLE_SELECT + " ORDER BY ended_at DESC LIMIT 1").fetchone()
        return self._sample(row) if row is not None else None

    def first_frame_png(self, sample_id: int) -> Optional[bytes]:
        image = self.first_frame_image(sample_id)
        return image["png"] if image else None

    def first_frame_image(self, sample_id: int) -> Optional[dict]:
        with self._connect() as db:
            row = db.execute(
                "SELECT png, captured_at FROM sample_images WHERE sample_id = ?", (sample_id,)
            ).fetchone()
        if row is None:
            return None
        return {"png": bytes(row["png"]), "filename": self.image_filename(sample_id, row["captured_at"])}

    def write_images_zip(self, start: float, end: float, output) -> int:
        count = 0
        # Iterate all matching photos, independently of the history list's display limit.
        with self._connect() as db, zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
            rows = db.execute(
                """SELECT sample_images.* FROM sample_images
                   JOIN samples ON samples.id = sample_images.sample_id
                   WHERE samples.ended_at >= ? AND samples.ended_at <= ?
                   ORDER BY samples.ended_at, samples.id""", (start, end),
            )
            for row in rows:
                archive.writestr(self.image_filename(row["sample_id"], row["captured_at"]), row["png"])
                count += 1
        return count

    def delete_sample(self, sample_id: int) -> bool:
        with self._connect() as db:
            cursor = db.execute("DELETE FROM samples WHERE id = ?", (sample_id,))
        return cursor.rowcount > 0

    def delete_samples(self, start: float, end: float) -> int:
        with self._connect() as db:
            cursor = db.execute(
                "DELETE FROM samples WHERE ended_at >= ? AND ended_at <= ?",
                (start, end),
            )
        return cursor.rowcount

    def consecutive_at_or_above(self, threshold: float, limit: int = 100, *, region_revision: int = 0) -> int:
        with self._connect() as db:
            rows = db.execute(
                "SELECT average_max, region_revision FROM samples ORDER BY ended_at DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
        count = 0
        for row in rows:
            if row["region_revision"] != region_revision or row["average_max"] < threshold:
                break
            count += 1
        return count

    def history_csv(self, start: float, end: float) -> bytes:
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            ["time", "average_max_c", "peak_max_c", "frame_count", "capture_mode", "measurement_region", "region_revision"]
        )
        for sample in self.query_samples(start, end):
            writer.writerow(
                [
                    datetime.fromtimestamp(sample["ended_at"]).astimezone().isoformat(timespec="seconds"),
                    f'{sample["average_max"]:.3f}',
                    f'{sample["peak_max"]:.3f}',
                    sample["frame_count"],
                    sample["capture_mode"],
                    json.dumps(sample["measurement_region"]) if sample["measurement_region"] else "full_frame",
                    sample["region_revision"],
                ]
            )
        return ("\ufeff" + output.getvalue()).encode("utf-8")

    @staticmethod
    def _alarm(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "level": row["level"],
            "temperature": row["temperature"],
            "reason": row["reason"],
            "acknowledged_at": row["acknowledged_at"],
        }

    def add_alarm(self, level: str, temperature: float, reason: str) -> dict:
        with self._connect() as db:
            cursor = db.execute(
                "INSERT INTO alarms (created_at, level, temperature, reason) VALUES (?, ?, ?, ?)",
                (time.time(), level, temperature, reason),
            )
            row = db.execute("SELECT * FROM alarms WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return self._alarm(row)

    def latest_unacknowledged_alarm(self) -> Optional[dict]:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM alarms WHERE acknowledged_at IS NULL ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        return self._alarm(row) if row is not None else None

    def acknowledge_alarm(self, alarm_id: int) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE alarms SET acknowledged_at = ? WHERE id = ? AND acknowledged_at IS NULL",
                (time.time(), alarm_id),
            )
