"""The concise, shared rules returned to every client."""
VERSION="1.0"
PROTOCOL=dict(version='1.2',rules=[
    "统一报「预计用多少，持续几分钟」。例如 GPU 30%，20 分钟。项目和时间自动补齐。",
    "GPU 用单卡百分比，CPU 用逻辑线程数，内存、提交量和显存用 GiB。按峰值估计，时间用分钟。",
    "plan 只记录本项目计划。run 会自动申报、协调、等待和归还。获配后再启动，结束自动释放，预计时间不是强制截止时间。",
    "可缩减才填最低需求。先实际减量再归还，扩容先申请。",
    "申报时只看资源余量和任务数量。心跳只维护本任务。不汇报常规进度或调额。仅在排队满 3 分钟仍需协商时用 negotiate，协商请求按需查阅。用户手动发送的消息直接进入目标会话队列。" 
],example="python client.py plan --project 项目名 --gpu 30 --minutes 20")
UNITS=dict(cpu='CPU {} 线程',ram='内存 {} GiB',commit='提交量 {} GiB',gpu='GPU {}%',vram='显存 {} GiB')
LIMITS=dict(cpu=(1,4096,True),ram=(0.01,1000000,False),commit=(0.01,1000000,False),gpu=(1,100,True),vram=(0.01,50000,False))

def describe(row):
    return ' · '.join(fmt.format(f'{row[k]:g}') for k,fmt in UNITS.items() if row.get(k) and
         not (k=='commit' and row.get('ram')==row[k]))

