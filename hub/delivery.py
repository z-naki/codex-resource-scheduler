"""Submit an explicit console message using the installed Codex CLI.

Never interpret message text as a shell command. Never auto-retry a submission
whose outcome is unknown. A queue receipt is not a read receipt.
"""
from pathlib import Path
import os,shutil,subprocess,threading
from .config import ROOT,DATA
from .titles import valid

ORIGIN='来自控制台 User'
PREFIX='【'+ORIGIN+'】\n'
LIMIT=1200
_gate=threading.BoundedSemaphore(2)

def cli():
    stored=DATA/'codex-cli.path'
    choices=[os.environ.get('CODEX_APP_RUNTIME_CLI_PATH','')]
    try:choices.append(stored.read_text(encoding='utf-8-sig').strip())
    except OSError:pass
    choices.append(shutil.which('codex.exe') or '')
    # The Windows Store path includes a version. Never run a CLI from a project.
    for name in choices:
        if not name:continue
        p=Path(name)
        if p.is_absolute() and p.name.lower()=='codex.exe' and p.is_file() and not p.resolve().is_relative_to(ROOT):
            return str(p)
    return None

def local_env():
    env=os.environ.copy()
    for name in list(env):
        if name.startswith(('CODEX_THREAD_', 'CODEX_SESSION_', 'CODEX_MCP_', 'CODEX_APP_TOOLS_', 'CODEX_TOOL_CALL_','CODEX_HUB_')):
            env.pop(name,None)
    return env

def dispatch(thread_id,text):
    if not valid(thread_id) or not text.strip() or len(text)>LIMIT:
        return 'failed','目标会话或消息内容无效'
    exe=cli()
    if not exe:return 'failed','没有找到可用的本机 Codex CLI'
    if not _gate.acquire(timeout=3):return 'failed','同时发送的消息过多，请稍后再试'
    try:
        try:
            p=subprocess.run([exe,'queue','--thread',thread_id,'--message',PREFIX+text,'--resume'],
                cwd=ROOT,env=local_env(),shell=False,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),
                stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=32)
        except subprocess.TimeoutExpired:return 'unknown','等待 Codex 回执超时。请先核对目标会话，避免重复投递'
        except OSError:return 'failed','无法启动本机 Codex CLI'
        combined=(p.stdout+p.stderr).decode('utf-8','replace').lower()
        if p.returncode==0:
            if 'warn' in combined or 'failed to resume' in combined or 'could not resume' in combined:
                return 'queued_warning','已入队，未确认会话已唤醒。会话恢复后可处理'
            return 'queued','Codex 已接受入队，尚未确认阅读'
        if 'no rollout found' in combined or 'thread not found' in combined or 'session not found' in combined:
            return 'failed','本机找不到该 Codex 会话，请核对会话关联'
        if 'unexpected argument' in combined or 'unrecognized subcommand' in combined:
            return 'failed','当前 Codex CLI 不支持此投递命令'
        return 'unknown','Codex 未确认入队。请先核对目标会话，避免重复投递'
    finally:_gate.release()

