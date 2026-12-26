"""Run with python -B -m unittest discover -s tests -p test_sensors.py."""
import json
import os
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, patch

import psutil

from hub.sensors import Sensors, _children, _script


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
