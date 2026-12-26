"""Read only the name of a linked Codex thread. Never read its messages."""
import os,re,sqlite3,json,time,threading
from pathlib import Path
from contextlib import closing
_lock=threading.RLock()
_cache={}
def valid(t):
    return isinstance(t,str) and re.fullmatch('[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}',t)
def clean(name):
    return ' '.join(str(name or '').split())[:120].strip()
def lookup(thread_id):
    if not valid(thread_id):return ''
    root=Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex')
    with _lock:
        now=time.monotonic()
        k=(root,thread_id)
        if k in _cache and now-_cache[k][0]<15:return _cache[k][1]
        result=''
        try:
            for file in sorted(root.glob('state_*.sqlite'),key=lambda p:p.stat().st_mtime,reverse=True):
                try:
                    with closing(sqlite3.connect(file.resolve().as_uri()+'?mode=ro',uri=True,timeout=.1)) as conn:
                        row=conn.execute('SELECT name FROM threads WHERE id=? LIMIT 1',(thread_id,)).fetchone()
                        if row and row[0]:
                            result=clean(row[0])
                            break
                except sqlite3.Error:continue
            if not result:
                with (root/'session_index.jsonl').open(encoding='utf8') as f:
                    for line in f:
                        if thread_id not in line:continue
                        try:
                            row=json.loads(line)
                            if row.get('id')==thread_id:result=clean(row.get('thread_name'))
                        except (ValueError,AttributeError):continue
        except OSError:pass
        _cache[k]=(now,result)
        return result

