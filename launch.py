"""Start one local instance, open a short-lived administrator entry on request."""
import ctypes,sys,os,json,subprocess,time,http.client
from pathlib import Path
from hub.config import ROOT,DATA,HOST,PORT,NAME,URL,new_ticket

def ready():
    c=http.client.HTTPConnection(HOST,PORT,timeout=1)
    try:
        c.request('GET','/api/health')
        status=json.loads(c.getresponse().read(1024))
        if status.get('service')!=NAME:raise ValueError()
        return status.get('ready')
    except (ConnectionError,TimeoutError):return False
    except Exception:raise RuntimeError(f'端口 {PORT} 已被其他服务使用。')
    finally:c.close()

def launch():
    if not ready():
        DATA.mkdir(parents=True,exist_ok=True)
        exe=Path(sys.executable).with_name('pythonw.exe')
        if not exe.is_file():exe=sys.executable
        proc=subprocess.Popen([str(exe),str(ROOT/'server.py')],cwd=ROOT,
             creationflags=subprocess.CREATE_NO_WINDOW,stdin=subprocess.DEVNULL,
             stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        for i in range(70):
            time.sleep(.2)
            if ready():break
            if i>8 and proc.poll() is not None:break
        if not ready():raise RuntimeError('启动失败，请检查 Python、psutil 以及 '+str(DATA/'service.log'))
    if '--no-browser' not in sys.argv:
        os.startfile(URL+'/#open='+new_ticket())
    elif sys.stdout:print('Ready '+URL)
if __name__=='__main__':
    try:launch()
    except Exception as e:
        if sys.stderr:raise
        ctypes.windll.user32.MessageBoxW(None,str(e),'资源协调台',16)

