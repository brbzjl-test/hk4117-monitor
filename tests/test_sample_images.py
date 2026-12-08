import io
import json
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import urlopen

from hk4117.monitor import HistoryStore, MonitorConfig
from hk4117.protocol import RadiometricFrame
from hk4117.render import render_png
from hk4117.server import CameraWorker, ViewerHandler


def frame_at(timestamp, maximum):
    temperatures = [22.0 + index / 100 for index in range(400)]
    temperatures[210 + int(timestamp) % 100] = maximum
    return RadiometricFrame(20, 20, tuple(temperatures), b"", timestamp)


class SampleImagesTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.data_patch = patch("hk4117.server.DATA", self.directory)
        self.data_patch.start()
        self.addCleanup(self.data_patch.stop)
        self.worker = CameraWorker()
        self.first = frame_at(100, 31.0)
        self.later = frame_at(104, 35.0)

    def add_sample(self, ended_at=105, with_image=True):
        return self.worker.history.add_sample(
            started_at=ended_at - 5,
            ended_at=ended_at,
            average_max=33,
            peak_max=35,
            frame_count=5,
            capture_mode="frmi",
            first_frame_png=render_png(self.first) if with_image else None,
            first_frame_at=self.first.captured_at if with_image else None,
        )

    def test_images_survive_reopen_and_are_deleted_with_their_own_records(self):
        first = self.add_sample()
        second = self.add_sample(ended_at=205)
        legacy = self.add_sample(ended_at=305, with_image=False)
        reopened = HistoryStore(self.worker.history.path)
        self.assertEqual(reopened.first_frame_png(first["id"]), render_png(self.first))
        records = reopened.query_samples(0, 400)
        self.assertEqual(records[0]["image_captured_at"], 100)
        self.assertEqual(records[0]["image_url"], first["image_url"])
        self.assertIsNone(records[2]["image_url"])
        reopened.delete_sample(first["id"])
        self.assertIsNone(reopened.first_frame_png(first["id"]))
        self.assertIsNotNone(reopened.first_frame_png(second["id"]))
        self.assertEqual(reopened.delete_samples(200, 210), 1)
        self.assertIsNone(reopened.first_frame_png(second["id"]))
        self.assertEqual(reopened.latest_sample()["id"], legacy["id"])
        with sqlite3.connect(reopened.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sample_images").fetchone()[0], 0)

    def test_existing_database_is_upgraded_without_losing_history(self):
        path = self.directory / "legacy.sqlite3"
        with sqlite3.connect(path) as db:
            db.executescript("""
                CREATE TABLE samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, started_at REAL NOT NULL,
                    ended_at REAL NOT NULL, average_max REAL NOT NULL, peak_max REAL NOT NULL,
                    frame_count INTEGER NOT NULL, capture_mode TEXT NOT NULL
                );
                INSERT INTO samples VALUES (1, 100, 105, 33, 35, 120, 'frmi');
            """)
        store = HistoryStore(path)
        row = store.latest_sample()
        self.assertEqual(row["average_max"], 33)
        self.assertEqual(row["frame_count"], 120)
        self.assertIsNone(row["image_url"])
        self.assertIsNone(store.first_frame_png(1))

    def test_each_capture_path_saves_first_frame_not_last_or_previous_frame(self):
        config = MonitorConfig(sample_interval_minutes=1, sample_duration_seconds=5)
        self.worker.config_store.save(config)
        self.worker.running = True
        for cycle, high_speed in enumerate((True, False), start=1):
            with self.subTest(high_speed=high_speed):
                elapsed = 0.0
                camera = Mock()

                def capture(*args, **kwargs):
                    nonlocal elapsed
                    elapsed += 1
                    frame = self.first if elapsed == 1 else self.later
                    return (int(elapsed), frame) if high_speed else frame

                camera.wait_temperature_frame.side_effect = capture
                camera.capture_radiometric.side_effect = capture
                self.worker.png = b"stale image from previous sample"
                self.worker.capture_mode = "frmi" if high_speed else "2046"
                with patch("hk4117.server.HK4117", return_value=camera), \
                     patch.object(self.worker, "_prepare_camera", return_value=high_speed), \
                     patch("hk4117.server.time.monotonic", side_effect=lambda: cycle * 1000 + elapsed):
                    self.worker._run_sample(config)
                sample = self.worker.latest_sample
                saved_png = self.worker.history.first_frame_png(sample["id"])
                self.assertEqual(sample["frame_count"], 5)
                self.assertEqual(sample["image_captured_at"], 100)
                self.assertEqual(sample["peak_max"], 35)
                self.assertEqual(saved_png, render_png(self.first))
                self.assertNotEqual(saved_png, self.worker.png)
                self.assertEqual(self.worker.png, render_png(self.later))
                camera.close.assert_called_once()

    def test_photo_http_preview_download_and_missing_image(self):
        sample = self.add_sample()
        legacy = self.add_sample(ended_at=205, with_image=False)
        handler = type("TestViewerHandler", (ViewerHandler,), {"worker": self.worker})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{httpd.server_port}"
        try:
            with urlopen(base + "/api/history?start=0&end=300", timeout=3) as response:
                records = json.load(response)["samples"]
            self.assertEqual(records[0]["image_url"], sample["image_url"])
            for suffix, disposition in (("", "inline"), ("?download=1", "attachment")):
                with urlopen(base + sample["image_url"] + suffix, timeout=3) as response:
                    self.assertEqual(response.headers["Content-Type"], "image/png")
                    self.assertTrue(response.headers["Content-Disposition"].startswith(disposition))
                    self.assertIn(sample["image_filename"], response.headers["Content-Disposition"])
                    self.assertEqual(response.read(), render_png(self.first))
            self.worker.delete_history_sample(sample["id"])
            for sample_id in (sample["id"], legacy["id"], 9999):
                with self.assertRaises(HTTPError) as error:
                    urlopen(base + f"/api/history/{sample_id}/first-frame.png", timeout=3)
                self.assertEqual(error.exception.code, 404)
                error.exception.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)

    def test_bulk_download_filters_range_and_preserves_timestamped_images(self):
        self.add_sample(ended_at=99)
        first = self.add_sample(ended_at=100)
        self.add_sample(ended_at=150, with_image=False)
        second = self.add_sample(ended_at=200)
        self.add_sample(ended_at=201)
        stamp = datetime.fromtimestamp(self.first.captured_at).strftime("%Y-%m-%d_%H-%M-%S")
        expected_names = [f'hk4117_{stamp}_sample-{sample["id"]}.png' for sample in (first, second)]
        handler = type("TestBulkViewer", (ViewerHandler,), {"worker": self.worker})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{httpd.server_port}/api/history-images.zip"
        try:
            with urlopen(base + "?start=100&end=200", timeout=3) as response:
                self.assertEqual(response.headers["Content-Type"], "application/zip")
                self.assertEqual(response.headers["X-Photo-Count"], "2")
                self.assertIn('attachment; filename="hk4117-photos_', response.headers["Content-Disposition"])
                body = response.read()
                self.assertEqual(int(response.headers["Content-Length"]), len(body))
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                self.assertIsNone(archive.testzip())
                self.assertEqual(archive.namelist(), expected_names)
                for name in expected_names:
                    self.assertEqual(archive.read(name), render_png(self.first))
            for query, status in (("start=149&end=151", 404), ("start=300&end=400", 404),
                                  ("start=200&end=100", 400), ("start=nan&end=200", 400),
                                  ("start=0&end=inf", 400)):
                with self.subTest(query=query), self.assertRaises(HTTPError) as error:
                    urlopen(base + "?" + query, timeout=3)
                self.assertEqual(error.exception.code, status)
                self.assertIn("error", json.load(error.exception))
                error.exception.close()
            self.assertEqual(len(self.worker.history.query_samples(0, 300)), 5)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
