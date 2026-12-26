# Codex Resource Scheduler · 资源协调台

A local CPU and GPU scheduler for concurrent OpenAI Codex sessions on Windows. Track RAM and VRAM usage, queue jobs, and adjust resource limits while tasks run.

在一台 Windows 电脑上同时运行多个 Codex 会话时，资源协调台可以按可用的 CPU、物理内存、Windows 提交量、GPU 份额和显存安排任务。资源足够时并行，暂时不足时排队。客户端获准后在项目目录启动程序，退出时归还配额。

控制台可以查看整机负载、审批会话、调整保留量、置顶排队任务，并向指定的已授权 Codex 会话发送消息。资源协调依赖各项目按实际峰值申报，程序仍需自行控制用量。

![资源总览，展示 CPU、GPU、内存和显存趋势、当前可分配量与进程列表](docs/screenshots/overview.jpg)

## 任务队列

示例中，视频任务需要 45% 的 GPU 份额，当前还可分配 22%。该任务已置顶，其余任务会等它启动后再分配资源。点击任务右侧的「⋯」可调整优先级或取消排队。

![任务队列，展示 GPU 份额不足、最高优先级及更多操作菜单](docs/screenshots/queue.jpg)

## 运行环境

| 项目 | 要求 |
| --- | --- |
| 操作系统 | Windows，客户端使用 Windows DPAPI 保存凭据 |
| Python | 3.12.x |
| 第三方 Python 库 | 服务端仅需 [`psutil==7.2.2`](requirements.txt)，客户端只用 Python 标准库 |
| GPU 监测（可选） | NVIDIA 驱动提供的 NVML。没有可用显卡时仍可运行 CPU 任务 |
| 会话直达消息（可选） | 本机 [Codex CLI](https://developers.openai.com/codex/cli/reference/) 需支持 `codex queue --resume` |

## 快速开始

1. 在有写入权限的目录中解压或克隆本仓库。
2. 在仓库根目录打开 PowerShell，用同一个 Python 环境安装依赖并启动。

   ```powershell
   python -m pip install -r requirements.txt
   python .\launch.py
   ```

3. 浏览器打开管理页面后，点击「已接入项目」旁的「＋」，复制接入指令并发给目标 Codex 会话。在「接入管理」中核对申请并批准。
4. 让已接入的会话用 `client.py run` 启动实际任务。独立终端也可以通过 `--project` 指定项目名接入。

例如，在已授权的 Codex 会话中，从协调台目录执行以下命令。它申请 2 个逻辑线程和 2 GiB 内存，打印获配的线程数后退出。

```powershell
python .\client.py run --label 'CPU 示例' --cpu 2 --ram 2 --minutes 1 -- python -c "import os; print(os.environ['CODEX_HUB_CPU'])"
```

实际任务可以在各自的项目目录里执行。路径设置、GPU 任务和弹性配额的示例见 [使用说明](使用说明.md) 和 [给 Codex 的接入说明](给Codex的接入说明.md)。

## 启动与退出

- 默认监听 `127.0.0.1:19743`。启动器会生成一次性管理入口。也可以双击 `打开控制台.cmd`，前提是终端默认的 Python 已安装依赖。
- 关闭网页后，后台服务继续运行。所有任务结束后可从设置里停止服务。同一端口只运行一份协调台，切换安装目录前请先停止旧服务。

## 本地数据和隐私

- 只接入同一 Windows 用户下相互信任的项目。服务会读取系统资源和进程信息，按已关联的会话 ID 查询本机标题。手动发送的消息会交给 Codex CLI 处理。
- 默认的 `data/` 目录存放授权状态、任务、消息、日志、入口票据和本机加密凭据。首次运行时会自动生成。请勿上传这个目录、个人快捷方式或带有一次性入口的链接。
- 分享截图或报错前，隐去会话标题和编号、项目名、进程信息、安装路径及密钥。用 Git 发布时请保留仓库里的 `.gitignore`。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。
