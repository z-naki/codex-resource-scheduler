"""Run with python -B -m unittest discover -s tests -p test_sensors.py."""
import json
import os
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, patch

import psutil

from hub import sensors
from hub.sensors import Sensors, _children, _script


class SmiLoadTests(unittest.TestCase):
    def setUp(self):
        which = patch("hub.sensors.shutil.which", return_value="nvidia-smi.exe")
        run = patch("hub.sensors.subprocess.run")
        self.which = which.start()
        self.addCleanup(which.stop)
        self.run = run.start()
        self.addCleanup(run.stop)

    def test_reads_multiple_devices_including_idle(self):
        self.run.return_value = subprocess.CompletedProcess(
            [], 0, stdout="GPU-b, 100\r\nGPU-a, 0\r\nGPU-c, 47\r\n")
        self.assertEqual(sensors._smi_loads(), {"GPU-a": 0, "GPU-b": 100, "GPU-c": 47})
        self.which.assert_called_with("nvidia-smi")
        self.run.assert_called_once()
        self.assertGreater(self.run.call_args.kwargs["timeout"], 0)

    def test_missing_or_invalid_readings_are_not_idle(self):
        self.run.return_value = subprocess.CompletedProcess(
            [], 0, stdout="GPU-a, N/A\nGPU-b, -1\nGPU-c, 101\nGPU-d,\n, 0\ninvalid\n")
        self.assertEqual(sensors._smi_loads(), {})

    def test_unavailable_command(self):
        self.which.return_value = None
        self.assertEqual(sensors._smi_loads(), {})
        self.run.assert_not_called()

    def test_rejects_failed_command_even_with_partial_output(self):
        def failed(*args, **kwargs):
            result = subprocess.CompletedProcess([], 1, stdout="GPU-a, 0\n")
            if kwargs.get("check"):
                result.check_returncode()
            return result
        self.run.side_effect = failed
        self.assertEqual(sensors._smi_loads(), {})

    def test_ignores_launch_errors_and_timeouts(self):
        for error in (OSError("unavailable"), subprocess.TimeoutExpired("nvidia-smi", 1)):
            with self.subTest(error=type(error).__name__):
                self.run.side_effect = error
                self.assertEqual(sensors._smi_loads(), {})

    def test_fills_only_missing_loads_by_exact_uuid(self):
        cards = [dict(id=2, uuid="GPU-b", percent=None),
                 dict(id=4, uuid="GPU-a", percent=0),
                 dict(id=6, uuid="GPU-d", percent=44),
                 dict(id=8, uuid="GPU-c", percent=None),
                 dict(id=9, uuid="GPU-e", percent=None),
                 dict(id=11, uuid=None, percent=None)]
        loads = {"GPU-a": 85, "GPU-c": 0, "GPU-d": 17, "GPU-b": 62, "GPU-e2": 50}
        self.assertEqual(sensors._fill_gpu_loads(cards, loads), [2, 8])
        self.assertEqual([c["percent"] for c in cards], [62, 0, 44, 0, None, None])
        self.assertEqual(sensors._fill_gpu_loads(cards, loads), [])


