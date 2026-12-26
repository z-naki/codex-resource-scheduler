"""Loopback-only API. Execution always stays with the requesting client."""
import json,time,logging,threading,re,secrets,socket,sys
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from hub.config import HOST,PORT,ADDR,URL,DATA,ROOT,NAME,use_ticket
from hub.sensors import Sensors
from hub.protocol import PROTOCOL,VERSION
from hub.store import Store,Problem,string

static={'/':('index.html','text/html'),'/ui.js':('ui.js','text/javascript'),
        '/ui.css':('ui.css','text/css'),'/mark.svg':('mark.svg','image/svg+xml')}

def ui_revision():
    return '-'.join(str((ROOT/'static'/name).stat().st_mtime_ns) for name,_ in static.values())

def admin_install_dir():
    """Use a home-relative path in copyable instructions when possible."""
    home=Path.home()
    if ROOT.is_relative_to(home):
        return str(Path('~')/ROOT.relative_to(home))
    return str(ROOT)

class LocalServer(ThreadingHTTPServer):
    allow_reuse_address=False
    request_queue_size=48
    daemon_threads=False
    def server_bind(self):
        if hasattr(socket,'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
        super().server_bind()
    def handle_error(self,*args):
        if not isinstance(sys.exc_info()[1],(BrokenPipeError,ConnectionError,TimeoutError)):
            logging.exception('request failed')

class Handler(BaseHTTPRequestHandler):
    server_version='LocalHub'
    sys_version=''
    def log_message(self,*args):pass
    def setup(self):
        super().setup()
        self.connection.settimeout(6)
    def answer(self,data,status=200,cookie=None):
        if isinstance(data,tuple):
            buf,kind=data
        else:
            kind='application/json'
            buf=json.dumps(data,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()
        self.send_response(status)
        self.send_header('Content-Type',kind+'; charset=utf-8')
        self.send_header('Content-Length',str(len(buf)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('X-Frame-Options','DENY')
        self.send_header('Content-Security-Policy',"default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        if cookie:self.send_header('Set-Cookie',cookie)
        self.end_headers()
        self.wfile.write(buf)
    def handle_route(self):
        try:
            if self.headers.get_all('Host')!=[ADDR] or self.headers.get('Origin',URL)!=URL:
                raise Problem('仅接受本机控制台请求',403)
            if self.headers.get('Sec-Fetch-Site') in ('cross-site','same-site'):raise Problem('不允许跨站请求',403)
            d={}
            if self.command=='POST':
                if self.headers.get_content_type()!='application/json':raise Problem('仅接受 JSON',415)
                try:
                    n=int(self.headers.get('Content-Length') or 0)
                    if not 0<n<=32768:raise Problem('数据长度错误',413)
                    raw=self.rfile.read(n).decode()
                    d=json.loads(raw)
                    if not isinstance(d,dict):raise ValueError()
                    json.dumps(d,ensure_ascii=False,allow_nan=False).encode()
                except (ValueError,RecursionError):raise Problem('JSON 格式无效')
            self.route(self.command,self.path,d)
        except Problem as e:self.answer(dict(error=e.message,code=e.code),e.http)
        except (ConnectionError,TimeoutError):pass
        except Exception:
            logging.exception('API error')
            self.answer(dict(error='本地调度器发生异常，请查看日志',code='internal'),500)
    do_POST=do_GET=handle_route
    def route(self,method,path,d):
        get=method=='GET'
        h=self.server
        s=h.db
        if get and path in static:
            name,mime=static[path]
            buf=(ROOT/'static'/name).read_bytes()
            if name=='index.html':
                buf=buf.replace(b'__HUB_UI_REVISION__',ui_revision().encode())
            return self.answer((buf,mime))
        if get and path=='/api/health':return self.answer(dict(service=NAME,version='1.2',features=['queue_priority','codex_delivery','quiet_negotiation'],ready=not h.stop.is_set()))
        if get and path=='/api/protocol':return self.answer(PROTOCOL)
        if path.startswith('/api/admin/'):
            if self.headers.get('X-Hub-Admin')!='1':raise Problem('需要管理员入口',403)
            if not get and path=='/api/admin/session':
                if not use_ticket(string(d.get('ticket'),150)):raise Problem('入口已过期，请重新双击启动器',401)
                key=secrets.token_urlsafe(32)
                with s.lock:
                    h.sessions={k:v for k,v in h.sessions.items() if v>time.monotonic()}
                    h.sessions[key]=time.monotonic()+86400
                return self.answer({'ok':True},cookie=f'crh_{PORT}={key}; HttpOnly; SameSite=Strict; Path=/api/admin/')
            c=SimpleCookie()
            c.load(self.headers.get('Cookie',''))
            k=c.get('crh_'+str(PORT))
            if not k or h.sessions.get(k.value,0)<time.monotonic():raise Problem('请从本机启动器进入控制台',401,'login')
            if get and path=='/api/admin/state':
                return self.answer(dict(s.snapshot(),ui_revision=ui_revision(),version='1.2',
                                        install_dir=admin_install_dir()))
            if not get:
                if path=='/api/admin/settings':return self.answer(s.settings(d))
                if path=='/api/admin/dispatch':
                    if h.stop.is_set():raise Problem('正在更新服务，请稍后重试',503)
                    return self.answer(s.deliver(d))
                if path=='/api/admin/messages':raise Problem('请刷新网页并指定一个 Codex 会话后再发送',409)
                if path=='/api/admin/projects':return self.answer(s.project_action(None,'create',d))
                m=re.fullmatch(r'/api/admin/(projects|jobs)/([a-f0-9]{16})/([a-z]+)',path)
                if m and m[1]=='projects' and m[3] in ('approve','reject','revoke','rotate','delete'):
                    return self.answer(s.project_action(m[2],m[3],d))
                if m and m[1]=='jobs' and m[3] in ('cancel','free','prioritize','unprioritize'):
                    return self.answer(s.updatejob(None,m[2],m[3],d))
                if path=='/api/admin/stop':
                    with s.lock:
                        if any(j['status'] in ('running','waiting') for j in s.state['jobs']):
                            raise Problem('仍有任务运行或排队，请先等待它们结束或释放配额',409)
                        if any(m.get('delivery')=='sending' for m in s.state['messages']):raise Problem('正在投递消息',409)
                        h.stop.set()
                    self.answer(dict(ok=True))
                    h.shutdown()
                    return
        else:
            if not get and path=='/api/enroll':return self.answer(s.enroll(d))
            if not get and path=='/api/claim':return self.answer(s.claim(d))
            auth=self.headers.get('Authorization','')
            if not auth.startswith('Bearer '):raise Problem('需要项目密钥',401,'unauthorized')
            key=auth[7:]
            if not get and path in ('/api/jobs','/api/plans','/api/intent','/api/negotiate','/api/messages') and self.headers.get('X-Hub-Protocol')!=VERSION:
                raise Problem('请先运行 client.py protocol 并使用当前版本客户端',409,'protocol')
            if not get and path in ('/api/plans','/api/intent'):return self.answer(s.plan(key,d))
            if not get and path=='/api/negotiate':return self.answer(s.negotiate(key,d))
            if get and path=='/api/me':return self.answer(s.me(key))
            if get and path=='/api/status':return self.answer(s.snapshot(key))
            if get and path=='/api/messages':return self.answer(s.snapshot(key,True))
            if not get and path=='/api/messages':return self.answer(s.send(key,d))
            if not get and path=='/api/jobs':
                with s.lock:
                    if h.stop.is_set():raise Problem('正在停止服务',503)
                    data=s.request(key,d)
                return self.answer(data)
            m=re.fullmatch(r'/api/jobs/([a-f0-9]{16})/(beat|release|resize)',path)
            if not get and m:return self.answer(s.updatejob(key,m[1],m[2],d))
        raise Problem('没有该接口',404)
def sample(h,sensors):
    while not h.stop.wait(1.5):
        try:h.db.update(sensors.sample(h.db.pids()))
        except Exception:logging.exception('Metrics update failed')
def main():
    DATA.mkdir(parents=True,exist_ok=True)
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s',
        handlers=[RotatingFileHandler(DATA/'service.log',maxBytes=524288,backupCount=2,encoding='utf-8')])
    with LocalServer((HOST,PORT),Handler) as h:
        h.sessions={}
        h.stop=threading.Event()
        sensors=Sensors()
        initial=sensors.sample()
        h.db=Store(DATA/'hub.sqlite3',initial)
        h.db.update(initial)
        t=threading.Thread(target=sample,args=(h,sensors),daemon=True)
        t.start()
        logging.info('Ready at %s',URL)
        try:h.serve_forever(poll_interval=.25)
        except KeyboardInterrupt:pass
        finally:
            h.stop.set();t.join()
            h.server_close()
            sensors.close();h.db.close()
            logging.info('Stopped')
if __name__=='__main__':
    try:main()
    except Exception:
        logging.exception('Startup failed')
        raise

