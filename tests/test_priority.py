"""Task-level priority tests using synthetic metrics and no live processes."""
import unittest

from hub.scheduler import DEFAULTS, schedule


METRICS = dict(cpu=dict(logical=6, percent=0),
               memory=dict(total=16, available=16, limit=24, commit=0),
               gpus=[dict(id=0, percent=0, total=8, free=8)])


def task(queued, cpu=1, **options):
    return dict(project_id='same-project', queued=queued, cpu=cpu, ram=1, commit=1,
                requested='auto', status='waiting', gpu=0, vram=0, **options)


class TaskPriorityTests(unittest.TestCase):
    def test_selected_task_starts_before_older_sibling(self):
        older, selected = task(1, cpu=4), task(2, cpu=4, priority=True)
        granted, _ = schedule([older, selected], METRICS, DEFAULTS, now=10)
        self.assertEqual(granted, [selected])
        self.assertFalse(selected.get('priority'))
        self.assertEqual((older['status'], older['position']), ('waiting', 1))

    def test_reserve_until_release_then_grant_remaining_room(self):
        running = task(0, cpu=2)
        running.update(status='running', started=1)
        small, selected = task(1), task(2, cpu=3, priority=True)
        jobs = [running, small, selected]
        granted, _ = schedule(jobs, METRICS, DEFAULTS, now=10)
        self.assertEqual(granted, [])
        self.assertEqual((running['status'], running['started']), ('running', 1))
        self.assertEqual((selected['position'], small['position']), (1, 2))
        self.assertTrue(selected['priority'])
        self.assertIn('优先', small['reason'])
        running['status'] = 'released'
        granted, _ = schedule(jobs, METRICS, DEFAULTS, now=11)
        self.assertEqual(granted, [selected, small])
        self.assertEqual((selected['started'], small['started']), (11, 11))
        self.assertFalse(selected.get('priority'))

    def test_unpin_restores_bypass_for_unrelated_cpu_work(self):
        gpu, cpu = task(1, priority=True, skips=3), task(2)
        gpu.update(gpu=50, vram=1)
        busy = dict(METRICS, gpus=[dict(METRICS['gpus'][0], percent=99)])
        self.assertEqual(schedule([gpu, cpu], busy, DEFAULTS)[0], [])
        gpu['priority'] = False
        self.assertEqual(schedule([gpu, cpu], busy, DEFAULTS)[0], [cpu])
        self.assertEqual((gpu['status'], gpu['position'], gpu['skips']), ('waiting', 1, 3))
