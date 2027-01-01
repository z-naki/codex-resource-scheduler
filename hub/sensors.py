"""Low-overhead local system telemetry. All memory figures are binary GiB.

The collector is read-only. Call sample() periodically on a single Sensors
instance. It deliberately does not return executable paths or command lines.
"""
from __future__ import annotations

import contextlib
import ctypes as C
import os
import platform
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import psutil

_WIN = os.name == "nt"
_DWORD, _U64, _PTR, _SIZE = C.c_uint32, C.c_uint64, C.c_void_p, C.c_size_t
_GIB = 1 << 30
_WIN_EPOCH = 11_644_473_600
_ERRORS = (psutil.Error, OSError, RuntimeError, ValueError, TypeError, AttributeError, C.ArgumentError)


def _gb(b):
    return round(b / _GIB, 6) if b is not None else None


def _disk_roots():
    """Report only the system and installation drives, once each."""
    if not _WIN:
        return ("/",)
    drives = (os.environ.get("SystemDrive", ""), Path(__file__).resolve().drive)
    return tuple(dict.fromkeys(d.upper() + "/" for d in drives if re.fullmatch(r"[A-Za-z]:", d)))


def _safe(call, default=None):
    try:
        return call()
    except _ERRORS:
        return default


class _Performance(C.Structure):
    # psapi.h PERFORMANCE_INFORMATION, all page counts are SIZE_T.
    _fields_ = [("cb", _DWORD), ("commit", _SIZE), ("limit", _SIZE),
                ("rest", _SIZE * 7), ("page_size", _SIZE), ("counts", _DWORD * 3)]


def _commit():
    data = _Performance()
    data.cb = C.sizeof(data)
    if not C.WinDLL("psapi.dll").GetPerformanceInfo(C.byref(data), data.cb):
        raise OSError("GetPerformanceInfo")
    return _gb(data.commit * data.page_size), _gb(data.limit * data.page_size)


def _cpu_name():
    if _WIN:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            return winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
    return platform.processor() or platform.machine()


class _ProcessHeader(C.Structure):
    # Windows SYSTEM_PROCESS_INFORMATION through PrivatePageCount.
    # NextEntryOffset also covers the thread array and the variable-length name.
    _fields_ = [("next", _DWORD), ("threads", _DWORD), ("reserved", _U64 * 3),
                ("created", _U64), ("user", _U64), ("kernel", _U64),
                ("name_bytes", C.c_uint16), ("capacity", C.c_uint16), ("name", _PTR),
                ("priority", _DWORD), ("pid", _SIZE), ("ppid", _SIZE),
                ("handles", _DWORD), ("session", _DWORD), ("key", _SIZE),
                ("peak_virtual", _SIZE), ("virtual", _SIZE), ("faults", _DWORD),
                ("peak_rss", _SIZE), ("rss", _SIZE), ("quota", _SIZE * 6),
                ("private", _SIZE)]


