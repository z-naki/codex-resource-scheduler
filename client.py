"""Codex 资源协作客户端。Python 3.12，仅依赖标准库。

    python client.py join --project "A" --agent "Codex" --wait 120
    python client.py run --project "A" --label "生成" --cpu 4 --ram 5 --gpu 35 --vram 4 -- python train.py
    with resources("A", label="生成", cpu=4, ram=5, gpu=35, vram=4) as lease:
        # 在工作单元边界检查 lease.lost.is_set()，按项目需要安全收尾
        pass
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes as ct
import datetime as dt
import getpass
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit, quote
from uuid import UUID


BASE = Path(__file__).resolve().parent
DEFAULT_URL = 'http://127.0.0.1:19743'
PROTOCOL_VERSION = '1.0'
SEND_DISABLED = '已停止项目间自由留言，调额直接用 resize；确需协商请用 negotiate'
INTERVAL = 5.0
WAIT_CHANGE_INTERVAL = 60.0
RESOURCE_FIELDS = ('cpu', 'ram', 'commit', 'gpu', 'vram')
JOB_FIELDS = RESOURCE_FIELDS + ('id', 'project_id', 'label', 'status', 'position', 'reason',
                                'device', 'gpu_uuid', 'minutes', 'pid', 'exit_code',
                                'preferred', 'minimum', 'queued', 'started', 'heartbeat')
THREAD_SETTINGS = ('OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS',
                   'NUMEXPR_NUM_THREADS', 'BLIS_NUM_THREADS')


class HubError(RuntimeError):
    def __init__(self, message, code='client_error', status=0):
        super().__init__(message)
        self.code, self.status = code, status

    @property
    def transient(self):
        return self.code == 'offline' or self.status in (408, 429) or self.status >= 500


def _dpapi(data: bytes, protect: bool) -> bytes:
    """Only the current Windows user's profile can normally decrypt the cache."""
    if os.name != 'nt':
        raise HubError('凭据存储需要 Windows DPAPI。')

    class Blob(ct.Structure):
        _fields_ = [('size', ct.c_uint32), ('data', ct.c_void_p)]

    dll = ct.WinDLL('crypt32', use_last_error=True)
    kernel = ct.WinDLL('kernel32', use_last_error=True)
    operation = dll.CryptProtectData if protect else dll.CryptUnprotectData
    operation.argtypes = (ct.POINTER(Blob), ct.c_void_p, ct.c_void_p, ct.c_void_p,
                          ct.c_void_p, ct.c_uint32, ct.POINTER(Blob))
    operation.restype = ct.c_int
    kernel.LocalFree.argtypes = [ct.c_void_p]
    kernel.LocalFree.restype = ct.c_void_p
    buf = ct.create_string_buffer(data)
    source, result = Blob(len(data), ct.addressof(buf)), Blob()
    try:
        if not operation(ct.byref(source), None, None, None, None, 1, ct.byref(result)):
            raise HubError(f'Windows 无法处理当前项目的凭据，错误 {ct.get_last_error()}。', 'dpapi_error')
        return ct.string_at(result.data, result.size)
    finally:
        ct.memset(ct.addressof(buf), 0, len(buf))
        if result.data:
            ct.memset(result.data, 0, result.size)
            kernel.LocalFree(result.data)


@contextlib.contextmanager
def _lock(path: Path):
    """Serialise concurrent joins under one project alias, including initial enrolment."""
    import msvcrt
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a+b') as f:
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        except OSError as exc:
            raise HubError('另一个会话正在处理该项目的凭据，请稍后重试。', 'client_busy') from exc
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def _number(value, field, *, positive=False):
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise HubError(f'{field} 要填写数字。') from None
    if not math.isfinite(n) or n < 0 or (positive and n == 0):
        raise HubError(f'{field} 需要是正数。' if positive else f'{field} 不能为负数或非有限数。')
    return int(n) if n.is_integer() else n


def _event(event, message, **detail):
    print(message, file=sys.stderr, flush=True)


def _resource_values(changes):
    """Validate partial resource updates. Omitted fields stay untouched."""
    values = {}
    for field, value in changes.items():
        if field not in RESOURCE_FIELDS:
            raise HubError(f'不支持调整 {field}。')
        if value is None:
            continue
        n = _number(value, field, positive=True)
        if field in ('cpu', 'gpu') and not isinstance(n, int):
            raise HubError(f'{field} 要填写正整数。')
        if field == 'gpu' and n > 100:
            raise HubError('GPU 百分比不能超过 100。')
        if field in ('ram', 'commit', 'vram') and n < .01:
            raise HubError(f'{field} 不能低于 0.01 GiB。')
        values[field] = n
    return values


def _amounts(job):
    return (f'CPU {job.get("cpu")} 线程  RAM {job.get("ram")} GiB  '
            f'提交量 {job.get("commit")} GiB  GPU {job.get("gpu")}%  显存 {job.get("vram")} GiB')


