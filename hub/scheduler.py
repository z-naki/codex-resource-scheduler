"""Admission control. All memory fields are GiB, not decimal GB."""
import math
import time

DEFAULTS = dict(cpu_keep=2, ram_keep=3, commit_keep=3, vram_keep=1,
                gpu_busy=92, paused=False, bypass=3)
TIMEOUT = 45

def usage(jobs, metrics):
    """Credit a process at most once; do not trust reused PIDs."""
    procs = {p['pid']: p for p in metrics.get('processes', [])}
    roots = {}
    for j in jobs:
        if j['status'] != 'running': continue
        u = j['actual'] = dict(cpu=0.0,ram=0.0,commit=0.0,vram=0.0,pids=[],vram_known=False)
        pid = j.get('pid')
        p = procs.get(pid)
        if p and j.get('created') and abs((p.get('created') or 0) - j['created']) < .05:
            roots.setdefault(pid, j)
    for pid,p in procs.items():
        n, seen = p, set()
        while n and n['pid'] not in seen:
            seen.add(n['pid'])
            if n['pid'] in roots:
                j = roots[n['pid']]
                a = j['actual']
                a['pids'].append(pid)
                a['cpu'] += (p.get('cpu') or 0)*metrics['cpu']['logical']/100
                a['ram'] += p.get('ram') or 0
                a['commit'] += p.get('private') or 0
                v = (p.get('vram_by_gpu') or {}).get(str(j.get('device')))
                if v is None and str(p.get('gpu_id')) == str(j.get('device')):v=p.get('vram')
                if v is not None:
                    a['vram_known'] = True
                    a['vram'] += v
                break
            parent = procs.get(n.get('ppid'))
            if parent and (parent.get('created') or 0) > (n.get('created') or 0) + .05: break
            n=parent

def budget(running, metrics, cfg):
    c=metrics['cpu']; m=metrics['memory']
    def left(k, free, ceiling, reserve, rows):
        if free is None or ceiling is None: return 0
        pledged = sum(j[k] for j in rows)
        rest = sum(max(0,j[k] - j.get('actual',{}).get(k,0)) for j in rows)
        return max(0, min(ceiling - pledged, free - rest) - reserve)
    raw_cpu = c['logical']*(1-(c.get('avg',c['percent']) or 0)/100) if c.get('percent') is not None else 0
    commit_free = m['limit']-m['commit'] if m.get('limit') and m.get('commit') is not None else None
    b = dict(cpu=math.floor(left('cpu',raw_cpu,c['logical'],cfg['cpu_keep'],running)),
             ram=round_down(left('ram',m['available'],m['total'],cfg['ram_keep'],running)),
             commit=round_down(left('commit',commit_free,m.get('limit'),cfg['commit_keep'],running)),
             reserved={k:round(sum(j[k] for j in running),2) for k in ('cpu','ram','commit','gpu','vram')},
             gpus=[],tracked=len(running))
    for g in metrics['gpus']:
        rows = [j for j in running if j['gpu'] and str(j['device'])==str(g['id'])]
        busy = g.get('avg',g.get('percent'))
        # Instantaneous GPU utilisation is a pressure signal, not VRAM.
        declared=sum(j['gpu'] for j in rows)
        # Subtract observed pressure once. Ignore <=5% incidental desktop activity.
        load=100 if busy is None else (0 if busy<=5 else math.ceil(busy))
        share=max(0,100-max(declared,load))
        b['gpus'].append(dict(id=g['id'],gpu=share,reserved_gpu=declared,
          vram=round_down(left('vram',g.get('free'),g.get('total'),cfg['vram_keep'],rows)),
          high=busy is not None and busy>=cfg['gpu_busy'] and cfg['gpu_busy']<=100,
          busy=busy, reserved_vram=round(sum(j['vram'] for j in rows),2),running=len(rows)))
    return b

def round_down(x):
    return math.floor(x*100+1e-6)/100

def device_list(j,metrics):
    return [g for g in metrics['gpus'] if j.get('requested','auto')=='auto' or str(g['id'])==str(j['requested'])]

