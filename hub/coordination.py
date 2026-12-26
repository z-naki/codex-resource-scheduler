"""An opt-in, single-recipient request for a genuinely actionable conflict."""
from .scheduler import assess,budget
from .protocol import LIMITS
MIN_WAIT=180
QUIET_END=300
COOLDOWN=900

def candidate(j, donor, active, metrics, cfg, current, now):
    if donor['project_id']==j['project_id'] or donor.get('draining') or donor.get('lost'):return
    remaining=donor['started']+donor['minutes']*60-now
    if 0<remaining<=QUIET_END:return
    low={**j,**j.get('minimum',{})}
    actual=donor.get('actual',{})
    # Only resources explicitly advertised as flexible can be negotiated.
    flex={k:max(0,donor[k]-max(floor,actual.get(k,0))) for k,floor in donor.get('minimum',{}).items()}
    if not any(flex.values()):return
    cards=[None] if not low['gpu'] else [g for g in current['gpus'] if low['requested'] in ('auto',str(g['id'])) and not g['high'] and g['busy'] is not None]
    for card in cards:
        available={k:current[k] for k in ('cpu','ram','commit')}
        if card:
            available.update(gpu=card['gpu'],vram=card['vram'])
        gaps={k:round(low[k]-v,3) for k,v in available.items() if low[k]>v}
        if not gaps or any(flex.get(k,0)+1e-6<v for k,v in gaps.items()):continue
        if ('gpu' in gaps or 'vram' in gaps) and donor['device']!=card['id']:continue
        trial={**donor,**{k:donor[k]-v for k,v in gaps.items()}}
        forecast=budget([trial if x['id']==donor['id'] else x for x in active],metrics,cfg)
        if not assess(low,forecast,cfg)[0]:return gaps