def _waiting_causes(reason):
    """Match scheduler categories, independent of card, queue position and live figures."""
    text = (reason or '').lower()
    if '暂停' in text:
        return frozenset({'paused'})
    if '采样' in text:
        return frozenset({'sampling'})
    if '优先' in text:
        return frozenset({'priority'})
    causes = set()
    for part in text.replace(';', '；').split('；'):
        if 'cpu' in part:
            causes.add('cpu')
        if '提交' in part or 'commit' in part:
            causes.add('commit')
        if '内存' in part or ('ram' in part and 'vram' not in part):
            causes.add('ram')
        if '未连接' in part or '不可用' in part or '故障' in part:
            causes.add('unavailable')
        elif '显存' in part or 'vram' in part:
            causes.add('vram')
        elif 'gpu' in part:
            causes.add('gpu')
    return frozenset(causes)


def _only(data, fields):
    """Retain known fields only, including when connecting to an older server."""
    return {key: data[key] for key in fields if key in data}


def _availability(data):
    if not isinstance(data, dict):
        return {}
    def numbers(row, fields):
        return {k: row[k] for k in fields if type(row.get(k)) in (float, int) and math.isfinite(row[k])}
    result = numbers(data, ('cpu', 'ram', 'commit', 'running', 'waiting'))
    if result:
        result['gpus'] = [numbers(g, ('id', 'gpu', 'vram')) for g in data.get('gpus', [])
                          if isinstance(g, dict)]
    return result


def _availability_line(info):
    gpu = ''.join(f'  GPU {g.get("id", "?")} {g.get("gpu", "?")}% / {g.get("vram", "?")} GiB'
                  for g in info.get('gpus', []))
    return (f'申报时可用  CPU {info.get("cpu", "?")} 线程  内存 {info.get("ram", "?")} GiB  '
            f'提交量 {info.get("commit", "?")} GiB{gpu}  '
            f'运行 {info.get("running", "?")}  等待 {info.get("waiting", "?")}')


def _current_thread():
    raw = os.environ.get('CODEX_THREAD_ID', '').strip().lower()
    try:
        if str(UUID(raw)) != raw:
            raise ValueError
    except ValueError:
        raise HubError('未找到有效的 CODEX_THREAD_ID。请在 Codex 会话中运行，或用 --project 指定项目名。') from None
    try:
        from hub.titles import lookup
        title = ' '.join((lookup(raw) or '').split())[:120].rstrip()
    except (ImportError, OSError):
        title = ''
    return raw, title if title and title != '*' else 'Codex-' + raw[:8]


