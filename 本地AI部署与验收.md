# 课程平台与本地 DeepSeek

## 在已部署的 Windows 电脑上使用

1. 双击「启动本地AI.bat」。窗口会等待网关和推理服务就绪。打开 http://127.0.0.1:18080 。实际端口取自本目录 .env 中的 COURSE_PORT。
2. 用演示账号登录，选定项目，打开左侧「AI 助手」。可以点推荐问题，也可以打字。Enter 发送，Shift + Enter 换行。回答下方的「查看数据依据」显示这次查询使用的项目记录。
3. 双击「停止本地AI.bat」释放显存并停止这一套容器。此操作保留数据卷和本地模型。电脑重启后可重新双击启动。没有设置 Windows 登录自启动。

原「启动系统.bat」用于 SQLite 单机模式。「启动分布式.bat」使用 Windows Docker 命令启动基础版。要使用本文配置的 WSL Docker 和 GPU 模型，请选择「启动本地AI.bat」。

## 可以问什么

| 角色 | 可直接输入的问题 | 可核对的数据 |
|---|---|---|
| 学生 s1 | 我还有几份互评没完成？我能上传成果吗？ | 本人互评进度、本队成果、截止时间、上传冻结原因 |
| 学生 s1 | 我的成绩发布了吗？ | 仅本人当前有效版本的个人分，撤回后不可再从项目查询 |
| 教师 t1 | 请列出各队总分和平均分，标明是否已发布。 | 当前项目团队汇总，未发布时为试算 |
| 助教 ta1 | 哪些组在第二次迭代还缺交？ | 迭代提交统计及缺交名单，不提供个人分和终评分 |
| 教务 a1 | 当前有几个 Web 和 Worker 在线？通知队列还剩多少？ | 应用健康检查、后台心跳、任务量、缓存统计 |

助手只读取授权数据，无法代替用户执行发布、撤回、修改成绩等写操作。模型输出可能有误，提交限制以界面上的系统规则和实际业务校验为准，成绩以成绩管理中的发布记录为准。新演示项目初始未发布成绩且互评已打开。

后端在每次提问时按登录会话重新校验角色和项目。输入最多 500 字，最近三轮问答用于理解追问。清空对话、切换项目或退出账号后不再带入原会话。模型收到有限的项目摘要，不接收文件原文、密码或数据库连接信息。单次明细最多包含最早 12 次迭代、每轮前 10 个缺交队名、前 20 条团队评分及本人前 8 项未完成任务。摘要过长时缩减迭代明细。统计值覆盖查询到的完整团队集合。对话不写入业务数据库。

## 从 GitHub 在新机器部署

使用启用 systemd 的 WSL 2 Ubuntu、Docker Engine、Compose v2.30 以上、Buildx 和 NVIDIA Container Toolkit。测试环境使用 RTX 4060 Laptop 8GB、WSL 可用内存约 15 GiB。模型容器使用显卡，不需要云端 API Key。

- 官方参考包括 [Docker Engine](https://docs.docker.com/engine/install/ubuntu/) 和 [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)。
- 本地推理使用 [DeepSeek-R1-0528-Qwen3-8B](https://huggingface.co/deepseek-ai/DeepSeek-R1-0528-Qwen3-8B) 的 [Unsloth Q4_K_M GGUF](https://huggingface.co/unsloth/DeepSeek-R1-0528-Qwen3-8B-GGUF)。首次启动下载 5,027,785,216 字节并校验 SHA-256，模型保存于 WSL 的 /var/lib/course-platform-ai/deepseek.gguf。镜像和模型初次下载需要联网。推理容器只接入 Compose 内部网络，不发布主机端口。
- 在项目目录运行启动脚本，首次启动如无镜像会自动构建。更新代码后，在 PowerShell 运行以下命令重建，再双击启动脚本。WSL 的 Docker 守护进程和构建网络都需要可以访问依赖源。

```powershell
wsl -d Ubuntu -u root -- bash ./tools/ai-stack.sh build
```

## 查看状态与排查

从项目根目录的 PowerShell 执行以下命令。

```powershell
wsl -d Ubuntu -u root -- bash ./tools/ai-stack.sh status
wsl -d Ubuntu -u root -- python3 tools/check_cluster.py --port 18080
wsl -d Ubuntu -u root -- docker compose -f compose.yaml -f compose.ai.yaml logs --tail 30 llm web1 web2
```

预期为 9 个常驻容器及 1 个成功退出的 init。llm、web1、web2 和 db 应为 healthy。运行期间启动脚本保留一个隐藏的 WSL 等待进程，防止 WSL 空闲关闭。网关停止后该进程自动退出。推理服务不可用时，课程业务仍可独立运行。检查显存时可执行 nvidia-smi。

模型按单路并发、8192 上下文配置。多人同时提问时可能排队。请保留本地 .env，勿提交。使用默认演示账号时仅限本机访问。操作真实教学数据前请替换密码并独立备份数据库和文件。

## 回归验证

使用已安装测试依赖的 Python 执行 `python -m pytest -q backend/tests tests/test_full_api.py`。覆盖全局登录保护、AI 身份隔离、成绩发布和撤回及原有业务。分布式测试步骤见「分布式部署与答辩.md」，在 WSL 中执行时为 Compose 指定两个配置文件，端口以本目录 .env 为准。
