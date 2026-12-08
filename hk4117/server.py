"""Local HK4117 intermittent monitor, history viewer, and alarm server."""

from __future__ import annotations

import argparse
import atexit
from collections import deque
from dataclasses import replace
from datetime import datetime
import json
import math
import mimetypes
import signal
import subprocess
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

from .monitor import ConfigStore, HistoryStore, MonitorConfig
from .protocol import CameraError, HK4117, RadiometricFrame
from .render import frame_csv, render_png


ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"
DATA = ROOT / "data"
ALARM_SOUND = Path("/System/Library/Sounds/Sosumi.aiff")


class CameraWorker:
    def __init__(self, body_compensation: bool = False) -> None:
        self.body_compensation = body_compensation
        self.config_store = ConfigStore(DATA / "monitor_config.json")
        self.history = HistoryStore(DATA / "temperature_history.sqlite3")
        self.camera: Optional[HK4117] = None
        self.frame: Optional[RadiometricFrame] = None
        self.frame_stats: Optional[dict] = None
        self.png: Optional[bytes] = None
        self.settings: dict = {}
        self.error: Optional[str] = None
        self.stream_note: Optional[str] = None
        self.capture_mode = "idle"
        self.phase = "starting"
        self.frame_rate = 0.0
        self.sample_started_at: Optional[float] = None
        self.sample_ends_at: Optional[float] = None
        self.next_sample_at: Optional[float] = time.time()
        self.sample_frame_count = 0
        self.sample_average_max: Optional[float] = None
        self.sample_peak_max: Optional[float] = None
        self.latest_sample = self.history.latest_sample()
        self.danger_streak = self.history.consecutive_at_or_above(
            self.config_store.get().danger_alarm_c,
            region_revision=self.config_store.get().region_revision,
        )
        self.camera_failure_count = 0
        self.active_alarm = self.history.latest_unacknowledged_alarm()
        self._frame_times = deque(maxlen=120)
        self._last_render_at = 0.0
        self._wake = threading.Event()
        self._force_sample = threading.Event()
        self._alarm_stop = threading.Event()
        self._alarm_thread: Optional[threading.Thread] = None
        self.running = False
        self.lock = threading.RLock()
        self.thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self.running = True
        self.thread = threading.Thread(target=self._run, name="hk4117-monitor", daemon=True)
        self.thread.start()
        if self.active_alarm is not None:
            self._start_alarm_outputs(self.active_alarm)

    def stop(self) -> None:
        self.running = False
        self._wake.set()
        self._alarm_stop.set()
        camera = self.camera
        if camera is not None:
            camera.close()
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=5.0)
        if self._alarm_thread is not None:
            self._alarm_thread.join(timeout=2.0)

    def get_config(self) -> MonitorConfig:
        return self.config_store.get()

    def update_config(self, raw: dict) -> dict:
        with self.lock:
            previous = self.get_config()
            config = MonitorConfig.from_dict({**previous.to_dict(), **raw, "region_revision": previous.region_revision})
            region_changed = config.measurement_region != previous.measurement_region
            if region_changed and self.phase in ("connecting", "sampling"):
                raise ValueError("本轮正在采样，请结束后再修改测温范围")
            if region_changed:
                config = replace(config, region_revision=previous.region_revision + 1)
            self.config_store.save(config)
            if previous.mode != config.mode and config.mode == "automatic":
                self.next_sample_at = time.time()
            elif self.next_sample_at is None:
                self.next_sample_at = time.time() + config.sample_interval_minutes * 60
            else:
                self.next_sample_at = min(
                    self.next_sample_at,
                    time.time() + config.sample_interval_minutes * 60,
                )
            self.danger_streak = self.history.consecutive_at_or_above(
                config.danger_alarm_c, region_revision=config.region_revision
            )
            if region_changed:
                self.sample_frame_count = 0
                self.sample_average_max = None
                self.sample_peak_max = None
                if self.frame is not None:
                    self.frame_stats = self.frame.stats(config.measurement_region)
                    self.png = render_png(self.frame, region=config.measurement_region)
        self._wake.set()
        return config.to_dict()

    def sample_now(self) -> bool:
        with self.lock:
            if self.get_config().mode != "automatic" or self.phase in ("connecting", "sampling", "manual"):
                return False
        self._force_sample.set()
        self._wake.set()
        return True

    def _refresh_history_summary(self) -> None:
        latest = self.history.latest_sample()
        config = self.get_config()
        streak = self.history.consecutive_at_or_above(config.danger_alarm_c, region_revision=config.region_revision)
        with self.lock:
            self.latest_sample = latest
            self.danger_streak = streak

    def delete_history_sample(self, sample_id: int) -> bool:
        deleted = self.history.delete_sample(sample_id)
        if deleted:
            self._refresh_history_summary()
        return deleted

    def delete_history_range(self, start: float, end: float) -> int:
        deleted = self.history.delete_samples(start, end)
        if deleted:
            self._refresh_history_summary()
        return deleted

    def acknowledge_alarm(self) -> None:
        with self.lock:
            alarm = self.active_alarm
            self.active_alarm = None
        if alarm is not None:
            self.history.acknowledge_alarm(int(alarm["id"]))
        self._alarm_stop.set()

    def test_alarm(self) -> dict:
        with self.lock:
            temperature = (
                float(self.frame_stats["max"])
                if self.frame_stats is not None
                else self.get_config().instant_alarm_c
            )
        return self._trigger_alarm("test", temperature, "报警测试：声音和通知工作正常")

    def _run(self) -> None:
        while self.running:
            config = self.get_config()
            if config.mode == "manual":
                self._force_sample.clear()
                self._run_manual(config)
                if self.running and self.get_config().mode == "manual":
                    self._wake.wait(5.0)
                    self._wake.clear()
                continue
            forced = self._force_sample.is_set()
            if forced:
                self._force_sample.clear()
            now = time.time()
            due = self.next_sample_at is None or now >= self.next_sample_at
            if forced or (config.monitoring_enabled and due):
                started_at = time.time()
                self._run_sample(config)
                with self.lock:
                    if self.camera_failure_count:
                        self.next_sample_at = time.time() + 60
                        self.phase = "error"
                    else:
                        self.next_sample_at = max(
                            time.time() + 1,
                            started_at + config.sample_interval_minutes * 60,
                        )
                        self.phase = "waiting" if config.monitoring_enabled else "paused"
                continue

            with self.lock:
                self.phase = "waiting" if config.monitoring_enabled else "paused"
                timeout = 1.0
                if config.monitoring_enabled and self.next_sample_at is not None:
                    timeout = max(0.1, min(1.0, self.next_sample_at - now))
            self._wake.wait(timeout)
            self._wake.clear()

    def _prepare_camera(self, camera: HK4117, phase: str) -> bool:
        camera.open()
        camera.start()
        try:
            camera.set_body_compensation(self.body_compensation)
        except Exception as exc:
            self.stream_note = f"无法设置人体补偿，继续使用相机当前设置：{exc}"
        try:
            self.settings = camera.thermometry_settings()
        except Exception:
            self.settings = {}
        high_speed = False
        try:
            high_speed = camera.enable_temperature_stream()
            if not high_speed:
                self.stream_note = "高速温度流不可用，使用 2046 兼容模式；" + camera.stream_diagnostic
        except Exception as exc:
            self.stream_note = f"高速温度流不可用，使用 2046 兼容模式：{exc}"
        with self.lock:
            self.capture_mode = "frmi" if high_speed else "2046"
            self.phase = phase
        return high_speed

    def _run_manual(self, config: MonitorConfig) -> None:
        camera = HK4117()
        with self.lock:
            self.camera = camera
            self.phase = "connecting"
            self.error = None
            self.stream_note = None
            self.capture_mode = "starting"
            self.sample_started_at = None
            self.sample_ends_at = None
            self.sample_frame_count = 0
            self.sample_average_max = None
            self.sample_peak_max = None
            self.frame_rate = 0.0
            self._frame_times.clear()
        try:
            high_speed = self._prepare_camera(camera, "manual")
            if high_speed:
                sequence = 0
                while self.running and self.get_config().mode == "manual":
                    item = camera.wait_temperature_frame(sequence, timeout=0.5)
                    if item is None:
                        continue
                    sequence, frame = item
                    self._publish(frame, track_sample=False)
            else:
                while self.running and self.get_config().mode == "manual":
                    self._publish(camera.capture_radiometric(), track_sample=False)
        except Exception as exc:
            self._record_camera_failure(exc)
        finally:
            camera.close()
            with self.lock:
                if self.camera is camera:
                    self.camera = None

    def _run_sample(self, config: MonitorConfig) -> None:
        camera = HK4117()
        started_at = time.time()
        maxima: list[float] = []
        first_frame: Optional[RadiometricFrame] = None
        instant_triggered = False
        with self.lock:
            # Lock the region for this entire sample; region edits are rejected until it finishes.
            config = self.get_config()
            self.camera = camera
            self.phase = "connecting"
            self.error = None
            self.stream_note = None
            self.capture_mode = "starting"
            self.sample_started_at = started_at
            self.sample_ends_at = started_at + config.sample_duration_seconds
            self.sample_frame_count = 0
            self.sample_average_max = None
            self.sample_peak_max = None
            self.frame_rate = 0.0
            self._frame_times.clear()
        try:
            high_speed = self._prepare_camera(camera, "sampling")
            with self.lock:
                started_at = time.time()
                self.sample_started_at = started_at
                self.sample_ends_at = started_at + config.sample_duration_seconds
            deadline = time.monotonic() + config.sample_duration_seconds

            if high_speed:
                sequence = 0
                while self.running and self.get_config().mode == "automatic" and time.monotonic() < deadline:
                    item = camera.wait_temperature_frame(
                        sequence, timeout=min(0.5, max(0.01, deadline - time.monotonic()))
                    )
                    if item is None:
                        continue
                    sequence, frame = item
                    current_max = self._publish(frame)
                    if first_frame is None:
                        first_frame = frame
                    maxima.append(current_max)
                    if not instant_triggered and current_max >= config.instant_alarm_c:
                        instant_triggered = True
                        self._trigger_alarm(
                            "instant",
                            current_max,
                            f"测温区域最高温度达到 {current_max:.1f}°C，超过 {config.instant_alarm_c:.1f}°C",
                        )
            else:
                while self.running and self.get_config().mode == "automatic" and time.monotonic() < deadline:
                    frame = camera.capture_radiometric()
                    current_max = self._publish(frame)
                    if first_frame is None:
                        first_frame = frame
                    maxima.append(current_max)
                    if not instant_triggered and current_max >= config.instant_alarm_c:
                        instant_triggered = True
                        self._trigger_alarm(
                            "instant",
                            current_max,
                            f"测温区域最高温度达到 {current_max:.1f}°C，超过 {config.instant_alarm_c:.1f}°C",
                        )

            if self.get_config().mode != "automatic":
                return
            if maxima:
                ended_at = time.time()
                average_max = sum(maxima) / len(maxima)
                peak_max = max(maxima)
                sample = self.history.add_sample(
                    started_at=started_at,
                    ended_at=ended_at,
                    average_max=average_max,
                    peak_max=peak_max,
                    frame_count=len(maxima),
                    capture_mode=self.capture_mode,
                    first_frame_png=render_png(first_frame, region=config.measurement_region),
                    first_frame_at=first_frame.captured_at,
                    measurement_region=config.measurement_region,
                    region_revision=config.region_revision,
                )
                streak = self.history.consecutive_at_or_above(config.danger_alarm_c, region_revision=config.region_revision)
                with self.lock:
                    self.latest_sample = sample
                    self.danger_streak = streak
                if streak == config.danger_consecutive_count:
                    self._trigger_alarm(
                        "danger",
                        average_max,
                        f"分钟平均最高温度连续 {streak} 次达到危险值：{average_max:.1f}°C",
                    )
            else:
                raise CameraError("本次采样没有取得温度帧")
        except Exception as exc:
            self._record_camera_failure(exc)
        finally:
            camera.close()
            with self.lock:
                if self.camera is camera:
                    self.camera = None
                self.sample_started_at = None
                self.sample_ends_at = None

    def _publish(self, frame: RadiometricFrame, track_sample: bool = True) -> float:
        with self.lock:
            region = self.get_config().measurement_region
            stats = frame.stats(region)
            now = time.monotonic()
            self._frame_times.append(now)
            if len(self._frame_times) >= 2:
                elapsed = self._frame_times[-1] - self._frame_times[0]
                if elapsed > 0:
                    self.frame_rate = (len(self._frame_times) - 1) / elapsed
            if now - self._last_render_at >= 0.18:
                self.png = render_png(frame, region=region)
                self._last_render_at = now
            self.frame = frame
            self.frame_stats = stats
            self.camera_failure_count = 0
            self.error = None
            if track_sample:
                self.sample_frame_count += 1
                count = self.sample_frame_count
                previous = self.sample_average_max
                self.sample_average_max = (
                    stats["max"] if previous is None else previous + (stats["max"] - previous) / count
                )
                self.sample_peak_max = (
                    stats["max"]
                    if self.sample_peak_max is None
                    else max(self.sample_peak_max, stats["max"])
                )
        return float(stats["max"])

    def _record_camera_failure(self, exc: Exception) -> None:
        with self.lock:
            self.camera_failure_count += 1
            count = self.camera_failure_count
            self.error = str(exc)
            self.phase = "error"
        if count == 2:
            self._trigger_alarm(
                "camera",
                0.0,
                f"相机连续 2 次采样失败，请检查 USB 连接：{exc}",
            )

    def _trigger_alarm(self, level: str, temperature: float, reason: str) -> dict:
        with self.lock:
            if self.active_alarm is not None:
                return self.active_alarm
        alarm = self.history.add_alarm(level, temperature, reason)
        with self.lock:
            self.active_alarm = alarm
        self._start_alarm_outputs(alarm)
        return alarm

    def _start_alarm_outputs(self, alarm: dict) -> None:
        self._alarm_stop.set()
        previous = self._alarm_thread
        if previous is not None and previous.is_alive():
            previous.join(timeout=0.3)
        self._alarm_stop = threading.Event()
        self._alarm_thread = threading.Thread(
            target=self._alarm_output_loop,
            args=(int(alarm["id"]), str(alarm["reason"])),
            name="hk4117-alarm",
            daemon=True,
        )
        self._alarm_thread.start()

    def _alarm_output_loop(self, alarm_id: int, reason: str) -> None:
        script = (
            'on run argv\n'
            'display notification (item 1 of argv) with title "宝宝温度监控报警" '
            'sound name "Sosumi"\nend run'
        )
        try:
            subprocess.run(
                ["/usr/bin/osascript", "-e", script, reason],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        while self.running and not self._alarm_stop.is_set():
            with self.lock:
                if self.active_alarm is None or int(self.active_alarm["id"]) != alarm_id:
                    return
            if ALARM_SOUND.exists():
                try:
                    subprocess.run(
                        ["/usr/bin/afplay", "-v", "1.0", str(ALARM_SOUND)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                        check=False,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    pass
            self._alarm_stop.wait(3.0)

    def status(self) -> dict:
        with self.lock:
            frame = self.frame
            camera = self.camera
            data = {
                "connected": bool(camera and camera.connected),
                "ready": frame is not None,
                "error": self.error,
                "body_compensation": self.body_compensation,
                "settings": self.settings,
                "capture_mode": self.capture_mode,
                "phase": self.phase,
                "frame_rate": self.frame_rate,
                "stream_note": self.stream_note,
                "next_sample_at": self.next_sample_at,
                "sample_started_at": self.sample_started_at,
                "sample_ends_at": self.sample_ends_at,
                "sample_frame_count": self.sample_frame_count,
                "sample_average_max": self.sample_average_max,
                "sample_peak_max": self.sample_peak_max,
                "latest_sample": self.latest_sample,
                "danger_streak": self.danger_streak,
                "camera_failure_count": self.camera_failure_count,
                "active_alarm": self.active_alarm,
                "config": self.get_config().to_dict(),
            }
            if frame is not None and self.frame_stats is not None:
                data.update(self.frame_stats)
                data.update(
                    {
                        "width": frame.width,
                        "height": frame.height,
                        "captured_at": frame.captured_at,
                        "age": max(0.0, time.time() - frame.captured_at),
                    }
                )
            return data


class ViewerHandler(BaseHTTPRequestHandler):
    worker: CameraWorker

    def log_message(self, format: str, *args) -> None:
        return

    def _send(
        self, status: int, body: bytes, content_type: str, headers: Optional[dict] = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, value: object, status: int = 200) -> None:
        self._send(
            status,
            json.dumps(value, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= 65_536:
            raise ValueError("请求内容为空或过大")
        value = json.loads(self.rfile.read(length))
        if not isinstance(value, dict):
            raise ValueError("请求必须是 JSON 对象")
        return value

    @staticmethod
    def _history_range(query: dict) -> tuple[float, float]:
        now = time.time()
        try:
            start = float(query.get("start", [now - 86_400])[0])
            end = float(query.get("end", [now])[0])
        except (TypeError, ValueError) as exc:
            raise ValueError("时间范围无效") from exc
        if not math.isfinite(start) or not math.isfinite(end) or not start < end:
            raise ValueError("开始时间必须早于结束时间")
        return start, end

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/":
            return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/status":
            return self._json(self.worker.status())
        if path == "/api/config":
            return self._json(self.worker.get_config().to_dict())
        if path.startswith("/api/history/") and path.endswith("/first-frame.png"):
            parts = path.strip("/").split("/")
            if len(parts) != 4 or not parts[2].isascii() or not parts[2].isdigit():
                return self._json({"error": "历史记录编号无效"}, 400)
            image = self.worker.history.first_frame_image(int(parts[2]))
            if image is None:
                return self._json({"error": "此记录没有保存首帧照片，或已删除"}, 404)
            download = urllib.parse.parse_qs(parsed.query).get("download") == ["1"]
            disposition = "attachment" if download else "inline"
            return self._send(200, image["png"], "image/png", {
                "Content-Disposition": f'{disposition}; filename="{image["filename"]}"'
            })
        if path == "/api/history-images.zip":
            try:
                start, end = self._history_range(urllib.parse.parse_qs(parsed.query))
                with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as archive:
                    count = self.worker.history.write_images_zip(start, end, archive)
                    if not count:
                        return self._json({"error": "所选时间内没有已保存的照片"}, 404)
                    length = archive.tell()
                    archive.seek(0)
                    filename = f'hk4117-photos_{datetime.now():%Y-%m-%d_%H-%M-%S}.zip'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(length))
                    self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("X-Photo-Count", str(count))
                    self.end_headers()
                    try:
                        while chunk := archive.read(64 * 1024):
                            self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    return
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
        if path in ("/api/history", "/api/history.csv"):
            try:
                start, end = self._history_range(urllib.parse.parse_qs(parsed.query))
                if path.endswith(".csv"):
                    return self._send(
                        200,
                        self.worker.history.history_csv(start, end),
                        "text/csv; charset=utf-8",
                        {"Content-Disposition": 'attachment; filename="temperature-history.csv"'},
                    )
                return self._json({"samples": self.worker.history.query_samples(start, end)})
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
        if path == "/api/temperature":
            query = urllib.parse.parse_qs(parsed.query)
            try:
                x, y = int(query["x"][0]), int(query["y"][0])
                with self.worker.lock:
                    if self.worker.frame is None:
                        raise CameraError("尚无温度帧")
                    region = self.worker.get_config().measurement_region
                    if region:
                        x0, y0, x1, y1 = region.bounds(self.worker.frame.width, self.worker.frame.height)
                        if not (x0 <= x < x1 and y0 <= y < y1):
                            raise ValueError("此位置在测温范围外")
                    value = self.worker.frame.temperature_at(x, y)
                return self._json({"x": x, "y": y, "temperature": value})
            except (KeyError, ValueError, IndexError, CameraError) as exc:
                return self._json({"error": str(exc)}, 400)
        if path in ("/frame.png", "/snapshot.png"):
            with self.worker.lock:
                body = self.worker.png
            if body is None:
                return self._send(503, b"frame not ready", "text/plain")
            headers = (
                {"Content-Disposition": 'attachment; filename="hk4117-thermal.png"'}
                if path == "/snapshot.png"
                else None
            )
            return self._send(200, body, "image/png", headers)
        if path == "/snapshot.csv":
            with self.worker.lock:
                frame = self.worker.frame
                region = self.worker.get_config().measurement_region
            if frame is None:
                return self._send(503, b"frame not ready", "text/plain")
            return self._send(
                200,
                frame_csv(frame, region),
                "text/csv; charset=utf-8",
                {"Content-Disposition": 'attachment; filename="hk4117-temperatures.csv"'},
            )
        if path.startswith("/static/"):
            requested = (STATIC / path.removeprefix("/static/")).resolve()
            if STATIC.resolve() not in requested.parents or not requested.is_file():
                return self._send(404, b"not found", "text/plain")
            return self._send(
                200,
                requested.read_bytes(),
                mimetypes.guess_type(requested)[0] or "application/octet-stream",
            )
        self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        try:
            if path == "/api/config":
                return self._json({"config": self.worker.update_config(self._read_json())})
            if path == "/api/region":
                raw = self._read_json()
                if "measurement_region" not in raw:
                    raise ValueError("请选择测温范围，或恢复全画面")
                return self._json({"config": self.worker.update_config({"measurement_region": raw["measurement_region"]})})
            if path == "/api/sample-now":
                started = self.worker.sample_now()
                return self._json({"ok": True, "started": started})
            if path == "/api/alarm/ack":
                self.worker.acknowledge_alarm()
                return self._json({"ok": True})
            if path == "/api/alarm/test":
                return self._json({"alarm": self.worker.test_alarm()})
            if path == "/api/history/delete":
                raw = self._read_json()
                try:
                    sample_id = int(raw["id"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError("历史记录编号无效") from exc
                if sample_id <= 0:
                    raise ValueError("历史记录编号无效")
                deleted = self.worker.delete_history_sample(sample_id)
                return self._json({"ok": True, "deleted": 1 if deleted else 0})
            if path == "/api/history/delete-range":
                raw = self._read_json()
                try:
                    start, end = float(raw["start"]), float(raw["end"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError("时间范围无效") from exc
                if not start < end:
                    raise ValueError("开始时间必须早于结束时间")
                deleted = self.worker.delete_history_range(start, end)
                return self._json({"ok": True, "deleted": deleted})
            return self._json({"error": "not found"}, 404)
        except (ValueError, json.JSONDecodeError) as exc:
            return self._json({"error": str(exc)}, 400)


def main() -> None:
    parser = argparse.ArgumentParser(description="HK4117 intermittent temperature monitor")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=4117)
    parser.add_argument(
        "--body-compensation",
        action="store_true",
        help="show screening-compensated body temperature instead of surface temperature",
    )
    parser.add_argument("--open-browser", action="store_true")
    args = parser.parse_args()
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        parser.error("for safety this viewer only binds to the local computer")

    worker = CameraWorker(body_compensation=args.body_compensation)
    worker.start()
    ViewerHandler.worker = worker
    server = ThreadingHTTPServer((args.host, args.port), ViewerHandler)
    atexit.register(worker.stop)

    def shutdown(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"HK4117 monitor: {url}", flush=True)
    if args.open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    finally:
        server.server_close()
        worker.stop()


if __name__ == "__main__":
    main()