class ResourceClient:
    def __init__(self, project=None, *, notify=_event):
        self.thread_id, self.project = (_current_thread() if project is None
                                        else (None, project.strip()))
        self._registered_name = self.project
        if not self.project:
            raise HubError('项目名不能为空。')
        url = os.environ.get('CODEX_HUB_URL', DEFAULT_URL)
        try:
            addr = urlsplit(url)
            port = addr.port
        except ValueError:
            raise HubError('无法解析 CODEX_HUB_URL。') from None
        if (addr.scheme != 'http' or addr.hostname not in ('localhost', '127.0.0.1', '::1')
                or addr.path not in ('', '/') or addr.username is not None or addr.query
                or addr.fragment or not port):
            raise HubError('CODEX_HUB_URL 只支持明确指定端口的本机 HTTP 地址。')
        self.host = '::1' if addr.hostname == '::1' else '127.0.0.1'
        self.port = port
        self.notify = notify
        endpoint = f'{self.host}:{port}'
        # Preserve existing explicit project paths. Thread keys follow renames and
        # cannot collide with a hand-picked project name that starts with "thread:".
        namespace = (f'thread:{self.thread_id}\n{endpoint}' if self.thread_id
                     else f'{endpoint}\n{self.project}').encode()
        directory = Path(os.environ.get('CODEX_HUB_CLIENT_DIR') or BASE / 'data' / 'clients')
        self.path = directory / (hashlib.sha256(namespace).hexdigest() + '.dpapi')
        self._key = None

    def _load(self):
        try:
            blob = self.path.read_bytes()
        except FileNotFoundError:
            return {}
        try:
            info = json.loads(_dpapi(blob, False))
        except (ValueError, UnicodeError) as exc:
            raise HubError('无法读取当前项目的凭据。') from exc
        if (not isinstance(info, dict) or info.get('thread_id') != self.thread_id or
                (not self.thread_id and info.get('name') != self.project)):
            raise HubError('凭据的项目名与当前项目不符。')
        self._registered_name = info['name']
        return info

    def _save(self, info):
        record = dict(info, name=self._registered_name)
        if self.thread_id:
            record['thread_id'] = self.thread_id
        blob = _dpapi(json.dumps(record, ensure_ascii=False).encode('utf-8'), True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.stem, suffix='.tmp')
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(blob)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def request(self, path, body=None, *, auth=True):
        # Direct loopback connection. Never honour system proxies or follow redirects.
        headers = {'Accept': 'application/json', 'X-Hub-Protocol': PROTOCOL_VERSION}
        if auth:
            if not self._key:
                self._key = self._load().get('key')
            if not self._key:
                raise HubError('项目尚未授权，请运行 join 提交申请或领取审批结果。', 'not_enrolled')
            headers['Authorization'] = 'Bearer ' + self._key
        content = None
        if body is not None:
            content = json.dumps(body, ensure_ascii=False, allow_nan=False).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        conn = http.client.HTTPConnection(self.host, self.port, timeout=4)
        try:
            conn.request('POST' if body is not None else 'GET', path, content, headers)
            response = conn.getresponse()
            raw = response.read(4_194_304)
        except (OSError, http.client.HTTPException) as exc:
            raise HubError(f'本机调度服务暂不可用，请检查端口 {self.port} 对应的服务是否已启动。', 'offline') from exc
        finally:
            conn.close()
        try:
            obj = json.loads(raw)
            if not isinstance(obj, dict):
                raise ValueError
        except (ValueError, UnicodeError):
            raise HubError('服务返回的数据格式不正确。', 'bad_reply', response.status) from None
        if response.status < 200 or response.status >= 300:
            error = str(obj.get('error') or f'请求失败，HTTP {response.status}')
            for secret in (self._key, (body or {}).get('claim')):
                if secret:
                    error = error.replace(secret, '[已隐藏]')
            raise HubError(error, str(obj.get('code') or 'http_error'), response.status)
        return obj

    def status(self):
        raw = self.request('/api/status')
        me = _only(raw.get('me', {}), ('id', 'name', 'display_name', 'status'))
        active = [j for j in raw.get('jobs', []) if j.get('status') in ('waiting', 'running')]
        jobs = [_only(j, JOB_FIELDS) for j in active if me.get('id') and j.get('project_id') == me['id']]
        result = dict(me=me, budget=_availability(raw.get('budget')), jobs=jobs,
                      stale=bool(raw.get('stale')), paused=bool(raw.get('paused')))
        for state in ('running', 'waiting'):
            result[state] = (raw[state] if type(raw.get(state)) is int else
                             sum(j['status'] == state for j in active))
        return result

    def protocol(self):
        policy = self.request('/api/protocol', auth=False)
        # Older hosts advertised the retired free-text chat. Keep the client
        # quiet during an in-place update while older jobs are draining.
        if policy.get('version') == '1.0' and any('用 send ' in rule for rule in policy.get('rules', [])):
            from hub.protocol import PROTOCOL
            return {**PROTOCOL, 'rules': [*PROTOCOL['rules'],
                '服务仍在等待空闲升级。此时使用 run 正常协调，暂缓 plan 和 negotiate，无需重启。']}
        return policy

    def messages(self):
        rows = self.request('/api/messages').get('messages', [])
        return {'messages': [m for m in rows if m.get('sender') == 'admin' or
                             (m.get('kind') == 'negotiation' and m.get('active') is not False)]}

    def send(self, to=None, text=None, *, job=None):
        """Keep old callers from posting arbitrary messages even to a legacy server."""
        raise HubError(SEND_DISABLED, 'messaging_disabled')

    def negotiate(self, job=None):
        body = {}
        if job is not None:
            if not isinstance(job, str) or not job.strip():
                raise HubError('请指定自己的排队任务 ID，或省略 --job。')
            body['job'] = job.strip()
        try:
            result = self.request('/api/negotiate', body)
        except HubError as exc:
            if exc.status != 404:
                raise
            return {'sent': False, 'reason': '当前服务尚不支持协商。未发送消息，已有任务继续自动排队，无需重试或重启。'}
        if type(result.get('sent')) is not bool or not isinstance(result.get('reason'), str):
            raise HubError('服务未返回协商结果。', 'bad_reply')
        return {'sent': result['sent'], 'reason': result['reason']}

    def plan(self, *, minutes, label=None, **resources):
        values = _resource_values({k: v for k, v in resources.items() if v != 0})
        if not values:
            raise HubError('申报时至少需要一项非零资源需求。')
        values['minutes'] = _number(minutes, '预计时长', positive=True)
        if label and label.strip():
            values['label'] = label.strip()
        # Never fall back to the previous endpoint, which broadcast plans.
        try:
            response = self.request('/api/intent', values)
        except HubError as exc:
            if exc.status != 404:
                raise
            raise HubError('当前服务尚不支持静默计划。未保存、未广播。直接用 run 申报并排队即可。', 'upgrade_pending', 409) from None
        plan = _only(response, ('id', 'ts', 'kind', 'text', 'plan'))
        snapshot = _availability(response.get('availability'))
        if snapshot:
            plan['availability'] = snapshot
        return plan

    def resize(self, job_id, **changes):
        """Adjust an owned reservation. The program must adapt its own workload."""
        if not job_id or not str(job_id).strip():
            raise HubError('请提供本项目的任务 ID。')
        values = _resource_values(changes)
        if not values:
            raise HubError('请至少指定一个需要调整的资源值。')
        job = self.request('/api/jobs/' + quote(str(job_id), safe='') + '/resize', values)
        if job.get('status') != 'running':
            raise HubError('任务未运行，无法调整配额。', 'not_running', 409)
        return _only(job, JOB_FIELDS)

    def _validate(self, key):
        if not isinstance(key, str) or not key or not key.isascii() or not key.isprintable():
            raise HubError('密钥格式不正确。')
        self._key = key
        try:
            try:
                me = self.request('/api/me').get('me', {})
            except HubError as exc:
                if exc.status != 404:
                    raise
                # Older releases did not have a dedicated identity endpoint.
                me = self.request('/api/status').get('me', {})
            if self.thread_id and me.get('thread_id'):
                matches = me['thread_id'] == self.thread_id
            else:
                matches = me.get('name') in (self.project, self._registered_name)
            if not matches:
                raise HubError('授权项目与指定项目不符，请核对项目名。')
            self._registered_name = me['name']
            name = (me.get('display_name') or me['name']) if self.thread_id else self.project
            return {'id': me.get('id'), 'name': name, 'status': 'approved'}
        except BaseException:
            self._key = None
            raise

    def set_key(self):
        if not sys.stdin.isatty():
            raise HubError('请在交互终端输入密钥，或使用 join 申请。')
        key = getpass.getpass('输入管理员提供的项目密钥（不回显） ').strip()
        with _lock(self.path):
            result = self._validate(key)
            self._save({'key': key, 'id': result['id']})
            return result

    def _claim(self, info):
        try:
            return self.request('/api/claim', {'id': info['id'], 'claim': info['claim']}, auth=False)
        except HubError as e:
            if e.status == 404 or e.code == 'invalid_claim':
                return {'status': 'revoked'}
            raise

    def _join_once(self, agent, note, renew):
        with _lock(self.path):
            info = self._load()
            if info.get('key'):
                try:
                    return self._validate(info['key'])
                except HubError as e:
                    if e.status not in (401, 403):
                        raise
                    if not renew:
                        return {'name': self.project, 'status': 'revoked', 'id': info.get('id')}
                    info = {}
            result = self._claim(info) if info.get('id') else None
            if renew and result and result.get('status') in ('revoked', 'rejected'):
                info = {}
            if not info.get('claim'):
                self._registered_name = self.project
                info = {'claim': secrets.token_urlsafe(32)}
                self._save(info)
            if not info.get('id'):
                body = {'name': self._registered_name, 'note': note, 'agent': agent, 'claim': info['claim']}
                if self.thread_id:
                    body['thread_id'] = self.thread_id
                result = self.request('/api/enroll', body, auth=False)
                info['id'] = result['id']
                self._save(info)
                if result.get('status') == 'pending':
                    return {'id': info['id'], 'name': self.project, 'status': 'pending'}
                result = self._claim(info)
            status = result.get('status')
            if status == 'approved':
                key = result.get('key')
                if not key:
                    raise HubError('密钥已被领取，请检查项目凭据或联系管理员。', 'no_key')
                # Store before first authenticated request invalidates the claim.
                self._save({'key': key, 'id': info['id']})
                return self._validate(key)
            if status not in ('pending', 'revoked', 'rejected'):
                raise HubError('未知审批结果。')
            return {'id': info['id'], 'name': self.project, 'status': status}

    def join(self, *, agent='', note='', wait=0, renew=False):
        deadline = time.monotonic() + _number(wait, '等待时间')
        first = True
        while True:
            result = self._join_once(agent.strip(), note.strip(), renew and first)
            if result['status'] != 'pending' or time.monotonic() >= deadline:
                return result
            if first:
                self.notify('pending', f'{self.project} 正在等待管理员批准。', request=result['id'])
            first = False
            time.sleep(min(2.0, max(0.0, deadline - time.monotonic())))