def impossible(j,metrics,cfg):
    c,m=metrics['cpu'],metrics['memory']
    if j['cpu']>max(0,c['logical']-cfg['cpu_keep']):return 'CPU 申请超过可分配的逻辑核数'
    if m.get('total') and j['ram']>m['total']-cfg['ram_keep']:return '内存申请超过可分配的物理内存'
    if m.get('limit') and j['commit']>m['limit']-cfg['commit_keep']:return '预计提交量超过当前可分配的提交上限'
    if j['gpu']:
        devices=device_list(j,metrics)
        if not devices: return '没有可用的目标 GPU，请检查设备编号和监测状态'
        if all(g.get('total') and j['vram']>g['total']-cfg['vram_keep'] for g in devices):
            return '显存申请超过单卡可分配的容量'
    return ''

def assess(j,b,cfg):
    reasons=[]
    for k,title,unit in [('cpu','CPU',' 核'),('ram','内存',' GiB'),('commit','Windows 提交余量',' GiB')]:
        if j[k]>b[k]: reasons.append((k,f'{title}不足，需要 {j[k]:g}{unit}，可分配 {b[k]:g}{unit}'))
    device=None
    if j['gpu']:
        cards=[g for g in b['gpus'] if j['requested']=='auto' or str(j['requested'])==str(g['id'])]
        if not cards: reasons.append(('gpu','目标 GPU 未连接或监测不可用'))
        else:
            def judge(g):
                if g['busy'] is None:return f"GPU {g['id']} 负载读数不可用"
                if g['high']:return f"GPU {g['id']} 近期平均负载 {g['busy']:.0f}%，等待负载回落"
                if g['gpu']<j['gpu']:return f"GPU {g['id']} 计算份额不足，需要 {j['gpu']}%，尚余 {g['gpu']}%"
                if g['vram']<j['vram']:return f"GPU {g['id']} 显存不足，需要 {j['vram']:g} GiB，可分配 {g['vram']:g} GiB"
                return ''
            cards.sort(key=lambda g:(bool(judge(g)), -g['vram'],g['busy'] or 0))
            card=cards[0]; why=judge(card)
            if why: reasons.append(('gpu',why))
            else: device=card['id']
    return reasons,device

def fit(j,b,cfg):
    why,device=assess(j,b,cfg)
    if not why or not j.get('minimum'):return why,device,{}
    low={**j,**j['minimum']}
    why,device=assess(low,b,cfg)
    if why:return why,device,{}
    amounts={k:min(j[k],b[k]) for k in ('cpu','ram','commit')}
    if j['gpu']:
        card=next(c for c in b['gpus'] if c['id']==device)
        amounts.update({k:min(j[k],card[k]) for k in ('gpu','vram')})
    return [],device,amounts

def schedule(jobs,metrics,cfg,now=None,healthy=True):
    now=time.time() if now is None else now
    active=[j for j in jobs if j['status']=='running']
    usage(active,metrics)
    waiting=sorted((j for j in jobs if j['status']=='waiting'),
                   key=lambda j:(not j.get('priority'),j['queued']))
    assigned=[]
    b=budget(active,metrics,cfg)
    ahead=[]
    for j in waiting:
        why,device,amounts=fit(j,b,cfg)
        # A pinned job blocks all bypass until it starts. Running jobs keep their
        # allocations, and ordinary fairness resumes in the same pass after grant.
        if ahead and ahead[0][0].get('priority'):
            why=[('priority','等待最高优先级任务先启动')]
        if not healthy: why=[('offline','系统采样暂不可用，等待恢复')]
        if cfg['paused']:why=[('pause','管理员已暂停放行新任务')]
        if not why:
            for old,cks in ahead:
                if old.get('skips',0)<cfg['bypass']: continue
                # A blocked GPU must not stall unrelated CPU jobs.
                if 'gpu' in cks and (not j['gpu'] or old['requested'] not in ('auto',str(device))):
                    if len(cks)==1:continue
                why=[('fair','已为先到的任务保留优先权')]
                break
        if why:
            j['reason']='；'.join(v for k,v in why)
            ahead.append((j,{k for k,v in why}))
            j['position']=len(ahead)
        else:
            for old,cks in ahead:
                if 'gpu' in cks and len(cks)==1 and not j['gpu']:continue
                old['skips']=old.get('skips',0)+1
            j.update(amounts)
            if j.get('priority'):j['priority']=False
            j.update(status='running',started=now,reason='',device=device,position=0)
            active.append(j);assigned.append(j)
            b=budget(active,metrics,cfg)
    return assigned,b


