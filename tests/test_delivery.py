"""In-memory store and fake CLI only. No session lookup or actual delivery."""
import os
import subprocess
import unittest
from unittest.mock import patch

from hub import delivery
from hub.store import Problem, Store


THREAD = '11111111-1111-4111-8111-111111111111'
OTHER = '22222222-2222-4222-8222-222222222222'
METRICS = dict(cpu=dict(logical=6, percent=0), gpus=[],
               memory=dict(total=16, available=16, limit=24, commit=0))


class DeliveryStoreTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('hub.store.lookup', return_value=''))
        self.dispatch = self.enterContext(patch('hub.store.dispatch', return_value=('queued', '已入队')))
        self.enterContext(patch('hub.delivery.subprocess.run', side_effect=AssertionError('unexpected CLI')))
        self.db = Store(':memory:', METRICS, clock=lambda: 1000)
        self.addCleanup(self.db.close)
        grant = self.db.project_action(None, 'create', dict(name='甲', thread_id=THREAD))
        self.key = grant['key']
        self.target = grant['project']['id']
        self.payload = dict(project_id=self.target, request_id='a' * 32, text='  测试消息  ')

    def test_one_bound_target_and_idempotent_submission(self):
        other = self.db.project_action(None, 'create', dict(name='乙', thread_id=OTHER))['project']['id']
        during = []

        def submit(thread, text):
            # Replay the same request while the first submission has no receipt.
            during.append(self.db.deliver(self.payload))
            return 'queued', '已入队'

        self.dispatch.side_effect = submit
        row = self.db.deliver(self.payload)
        self.assertEqual(during[0]['delivery'], 'sending')
        self.assertEqual(row['delivery'], 'queued')
        self.assertEqual((row['sender'], row['from'], row['receiver']), ('admin', '来自控制台 User', self.target))
        self.assertEqual(self.db.deliver(self.payload), row)
        for change in (dict(project_id=other), dict(text='不同内容')):
            with self.assertRaises(Problem) as caught:
                self.db.deliver(dict(self.payload, **change))
            self.assertEqual(caught.exception.http, 409)
        self.assertEqual(len(self.db.state['messages']), 1)
        self.dispatch.assert_called_once_with(THREAD, '测试消息')

    def test_refuse_unapproved_revoked_unbound_and_broadcast_targets(self):
        pending = self.db.enroll(dict(name='待批准', thread_id=OTHER, claim='c' * 32))['id']
        unbound = self.db.project_action(None, 'create', dict(name='无会话'))['project']['id']
        self.db.project_action(self.target, 'revoke', {})
        for target, expected in ((pending, 403), (self.target, 403), (unbound, 400), ('*', 404)):
            with self.subTest(target=target), self.assertRaises(Problem) as caught:
                self.db.deliver(dict(self.payload, project_id=target))
            self.assertEqual(caught.exception.http, expected)
        for bad in (dict(request_id=''), dict(text='  '), dict(text='文' * (delivery.LIMIT + 1))):
            with self.assertRaises(Problem):
                self.db.deliver(dict(self.payload, **bad))
        self.dispatch.assert_not_called()
        self.assertEqual(self.db.state['messages'], [])

    def test_receipt_warning_failure_or_uncertain_is_not_retried(self):
        self.dispatch.side_effect = [('queued_warning', '待唤醒'), ('failed', '找不到会话'), OSError()]
        for number, outcome in enumerate(('queued_warning', 'failed', 'unknown'), 1):
            request = dict(self.payload, request_id=str(number) * 32)
            result = self.db.deliver(request)
            self.assertEqual(result['delivery'], outcome)
            self.assertTrue(result['detail'])
            self.assertEqual(self.db.deliver(request), result)
            self.assertEqual(self.dispatch.call_count, number)

    def test_priority_is_admin_only_and_per_task(self):
        self.db.settings({'paused': True})
        a, b = [self.db.request(self.key, dict(request_id=label, label=label, cpu=1, ram=1))['id']
                for label in ('first', 'second')]
        with self.assertRaises(Problem):
            self.db.updatejob(self.key, a, 'prioritize', {})
        self.db.updatejob(None, a, 'prioritize', {})
        self.db.updatejob(None, b, 'prioritize', {})
        jobs = {j['id']: j for j in self.db.state['jobs']}
        self.assertEqual([j['id'] for j in jobs.values() if j.get('priority')], [b])
        self.assertEqual((jobs[b]['position'], jobs[a]['position']), (1, 2))
        self.db.updatejob(None, b, 'unprioritize', {})
        self.assertEqual((jobs[a]['position'], jobs[b]['position']), (1, 2))
        self.dispatch.assert_not_called()


class DeliveryCommandTests(unittest.TestCase):
    def setUp(self):
        self.exe = 'X:/mock executable/codex.exe'
        self.cli = self.enterContext(patch('hub.delivery.cli', return_value=self.exe))
        self.run = self.enterContext(patch('hub.delivery.subprocess.run'))
        self.enterContext(patch.dict(os.environ, {
            'CODEX_THREAD_ID': OTHER, 'CODEX_SESSION_ID': 'fake', 'CODEX_HUB_URL': 'fake',
            'CODEX_MCP_DUMMY': 'fake', 'CODEX_APP_TOOLS_DUMMY': 'fake',
            'CODEX_TOOL_CALL_ID': 'fake', 'PATH': 'fake-path',
        }, clear=True))

    def test_exact_prefix_single_argv_target_and_no_shell(self):
        text = '多行 "文字" && --thread\n保留原文'
        self.run.return_value = subprocess.CompletedProcess([], 0, b'ok', b'')
        self.assertEqual(delivery.dispatch(THREAD, text)[0], 'queued')
        self.run.assert_called_once_with(
            [self.exe, 'queue', '--thread', THREAD, '--message', '【来自控制台 User】\n' + text, '--resume'],
            cwd=delivery.ROOT, env={'PATH': 'fake-path'}, shell=False,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=32)

    def test_invalid_or_missing_target_never_launches(self):
        for thread, text in (('*', '文字'), (None, '文字'), (THREAD, ' '), (THREAD, '字' * 1201)):
            self.assertEqual(delivery.dispatch(thread, text)[0], 'failed')
        self.cli.assert_not_called()
        self.cli.return_value = None
        self.assertEqual(delivery.dispatch(THREAD, '文字')[0], 'failed')
        self.run.assert_not_called()

    def test_cli_outcomes_never_resubmit(self):
        for i, (response, expected) in enumerate([
            (subprocess.CompletedProcess([], 0, b'', b'WARN failed to resume'), 'queued_warning'),
            (subprocess.CompletedProcess([], 1, b'thread not found', b''), 'failed'),
            (subprocess.CompletedProcess([], 1, b'', b'unrecognized subcommand'), 'failed'),
            (subprocess.CompletedProcess([], 1, b'', b'unexpected result'), 'unknown'),
            (subprocess.TimeoutExpired('mock', 32), 'unknown'),
            (OSError(), 'failed'),
        ], 1):
            with self.subTest(expected=expected):
                self.run.side_effect = [response]
                state, detail = delivery.dispatch(THREAD, '文字')
                self.assertEqual(state, expected)
                self.assertTrue(detail)
                self.assertEqual(self.run.call_count, i)
