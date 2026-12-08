import tempfile
import unittest
from pathlib import Path

from hk4117.monitor import HistoryStore, MonitorConfig


class MonitorConfigTest(unittest.TestCase):
    def test_accepts_default_schedule(self):
        config = MonitorConfig.from_dict({})
        self.assertEqual(config.mode, "automatic")
        self.assertEqual(config.sample_interval_minutes, 30.0)
        self.assertEqual(config.sample_duration_seconds, 60)
        self.assertEqual(config.danger_alarm_c, 37.0)

    def test_rejects_instant_threshold_below_danger(self):
        with self.assertRaises(ValueError):
            MonitorConfig.from_dict({"danger_alarm_c": 38, "instant_alarm_c": 37})


class HistoryStoreTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.store = HistoryStore(Path(self.temporary.name) / "history.sqlite3")

    def tearDown(self):
        self.temporary.cleanup()

    def test_history_and_consecutive_threshold(self):
        for index, average in enumerate((30.0, 35.5, 36.0)):
            self.store.add_sample(
                started_at=index * 10,
                ended_at=index * 10 + 5,
                average_max=average,
                peak_max=average + 1,
                frame_count=10,
                capture_mode="frmi",
            )
        self.assertEqual(self.store.consecutive_at_or_above(35.0), 2)
        self.assertEqual(len(self.store.query_samples(0, 100)), 3)
        self.assertIn(b"average_max_c", self.store.history_csv(0, 100))

    def test_alarm_acknowledgement(self):
        alarm = self.store.add_alarm("instant", 39.0, "test")
        self.assertEqual(self.store.latest_unacknowledged_alarm()["id"], alarm["id"])
        self.store.acknowledge_alarm(alarm["id"])
        self.assertIsNone(self.store.latest_unacknowledged_alarm())

    def test_delete_single_sample_and_time_range(self):
        samples = []
        for index in range(3):
            samples.append(
                self.store.add_sample(
                    started_at=index * 10,
                    ended_at=index * 10 + 5,
                    average_max=30 + index,
                    peak_max=31 + index,
                    frame_count=10,
                    capture_mode="frmi",
                )
            )
        self.assertTrue(self.store.delete_sample(samples[1]["id"]))
        self.assertFalse(self.store.delete_sample(samples[1]["id"]))
        self.assertEqual(self.store.delete_samples(0, 6), 1)
        self.assertEqual([row["id"] for row in self.store.query_samples(0, 100)], [samples[2]["id"]])


if __name__ == "__main__":
    unittest.main()