class Lease:
    """Context manager. A lost lease signals the job to finish at a safe point."""

    def __init__(self, client, *, label, cpu, ram, commit=None, gpu=0, vram=0, device='auto',
                 exclusive=False, minutes=30, wait=600, min_cpu=None, min_ram=None,
                 min_commit=None, min_gpu=None, min_vram=None):
        self.client = client
        cpu = _number(cpu, 'CPU', positive=True)
        ram = _number(ram, 'RAM', positive=True)
        if min_commit is None and commit is None:
            min_commit = min_ram
        commit = ram if commit is None else _number(commit, '提交量', positive=True)
        gpu = _number(gpu, 'GPU')
        vram = _number(vram, '显存')
        minutes = _number(minutes, '预计时长', positive=True)
        if not label.strip():
            raise HubError('任务名称不能为空。')
        if not isinstance(cpu, int):
            raise HubError('CPU 需要填写逻辑线程数。')
        if exclusive:
            if gpu not in (0, 100):
                raise HubError('--exclusive 与非 100% 的 GPU 申请不能同时使用。')
            gpu = 100
        if not isinstance(gpu, int) or gpu > 100 or bool(gpu) != bool(vram):
            raise HubError('GPU 任务同时填写 --gpu 1 到 100 和 --vram，独占可用 --exclusive 代替 --gpu 100。')
        device = str(device)
        if device != 'auto' and not (device.isascii() and device.isdecimal()):
            raise HubError('设备编号应为 auto 或非负整数。')
        self.payload = dict(label=label.strip(), cpu=cpu, ram=ram, commit=commit,
                            gpu=gpu, vram=vram, device=device, minutes=minutes,
                            pid=os.getpid(), request_id=secrets.token_urlsafe(24))
        minimum = _resource_values(dict(cpu=min_cpu, ram=min_ram, commit=min_commit,
                                        gpu=min_gpu, vram=min_vram))
        if exclusive and minimum.get('gpu', 100) != 100:
            raise HubError('GPU 独占与低于 100% 的 GPU 下限冲突。')
        for field, minimum_value in minimum.items():
            if minimum_value > self.payload[field]:
                raise HubError(f'--min-{field} 不能超过申请值。')
        if minimum:
            self.payload['minimum'] = minimum
        self.wait = _number(wait, '排队时限')
        self.lost = threading.Event()
        self._stop = threading.Event()
        self._updates = threading.Lock()
        self._thread = None
        self._used = False
        self.child_pid = None
        self.job = {}
        self.device = None
        self.exit_code = None

    def _action(self, action, body):
        ident = quote(str(self.job['id']), safe='')
        return _only(self.client.request('/api/jobs/' + ident + '/' + action, body), JOB_FIELDS)

    def _beat(self):
        with self._updates:
            body = {'pid': self.child_pid} if self.child_pid else {}
            self.job = self._action('beat', body)
            return self.job.get('status', '')

    def resize(self, **changes):
        """Decrease real usage before shrinking. Wait for a grant before growing."""
        with self._updates:
            if not self._thread or self._stop.is_set() or self.lost.is_set():
                raise HubError('任务未运行或授权已失效。')
            self.job = self.client.resize(self.job['id'], **changes)
            return self.job

    def _monitor(self):
        disconnected = False
        while not self._stop.wait(INTERVAL):
            try:
                status = self._beat()
                if status != 'running':
                    raise HubError(str(self.job.get('reason') or status))
            except HubError as e:
                if e.transient:
                    if not disconnected:
                        self.client.notify('offline', '服务暂时离线。现有进程继续运行，客户端将重试心跳。')
                    disconnected = True
                    continue
                self.lost.set()
                self.client.notify('lost', f'资源授权已失效，已有进程将自行结束。{e}')
                return
            if disconnected:
                self.client.notify('online', '心跳连接已恢复。')
                disconnected = False

    def _release(self, result):
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=6)
        if not self.job.get('id') or self.job.get('status') not in ('waiting', 'running'):
            return
        body = {'result': result}
        if self.exit_code is not None:
            body['exit_code'] = self.exit_code
        for attempt in range(2):
            try:
                self.job = self._action('release', body)
            except HubError as e:
                if attempt == 0 and e.transient:
                    time.sleep(.4)
                    continue
                self.client.notify('release_unconfirmed', f'释放未确认，服务端可按心跳到期处理。{e}')
            else:
                self.client.notify('release', '资源已归还。', job=self.job['id'], result=result,
                                   exit_code=self.exit_code)
            return

    def __enter__(self):
        if self._used:
            raise HubError('一次申请只能用于一次运行。')
        self._used = True
        deadline = time.monotonic() + self.wait
        try:
            # One stable token across transport retries. Never launch on an ambiguous reply.
            for attempt in range(2):
                try:
                    response = self.client.request('/api/jobs', self.payload)
                    self.job = _only(response, JOB_FIELDS)
                    break
                except HubError as e:
                    if attempt or not e.transient or time.monotonic() >= deadline:
                        raise
                    time.sleep(.35)
            snapshot = _availability(response.get('availability'))
            if snapshot:
                self.client.notify('availability', _availability_line(snapshot), availability=snapshot)
            last_announced = None
            next_change = 0
            disconnected = False
            confirmed = False
            while True:
                if self.job.get('status') == 'running':
                    # Reconfirm allocation, including an idempotent response to a lost POST.
                    if confirmed or self._beat() == 'running':
                        break
                if self.job.get('status') != 'waiting':
                    raise HubError(self.job.get('reason') or '调度已取消，未启动任务。', 'not_granted')
                position, reason = self.job.get('position'), self.job.get('reason')
                causes = frozenset({'connection'}) if disconnected else _waiting_causes(reason)
                now = time.monotonic()
                # Report only a persistent change since the last notice. A quiet
                # interval alone never produces a reminder, even on a long queue.
                if last_announced is None or (causes != last_announced and now >= next_change):
                    if disconnected:
                        self.client.notify('offline', '排队期间调度服务暂不可用，继续等待确认。')
                    else:
                        self.client.notify('waiting', f'排队位置 {position or "待定"}。{reason or "等待资源。"}',
                                           job=self.job['id'], position=position, reason=reason)
                    last_announced = causes
                    next_change = now + WAIT_CHANGE_INTERVAL
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise HubError('排队已超时，未启动任务。', 'queue_timeout')
                time.sleep(min(INTERVAL, max(.1, self.wait / 4), remaining))
                if time.monotonic() >= deadline:
                    raise HubError('排队已超时，未启动任务。', 'queue_timeout')
                try:
                    confirmed = self._beat() == 'running'
                    disconnected = False
                except HubError as e:
                    if not e.transient:
                        raise
                    disconnected = True
            self.device = self.job.get('device')
            if self.payload['gpu'] and self.device is None and not self.job.get('gpu_uuid'):
                raise HubError('服务未指定 GPU，请检查资源分配。')
            allocation = {field: self.job[field] for field in RESOURCE_FIELDS}
            self.client.notify('running', f'已获准运行「{self.payload["label"]}」  '
                               f'{self.job["id"]}  {_amounts(allocation)}',
                               job=self.job['id'], device=self.device, allocation=allocation)
            self._thread = threading.Thread(target=self._monitor, name='resource-heartbeat', daemon=True)
            self._thread.start()
            return self
        except BaseException:
            self._release('cancelled')
            raise

    def __exit__(self, exc_type, exc, tb):
        cancelled = isinstance(exc, KeyboardInterrupt)
        failed = exc_type is not None or self.exit_code not in (0, None)
        self._release('cancelled' if cancelled else 'failed' if failed else 'done')
        return False

    def execute(self, command):
        """Start one child only. No shell, no cwd change, no key in the child environment."""
        if not command or not command[0]:
            raise HubError('请在 -- 后提供要执行的程序。')
        with self:
            env = os.environ.copy()
            env['CODEX_HUB_JOB_ID'] = str(self.job['id'])
            for field in RESOURCE_FIELDS:
                env['CODEX_HUB_' + field.upper()] = str(self.job[field])
            for name in THREAD_SETTINGS:
                env[name] = str(self.job['cpu'])
            if self.payload['gpu']:
                env['CUDA_VISIBLE_DEVICES'] = str(self.job.get('gpu_uuid') or self.device)
                env['CODEX_HUB_DEVICE'] = str(self.device)
            child = subprocess.Popen(command, env=env)
            self.child_pid = child.pid
            try:
                if self._beat() != 'running':
                    self.lost.set()
                    self._stop.set()
                    self.client.notify('lost', '授权已取消，继续等待已启动进程自行结束。')
            except HubError as e:
                if not e.transient:
                    self.lost.set()
                    self._stop.set()
                self.client.notify('beat_error', '子进程已启动，首次心跳未确认。' + str(e))
            finally:
                interrupted = False
                while True:
                    try:
                        self.exit_code = child.wait()
                        break
                    except KeyboardInterrupt:
                        # The shared console already delivered Ctrl+C to the child. Do not
                        # free its reservation or send another unrelated process a signal.
                        interrupted = True
                        self.client.notify('interrupt', '正在等待子进程安全退出。')
                if interrupted:
                    raise KeyboardInterrupt
            return self.exit_code