def _windows_processes():
    """Fetch all processes in one kernel call, avoiding many handle opens per PID."""
    query = C.WinDLL("ntdll.dll").NtQuerySystemInformation
    query.restype = _DWORD
    size, length = 2 << 20, _DWORD()
    for _ in range(5):
        buf = C.create_string_buffer(size)
        err = query(5, buf, size, C.byref(length))
        if err != 0xC0000004:  # STATUS_INFO_LENGTH_MISMATCH
            break
        size = max(length.value + (256 << 10), size * 2)
    if err or length.value > size:
        raise OSError("NtQuerySystemInformation failed")
    start = C.addressof(buf)
    pos = 0
    while pos + C.sizeof(_ProcessHeader) <= length.value:
        h = _ProcessHeader.from_buffer(buf, pos)
        if h.pid > 0:
            name = ""
            if (h.name and h.name_bytes and start <= h.name
                    and h.name + h.name_bytes <= start + length.value):
                name = C.wstring_at(h.name, h.name_bytes // 2)
            yield (h.pid, h.ppid, name or str(h.pid),
                   h.created / 1e7 - _WIN_EPOCH if h.created else None,
                   (h.user + h.kernel) / 1e7, h.rss, h.private)
        if not h.next:
            return
        if h.next < C.sizeof(h):
            raise OSError("Malformed process snapshot")
        pos += h.next
    raise OSError("Incomplete process snapshot")


def _psutil_processes():
    keys = ["name", "ppid", "create_time", "cpu_times", "memory_info"]
    for p in psutil.process_iter(keys):
        if p.pid <= 0:
            continue
        info = p.info
        times, memory = info["cpu_times"], info["memory_info"]
        yield (p.pid, info["ppid"], info["name"] or str(p.pid), info["create_time"],
               times.user + times.system if times else None,
               memory.rss if memory else None, getattr(memory, "private", None))


def _children(rows, pids):
    edges = {}
    stamps = {r[0]: r[3] for r in rows}
    for pid, ppid, _, created, *_ in rows:
        # A recycled parent PID can be newer than a still-running child.
        if stamps.get(ppid) and created and stamps[ppid] > created:
            continue
        edges.setdefault(ppid, []).append(pid)
    selected = {p for p in pids if p in stamps and p > 0}
    todo = list(selected)
    while todo:
        for pid in edges.get(todo.pop(), ()):
            if pid not in selected:
                selected.add(pid)
                todo.append(pid)
    return selected


def _script(pid, name):
    if not re.fullmatch(r"(?:pythonw?(?:[0-9.]+)?|node)(?:\.exe)?", name, re.I):
        return None
    # Do not inspect -c, -m or -e inline code, or subsequent file arguments.
    for arg in psutil.Process(pid).cmdline()[1:]:
        if arg in ("-c", "-m", "-e", "--eval", "-"):
            break
        if arg.startswith("-"):
            continue
        leaf = Path(arg).name
        if len(leaf) <= 100 and re.fullmatch(r"[\w.() +@-]+\.(?:pyw?|[mc]?js)", leaf, re.I):
            return leaf
        break
    return None


class _PdhItem(C.Structure):
    _fields_ = [("instance", C.c_wchar_p), ("status", _DWORD), ("value", C.c_int64)]


class _Query(C.Structure):
    _fields_ = [("adapter", _DWORD), ("kind", _DWORD), ("data", _PTR), ("size", _DWORD)]


def _adapter(luid):
    """Translate high:low Windows adapter LUID to the PCI bus and device."""
    api = C.WinDLL("gdi32.dll")
    args = (_DWORD * 3)(luid[1], luid[0], 0)
    if api.D3DKMTOpenAdapterFromLuid(C.byref(args)):
        return None
    try:
        addr = (_DWORD * 3)()
        q = _Query(args[2], 6, C.addressof(addr), C.sizeof(addr))
        if not api.D3DKMTQueryAdapterInfo(C.byref(q)):
            return addr[0], addr[1]
    finally:
        api.D3DKMTCloseAdapter(C.byref(_DWORD(args[2])))
    return None


class _Dedicated:
    """WDDM exposes per-process dedicated bytes via PDH, not NVML."""
    _instance = re.compile(r"pid_(\d+)_luid_0x([0-9a-f]+)_0x([0-9a-f]+)_phys_\d+", re.I)

    def __init__(self):
        self.lib = C.WinDLL("pdh.dll")
        self.query, self.counter = _PTR(), _PTR()
        self.addresses = {}
        if self.lib.PdhOpenQueryW(None, 0, C.byref(self.query)):
            raise OSError("PdhOpenQuery")
        path = r"\GPU Process Memory(*)\Dedicated Usage"
        if self.lib.PdhAddEnglishCounterW(self.query, path, 0, C.byref(self.counter)):
            self.close()
            raise OSError("PdhAddEnglishCounter")

    def close(self):
        if self.query.value:
            self.lib.PdhCloseQuery(self.query)
            self.query = _PTR()

    def collect(self, cards):
        if self.lib.PdhCollectQueryData(self.query):
            return {}
        read = self.lib.PdhGetFormattedCounterArrayW
        size, count = _DWORD(), _DWORD()
        read(self.counter, 0x400, C.byref(size), C.byref(count), None)  # PDH_FMT_LARGE
        if not 0 < size.value < 16 << 20:
            return {}
        buf = C.create_string_buffer(size.value)
        if read(self.counter, 0x400, C.byref(size), C.byref(count), buf):
            return {}
        if count.value * C.sizeof(_PdhItem) > C.sizeof(buf):
            return {}
        by_pid = {}
        for row in (_PdhItem * count.value).from_buffer(buf):
            if row.status not in (0, 1) or row.value <= 0 or not row.instance:
                continue
            match = self._instance.fullmatch(row.instance)
            if not match:
                continue
            pid = int(match[1])
            luid = int(match[2], 16), int(match[3], 16)
            if luid not in self.addresses:
                self.addresses[luid] = _adapter(luid)
            idx = cards.get(self.addresses[luid])
            if idx is not None:
                key = pid, idx
                by_pid[key] = by_pid.get(key, 0) + row.value
        return by_pid


class _Memory(C.Structure):
    _fields_ = [("total", _U64), ("free", _U64), ("used", _U64)]


class _NvProcess(C.Structure):
    _fields_ = [("pid", _DWORD), ("memory", _U64), ("gpu", _DWORD), ("compute", _DWORD)]


class _Nvidia:
    def __init__(self):
        self.lib = C.WinDLL("nvml.dll") if _WIN else C.CDLL("libnvidia-ml.so.1")
        if self.lib.nvmlInit_v2():
            raise OSError("nvmlInit")
        self.pdh = _safe(_Dedicated) if _WIN else None

    def close(self):
        if self.pdh:
            self.pdh.close()
        self.lib.nvmlShutdown()

    def _query(self, name, arg, *inputs):
        try:
            func = getattr(self.lib, "nvmlDeviceGet" + name)
            if not func(*inputs, C.byref(arg)):
                return arg
        except _ERRORS:
            pass
        return None

    def _pids(self, handle):
        for which in ("Compute", "Graphics"):
            fn = getattr(self.lib, "nvmlDeviceGet" + which + "RunningProcesses_v3", None)
            if not fn:
                continue
            n = _DWORD(128)
            for _ in range(2):
                arr = (_NvProcess * n.value)()
                code = fn(handle, C.byref(n), arr)
                if code != 7 or n.value > 65536:  # NVML_ERROR_INSUFFICIENT_SIZE
                    break
                n.value += 8
            if not code:
                for entry in arr[:n.value]:
                    yield entry.pid, entry.memory if entry.memory != 2**64-1 else None

    def sample(self, warnings):
        count = self._query("Count_v2", _DWORD())
        if count is None:
            raise OSError("NVML device count unavailable")
        gpus, addresses, pid_bytes = [], {}, {}
        for idx in range(count.value):
            dev = self._query("HandleByIndex_v2", _PTR(), idx)
            if not dev or not dev.value:
                warnings.append(f"GPU {idx} 当前不可用")
                continue

            def string(suffix):
                buf = C.create_string_buffer(128)
                func = getattr(self.lib, "nvmlDeviceGet" + suffix, None)
                if func and not func(dev, buf, len(buf)):
                    return buf.value.decode("utf-8", "replace")
                return None

            def number(suffix, *args, scale=1):
                value = self._query(suffix, _DWORD(), dev, *args)
                return round(value.value / scale, 2) if value is not None else None

            mem = self._query("MemoryInfo", _Memory(), dev)
            util = self._query("UtilizationRates", (_DWORD * 2)(), dev)
            pci = self._query("PciInfo_v3", (_DWORD * 32)(), dev)
            if pci is not None:
                key = pci[5], pci[6]  # pci.bus and pci.device
                addresses[key] = idx if key not in addresses else None
            if mem is None:
                warnings.append(f"GPU {idx} 显存读数暂不可用")
            limit = number("EnforcedPowerLimit", scale=1000)
            if limit is None:
                limit = number("PowerManagementLimit", scale=1000)
            gpus.append(dict(id=idx, name=string("Name") or f"GPU {idx}", uuid=string("UUID"),
                             total=_gb(mem.total) if mem else None,
                             used=_gb(mem.used) if mem else None, free=_gb(mem.free) if mem else None,
                             percent=util[0] if util is not None else None,
                             temp=number("Temperature", 0), power=number("PowerUsage", scale=1000),
                             limit=limit, mhz=number("ClockInfo", 0)))
            for pid, amount in self._pids(dev):
                key = pid, idx
                if amount is not None or key not in pid_bytes:
                    pid_bytes[key] = amount
        if self.pdh:
            for key, value in _safe(lambda: self.pdh.collect(addresses), {}).items():
                if pid_bytes.get(key) is None:
                    pid_bytes[key] = value
        by_pid = {}
        for (pid, idx), amount in pid_bytes.items():
            by_pid.setdefault(pid, {})[str(idx)] = _gb(amount)
        return gpus, by_pid


def _smi_loads():
    """Read current loads through an independent driver client, never infer idle."""
    try:
        exe = shutil.which("nvidia-smi")
        if not exe:
            return {}
        result = subprocess.run(
            [exe, "--query-gpu=uuid,utilization.gpu", "--format=csv,noheader,nounits"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            return {}
        loads = {}
        for line in result.stdout.splitlines():
            fields = [s.strip() for s in line.split(",")]
            if len(fields) != 2 or not fields[0].startswith("GPU-"):
                continue
            if re.fullmatch(r"[0-9]{1,3}", fields[1]) and int(fields[1]) <= 100:
                loads[fields[0]] = int(fields[1])
        return loads
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return {}


def _fill_gpu_loads(cards, loads):
    filled = []
    for card in cards:
        uuid = card.get('uuid')
        value = loads.get(uuid) if uuid else None
        if card.get('percent') is None and type(value) is int and 0 <= value <= 100:
            card['percent'] = value
            filled.append(card['id'])
    return filled


class Sensors:
    def __init__(self):
        self.logical = psutil.cpu_count() or os.cpu_count() or 1
        self.physical = _safe(lambda: psutil.cpu_count(logical=False))
        self.name = _safe(_cpu_name, "CPU")
        self._roots = _disk_roots()
        self._last_times = {}
        self._last_ts = None
        self._labels = {}
        self._nv = None
        self._retry_at = 0
        self._partial_reads = 0
        self._reopen_after = 0
        self._probe_after = 0
        self._lock = threading.Lock()
        self._cpu_thread = None

    def _cpu_percent(self):
        # psutil's nonblocking counters are thread-local. Prime each sampling
        # thread with a real interval so a cold start won't falsely report idle.
        tid = threading.get_ident()
        value = psutil.cpu_percent(interval=None if tid == self._cpu_thread else .05)
        self._cpu_thread = tid
        return value

    def _processes(self, now, project_pids, gpu_usage):
        rows = list(_windows_processes() if _WIN else _psutil_processes())
        targets = _children(rows, project_pids)
        targets.update(gpu_usage)
        delta = now - self._last_ts if self._last_ts else 0
        stamps, values = {}, []
        for pid, ppid, name, created, total, rss, private in rows:
            key = pid, created
            before = self._last_times.get(key)
            percent = None
            if total is not None and before is not None and delta > 0:
                percent = round(max(0., min(100., 100 * (total - before) / (delta * self.logical))), 2)
            stamps[key] = total
            gpu = gpu_usage.get(pid, {})
            main = max(gpu, key=lambda i: gpu[i] or 0, default=None)
            values.append(dict(pid=pid, ppid=ppid, created=created, name=name, cpu=percent,
                               ram=_gb(rss), private=_gb(private), vram=gpu.get(main),
                               gpu_id=int(main) if main is not None else None,
                               vram_by_gpu=gpu))
        self._last_times, self._last_ts = stamps, now
        for field in ("private", "ram", "cpu", "vram"):
            ranked = sorted(values, key=lambda x: x[field] or 0, reverse=True)
            targets.update(x["pid"] for x in ranked[:10] if x[field])
        result = [x for x in values if x["pid"] in targets]
        self._labels = {k: v for k, v in self._labels.items() if k in stamps}
        for x in result:
            key = x["pid"], x["created"]
            if key not in self._labels:
                self._labels[key] = _safe(lambda: _script(x["pid"], x["name"]))
            x["script"] = self._labels[key]
        result.sort(key=lambda x: x["private"] or x["ram"] or 0, reverse=True)
        return result

    def _gpu_sample(self, now, warnings):
        if not self._nv and now >= self._retry_at:
            self._nv = _safe(_Nvidia)
            self._retry_at = now + 30
        if self._nv:
            try:
                cards, usage = self._nv.sample(warnings)
                if cards:
                    # NVML can enumerate cards and return memory while utilisation
                    # stops working. Zero is a real sample, never a missing one.
                    missing = [str(g['id']) for g in cards if g.get('percent') is None
                               or g.get('free') is None or g.get('total') is None]
                    if not missing:
                        self._partial_reads = 0
                    else:
                        self._partial_reads += 1
                        if now >= self._probe_after and any(
                                g.get('uuid') and g.get('percent') is None for g in cards):
                            self._probe_after = now + 5
                            filled = _fill_gpu_loads(cards, _smi_loads())
                            if filled:
                                warnings.append("GPU " + ", ".join(map(str, filled)) + " 负载来自 nvidia-smi")
                        missing = [str(g['id']) for g in cards if g.get('percent') is None
                                   or g.get('free') is None or g.get('total') is None]
                        if missing:
                            warnings.append("GPU " + ", ".join(missing) + " 负载或显存读数不完整")
                        if self._partial_reads >= 3 and now >= self._reopen_after:
                            # Keep the partial snapshot. Only reconnect the sampler
                            # on the next tick and rate-limit persistent failures.
                            self._close_nv()
                            self._reopen_after = now + 30
                            warnings.append("下一轮将重新连接 GPU 监测接口")
                    return cards, usage
                self._close_nv()
                self._retry_at = now + 10
            except _ERRORS:
                self._close_nv()
                self._retry_at = now + 10
        warnings.append("暂时无法读取 NVIDIA GPU")
        return [], {}

    def sample(self, project_pids=None):
        with self._lock:
            ts, now = time.time(), time.monotonic()
            warnings = []
            freq = _safe(psutil.cpu_freq)
            cpu = dict(name=self.name, logical=self.logical, physical=self.physical,
                       percent=_safe(self._cpu_percent), mhz=freq.current if freq else None)
            memory = dict.fromkeys(("total", "available", "used", "percent", "commit", "limit"))
            ram = _safe(psutil.virtual_memory)
            if ram:
                memory.update(total=_gb(ram.total), available=_gb(ram.available),
                              used=_gb(ram.total - ram.available), percent=ram.percent)
            else:
                warnings.append("物理内存读数不可用")
            if _WIN:
                memory["commit"], memory["limit"] = _safe(_commit, (None, None))
                if not memory["limit"]:
                    warnings.append("系统提交额度读数不可用")
            disks = []
            for root in self._roots:
                usage = _safe(lambda: psutil.disk_usage(root))
                if usage:
                    disks.append(dict(name=root[:-1] or "/", total=_gb(usage.total), free=_gb(usage.free)))
            gpus, usage = self._gpu_sample(now, warnings)
            try:
                processes = self._processes(time.monotonic(), project_pids or (), usage)
            except _ERRORS:
                processes = []
                warnings.append("进程快照暂时不可用")
            return dict(ts=ts, cpu=cpu, memory=memory, gpus=gpus, disks=disks,
                        processes=processes, warnings=warnings)

    def _close_nv(self):
        self._partial_reads = 0
        if self._nv:
            with contextlib.suppress(*_ERRORS):
                self._nv.close()
            self._nv = None
            self._retry_at = 0

    def close(self):
        with self._lock:
            self._close_nv()
