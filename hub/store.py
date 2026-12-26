"""Small, crash-safe store for local resource reservations and project grants."""
from contextlib import contextmanager
from copy import deepcopy
import hashlib,hmac,json,math,secrets,sqlite3,threading,time,unicodedata,re
from pathlib import Path
import psutil
from .scheduler import DEFAULTS, schedule, impossible, TIMEOUT, assess
from .protocol import LIMITS,describe,VERSION
from .titles import lookup,valid
from .delivery import ORIGIN,LIMIT,dispatch
from .coordination import candidate,MIN_WAIT,COOLDOWN

def scrub(t): return hashlib.sha256(t.encode('utf8')).hexdigest()
def token(prefix):return prefix+secrets.token_urlsafe(24)
def ident():return secrets.token_hex(8)
def canonical(name):return unicodedata.normalize("NFKC",name).strip().casefold()
class Problem(Exception):
    def __init__(self,message,http=400,code='invalid'):
        self.message,self.http,self.code=message,http,code
        super().__init__(message)
def string(raw, length=100, optional=False):
    if raw is None and optional:return ''
    if not isinstance(raw,str) or (not optional and not raw.strip()) or len(raw)>length or any(ord(c)<32 and c not in '\r\n\t' for c in raw):
        raise Problem(f'请填写有效文本，最多 {length} 个字符')
    return raw.strip()
def number(v,lo,hi,integer=False):
    if type(v) not in (int,float) or not lo<=v<=hi or not math.isfinite(v) or (integer and int(v)!=v):
        raise Problem(f'数值应在 {lo:g} 至 {hi:g} 之间'+('，且为整数' if integer else ''))
    return int(v) if integer else math.ceil(float(v)*1000-1e-8)/1000
def newstate():
    return dict(projects=[],jobs=[],settings=DEFAULTS.copy(),messages=[],events=[],seq=0)
def find(rows,key,what='项目'):
    for row in rows:
        if row['id']==key:return row
    raise Problem(what+'不存在',404,'not_found')
def pid_info(pid):
    if not pid:return None
    try:
        p=psutil.Process(pid)
        return p.create_time() if p.is_running() else None
    except (psutil.NoSuchProcess,psutil.ZombieProcess):return None
    except (psutil.AccessDenied,OSError):return -1
def alive(j):
    if not j.get('pid') or not j.get('created'):return False
    cur=pid_info(j['pid'])
    return cur==-1 or (cur is not None and abs(cur-j['created'])<.05)
def public(p):
    return {k:v for k,v in p.items() if k not in ('key_hash','claim_hash','retired','canon')}
def publicjob(j):return {k:v for k,v in j.items() if k not in ('created','request_id')}
def project_name(data):
    name=string(data.get('name'),120)
    if canonical(name) in ('*','控制台') or re.search(r'[\r\n\t]',name):raise Problem('请使用单行项目名称')
    return name