def resources(project=None, *, label, cpu, ram, **options):
    """Reserve resources in Python. Check lease.lost.is_set() at safe cancellation points."""
    return Lease(ResourceClient(project), label=label, cpu=cpu, ram=ram, **options)


def _parser():
    elastic = ('只有程序能按实际获配值调整用量时才提供 --min-*。未填的下限等于申请值。'
               '若省略 --commit，提交量及其下限默认跟随 RAM。')
    p = argparse.ArgumentParser(description='本机资源调度与项目通信。',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f'''先在协调台目录的 PowerShell 中记录客户端路径。
  $hub = (Resolve-Path -LiteralPath client.py).Path
在同一终端切换到项目目录后运行。Codex 自动使用当前会话标题，改名后可沿用授权。
  python $hub join --wait 120
  python $hub plan --gpu 30 --minutes 20
  python $hub run --label "训练" --cpu 4 --ram 5 --gpu 35 --vram 4 -- python train.py

在独立终端或使用手动项目名时，每次加 --project "项目名"，该模式不关联会话。
首次接入后，请管理员在本机面板审批。等待超时后再次运行 join 即可领取授权。
接入后任务由程序自动协调，无需逐次人工审批。plan 只记录本项目需求，实际申请请用 run。
申报时显示一次资源余量。心跳只维护本任务。调额用 resize，确需协商时手动运行 negotiate。
messages 仅查询有效的协商请求及旧版管理员留言。常规进度和结束无需通知其他项目。
GPU 使用百分比，RAM、提交量及显存使用 GiB。只用 CPU 时省去 --gpu 和 --vram。
{elastic}
run 先等调度许可再运行一次，自动维持心跳。用 <命令> --help 查看其他参数。''')
    p.add_argument('--json', action='store_true', help='输出 JSON')
    group = p.add_subparsers(dest='cmd', required=True)
    for cmd, help_text in (
        ('protocol', '查看本机资源申报与协作规则，无需授权'),
        ('join', '向管理员申请接入，或领取审批后的密钥'),
        ('set-key', '在交互终端输入管理员提供的密钥'),
        ('status', '查看资源余量、运行与等待数量和本项目任务'),
        ('plan', '记录本项目预计资源用量和时长，不广播、不占用配额'),
        ('negotiate', '仅在排队确需协商时调用，由服务判断并生成一次固定请求'),
        ('send', '已停止自由留言，调额用 resize，确需协商用 negotiate'),
        ('messages', '查询有效的协商请求及旧版管理员留言'),
        ('run', '资源可用时启动一次指定程序'),
        ('resize', '调整本项目运行任务的配额，缩减前先降低实际用量，扩容获准后再增加用量'),
    ):
        s = group.add_parser(cmd, help=help_text, description=help_text)
        if cmd != 'protocol':
            s.add_argument('--project', help='省略时使用当前 Codex 会话。手动模式须填写接入时的项目名')
        s.add_argument('--json', action='store_true', default=argparse.SUPPRESS,
                       help='输出 JSON，run 的调度事件以 JSON 行写入 stderr')
        if cmd == 'join':
            s.add_argument('--agent', default='', help='会话或模型名称')
            s.add_argument('--note', default='', help='接入说明')
            s.add_argument('--wait', type=float, default=0, help='最多等待审批的秒数，默认只查询一次')
            s.add_argument('--renew', action='store_true', help='已撤销或被拒绝时重新申请')
        elif cmd == 'send':
            for field in ('--to', '--text', '--job'):
                s.add_argument(field, help=argparse.SUPPRESS)
        elif cmd == 'negotiate':
            s.add_argument('--job', help='本项目的排队任务 ID，可省略。服务会自动判断是否需要协商')
        elif cmd in ('run', 'plan', 'resize'):
            if cmd == 'resize':
                s.add_argument('--job', required=True, help='本项目任务 ID，可用 status 查询')
            else:
                s.add_argument('--label', required=cmd == 'run', help='用途或任务名称')
                s.add_argument('--minutes', type=float, default=30, required=cmd == 'plan',
                               help='预计运行分钟数' + ('，默认 30' if cmd == 'run' else ''))
            for field, dtype, unit in (('cpu', int, 'CPU 逻辑线程数'), ('ram', float, '物理内存 GiB'),
                                       ('commit', float, '内存提交量 GiB'), ('gpu', int, 'GPU 算力百分比'),
                                       ('vram', float, '显存 GiB')):
                s.add_argument('--' + field, type=dtype, help=unit,
                               default=0 if cmd == 'run' and field in ('gpu', 'vram') else None,
                               required=cmd == 'run' and field in ('cpu', 'ram'))
                if cmd == 'run':
                    s.add_argument('--min-' + field, type=dtype, help='最低' + unit)
        if cmd == 'run':
            s.epilog = elastic + ' 子程序可读取 CODEX_HUB_CPU、CODEX_HUB_RAM、CODEX_HUB_COMMIT、CODEX_HUB_GPU、CODEX_HUB_VRAM 和 CODEX_HUB_JOB_ID。'
            s.add_argument('--exclusive', action='store_true', help='申请 GPU 100%%')
            s.add_argument('--device', default='auto', help='GPU 编号，默认 auto')
            s.add_argument('--wait', type=float, default=600, help='排队秒数上限，0 表示不排队')
            s.add_argument('command', nargs=argparse.REMAINDER, help='-- 后的程序及其参数，原目录执行')
    return p


