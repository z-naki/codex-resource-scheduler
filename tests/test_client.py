"""Run with python -B -m unittest discover -s tests -p test_client.py."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

import client


AVAILABILITY = dict(cpu=3, ram=8, commit=9, gpus=[dict(id=0, gpu=35, vram=2)],
                    running=2, waiting=1)


@unittest.skipUnless(os.name == 'nt', 'DPAPI is Windows-only')
class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.claim = None
        self.status = 'pending'
        self.enrollment = {}
        self.me = {}
        self.gets = []
        self.legacy = False
        self.key = 'dummy-for-test-only-' + 'K' * 32
        self.project = '本机模拟项目'
        self.enrollments = 0
        self.bodies = []
        self.protocol = {'version': '1.0', 'rules': ['测试协商规则'], 'types': {}}
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, http_status=200, **data):
                self.send_response(http_status)
                self.end_headers()
                self.wfile.write(json.dumps(data, ensure_ascii=False).encode())

            def do_GET(self):
                server.gets.append(self.path)
                if self.headers.get('X-Hub-Protocol') != '1.0':
                    self.reply(400, error='需协议版本')
                elif self.path == '/api/protocol' and 'Authorization' not in self.headers:
                    self.reply(**server.protocol)
                elif self.path == '/api/me' and server.legacy:
                    self.reply(404, error='旧服务')
                elif (server.status == 'approved' and self.path in ('/api/me', '/api/status') and
                        self.headers.get('Authorization') == 'Bearer ' + server.key):
                    self.reply(me={'name': server.project, 'id': 'test', **server.me})
                else:
                    self.reply(401, error='密钥无效', code='unauthorized')

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if self.headers.get('X-Hub-Protocol') != '1.0':
                    self.reply(400, error='需协议版本')
                elif self.path == '/api/enroll':
                    server.enrollments += 1
                    server.enrollment = body
                    server.claim = body['claim']
                    self.reply(id='test', status='pending')
                elif self.path == '/api/claim' and server.claim == body['claim']:
                    if server.status == 'deleted':
                        self.reply(404, error='项目不存在', code='not_found')
                    elif server.status == 'approved':
                        self.reply(status='approved', key=server.key)
                    else:
                        self.reply(status=server.status)
                elif self.headers.get('Authorization') == 'Bearer ' + server.key:
                    server.bodies.append((self.path, body))
                    if self.path == '/api/jobs/job/resize' and body.get('cpu', 0) > 2:
                        self.reply(409, error='扩容暂未获准', code='conflict')
                    elif self.path == '/api/jobs/job/resize':
                        self.reply(id='job', status='running', **body)
                    elif self.path == '/api/jobs/old/resize':
                        self.reply(id='old', status='released')
                    elif self.path == '/api/intent':
                        self.reply(id=1, text='已记录', availability=dict(AVAILABILITY, project='其他会话'))
                    elif self.path == '/api/negotiate':
                        self.reply(sent=bool(body), reason='已协商' if body else '无需协商', other='不应显示')
                    else:
                        self.reply(404, error='未知接口')
                else:
                    self.reply(403, error='无效', code='invalid_claim')

        httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(httpd.server_close)
        threading.Thread(target=httpd.serve_forever, args=(.02,), daemon=True).start()
        self.addCleanup(httpd.shutdown)
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=Path(__file__).parent))
        self.enterContext(patch.dict(os.environ, CODEX_HUB_CLIENT_DIR=folder,
                                     CODEX_HUB_URL=f'http://127.0.0.1:{httpd.server_port}'))

    def join(self, *flags):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = client.main(['join', '--project', self.project, '--json', *flags])
        self.assertNotIn(self.key, out.getvalue())
        self.assertNotIn(self.claim, out.getvalue())
        data = json.loads(out.getvalue())
        if code == 0:
            self.assertEqual(data['protocol'], self.protocol)
        return code, data['status']

    def test_approval_and_revocation(self):
        self.assertEqual(self.join(), (3, 'pending'))
        self.assertNotIn('thread_id', self.enrollment)
        self.assertEqual(self.join('--renew'), (3, 'pending'))
        path = client.ResourceClient(self.project).path
        self.assertNotIn(self.claim.encode(), path.read_bytes())
        self.status = 'approved'
        self.assertEqual(self.join(), (0, 'approved'))
        self.assertNotIn(self.key.encode(), path.read_bytes())
        self.assertEqual(self.join('--renew'), (0, 'approved'))
        self.assertNotIn('/api/status', self.gets)
        self.legacy = True
        self.assertEqual(self.join(), (0, 'approved'))
        self.assertEqual(self.gets[-3:], ['/api/me', '/api/status', '/api/protocol'])
        self.status = 'revoked'
        self.assertEqual(self.join(), (4, 'revoked'))
        self.assertEqual(self.enrollments, 1)
        self.assertEqual(self.join('--renew'), (3, 'pending'))
        self.assertEqual(self.enrollments, 2)

    def test_thread_title_rename_and_per_thread_cache(self):
        tid = '01234567-89ab-4def-8abc-0123456789ab'
        other = '11111111-89ab-4def-8abc-0123456789ab'
        lookup = Mock(return_value='示例项目')
        self.enterContext(patch.dict(sys.modules, {'hub.titles': SimpleNamespace(lookup=lookup)}))
        self.enterContext(patch.dict(os.environ, CODEX_THREAD_ID=tid))

        def auto_join(expected):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                self.assertEqual(client.main(['join', '--json']), expected, out.getvalue())
            return json.loads(out.getvalue())

        self.assertEqual(auto_join(3)['name'], '示例项目')
        self.assertEqual(self.enrollment['thread_id'], tid)
        self.assertEqual(self.enrollment['name'], '示例项目')
        original = client.ResourceClient().path
        lookup.return_value = '更名项目'
        self.status = 'approved'
        self.me = dict(name='示例项目', display_name='更名项目', thread_id=tid)
        self.assertEqual(auto_join(0)['name'], '更名项目')
        lookup.return_value = ''
        self.assertEqual(client.ResourceClient().project, 'Codex-01234567')
        self.assertEqual(auto_join(0)['name'], '更名项目')
        self.assertEqual(client.ResourceClient().path, original)
        self.assertEqual(self.enrollments, 1)
        self.assertNotEqual(client.ResourceClient('示例项目').path, original)
        self.assertNotEqual(client.ResourceClient('thread:' + tid).path, original)
        self.assertEqual(lookup.call_args.args, (tid,))
        os.environ['CODEX_THREAD_ID'] = other
        lookup.return_value = '更名项目'
        self.assertNotEqual(client.ResourceClient().path, original)
        with patch.object(sys.stdin, 'isatty', return_value=True), \
                patch.object(client.getpass, 'getpass', return_value=self.key):
            with self.assertRaises(client.HubError):
                client.ResourceClient().set_key()
            self.me['thread_id'] = other
            self.assertEqual(client.ResourceClient().set_key()['name'], '更名项目')
        self.assertEqual(auto_join(0)['status'], 'approved')
        lookup.return_value = '长' * 130
        self.assertEqual(len(client.ResourceClient().project), 120)
        os.environ.pop('CODEX_THREAD_ID')
        with self.assertRaisesRegex(client.HubError, '--project'):
            client.ResourceClient()
        self.assertEqual(client.ResourceClient('示例项目').project, '示例项目')
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(client.main(['protocol']), 0)

    def test_deleted_pending_request(self):
        self.assertEqual(self.join(), (3, 'pending'))
        self.status = 'deleted'
        self.assertEqual(self.join(), (4, 'revoked'))
        self.assertEqual(self.join('--renew'), (3, 'pending'))
        self.assertEqual(self.enrollments, 2)

    def test_protocol_plan_message_resize(self):
        def command(cmd, *flags, expected=0):
            out = io.StringIO()
            options = [] if cmd == 'protocol' else ['--project', self.project]
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = client.main([cmd, '--json', *options, *flags])
            self.assertEqual(code, expected, out.getvalue())
            self.assertNotIn(self.key, out.getvalue())
            return json.loads(out.getvalue())

        self.assertEqual(command('protocol'), self.protocol)
        self.status = 'approved'
        with patch.object(sys.stdin, 'isatty', return_value=True), \
                patch.object(client.getpass, 'getpass', return_value=self.key):
            self.assertEqual(command('set-key')['protocol'], self.protocol)
        plan = command('plan', '--gpu', '30', '--minutes', '20')
        self.assertEqual(plan['availability'], AVAILABILITY)
        self.assertNotIn('/api/status', self.gets)
        command('plan', '--ram', '5', '--cpu', '2', '--minutes', '10', '--label', '转换')
        command('plan', '--gpu', '0', '--minutes', '10', expected=2)
        command('send', '--to', '另一个项目', '--text', '已调整', expected=2)
        command('send', '--to', '*', '--text', '可以开始', '--job', 'job', expected=2)
        self.assertEqual(command('negotiate'), {'sent': False, 'reason': '无需协商'})
        self.assertEqual(command('negotiate', '--job', 'job'), {'sent': True, 'reason': '已协商'})
        command('resize', '--job', 'job', '--cpu', '2', '--gpu', '30')
        conflict = command('resize', '--job', 'job', '--cpu', '4', expected=2)
        self.assertEqual(conflict['code'], 'conflict')
        ended = command('resize', '--job', 'old', '--cpu', '1', expected=2)
        self.assertEqual(ended['code'], 'not_running')
        self.assertEqual(self.bodies, [
            ('/api/intent', {'gpu': 30, 'minutes': 20}),
            ('/api/intent', {'ram': 5, 'cpu': 2, 'minutes': 10, 'label': '转换'}),
            ('/api/negotiate', {}),
            ('/api/negotiate', {'job': 'job'}),
            ('/api/jobs/job/resize', {'cpu': 2, 'gpu': 30}),
            ('/api/jobs/job/resize', {'cpu': 4}),
            ('/api/jobs/old/resize', {'cpu': 1}),
        ])


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(client, 'INTERVAL', .02))
        self.hub = Mock()
        self.running = dict(id='job', status='running', device=2, gpu_uuid='GPU-test-uuid',
                            cpu=1, ram=1, commit=2.5, gpu=20, vram=1)
        self.waiting = dict(id='job', status='waiting', position=2)
        self.released = dict(id='job', status='released')

    def lease(self, **kwargs):
        return client.Lease(self.hub, cpu=2, ram=1.5, label='测试', **kwargs)

    def test_status_drops_other_projects_and_messages(self):
        old = dict(me=dict(id='mine', name='当前项目'), budget=AVAILABILITY,
                   jobs=[dict(self.running, project_id='mine', label='自己的任务',
                              notices=[{'text': '其他会话'}]),
                         dict(self.waiting, project_id='other', label='其他会话')],
                   projects=[{'name': '其他会话'}], messages=[{'text': '其他会话'}],
                   events=['其他会话'], metrics={'processes': ['其他会话']})
        with patch.object(client.ResourceClient, 'request', return_value=old) as call:
            for options in ([], ['--json']):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(client.main(['status', '--project', '当前项目', *options]), 0)
                call.assert_called_with('/api/status')
                self.assertNotIn('其他会话', out.getvalue())
                self.assertIn('自己的任务', out.getvalue())
            data = json.loads(out.getvalue())
            self.assertEqual((data['running'], data['waiting']), (1, 1))
            self.assertNotIn('messages', data)
            updated = dict(old, running=6, waiting=7, paused=True, stale=True)
            call.return_value = updated
            status = client.ResourceClient('当前项目').status()
            self.assertEqual((status['running'], status['waiting']), (6, 7))
            self.assertTrue(status['paused'] and status['stale'])
            call.return_value = {'messages': [
                {'kind': 'message', 'sender': 'peer', 'text': '普通广播'},
                {'kind': 'plan', 'sender': 'peer', 'text': '已释放'},
                {'kind': 'negotiation', 'active': False, 'text': '已过期'},
                {'kind': 'negotiation', 'text': '需要协商'},
                {'sender': 'admin', 'text': '管理员留言'},
            ]}
            for options in ([], ['--json']):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(client.main(['messages', '--project', '当前项目', *options]), 0)
                call.assert_called_with('/api/messages')
                for text in ('需要协商', '管理员留言'):
                    self.assertIn(text, out.getvalue())
                for text in ('普通广播', '已释放', '已过期'):
                    self.assertNotIn(text, out.getvalue())

    def test_old_server_cannot_receive_free_text_or_broadcast_a_plan(self):
        with patch.object(client.ResourceClient, 'request') as call:
            hub = client.ResourceClient('项目')
            with self.assertRaisesRegex(client.HubError, '已停止项目间自由留言'):
                hub.send('*', '进度')
            out = io.StringIO()
            with contextlib.redirect_stderr(out), patch.dict(os.environ, CODEX_THREAD_ID=''):
                self.assertEqual(client.main(['send', '--to', '*', '--text', '进度']), 2)
            self.assertIn(client.SEND_DISABLED, out.getvalue())
            call.assert_not_called()
            call.side_effect = client.HubError('旧版', 'not_found', 404)
            with self.assertRaises(client.HubError):
                hub.plan(minutes=20, gpu=30)
            call.assert_called_once_with('/api/intent', {'minutes': 20, 'gpu': 30})
            call.reset_mock()
            result = client.ResourceClient('A').negotiate()
            self.assertFalse(result['sent'])
            self.assertIn('继续自动排队',result['reason'])
            call.assert_called_once_with('/api/negotiate', {})

    def test_only_initial_request_reports_availability(self):
        unrelated = dict(notices=[dict(id=1, text='其他会话')], waiting_peers=[dict(id='other')],
                         availability=dict(AVAILABILITY, label='其他会话'))
        self.hub.request.side_effect = [
            dict(self.waiting, **unrelated), dict(self.waiting, **unrelated),
            dict(self.running, **unrelated), self.released,
        ]
        with self.lease() as lease:
            self.assertNotIn('notices', lease.job)
            self.assertNotIn('waiting_peers', lease.job)
        events = self.hub.notify.call_args_list
        self.assertEqual([e.args[0] for e in events], ['availability', 'waiting', 'running', 'release'])
        self.assertEqual(events[0].kwargs['availability'], AVAILABILITY)
        self.assertNotIn('其他会话', repr(events))
        self.assertTrue(all(c.args[0].startswith('/api/jobs') for c in self.hub.request.call_args_list))
        self.hub.request.side_effect = [dict(self.waiting, **unrelated), dict(id='job', status='cancelled')]
        self.assertEqual(lease._beat(), 'waiting')
        self.assertEqual(lease._beat(), 'cancelled')
        self.assertEqual(self.hub.notify.call_count, 4)

    def test_queue_logs_only_changed_causes_at_most_once_per_minute(self):
        # Simulate a long queue without waiting in real time. No notifications
        # should be generated merely because the 60-second interval elapsed.
        now = 0
        events = []

        def advance(seconds):
            nonlocal now
            now += seconds

        def waiting(reason, pos):
            return dict(self.waiting, reason=reason, position=pos)

        def notify(event, message, **details):
            events.append((now, event, message))

        self.hub.notify.side_effect = notify
        self.hub.request.side_effect = [
            waiting('CPU不足，需要 4 核，可分配 1 核', 8),  # t=0
            waiting('CPU不足，需要 4 核，可分配 2 核', 7),
            waiting('内存不足，需要 8 GiB，可分配 3.6 GiB', 6),
            waiting('内存不足，需要 8 GiB，可分配 3.9 GiB', 5),  # t=60
            *[waiting('管理员已暂停放行新任务', 4)] * 6,  # t=80..180
            waiting('GPU 0 显存不足，可分配 1.6 GiB；CPU不足', 3),  # t=200
            waiting('CPU不足；GPU 1 显存不足，可分配 2.2 GiB', 3),
            waiting('CPU不足；GPU 1 显存不足，可分配 2.4 GiB', 2),
            waiting('CPU不足；GPU 0 显存不足，可分配 2.6 GiB', 1),
            *[client.HubError('暂时断开', 'offline')] * 4,  # t=280..340
            waiting('GPU 0 计算份额不足，需要 40%，尚余 35%', 1),
            self.running, self.released,
        ]
        clock = SimpleNamespace(sleep=advance, monotonic=lambda: now)
        with patch.object(client, 'time', clock), patch.object(client, 'INTERVAL', 20):
            with self.lease():
                pass
        self.assertEqual([(t, kind) for t, kind, _ in events], [
            (0, 'waiting'), (60, 'waiting'), (120, 'waiting'), (200, 'waiting'),
            (280, 'offline'), (360, 'waiting'), (380, 'running'), (380, 'release'),
        ])
        self.assertIn('位置 8', events[0][2])
        self.assertIn('CPU不足', events[0][2])
        self.assertIn('3.9 GiB', events[1][2])
        self.assertIn('暂停', events[2][2])

    def test_invalid_input(self):
        for args in ({'gpu': 12}, {'vram': 2}, {'exclusive': True}, {'gpu': 20.5, 'vram': 2},
                     {'min_cpu': 3}, {'min_ram': 1.6}, {'min_commit': 0},
                     {'min_gpu': 0, 'gpu': 100, 'vram': 2}, {'min_vram': .009, 'gpu': 30, 'vram': 2},
                     {'exclusive': True, 'min_gpu': 99, 'vram': 2},
                     {'gpu': 35, 'exclusive': True, 'vram': 2}, {'commit': float('nan')}):
            with self.assertRaises(client.HubError):
                self.lease(**args)
        with patch.dict(os.environ, CODEX_HUB_URL='http://127.0.0.1@other.example:123'):
            with self.assertRaises(client.HubError):
                client.ResourceClient('测试')
        self.hub.request.assert_not_called()

    def test_elastic_limits_and_resize(self):
        self.assertNotIn('minimum', self.lease().payload)
        self.assertEqual(self.lease(min_ram=1).payload['minimum'], {'ram': 1, 'commit': 1})
        self.assertEqual(self.lease(commit=3, min_ram=1).payload['minimum'], {'ram': 1})
        self.assertEqual(self.lease(gpu=30, vram=3, min_gpu=15).payload['minimum'], {'gpu': 15})
        self.hub.request.side_effect = [self.running, self.running, self.released]
        self.hub.resize.return_value = dict(self.running, gpu=15)
        with self.lease(gpu=30, vram=3, min_gpu=15) as lease:
            self.assertEqual(lease.resize(gpu=15)['gpu'], 15)
            self.hub.resize.assert_called_once_with('job', gpu=15)
        with self.assertRaises(client.HubError):
            lease.resize(gpu=20)

    def test_context_releases_on_failure(self):
        self.hub.request.side_effect = [self.running, self.running, self.released]
        with self.assertRaises(ArithmeticError):
            with self.lease(exclusive=True, vram=3) as lease:
                self.assertEqual(lease.payload['gpu'], 100)
                self.assertEqual(lease.payload['commit'], 1.5)
                self.assertEqual(lease.device, 2)
                raise ArithmeticError
        self.hub.request.assert_called_with('/api/jobs/job/release', {'result': 'failed'})

    def test_cancel_and_timeout_never_start(self):
        with patch.object(client.subprocess, 'Popen') as popen:
            self.hub.request.side_effect = [self.waiting, self.released]
            with self.assertRaisesRegex(client.HubError, '超时'):
                self.lease(wait=0).execute(['unused'])
            self.hub.request.assert_called_with('/api/jobs/job/release', {'result': 'cancelled'})
            self.hub.request.side_effect = [self.waiting, dict(id='job', status='cancelled')]
            with self.assertRaisesRegex(client.HubError, '取消'):
                self.lease().execute(['unused'])
            popen.assert_not_called()

    def test_survives_disconnect_and_revocation_without_restart(self):
        # A lost POST response must reuse the request ID. Once the child starts,
        # losing the server and the grant must not spawn a replacement.
        requests, pids = [], []

        def api(path, body):
            if path == '/api/jobs':
                requests.append(body['request_id'])
                if len(requests) == 1:
                    raise client.HubError('连接断开', 'offline')
                return self.waiting
            if path.endswith('/release'):
                return self.released
            if body.get('pid'):
                pids.append(body['pid'])
                if len(pids) == 1:
                    raise client.HubError('连接断开', 'offline')
                if len(pids) >= 3:
                    raise client.HubError('密钥失效', 'unauthorized', 401)
            return self.running

        self.hub.request.side_effect = api
        script = (
            f'import os,time; assert os.getcwd()=={os.getcwd()!r}; '
            'assert os.environ["CUDA_VISIBLE_DEVICES"]=="GPU-test-uuid"; '
            'assert os.environ["CODEX_HUB_DEVICE"]=="2"; '
            'assert os.environ["CODEX_HUB_JOB_ID"]=="job"; '
            f'assert all(os.environ[k]=="1" for k in {client.THREAD_SETTINGS!r}); '
            f'assert [os.environ["CODEX_HUB_"+k.upper()] for k in {client.RESOURCE_FIELDS!r}]'
            '==["1","1","2.5","20","1"]; time.sleep(.25); raise SystemExit(7)'
        )
        lease = self.lease(gpu=30, vram=2, commit=3, min_cpu=1, min_ram=1, min_gpu=20,
                           min_commit=2.5, min_vram=1)
        before = time.monotonic()
        code = lease.execute([sys.executable, '-B', '-c', script])
        self.assertGreaterEqual(time.monotonic() - before, .25)
        self.assertEqual(code, 7)
        self.assertEqual(requests, [lease.payload['request_id']] * 2)
        self.assertEqual(pids, [lease.child_pid] * 3)
        self.assertNotEqual(lease.child_pid, os.getpid())
        self.assertTrue(lease.lost.is_set())
        self.hub.request.assert_called_with('/api/jobs/job/release', {'result': 'failed', 'exit_code': 7})
        with self.assertRaises(client.HubError):
            lease.execute(['unused'])


if __name__ == '__main__':
    unittest.main()
