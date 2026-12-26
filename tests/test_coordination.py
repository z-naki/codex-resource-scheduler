import unittest
from copy import deepcopy
from unittest.mock import patch
from hub.store import Problem, Store


class Coordination(unittest.TestCase):
    def setUp(self):
        self.t=5000
        self.metrics=dict(cpu=dict(logical=16, percent=0),
            memory=dict(total=24,available=18,percent=25,limit=36,commit=12),
            gpus=[dict(id=0,total=16,free=14,used=2,percent=0)],processes=[])
        self.store=Store(':memory:',deepcopy(self.metrics),clock=lambda:self.t)
        self.addCleanup(self.store.close)
        self.a=self.store.project_action(None,'create',dict(name='A'))['key']
        self.b=self.store.project_action(None,'create',dict(name='B'))['key']

    def job(self,key,**kw):
        return self.store.request(key,dict(request_id='q',label='X',cpu=2,ram=4,**kw))

    def test_elastic_versus_fixed(self):
        a=self.job(self.a,gpu=65,vram=6)
        b=self.job(self.b,gpu=50,vram=9,minimum=dict(gpu=30,vram=5))
        self.assertEqual((b['status'],b['gpu'],b['vram']),('running',35,7))
        with self.assertRaises(Problem):
            self.store.updatejob(self.b,b['id'],'resize',dict(gpu=36))
        self.store.updatejob(self.a,a['id'],'resize',dict(gpu=30))
        self.assertEqual(self.store.updatejob(self.b,b['id'],'resize',dict(gpu=50))['gpu'],50)

    def test_heartbeat_is_silent_and_reports_do_not_change_clock(self):
        j=self.job(self.a,gpu=70,vram=3)
        self.t+=5
        self.assertEqual(self.job(self.b,gpu=40,vram=1)['status'],'waiting')
        self.t+=1
        self.store.plan(self.b,dict(minutes=20,gpu=30))
        self.t+=1
        self.store.send(None,dict(to='A',text='下一轮缩小批量'))
        r=self.store.updatejob(self.a,j['id'],'beat',{})
        self.assertNotIn('waiting_peers',r)
        self.assertNotIn('notices',r)
        self.assertNotIn('availability',r)
        visible=self.store.snapshot(self.a,True)['messages']
        self.assertEqual(len(visible),1)
        self.assertEqual(visible[0]['text'],'下一轮缩小批量')
        self.assertNotIn('availability',visible[0])
        self.assertNotIn('GPU 30%',str(visible))
        self.assertEqual(j['availability']['running'],0)
        state=self.store.snapshot(self.a)
        self.assertEqual((state['running'],state['waiting']),(1,1))
        self.assertNotIn('messages',state)
        self.assertNotIn('projects',state)
        self.assertEqual([j['id']],[x['id'] for x in state['jobs']])
        self.assertEqual(set(self.store.me(self.a)),{'me'})
        self.assertEqual(self.store.snapshot(self.a)['me']['last_request'],5000)
        self.assertEqual(self.store.snapshot(self.b)['me']['last_request'],5006)

    def test_follow_title(self):
        p=self.store.enroll(dict(name='原标题',thread_id='00000000-0000-0000-0000-000000000123',claim='A'*32))
        self.store.project_action(p['id'],'approve',{})
        with patch('hub.store.lookup',return_value='新标题'):
            self.store.update(deepcopy(self.metrics))
        self.assertEqual(self.store.snapshot()['projects'][-1]['display_name'],'新标题')
        self.assertEqual(self.store.send(None,dict(to='新标题',text='hello'))['receiver'],p['id'])

    def test_external_load_and_shrink(self):
        self.metrics['gpus'][0]['percent']=72
        self.store.update(deepcopy(self.metrics))
        self.assertEqual(self.job(self.a,gpu=30,vram=3)['status'],'waiting')
        self.assertEqual(self.job(self.b,gpu=30,vram=3,minimum={'gpu':20})['gpu'],28)


    def blocked(self, flexible=True, minutes=30):
        options=dict(minimum={'cpu':3}) if flexible else {}
        one=self.store.request(self.a,dict(label='hidden',request_id='holder',cpu=11,ram=2,minutes=minutes,**options))
        two=self.store.request(self.b,dict(label='private',request_id='wait',cpu=6,ram=3,minutes=10))
        self.assertEqual(two['status'],'waiting')
        return one,two

    def keep(self,a,b):
        self.t+=182
        for j in self.store.state['jobs']:j['heartbeat']=self.t
        self.store.update(deepcopy(self.metrics))

    def test_cooperation_once_and_expiry(self):
        a,b=self.blocked()
        self.assertFalse(self.store.negotiate(self.b,{})['sent'])
        self.keep(a,b)
        self.assertTrue(self.store.negotiate(self.b,{})['sent'])
        self.assertFalse(self.store.negotiate(self.b,{})['sent'])
        self.assertEqual(len(self.store.snapshot(self.a,True)['messages']),1)
        self.assertNotIn('private',repr(self.store.snapshot(self.a,True)))
        self.assertNotIn('messages',self.store.snapshot(self.a))
        self.assertNotIn('notices',self.store.updatejob(self.a,a['id'],'beat',{}))
        self.store.updatejob(self.a,a['id'],'resize',dict(cpu=7))
        self.assertEqual(self.store.snapshot(self.a,True)['messages'],[])
        self.assertEqual(self.store.snapshot(self.b)['jobs'][0]['status'],'running')

    def test_fixed_no_message(self):
        a,b=self.blocked(False)
        self.keep(a,b)
        self.assertFalse(self.store.negotiate(self.b,{})['sent'])
        with self.assertRaises(Problem):self.store.send(self.a,dict(to='B',text='free now'))

    def test_external_pressure_no_request(self):
        a,b=self.blocked()
        self.metrics['cpu']['percent']=80
        self.keep(a,b)
        self.assertFalse(self.store.negotiate(self.b,{})['sent'])

    def test_short_remaining_quiet(self):
        a,b=self.blocked(minutes=7)
        self.keep(a,b)
        self.assertFalse(self.store.negotiate(self.b,{})['sent'])