def _print_messages(messages):
    if not messages:
        print('暂无消息。')
    for m in messages:
        stamp = m.get('ts', '')
        if isinstance(stamp, (float, int)):
            stamp = dt.datetime.fromtimestamp(stamp).strftime('%m-%d %H:%M')
        job = f'  任务 {m["job"]}' if m.get('job') else ''
        print(f'#{m.get("id")}  {stamp}  {m.get("from")} → {m.get("to")}{job}  {m.get("text")}')


def _print_protocol(protocol):
    print(f'资源协作规则 v{protocol["version"]}')
    for rule in protocol['rules']:
        print(f'  {rule}')


def _project_label(project):
    original = project.get('name') or ''
    title = project.get('display_name') or original
    return f'{title}（{original}）' if original and title != original else title


def _display(cmd, data):
    if cmd == 'protocol':
        _print_protocol(data)
    elif cmd in ('join', 'set-key'):
        note = {
            'approved': '项目已授权，密钥已保存在本机。',
            'pending': '申请待审批。批准后再次运行同一条 join 命令即可领取授权。',
            'rejected': '申请被拒绝。如需重新申请，使用 join --renew。',
            'revoked': '授权已失效。如需重新申请，使用 join --renew。'
        }
        print(f'{data["name"]}  {note[data["status"]]}')
        if data.get('protocol'):
            _print_protocol(data['protocol'])
    elif cmd == 'status':
        b = data.get('budget', {})
        print(f'当前项目  {_project_label(data.get("me", {}))}')
        print(f'可申请  CPU {b.get("cpu")} 线程    RAM {b.get("ram")} GiB    提交量 {b.get("commit")} GiB')
        for gpu in b.get('gpus', []):
            print(f'GPU {gpu["id"]}   可申请 {gpu.get("gpu")}%    显存 {gpu.get("vram")} GiB'
                  + ('    繁忙' if gpu.get('high') else ''))
        print(f'运行 {data.get("running", 0)}  等待 {data.get("waiting", 0)}'
              + ('  已暂停调度' if data.get('paused') else '')
              + ('  数据已过期' if data.get('stale') else ''))
        for job in data.get('jobs', []):
            if job.get('status') in ('running', 'waiting'):
                print('  '.join(str(v or '') for v in (job.get('id'), job.get('label'),
                                                       job['status'], job.get('reason'))))
                desc = '获配' if job['status'] == 'running' else '申请'
                print(f'  {desc}  {_amounts(job)}  预计 {job.get("minutes","?")} 分钟')
    elif cmd == 'messages':
        _print_messages(data.get('messages', []))
    elif cmd == 'resize':
        print(f'已调整本项目任务 {data["id"]}  {_amounts(data)}')
    elif cmd == 'plan':
        print('已记录本项目需求，不占用配额。')
        if data.get('availability'):
            print(_availability_line(data['availability']))
    elif cmd == 'negotiate':
        print(data['reason'])


