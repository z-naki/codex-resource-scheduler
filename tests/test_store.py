"""Deterministic admission tests, using synthetic telemetry and a temporary DB."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from hub.scheduler import TIMEOUT
from hub.store import Problem, Store


def sample():
    return {
        "cpu": dict(logical=8, percent=0),
        "memory": dict(total=32, available=27, used=5, percent=15.625, limit=48, commit=10),
        "gpus": [dict(id=0, uuid="gpu0", total=16, free=15, used=1, percent=0)],
        "processes": [],
    }


class StoreTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "test.sqlite"
        self.now = 1000.0
        self.procs = {}
        probe = patch("hub.store.pid_info", side_effect=self.procs.get)
        probe.start()
        self.addCleanup(probe.stop)
        self.store = Store(self.path, sample(), clock=lambda: self.now)
        self.addCleanup(lambda: self.store.close())
        self.a = self.create("Alpha")
        self.b = self.create("Beta")

    def create(self, name):
        return self.store.project_action(None, "create", {"name": name})

    def request(self, rid, project=None, **resources):
        data = dict(request_id=rid, label=rid, ram=1, cpu=1)
        data.update(resources)
        return self.store.request((project or self.a)["key"], data)

    def job(self, job):
        return next(j for j in self.store.snapshot()["jobs"] if j["id"] == job["id"])

    def release(self, job, project=None):
        return self.store.updatejob((project or self.a)["key"], job["id"], "release", {})

    def error(self, status, method, *args, **kwargs):
        with self.assertRaises(Problem) as caught:
            method(*args, **kwargs)
        self.assertEqual(caught.exception.http, status, str(caught.exception))

    def race(self, fn, count=6):
        gate = Barrier(count, timeout=10)

        def work(i):
            gate.wait()
            return fn(i)

        with ThreadPoolExecutor(max_workers=count) as pool:
            return list(pool.map(work, range(count)))

    def test_atomic_admission_then_fifo(self):
        jobs = self.race(lambda i: self.request(str(i), cpu=3))
        active = [j for j in jobs if j["status"] == "running"]
        queue = [j for j in self.store.snapshot()["jobs"] if j["status"] == "waiting"]
        self.assertEqual(len(active), 2)
        self.assertEqual(sorted(j["position"] for j in queue), [1, 2, 3, 4])
        head = min(queue, key=lambda j: j["position"])
        self.release(active[0])
        self.assertEqual(self.job(head)["status"], "running")
        self.assertEqual(self.store.budget["reserved"]["cpu"], 6)
        self.assertEqual(self.store.budget["tracked"], 2)

    def test_retries_are_idempotent_per_project(self):
        jobs = self.race(lambda _: self.request("same", cpu=3))
        self.assertEqual(len({j["id"] for j in jobs}), 1)
        other = self.request("same", self.b, cpu=3)
        self.assertNotEqual(other["id"], jobs[0]["id"])
        self.release(jobs[0])
        self.assertEqual(self.release(jobs[0])["status"], "released")
        self.assertEqual(self.request("same")["status"], "released")
        self.assertEqual(len(self.store.snapshot()["jobs"]), 2)

    def test_backfill_bounded_for_large_task(self):
        self.store.settings({"bypass": 2})
        holder = self.request("holder", cpu=3)
        big = self.request("large", cpu=5)
        for i in range(2):
            small = self.request(str(i))
            self.assertEqual(small["status"], "running")
            self.release(small)
        self.assertEqual(self.request("late")["status"], "waiting")
        self.release(holder)
        self.assertEqual(self.job(big)["status"], "running")

    def test_blocked_gpu_does_not_stop_cpu(self):
        self.store.settings({"bypass": 0})
        first = self.request("first", gpu=75, vram=4)
        second = self.request("second", gpu=26, vram=2)
        self.assertEqual(second["status"], "waiting")
        self.assertEqual(self.request("cpu")["status"], "running")
        self.release(first)
        self.assertEqual(self.job(second)["device"], 0)

    def test_card_pressure_and_device_selection(self):
        m = sample()
        m["gpus"][0]["percent"] = 98
        m["gpus"].append(dict(id=1, uuid="gpu1", total=12, free=9, used=3, percent=5))
        self.store.update(m)
        blocked = self.request("pinned", gpu=10, vram=1, device=0)
        self.assertEqual(blocked["status"], "waiting")
        self.assertEqual(self.request("auto", gpu=40, vram=5)["device"], 1)
        self.assertEqual(self.request("memory", gpu=5, vram=4, device=1)["status"], "waiting")

    def test_commit_headroom_is_independent_of_free_ram(self):
        m = sample()
        m["memory"]["commit"] = 44
        self.store.update(m)
        job = self.request("commit", ram=1, commit=2)
        self.assertEqual(job["status"], "waiting")
        self.assertEqual(self.store.budget["commit"], 1)
        m["memory"]["commit"] = None
        self.store.update(m)
        self.assertEqual(self.store.budget["commit"], 0)
        self.store.update(sample())
        self.assertEqual(self.job(job)["status"], "running")

    def test_only_measured_process_tree_offsets_reservations(self):
        self.procs[40] = 100.0
        job = self.request("tree", cpu=3, ram=6, commit=6, gpu=40, vram=5, pid=40)
        m = sample()
        m["cpu"]["percent"] = 25
        m["memory"].update(available=23, used=9, commit=14)
        m["gpus"][0].update(free=12, used=4)
        m["processes"] = [
            dict(pid=40, ppid=0, created=100, cpu=12.5, ram=2, private=2, vram=1, gpu_id=0),
            dict(pid=41, ppid=40, created=101, cpu=12.5, ram=2, private=2, vram=2, gpu_id=0),
        ]
        self.store.update(m)
        budget = self.store.budget
        self.assertEqual((budget["cpu"], budget["ram"], budget["commit"]), (3, 18, 29))
        card = budget["gpus"][0]
        self.assertEqual((card["gpu"], card["vram"]), (60, 9))
        self.assertCountEqual(self.job(job)["actual"]["pids"], [40, 41])
        m["processes"][0]["created"] = 100.5
        self.store.update(m)
        self.assertEqual(self.job(job)["actual"]["pids"], [])
        self.assertEqual(self.store.budget["ram"], 14)

    def test_stale_samples_and_pause_prevent_new_grants(self):
        self.now += 13
        job = self.request("stale")
        self.assertTrue(self.store.snapshot()["stale"])
        self.assertEqual(job["status"], "waiting")
        self.store.settings({"paused": True})
        self.store.update(sample())
        self.assertEqual(self.job(job)["status"], "waiting")
        self.store.settings({"paused": False})
        self.assertEqual(self.job(job)["status"], "running")

    def test_enrollment_approval_and_key_rotation(self):
        form = dict(name="Delta", claim="a" * 32)
        pending = self.store.enroll(form)
        self.assertEqual(self.store.enroll(form), pending)
        claim = dict(id=pending["id"], claim=form["claim"])
        self.assertEqual(self.store.claim(claim)["status"], "pending")
        self.error(403, self.store.claim, dict(claim, claim="b" * 32))
        self.store.project_action(pending["id"], "approve", {})
        key = self.store.claim(claim)["key"]
        self.assertEqual(self.store.claim(claim)["key"], key)
        self.assertEqual(self.store.snapshot(key)["me"]["name"], "Delta")
        self.error(403, self.store.claim, claim)
        new = self.store.project_action(pending["id"], "rotate", {})
        self.error(401, self.store.snapshot, key)
        self.assertEqual(self.store.snapshot(new["key"])["me"]["id"], pending["id"])
        self.error(409, self.create, "  Ｄｅｌｔａ  ")

    def test_cross_project_access_and_message_visibility(self):
        job = self.request("private")
        self.error(403, self.release, job, self.b)
        self.assertEqual(self.job(job)["status"], "running")
        self.error(403,self.store.send,self.a["key"],dict(to="Beta", text="hello"))
        self.store.send(None,dict(to="Beta", text="hello"))
        third = self.create("Gamma")
        self.assertEqual(self.store.snapshot(third["key"], True)["messages"], [])
        view = self.store.snapshot(self.b["key"])
        self.assertEqual(self.store.snapshot(self.b["key"], True)["messages"][0]["text"], "hello")
        self.assertNotIn("messages", view)
        self.assertNotIn("metrics", view)
        self.assertNotIn("private", repr(view))
        self.assertEqual(view["jobs"], [])
        self.assertNotIn("key_hash", repr(view))

    def test_revocation_drains_live_pid_and_removes_waiters(self):
        self.procs[71] = 100.0
        running = self.request("live", cpu=6, pid=71)
        waiting = self.request("queued")
        other = self.request("other", self.b)
        self.store.project_action(self.a["project"]["id"], "revoke", {})
        self.error(401, self.request, "denied")
        self.assertEqual(self.job(waiting)["status"], "revoked")
        self.assertEqual(self.job(running)["status"], "running")
        self.assertEqual(self.job(other)["status"], "waiting")
        self.procs.clear()
        self.store.update(sample())
        self.assertEqual(self.job(running)["status"], "expired")
        self.assertEqual(self.job(other)["status"], "running")

    def test_lost_heartbeat_retains_only_matching_live_pid(self):
        self.procs[82] = 101.0
        live = self.request("live", pid=82)
        missing = self.request("missing")
        self.now += TIMEOUT + 1
        self.store.update(sample())
        self.assertTrue(self.job(live)["lost"])
        self.assertEqual(self.job(missing)["status"], "expired")
        self.assertEqual(self.store.pids(), [82])
        self.procs[82] = 999.0
        self.store.update(sample())
        self.assertEqual(self.job(live)["status"], "expired")
        self.assertEqual(self.store.budget["tracked"], 0)

    def test_heartbeats_and_queue_survive_reopen(self):
        first = self.request("first", cpu=6)
        next_job = self.request("waiter", self.b)
        for _ in range(12):
            self.now += 5
            self.store.update(sample())
            for job, grant in [(first, self.a), (next_job, self.b)]:
                self.store.updatejob(grant["key"], job["id"], "beat", {})
        self.store.close()
        self.store = Store(self.path, sample(), clock=lambda: self.now)
        self.assertEqual(self.job(first)["status"], "running")
        self.assertEqual(self.job(next_job)["status"], "waiting")
        self.release(first)
        self.assertEqual(self.job(next_job)["status"], "running")

    def test_invalid_requests_and_settings_rollback(self):
        for fields in (dict(cpu=True), dict(cpu=1.5), dict(ram=-1), dict(gpu=10),
                       dict(vram=2), dict(ram=float("nan")), dict(device="x"), dict(commit=float("inf"))):
            with self.subTest(fields=fields):
                self.error(400, self.request, "bad", **fields)
        for fields in (dict(cpu=7), dict(ram=30), dict(commit=46),
                       dict(gpu=10, vram=16), dict(gpu=1, vram=1, device=9)):
            with self.subTest(fields=fields):
                self.error(422, self.request, "too-big", **fields)
        self.error(400, self.store.settings, {"paused": True, "cpu_keep": 8})
        self.assertFalse(self.store.snapshot()["settings"]["paused"])
        self.assertEqual(self.store.snapshot()["jobs"], [])
        self.assertEqual(self.request("valid")["status"], "running")


if __name__ == "__main__":
    unittest.main()