class SensorTests(unittest.TestCase):
    def test_sample_and_project_descendants(self):
        sampler = Sensors()
        self.addCleanup(sampler.close)
        proc = subprocess.Popen([sys.executable, "-B", "-c", "import time;time.sleep(20)"])
        try:
            me = os.getpid()
            first = sampler.sample(project_pids=[me])
            second = sampler.sample(project_pids=[me])
            json.dumps(second, allow_nan=False)
            records = {p["pid"]: p for p in second["processes"]}
            self.assertIn(me, records)
            self.assertEqual(records[proc.pid]["ppid"], me)
            self.assertAlmostEqual(records[me]["created"], psutil.Process().create_time(), places=3)
            self.assertIsNone(records[proc.pid]["script"])
            self.assertNotIn("cmdline", records[me])
            self.assertTrue(0 <= records[me]["cpu"] <= 100)
            self.assertLessEqual(first["ts"], second["ts"])
            mem = second["memory"]
            self.assertAlmostEqual(mem["total"], mem["available"] + mem["used"], places=4)
            if os.name == "nt":
                self.assertGreater(mem["commit"], 0)
                self.assertGreaterEqual(mem["limit"], mem["commit"])
                self.assertGreater(records[me]["private"], 0)
            for card in second["gpus"]:
                if card["free"] is not None:
                    self.assertLessEqual(card["free"], card["total"])
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5)

    def test_disconnected_gpu_is_nonfatal_and_retried_later(self):
        sampler = Sensors()
        self.addCleanup(sampler.close)
        gpu = Mock()
        gpu.sample.side_effect = OSError("disconnected")
        sampler._nv = gpu
        sample = sampler.sample()
        self.assertEqual(sample["gpus"], [])
        self.assertTrue(sample["warnings"])
        self.assertGreater(sample["memory"]["available"], 0)
        gpu.close.assert_called_once()
        self.assertGreater(sampler._retry_at, time.monotonic())

    @patch("hub.sensors._smi_loads", new=lambda: {})
    @patch("hub.sensors._Nvidia")
    def test_partial_nvml_reconnect_keeps_snapshot_and_accepts_zero(self, factory):
        sampler = Sensors()
        self.addCleanup(sampler.close)
        gpu = sampler._nv = Mock()
        def reading(load):
            return [dict(id=0, percent=load, free=12, total=16)], {42: {"0": 4}}
        gpu.sample.side_effect = list(map(reading, [None, None, 0, None, None, None]))
        factory.return_value.sample.return_value = reading(0)
        for tick in range(5):
            sampler._gpu_sample(tick, [])
            gpu.close.assert_not_called()
        warnings = []
        self.assertEqual(sampler._gpu_sample(5, warnings), reading(None))
        self.assertTrue(warnings)
        gpu.close.assert_called_once()
        self.assertEqual(sampler._gpu_sample(6, []), reading(0))
        factory.assert_called_once()
        factory.return_value.close.assert_not_called()

    @patch("hub.sensors._smi_loads", new=lambda: {})
    @patch("hub.sensors._Nvidia")
    def test_persistent_partial_gpu_reconnect_is_rate_limited(self, factory):
        sampler = Sensors()
        self.addCleanup(sampler.close)
        old, new = Mock(), Mock()
        factory.side_effect = [old, new]
        old.sample.return_value = new.sample.return_value = (
            [dict(id=0, percent=0, free=0, total=16),
             dict(id=1, percent=42, free=None, total=16)], {})
        for tick in range(32):
            cards, _ = sampler._gpu_sample(tick, [])
            self.assertEqual(cards[0]["percent"], 0)
            self.assertIsNone(cards[1]["free"])
        old.close.assert_called_once()
        new.close.assert_not_called()
        sampler._gpu_sample(32, [])
        new.close.assert_called_once()

    def test_recycled_pid_does_not_pull_in_older_child(self):
        rows = [(1, 0, "root", 90), (2, 1, "old", 20), (3, 1, "new", 99),
                (4, 3, "grandchild", 100), (5, 2, "other", 102)]
        self.assertEqual(_children(rows, [1]), {1, 3, 4})

    def test_only_script_basename_is_exposed(self):
        with patch("hub.sensors.psutil.Process") as fake:
            fake.return_value.cmdline.return_value = ["python", "-u", "dir/start.py", "--secret", "arg"]
            self.assertEqual(_script(10, "python.exe"), "start.py")
            fake.return_value.cmdline.return_value = ["node", "-e", "private.js"]
            self.assertIsNone(_script(20, "node.exe"))
            self.assertIsNone(_script(30, "unrelated.exe"))


if __name__ == "__main__":
    unittest.main()