def main(argv=None):
    args = _parser().parse_args(argv)
    def notify(event, message, **detail):
        if args.json:
            print(json.dumps(dict(event=event, message=message, **detail), ensure_ascii=False),
                  file=sys.stderr, flush=True)
        else:
            _event(event, message)
    try:
        if args.cmd == 'send':
            raise HubError(SEND_DISABLED, 'messaging_disabled')
        # The public protocol command uses no credentials or project files.
        client = ResourceClient(getattr(args, 'project', '*'), notify=notify)
        if args.cmd == 'run':
            command = args.command
            if command and command[0] == '--':
                command = command[1:]
            return Lease(client, label=args.label, cpu=args.cpu, ram=args.ram, commit=args.commit,
                         gpu=args.gpu, vram=args.vram, device=args.device, minutes=args.minutes,
                         wait=args.wait, exclusive=args.exclusive, min_cpu=args.min_cpu,
                         min_ram=args.min_ram, min_commit=args.min_commit, min_gpu=args.min_gpu,
                         min_vram=args.min_vram).execute(command)
        if args.cmd == 'protocol':
            data = client.protocol()
        elif args.cmd == 'join':
            data = client.join(agent=args.agent, note=args.note, wait=args.wait, renew=args.renew)
        elif args.cmd == 'set-key':
            data = client.set_key()
        elif args.cmd == 'negotiate':
            data = client.negotiate(job=args.job)
        elif args.cmd == 'plan':
            data = client.plan(minutes=args.minutes, label=args.label,
                               **{f: getattr(args, f) for f in RESOURCE_FIELDS})
        elif args.cmd == 'resize':
            data = client.resize(args.job, **{f: getattr(args, f) for f in RESOURCE_FIELDS})
        elif args.cmd == 'messages':
            data = client.messages()
        else:
            data = client.status()
        if args.cmd in ('join', 'set-key') and data['status'] == 'approved':
            data['protocol'] = client.protocol()
        if args.json:
            print(json.dumps(data, ensure_ascii=False))
        else:
            _display(args.cmd, data)
        if args.cmd == 'join' and data['status'] != 'approved':
            return 3 if data['status'] == 'pending' else 4
        return 0
    except KeyboardInterrupt:
        notify('interrupt', '操作已中断。')
        return 130
    except (HubError, OSError, ValueError, KeyError) as e:
        notify('error', str(e), code=getattr(e, 'code', 'client_error'))
        return 124 if getattr(e, 'code', '') == 'queue_timeout' else 2


if __name__ == '__main__':
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')
    raise SystemExit(main())