class Store:
    def __init__(self,path,metrics,clock=time.time):
        self.clock=clock
        self.db=sqlite3.connect(str(path),isolation_level=None,check_same_thread=False)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL)')
        row=self.db.execute('SELECT value FROM state WHERE id=1').fetchone()
        self.state=json.loads(row[0]) if row else newstate()
        for m in self.state['messages']:
            if m.get('delivery')=='sending':
                m.update(delivery='unknown',detail='服务上次退出时没有收到回执，请先核对会话')
        self.lock=threading.RLock()
        self.metrics=metrics
        self.last_sample=clock()
        self.budget={}
        self.history=[]
        self.dirty=False
        self.started=clock()
        with self.lock:self.reconcile()
    def close(self):
        with self.lock:self.save();self.db.close()
    def save(self):
        if self.dirty:
            payload=json.dumps(self.state,ensure_ascii=False,separators=(',',':'),allow_nan=False)
            self.db.execute('INSERT OR REPLACE INTO state VALUES(1,?)',(payload,))
            self.dirty=False
    @contextmanager
    def change(self):
        with self.lock:
            old=deepcopy(self.state)
            try:
                yield
                self.reconcile()
            except Exception:
                self.state=old;self.dirty=False
                raise
    def event(self,kind,text):
        ev=self.state['events']
        ev.insert(0,dict(id=ident(),ts=self.clock(),kind=kind,text=text))
        del ev[160:];self.dirty=True
    def pids(self):
        with self.lock:return sorted({j['pid'] for j in self.state['jobs'] if j['status']=='running' and j.get('pid')})
    def update(self,metrics):
        with self.lock:
            now=self.clock();self.last_sample=now
            for p in self.state['projects']:
                if p.get('thread_id') and p['status'] in ('approved','pending'):
                    name=lookup(p['thread_id'])
                    if name and name!=p.get('display_name'):
                        p['display_name']=name
                        self.dirty=True
            m=metrics['memory']; c=metrics['cpu']
            self.history.append(dict(t=now,cpu=c['percent'],ram=m['percent'],
               commit=round(100*m['commit']/m['limit'],2) if m.get('limit') and m.get('commit') is not None else None,
               gpu=[g.get('percent') for g in metrics['gpus']],
               vram=[round(100*g['used']/g['total'],2) if g.get('total') and g.get('used') is not None else None for g in metrics['gpus']]))
            self.history=self.history[-600:]
            samples=[e for e in self.history[-8:] if e['t']>=now-8]
            for i,device in enumerate([c]+metrics['gpus']):
                vals=[e['cpu'] if i==0 else (e['gpu'][i-1] if len(e['gpu'])>=i else None) for e in samples]
                vals=[v for v in vals if v is not None]
                if vals:device['avg']=round(sum(vals)/len(vals),2)
            self.metrics=metrics
            self.reconcile()
    def finish(self,j,status,why):
        j.pop('priority',None)
        j.update(status=status,finished=self.clock(),reason=why,position=0)
        j.pop('actual',None)
        self.event('release',f"{j['project']} · {j['label']} · {why}")
    def reconcile(self):
        now=self.clock()
        s=self.state
        for j in s['jobs']:
            if j['status'] not in ('waiting','running'):continue
            if j.get('draining') or now-j['heartbeat']>TIMEOUT:
                if j['status']=='running' and alive(j):
                    if not j.get('lost'):
                        j['lost']=True
                        self.event('notice',j['project']+' · 心跳已停止，保留存活进程的资源')
                    continue
                self.finish(j,'expired','进程已退出或心跳过期')
        added,self.budget=schedule(s['jobs'],self.metrics,s['settings'],now,now-self.last_sample<12)
        for j in added:
            if j.get('device') is not None:
                g=next((g for g in self.metrics['gpus'] if g['id']==j['device']),{})
                if g.get('uuid'):j['gpu_uuid']=g['uuid']
            self.event('grant',f"{j['project']} · {j['label']} 已获准运行")
        if len(s['jobs'])>350:
            s['jobs']=[j for j in s['jobs'][:-250] if j['status'] in ('running','waiting')]+s['jobs'][-250:]
            self.dirty=True
        self.save()
    def authenticate(self,key):
        digest=scrub(key)
        if len(key)>20:
            for p in self.state['projects']:
                if p['status']=='approved' and hmac.compare_digest(p.get('key_hash',''),digest):
                    if p.get('claim_hash'):p.pop('claim_hash',None);self.dirty=True
                    if int(self.clock()/30)!=int(p.get('seen',0)/30):self.dirty=True
                    p['seen']=self.clock()
                    return p
        raise Problem('项目密钥无效或已撤销',401,'unauthorized')
    def addproject(self,d,manual):
        name=project_name(d); agent=string(d.get('agent'),80,True);note=string(d.get('note'),360,True)
        tid=d.get('thread_id') or ''
        if tid and not valid(tid):raise Problem('Codex 会话标识无效')
        canon=canonical(name)
        claim=None if manual else string(d.get('claim'),180)
        if claim is not None and len(claim)<28:raise Problem('申请凭据长度不足')
        rows=self.state['projects']
        for p in rows:
            if p['status'] in ('approved','pending') and (p['canon']==canon or (tid and p.get('thread_id')==tid)):
                if tid and p.get('thread_id')!=tid:
                    name=name[:109]+' · '+tid[:8]
                    canon=canonical(name)
                    if any(q['canon']==canon and q['status'] in ('approved','pending') for q in rows):raise Problem('同名项目已接入',409)
                    continue
                if claim and hmac.compare_digest(scrub(claim),p.get('claim_hash','')):
                    return dict(id=p['id'],status=p['status'])
                raise Problem('项目名已被使用，请在项目列表中检查授权或更换名称',409,'duplicate')
        if not manual and sum(p['status']=='pending' for p in rows)>=40:raise Problem('待审批数量过多，请先处理现有申请',429)
        p=dict(id=ident(),name=name,canon=canon,agent=agent,note=note,created=self.clock(),seen=0,
               status='approved' if manual else 'pending')
        if tid:p['thread_id']=tid
        p['display_name']=name
        rows.append(p)
        if manual:
            key=token('crh_')
            p['key_hash']=scrub(key);p['approved']=self.clock()
            self.event('access',f'已手动接入 {name}')
            return dict(project=public(p),key=key)
        p['claim_hash']=scrub(claim)
        self.event('request',f'{name} 申请接入')
        return dict(id=p['id'],status='pending')
    def enroll(self,d):
        with self.change():return self.addproject(d,False)
    def claim(self,d):
        with self.change():
            p=find(self.state['projects'],d.get('id'))
            ch=string(d.get('claim'),180)
            if not hmac.compare_digest(scrub(ch),p.get('claim_hash','')):
                raise Problem('领取凭据无效或密钥已激活',403,'invalid_claim')
            if p['status']!='approved':return dict(status=p['status'])
            key='crh_'+scrub('client|'+p['id']+'|'+ch)
            p['key_hash']=scrub(key)
            self.dirty=True
            return dict(status='approved',key=key,id=p['id'],name=p['name'])
    def project_action(self,id,action,d):
        with self.change():
            if action=='create':return self.addproject(d,True)
            p=find(self.state['projects'],id)
            if action in ('approve','reject'):
                if p['status']!='pending':raise Problem('该申请已处理',409)
                p['status']='approved' if action=='approve' else 'rejected'
                if action=='approve':p['approved']=self.clock()
                self.event('access',('已批准 ' if action=='approve' else '已拒绝 ')+p['name'])
            elif action=='rotate':
                if p['status']!='approved':raise Problem('仅已授权项目可以更换密钥')
                key=token('crh_');p['key_hash']=scrub(key);p.pop('claim_hash',None);p['seen']=0
                self.event('access',p['name']+' 已更换密钥')
                return dict(key=key,project=public(p))
            elif action in ('revoke','delete'):
                p.pop('key_hash',None);p['seen']=0
                for j in self.state['jobs']:
                    if j['project_id']!=id:continue
                    if j['status']=='waiting':self.finish(j,'revoked','授权已撤销')
                    elif j['status']=='running':j['draining']=True
                if action=='delete':
                    self.state['projects'].remove(p)
                    self.state['messages']=[m for m in self.state['messages'] if id not in (m['sender'],m['receiver'])]
                else:p['status']='revoked'
                self.event('access',('已移除 ' if action=='delete' else '已撤销 ')+p['name'])
            else:raise Problem('未知操作')
            return {'ok':True}
    def request(self,key,d):
        with self.change():
            p=self.authenticate(key)
            summary=self.availability()
            rid=string(d.get('request_id'),120)
            for j in self.state['jobs']:
                if j['project_id']==p['id'] and j['request_id']==rid:return publicjob(j)
            if sum(j['project_id']==p['id'] and j['status'] in ('waiting','running') for j in self.state['jobs'])>=50:raise Problem('单项目未结束任务已达 50 个',429)
            now=self.clock()
            device=str(d.get('device','auto'))
            if device!='auto' and not re.fullmatch('[0-9]{1,3}',device):raise Problem('GPU 设备编号应为 auto 或非负整数')
            ram=number(d.get('ram'),0.01,1000000)
            pid=number(d.get('pid') or 0,0,2**32-1,True)
            j=dict(id=ident(),project=p['name'],project_id=p['id'],request_id=rid,status='waiting',
                label=string(d.get('label'),140),cpu=number(d.get('cpu'),1,4096,True),ram=ram,
                commit=number(d.get('commit') if d.get('commit') is not None else ram,0.01,1000000),
                gpu=number(d.get('gpu',0),0,100,True),vram=number(d.get('vram',0),0,50000),
                requested=device,device=None,minutes=number(d.get('minutes',30),0.01,525600),
                queued=now,heartbeat=now,position=0,skips=0,pid=pid,created=pid_info(pid))
            if bool(j['gpu'])!=bool(j['vram']):raise Problem('使用 GPU 时请同时申报 GPU 计算份额与显存')
            low=d.get('minimum',{})
            if not isinstance(low,dict) or set(low)-set(LIMITS):raise Problem('最低需求字段无效')
            j['preferred']={k:j[k] for k in LIMITS}
            j['minimum']={k:number(v,LIMITS[k][0],j[k],LIMITS[k][2]) for k,v in low.items()}
            j['protocol']=VERSION
            why=impossible({**j,**j['minimum']},self.metrics,self.state['settings'])
            if why:raise Problem(why,422,'capacity')
            p['last_request']=now
            self.state['jobs'].append(j)
            self.event('request',p['name']+' 申请运行 '+j['label'])
        return {**publicjob(j),'availability':summary}
    def updatejob(self,key,jobid,action,d):
        with self.change():
            p=self.authenticate(key) if key is not None else None
            j=find(self.state['jobs'],jobid,'任务')
            if p and j['project_id']!=p['id']:raise Problem('只能操作本项目的任务',403,'forbidden')
            if j['status'] not in ('running','waiting'):
                if action in ('prioritize','unprioritize'):raise Problem('该任务已结束，无法调整优先级',409)
                if action=='resize':raise Problem('该任务已结束',409)
                return publicjob(j)
            if action=='beat' and p:
                if int(self.clock()/12)!=int(j['heartbeat']/12) or j.get('lost'):self.dirty=True
                j['heartbeat']=self.clock();j['lost']=False
                if d.get('pid') and j['pid']!=d['pid']:
                    j['pid']=number(d['pid'],1,2**32-1,True);j['created']=pid_info(j['pid']);self.dirty=True
            elif action=='resize' and p:
                if not d or set(d)-set(LIMITS):raise Problem('请提供需要调整的资源量')
                if j['status']!='running':raise Problem('只能调整运行中任务',409)
                if not j['gpu'] and ('gpu' in d or 'vram' in d):raise Problem('请另行申请 GPU 任务')
                amounts={k:number(v,*LIMITS[k]) for k,v in d.items()}
                if any(v>j[k] for k,v in amounts.items()):
                    cfg=self.state['settings']
                    if self.clock()-self.last_sample>=12 or cfg['paused']:raise Problem('暂停扩容，稍后再试',409)
                    if any(q['status']=='waiting' and (q.get('priority') or q.get('skips',0)>=cfg['bypass']) for q in self.state['jobs']):
                        raise Problem('已有任务优先等待，暂不能扩大配额',409)
                    delta={k:max(0,round(amounts.get(k,j[k])-j[k],3)) for k in LIMITS}
                    delta['requested']=str(j['device'])
                    free=deepcopy(self.budget)
                    if delta['vram'] and not delta['gpu']:
                        delta['gpu']=1
                        for g in free['gpus']:
                            g['gpu']+=1
                            g['high']=False
                    reasons,_=assess(delta,free,cfg)
                    if reasons:raise Problem('；'.join(x[1] for x in reasons),409,'capacity')
                p['last_request']=self.clock()
                j.update(amounts)
                self.event('resize',j['project']+' · '+j['label']+' 调整为 '+describe(j))
            elif action=='release' and p:
                result=d.get('result','done')
                if result not in ('done','cancelled','failed'):raise Problem('无效的结束类型')
                if d.get('exit_code') is not None:j['exit_code']=number(d['exit_code'],-2**32,2**32,True)
                self.finish(j,{'done':'released','failed':'failed','cancelled':'cancelled'}[result],
                        {'done':'运行完成','failed':'执行失败','cancelled':'已取消'}[result])
            elif action in ('prioritize','unprioritize') and not p:
                if j['status']!='waiting':raise Problem('该任务已不在队列中',409)
                chosen=action=='prioritize'
                if chosen:
                    for other in self.state['jobs']:other.pop('priority',None)
                    j['priority']=True
                else:j.pop('priority',None)
                self.event('priority',j['project']+' · '+j['label']+(' 已设为最高优先' if chosen else ' 已取消最高优先'))
            elif action=='cancel' and not p:
                if j['status']!='waiting':raise Problem('只能取消排队中的任务',409)
                self.finish(j,'cancelled','管理员取消排队')
            elif action=='free' and not p:
                self.finish(j,'released','管理员手动释放配额，未终止进程')
            else:raise Problem('不支持的任务操作')
        return publicjob(j)

    def me(self,key):
        with self.lock:
            p=self.authenticate(key)
            self.save()
            return dict(me=public(p))

    def availability(self):
        """One anonymous pre-request snapshot. Never attach it to renewals."""
        b=self.budget
        return dict(cpu=b['cpu'],ram=b['ram'],commit=b['commit'],
            gpus=[dict(id=g['id'],gpu=0 if g['high'] else g['gpu'],vram=g['vram']) for g in b['gpus']],
            running=sum(j['status']=='running' for j in self.state['jobs']),
            waiting=sum(j['status']=='waiting' for j in self.state['jobs']))

    def settings(self,d):
        with self.change():
            cfg=self.state['settings']
            if not d or set(d)-set(DEFAULTS):raise Problem('设置项无效')
            m=self.metrics
            caps=dict(cpu_keep=(0,m['cpu']['logical']-1,True),
                ram_keep=(0,(m['memory']['total'] or 100000)-0.01,False),
                commit_keep=(0,(m['memory']['limit'] or 100000)-0.01,False),
                vram_keep=(0,100000,False),gpu_busy=(1,101,True),bypass=(0,50,True))
            for k,v in d.items():
                if k=='paused':
                    if type(v)!=bool:raise Problem('暂停开关无效')
                    cfg[k]=v
                else:cfg[k]=number(v,*caps[k])
            self.event('config',('暂停放行新任务' if cfg['paused'] else '恢复调度') if 'paused' in d else '已修改调度设置')
            return cfg.copy()
    def negotiate(self,key,d):
        def skip(reason):return dict(sent=False,reason=reason)
        with self.change():
            p=self.authenticate(key)
            if set(d)-{'job'}:raise Problem('协商只需指定自己的排队任务，不接受自由文本或指定收件人')
            now=self.clock()
            rows=self.state['jobs']
            q=min((j for j in rows if j['project_id']==p['id'] and j['status']=='waiting' and
                    (not d.get('job') or j['id']==d['job'])),key=lambda j:j['position'],default=None)
            if not q:return skip('没有符合条件的排队任务')
            if q.get('asked'):return skip('这个任务已经协商过，继续自动等待')
            if now-q['queued']<MIN_WAIT:return skip('先自动排队满 3 分钟，无需催促')
            if q['position']!=1:return skip('当前任务尚未排到队首，继续自动等待')
            cfg=self.state['settings']
            if cfg['paused'] or now-self.last_sample>=12:return skip('当前暂停调度或监测不可用')
            active=[j for j in rows if j['status']=='running']
            for donor in active:
                gaps=candidate(q,donor,active,self.metrics,cfg,self.budget,now)
                if not gaps:continue
                donor_p=find(self.state['projects'],donor['project_id'])
                if now-max(p.get('last_neg',0),donor_p.get('last_neg',0))<COOLDOWN:continue
                if donor_p['status']!='approved':continue
                self.state['seq']+=1
                mid=self.state['seq']
                q['asked']=mid
                p['last_neg']=donor_p['last_neg']=now
                msg=dict(id=mid,ts=now,kind='negotiation',job=q['id'],target_job=donor['id'],
                    sender=p['id'],receiver=donor_p['id'],to=donor_p['name'],gaps=gaps,
                    text=f"队首任务还缺 {describe(gaps)}，预计运行 {q['minutes']:g} 分钟。若能安全调低用量，可直接 resize，无需回复。")
                msg['from']=p['name']
                messages=self.state['messages'];messages.insert(0,msg);del messages[300:]
                self.dirty=True
                return dict(sent=True,reason='已向一个可让出足够资源的项目留下一条协商请求，继续自动排队')
            return skip('没有能通过一次安全调额解决等待的项目，或仍在冷却期。继续自动排队')
    def plan(self,key,d):
        if set(d)-set(LIMITS)-{'minutes','label'}:raise Problem('计划字段无效')
        r={k:number(d[k],*v) for k,v in LIMITS.items() if k in d and d[k] is not None and d[k]!=0}
        if not r:raise Problem('至少申报一项资源')
        r['minutes']=number(d.get('minutes'),0.01,525600)
        label=string(d.get('label'),100,True)
        with self.change():
            p=self.authenticate(key)
            now=p['last_request']=self.clock()
            p['plan']=dict(**r,ts=now,label=label)
            self.dirty=True
            return dict(id='plan',ts=now,kind='plan',plan=r,availability=self.availability(),
                        text=(label+' · ' if label else '')+'预计 '+describe(r)+f" · {r['minutes']:g} 分钟",
                        **{'from':p['name'],'to':'本项目'})
    def deliver(self,d):
        """Reserve an idempotency key under lock; never hold up scheduling while waiting for Codex."""
        request_id=string(d.get('request_id'),64)
        if not re.fullmatch('[0-9a-f-]{30,64}',request_id):raise Problem('缺少有效的投递编号')
        text=string(d.get('text'),LIMIT)
        to=string(d.get('project_id'),32)
        with self.change():
            target=find(self.state['projects'],to)
            if target['status']!='approved':raise Problem('项目尚未获准或已撤销',403)
            tid=target.get('thread_id')
            if not valid(tid):raise Problem('这个项目没有绑定 Codex 会话，请从目标会话执行 join')
            rows=self.state['messages']
            for old in rows:
                if old.get('delivery_id')==request_id:
                    if old['receiver']!=to or old['text']!=text:raise Problem('请求编号冲突，请重新打开窗口',409)
                    return old.copy()
            self.state['seq']+=1
            msg=dict(id=self.state['seq'],delivery_id=request_id,ts=self.clock(),kind='direct',
                sender='admin',receiver=to,to=target.get('display_name') or target['name'],text=text,
                delivery='sending',detail='等待 Codex 回执',**{'from':ORIGIN})
            rows.insert(0,msg);del rows[300:];self.dirty=True
        try:
            state,detail=dispatch(tid,text)
        except Exception:state,detail='unknown','暂无法确认投递结果，请核对目标会话后再操作'
        with self.change():
            row=next((m for m in self.state['messages'] if m.get('delivery_id')==request_id),msg)
            row.update(delivery=state,detail=detail)
            self.dirty=True
            return row.copy()
    def send(self,key,d):
        with self.change():
            if key is not None:
                self.authenticate(key)
                raise Problem('项目间已关闭自由留言。调整资源直接用 resize，需要协商请使用 negotiate',403,'quiet')
            p=dict(id='admin',name='控制台')
            to=string(d.get('to'),120)
            if to=='*':target=dict(id='*',name='*')
            elif to=='控制台':target=dict(id='admin',name='控制台')
            else:
                target=next((q for q in self.state['projects'] if q['status']=='approved' and q['canon']==canonical(to)),None)
                if not target:
                    options=[q for q in self.state['projects'] if q['status']=='approved' and canonical(q.get('display_name',''))==canonical(to)]
                    if len(options)>1:raise Problem('有多个同名会话，请使用接入时的项目名')
                    if options:target=options[0]
                if not target:raise Problem('接收项目未接入',404)
            self.state['seq']+=1
            msg={'id':self.state['seq'],'ts':self.clock(),'sender':p['id'],'receiver':target['id'],
              'from':p['name'],'to':target['name'],'text':string(d.get('text'),1200)}
            msg['kind']='message'
            if d.get('job'):
                j=find(self.state['jobs'],d['job'],'任务')
                if p and j['project_id']!=p['id']:raise Problem('只能关联本项目任务',403)
                msg['job']=j['id']
            rows=self.state['messages'];rows.insert(0,msg);del rows[300:];self.dirty=True
            return msg.copy()
    def snapshot(self,key=None,only_messages=False):
        with self.lock:
            p=self.authenticate(key) if key is not None else None
            if p:self.save()
            s=self.state
            if only_messages:
                live={j['id']:j for j in s['jobs'] if j['status'] in ('waiting','running')}
                def relevant(m):
                    if not p:return True
                    if m['receiver'] not in ('*',p['id']):return False
                    if m.get('kind')=='direct':return False
                    if m['sender']=='admin':return True
                    if m.get('kind')!='negotiation' or self.clock()-m['ts']>COOLDOWN:return False
                    q=live.get(m.get('job'));donor=live.get(m.get('target_job'))
                    if not q or q['status']!='waiting' or not donor or donor['status']!='running':return False
                    if q['position']!=1 or s['settings']['paused'] or self.clock()-self.last_sample>=12:return False
                    gaps=candidate(q,donor,[j for j in live.values() if j['status']=='running'],
                                   self.metrics,s['settings'],self.budget,self.clock())
                    return gaps==m.get('gaps')
                return dict(messages=[m for m in s['messages'] if relevant(m)])
            stale=self.clock()-self.last_sample>=12
            if p:
                # The CLI never needs other projects' identities, job labels or messages.
                current=self.availability()
                return dict(me=public(p),stale=stale,paused=s['settings']['paused'],
                    budget=self.budget,running=current['running'],waiting=current['waiting'],
                    jobs=[publicjob(j) for j in s['jobs'] if j['project_id']==p['id'] and j['status'] in ('running','waiting')])
            return dict(now=self.clock(),started=self.started,stale=stale,metrics=self.metrics,
                budget=self.budget,settings=s['settings'].copy(),messages=s['messages'][:],
                jobs=list(map(publicjob,s['jobs'])),history=self.history[:],events=s['events'][:],
                projects=list(map(public,s['projects'])))


