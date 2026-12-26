from pathlib import Path
import os,hashlib,secrets,time

ROOT=Path(__file__).resolve().parent.parent
DATA=Path(os.getenv('CODEX_HUB_DATA_DIR') or ROOT/'data').resolve()
PORT=int(os.getenv('CODEX_HUB_PORT','19743'))
HOST='127.0.0.1'
ADDR=f'{HOST}:{PORT}'
URL='http://'+ADDR
NAME='CodexResourceHub'

def ticket_file(s):
    return DATA/'tickets'/hashlib.sha256(s.encode('utf-8')).hexdigest()

def new_ticket():
    ticket=secrets.token_urlsafe(32)
    path=ticket_file(ticket)
    path.parent.mkdir(parents=True,exist_ok=True)
    for f in path.parent.glob('?'*64):
        try:
            if f.is_file() and time.time()-f.stat().st_mtime>120:f.unlink()
        except OSError:pass
    path.touch(exist_ok=False)
    return ticket

def use_ticket(s):
    f=ticket_file(s)
    try:
        age=time.time()-f.stat().st_mtime
        f.unlink()
        return 0<=age<120
    except OSError:return False

