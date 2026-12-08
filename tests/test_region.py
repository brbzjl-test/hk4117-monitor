import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from hk4117.monitor import ConfigStore, HistoryStore
from hk4117.protocol import RadiometricFrame
from hk4117.region import MeasurementRegion
from hk4117.render import frame_csv, render_png
from hk4117.server import CameraWorker


REGION = MeasurementRegion(.25, .25, .75, .75)


def make_frame(inside_max=32, captured_at=100):
    # A 100°C object outside the middle 2x2 rectangle must not affect its readings.
    values = (100, 20, 20, 20, 20, 29, 30, 20, 20, 31, inside_max, 20, 20, 20, 20, 20)
    return RadiometricFrame(4, 4, values, b"", captured_at)


class RegionStatsTest(unittest.TestCase):
    def test_excludes_hot_object_and_keeps_sensor_coordinates(self):
        frame = make_frame()
        stats = frame.stats(REGION)
        self.assertEqual((stats["max"], stats["max_x"], stats["max_y"]), (32, 2, 2))
        self.assertEqual((stats["min"], stats["min_x"], stats["min_y"]), (29, 1, 1))
        self.assertEqual((stats["center"], stats["center_x"], stats["center_y"]), (32, 2, 2))
        self.assertEqual(stats["mean"], 30.5)
        self.assertEqual(frame.stats()["max"], 100)
        self.assertEqual(frame_csv(frame, REGION), b"29.000,30.000\n31.000,32.000\n")

    def test_invalid_regions_are_rejected_and_full_frame_normalizes(self):
        for raw in ({}, [], {"x0": 0, "y0": 0, "x1": 0, "y1": 1},
                    {"x0": -.1, "y0": 0, "x1": .5, "y1": .5},
                    {"x0": 0, "y0": 0, "x1": float("nan"), "y1": 1},
                    {"x0": 0, "y0": 0, "x1": float("inf"), "y1": 1},
                    {"x0": False, "y0": 0, "x1": .5, "y1": 1}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                MeasurementRegion.from_dict(raw)
        self.assertIsNone(MeasurementRegion.from_dict({"x0": 0, "y0": 0, "x1": 1, "y1": 1}))

    def test_edge_pixels_and_rounding(self):
        last_pixel = MeasurementRegion(119/120, 159/160, 1, 1)
        self.assertEqual(last_pixel.bounds(120, 160), (119, 159, 120, 160))
        edge = MeasurementRegion(31/120, 9/160, 32/120, 10/160)
        self.assertEqual(edge.bounds(120, 160), (31, 9, 32, 10))

    def test_saved_image_retains_full_view_with_green_region_outline(self):
        frame = RadiometricFrame(120, 160, tuple(20 + i/19200 for i in range(19200)), b"", 100)
        png = render_png(frame, region=REGION)
        with Image.open(io.BytesIO(png)) as image:
            self.assertEqual(image.size, (480, 640))
            self.assertEqual(image.getpixel((120, 300)), (99, 217, 160))


class RegionWorkerTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        data = patch("hk4117.server.DATA", self.directory)
        data.start()
        self.addCleanup(data.stop)
        self.worker = CameraWorker()
        self.worker.phase = "waiting"
        self.worker.update_config({"measurement_region": REGION.to_dict(),
                                   "sample_duration_seconds": 5, "sample_interval_minutes": 1,
                                   "danger_alarm_c": 34, "instant_alarm_c": 38})
        self.clock = 1000.0

    def sample(self, high_speed=True, inside_max=32):
        config = self.worker.get_config()
        self.worker.running = True
        camera = Mock()

        def capture(*args, **kwargs):
            self.clock += 1
            frame = make_frame(inside_max, self.clock)
            return (int(self.clock), frame) if high_speed else frame

        def prepare(*args):
            self.worker.capture_mode = "frmi" if high_speed else "2046"
            self.worker.phase = "sampling"
            return high_speed

        camera.wait_temperature_frame.side_effect = capture
        camera.capture_radiometric.side_effect = capture
        with patch("hk4117.server.HK4117", return_value=camera), \
             patch.object(self.worker, "_prepare_camera", side_effect=prepare), \
             patch("hk4117.server.time.monotonic", side_effect=lambda: self.clock):
            self.worker._run_sample(config)
        self.assertIsNone(self.worker.error)
        self.worker.phase = "waiting"

    def test_both_capture_paths_use_roi_for_history_photos_and_alarms(self):
        for mode in (True, False):
            with self.subTest(high_speed=mode), patch.object(self.worker, "_trigger_alarm") as alarm:
                self.sample(high_speed=mode)
                sample = self.worker.latest_sample
                self.assertEqual(sample["average_max"], 32)
                self.assertEqual(sample["peak_max"], 32)
                self.assertEqual(sample["measurement_region"], REGION.to_dict())
                self.assertEqual(sample["region_revision"], 1)
                saved_png = self.worker.history.first_frame_png(sample["id"])
                self.assertEqual(saved_png, render_png(make_frame(), region=REGION))
                alarm.assert_not_called()

    def test_in_region_instant_alarm_and_two_consecutive_danger_samples(self):
        with patch.object(self.worker, "_trigger_alarm") as alarm:
            self.sample(inside_max=35)
            alarm.assert_not_called()
            self.sample(inside_max=35)
            self.assertEqual(alarm.call_args.args[0], "danger")
            self.assertEqual(alarm.call_args.args[1], 35)
            alarm.reset_mock()
            self.sample(inside_max=40)
            alarm.assert_called_once()
            self.assertEqual(alarm.call_args.args[0:2], ("instant", 40))

    def test_region_change_resets_streak_and_restoring_region_starts_fresh(self):
        with patch.object(self.worker, "_trigger_alarm") as alarm:
            self.sample(inside_max=35)
            self.assertEqual(self.worker.danger_streak, 1)
            self.worker.update_config({"measurement_region": None})
            self.assertEqual(self.worker.danger_streak, 0)
            self.assertEqual(self.worker.frame_stats["max"], 100)
            self.worker.update_config({"measurement_region": REGION.to_dict()})
            self.assertEqual(self.worker.danger_streak, 0)
            self.assertEqual(self.worker.frame_stats["max"], 35)
            self.sample(inside_max=35)
            self.assertEqual(self.worker.danger_streak, 1)
            alarm.assert_not_called()
        self.assertEqual(self.worker.history.query_samples(0, 1e12)[0]["region_revision"], 1)
        self.assertEqual(self.worker.latest_sample["region_revision"], 3)

    def test_persistence_other_settings_and_sampling_lock(self):
        self.worker.update_config({"sample_interval_minutes": 15})
        loaded = ConfigStore(self.directory / "monitor_config.json").get()
        self.assertEqual(loaded.measurement_region, REGION)
        self.assertEqual(loaded.region_revision, 1)
        self.worker.phase = "sampling"
        with self.assertRaisesRegex(ValueError, "本轮正在采样"):
            self.worker.update_config({"measurement_region": None})
        self.assertEqual(self.worker.get_config(), loaded)
        self.worker.phase = "manual"
        self.worker._publish(make_frame(), track_sample=False)
        self.assertEqual(self.worker.status()["max"], 32)
        self.worker.update_config({"measurement_region": None})
        self.assertEqual(self.worker.status()["max"], 100)

    def test_history_csv_and_database_keep_the_original_region(self):
        self.sample()
        store = HistoryStore(self.worker.history.path)
        self.worker.update_config({"measurement_region": None})
        self.assertEqual(store.latest_sample()["measurement_region"], REGION.to_dict())
        exported = store.history_csv(0, 1e12).decode("utf-8-sig")
        self.assertIn("measurement_region", exported)
        self.assertIn("0.25", exported)


if __name__ == "__main__":
    unittest.main()
