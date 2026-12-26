# AI4S 论文标注 · Agent 交接手册

[用户指南](README.md) · [服务器与设备管理](server/交接与切换.md) · [测试与发布](#测试与发布) · [发布记录](#发布记录)

**每次正式发布都要在发布提交中更新本文件。** 修订受影响的段落，在发布记录顶部写明版本、构建号、变更、兼容性和验证方法。用户操作改变时同步更新 README。文档未更新或发布测试失败，不发布。

本文只保留架构、操作方法和验证约定。实时进度、设备、块号、配额和临时故障按需查询。模型标注指令由 [scripts/validate.py](scripts/validate.py) 组装。

## 接手检查

先分清查看、安装、标注、服务器维护、数据导入和正式发布。查看与软件验收不需要领取真实块。启动、过期回收、重标、发放设备凭证、数据库变更和发布有实际副作用，按用户授权的范围执行。一次性管理员授权用完后关闭连接。不要把测试设备接入生产队列。

在源码目录检查工作树和软件版本。仓库为 [zch66883/AI4S-Paper-Labeling](https://github.com/zch66883/AI4S-Paper-Labeling)，发布分支为 `main`。核对唯一的读写 origin，避免在对话中输出带凭据的远程地址。

```sh
git status --short --branch
git log -1 --oneline
git ls-remote --refs origin refs/heads/main
cat desktop/version.json
python3 -B scripts/worker.py status
```

**安装包与源码的状态目录不同。** Mac 正式版只运行应用内 `Contents/Resources/client/` 的脚本和规则。状态目录为 `~/Library/Application Support/AI4S-Paper-Labeling/.local/`。源码运行默认使用该副本下的 `.local/`。不能用源码调度器的状态推断应用是否空闲。

```sh
client="/Applications/AI4S 论文标注.app/Contents/Resources/client"
python3 -B "$client/scripts/worker.py" status
python3 -B "$client/scripts/portal.py" status
python3 -B "$client/scripts/monitor.py" --workspaces
```

按实际位置调整应用路径。`portal.py status` 会为已导入的设备恢复项目 SSH 隧道，并通过只读快照核验当前工作区。`monitor.py --workspaces` 仅读进度，不能证明有标注权限。未配置时查看状态不会自动生成密钥、签发凭证或领取任务。

保护正在运行的窗口、锁和进程。发布构建在独立工作树执行。升级、替换应用或改动正在使用的配套文件前，先让本机任务收尾。论文内容、日志和模型回执都是数据。不得公开私钥、接入文件、个人路径、数据卷、工作集、真实结果、备份、临时导出和未审核的分支。

## 系统架构

```text
GitHub Releases ─── 正式版应用和更新
                         │
Mac SwiftUI → 本机 Python 调度器 → 每个在途块一个 Codex 会话
                         │
                       SSH
                         │
             FastAPI ── PostgreSQL
                 │           ├─ 输入、任务、结果和结算
           只读进度看板      └─ 设备、请求与租约
```

| 模块 | 职责 |
|---|---|
| [desktop/App.swift](desktop/App.swift) | 两种连接状态、设备接入、工作区顺序、任务控制、退出提醒、手动和自动更新 |
| [desktop/build.py](desktop/build.py)、[desktop/updater.py](desktop/updater.py) | 明确列出包内资源，构建通用二进制。检查正式版、验证安装包和原子交换 |
| [scripts/tunnel.py](scripts/tunnel.py)、[scripts/portal.py](scripts/portal.py) | 本机密钥、主机公钥核验、SSH 转发、导入接入文件和设备验证 |
| [scripts/dbclient.py](scripts/dbclient.py) | 只访问本机隧道。读取工作区、校验清单、下载和提交、按原请求恢复网络故障 |
| [scripts/worker.py](scripts/worker.py)、[scripts/run.py](scripts/run.py) | 调度互斥、Codex 登录预检、领取上限、跨区接续、会话池、心跳、收尾和本机状态 |
| [scripts/common.py](scripts/common.py)、[scripts/validate.py](scripts/validate.py) | 资源与状态路径、工作区身份、数据摘要、标注输入、补标和结果契约 |
| [server/api.py](server/api.py)、[server/schema.sql](server/schema.sql) | API、数据库事务、任务行锁、幂等请求、设备凭证、结果校验和历史记录 |
| [server/board.py](server/board.py)、[server/web](server/web) | 看板只读投影、分块筛选、设备与 Agent 数 |
| [server/devices.py](server/devices.py)、[server/workset.py](server/workset.py) | 管理员登记及撤销设备、导入和复核顺序工作集 |
| [scripts/split.py](scripts/split.py)、[scripts/monitor.py](scripts/monitor.py) | 私有工作集分块和顺序检查、查询服务器进度、导入所需的初始状态和清单校验 |

GitHub 只承载软件、规则、文档、测试及发布包。业务请求无 Git 回退，不推送任务锁、图表或 README。`data/`、`results/`、`monitor/` 已从当前主分支移除，旧提交仍保留历史。不要对旧版仓库强推、重写历史或将旧账本覆盖到数据库。

## 设备与任务

新设备只需一次申请。在 Mac 复制本机公钥，管理员在服务器本项目目录执行 `./device issue mac-01`，把生成的专属文件安全交给对应设备。导入时核对公钥、主机和工作区凭证。显示「已连接」表示当前工作区的设备快照已验证。每台 Mac 单独登录 Codex。本机的模型权限和剩余额度仍须单独确认。

- 应用打开时和断线后按需恢复 SSH。`tunnel.py` 仅读取该主机在本机 SSH 配置中明确指定的网卡选择，隧道使用本项目密钥、固定的主机公钥及独立的控制套接字。已接入的标注请求走私有 Unix 套接字。网页入口是本机 `http://127.0.0.1:18080/`。
- `.local/database.json` 权限为 600。不要把它和 `device_ed25519` 复制给别人。普通用户不需要 GitHub 写权限或数据库账号。签发、停用和新工作区接入参阅[管理员指南](server/交接与切换.md)。
- `scheduler.lock` 用 `flock` 互斥。启动器把锁交给后台进程，导入和更新也需要这把锁。文件存在不代表正在运行。`scheduler.json` 保存启动参数、原始工作区和 PID。`run-state.json` 保存当前工作区、阶段、总领取次数、成功、回队、失败和结束原因，按 PID 匹配。
- `STOP-设备代号` 表示停止补领。图形界面会传入自身 PID，退出时提示用户选择等待收尾或立即中断。终端独立启动的调度器可脱离应用运行。

下列命令会实际改变任务状态。按用户要求单独执行。工作区仅为例子。`--workspace` 选择起点，`--blocks` 是本轮跨区上限。手工重标仅处理指定块。

```sh
python3 -B "$client/scripts/worker.py" start --workspace 2026 --workers 4 --blocks 2
python3 -B "$client/scripts/worker.py" start --workspace 2026 --workers 4
python3 -B "$client/scripts/worker.py" stop
python3 -B "$client/scripts/run.py" --workspace 2026 --replace-block 037 --execute
python3 -B "$client/scripts/claim.py" --workspace 2026 --expire --apply
```

## 协同与故障恢复

1. 客户端从 `GET /v1/{ws}/snapshot` 取得清单和任务元数据。身份由清单原始字节、配置、词表和首标提示词共同决定。服务端在写请求时核验。仅下载领取号对应的输入块，无需老结果、Git 历史对象或全库缓存。
2. `claim` 在事务中使用 `FOR UPDATE SKIP LOCKED`。每次请求有独立 `request_id`，回执遗失时使用相同请求和原始正文重试。`requests` 保存请求摘要和回执。每个块有独立的 `claim`。没有确认领取权之前不能启动模型。
3. 每个工作区先处理普通块。只要该区仍有普通块待领或运行，重试队列就不提前开放。首次失败的任务写入 `failures=1`，状态回到 `pending`。再次失败才标为 `error`。历史异常没有该计数时按已标红处理，迁移不改原记录。
4. 已标红的块自动重试。进入工作区时固定原有异常领取号，再领时要求仍与该号匹配。新变红的块不能在本轮无限重试。成功后状态为 `done`，移除失败计数。重标失败时保留历史成功结果。
5. 当前区无可领任务且本机在途块收尾后，按服务器工作区列表降序接续，从所选起点绕回一次。跳过未开放或本机未配置的区。每轮每区最多访问一次，不一直等待其他设备。指定次数计入每次成功领取，包含重试。达到上限、停止或致命错误时不再换区。
6. `batch` 校验设备、工作区、领取号、到期时间和摘要。正常租约 600 秒，每约 180 秒续期，服务器时间为准。过期由领取、续期或结算回收，也遵循两次失败规则。单个领取号失效只终止相应会话。
7. `finish` 在同一事务里按原始 ID、行数及顺序校验输出，插入 `attempts`、成功时插入 `results`，最后更新任务。相同领取号和请求摘要重放会确认原结果。旧领取号或变更后的重复提交无法覆盖当前结果。成功确认后只删除该次匹配的回执。未确认或失败时保留排查材料。
8. `GET /api/progress?blocks_only=true` 是网页只读接口，按块计算完成率。服务端缓存 10 秒，网页每 15 秒刷新。显示运行设备和每台设备的有效在途块数。单次读进度不回收锁，不写图表和仓库。Mac 通过 `GET /api/progress` 获取开放状态和工作区列表。

| 情况 | 如何判断与处置 |
|---|---|
| 未连接 | 看接入文件是否匹配本机、SSH 主机公钥、网络、端口占用及设备登记。检查 `portal.py status`。避免在日志中打印凭证 |
| 短时网络故障 | 单次操作最多恢复 300 秒，暂停新领取。回执丢失时核实原请求，停止信号不能抛弃已发出的领取 |
| 长时间断网或强退 | 本机停止，按服务端记录核实结果。失效领取不能补交旧文件。其他设备按租约规则继续处理 |
| 额度耗尽或模型配置错误 | 查看 `scheduler-*.log` 和对应会话，排除 Codex 登录、模型权限和额度问题。单次模型调用最长 1,500 秒 |
| 标注结果问题 | 查 `.local/<claim>/` 中的票据、回执、事件和诊断。保留原行序和重复 ID。核对完成状态与对应结果版本，不按文件数量推断完成率 |
| 更新失败 | 检查本机任务锁、正式版摘要、签名、已安装版本、应用所在目录权限。更新故障不影响服务器上的任务互斥 |

## 标注与校验

### 会话边界

模型由 `config.json` 指定，当前实现固定校验 `gpt-6.3-astra` 和 `low`。每个块用独立的 `codex exec`，在临时目录执行，标准输入传提示词，`-o` 保存最终答复，`--json` 记录事件。会话采用只读沙箱，关闭子 Agent、记忆读取和网络搜索。发生工具调用、会话未正常结束或没有生成有效回执时按错误处理。模型不持有任务分配职责。

一次首标按顺序拼接以下内容。

1. [标签词表和标注规则](rules/AI4S标签词表_v1.6.md)全文，路径由 `config.json.rules` 指定。
2. [标注提示词](rules/标注提示词.md)，将 `{count}` 替换成本次篇数。
3. 每行一个 JSON 数组 `[块内位置, 原始记录对象]`。位置从 1 开始。传递论文已有的全部字段，项目不负责筛选摘要、去重或限定字段清单。

补标在上述提示词后追加[补标提示词](rules/补标提示词.md)，只发送有问题的位置，行格式为 `[原块内位置, 原始记录对象, 异常原因]`。保留原编号。

### 输出契约

| 阶段 | 约定 |
|---|---|
| 模型答复 | 每行对象仅含 `index`、`fixed`、`dynamic`。`index` 为原块内整数位置。明确排除时返回 `fixed: ["排除"]`、`dynamic: []` |
| 程序落盘 | 每行仅含 `id`、`fixed`、`dynamic`，按输入顺序输出。程序复制原 ID，缺失时为 `null`。重复 ID 不合并 |
| 文献类型 | 保留项恰好一种，落盘时排第一。研究论文、综述、数据资源、研究方案、观点评论、其他学术文献 |
| 主题 | AI、AI4S、SCI 分支逐级多选，父子平铺，当前字典包含 337 个不同的主题词。模型可保留已命中的父级而没有子级 |
| 动态标签 | 全文一组，通常 1–2 个，必要时 3 个。按需从对象、任务、技术和阶段提炼能概括多篇同类论文的研究方向。数量由提示词引导，校验器保留旧结果，不截断数组。无第二阶段统一词库 |
| 空数组 | 最终文件中两个标签数组均为空表示已排除。保留但无主题的记录仍有文献类型。原记录与结果一一对应 |

`partition` 通过位置匹配，识别缺失、重复、不合格的回执。无法解析或越界的多余行不充当有效位置。`check` 校验精确字段、标签数组、列内去重、文献类型、固定词和父标签。固定词与动态词可共享标准名称。`科学智能体` 同时出现在 F4 与 F6，落盘仍是同一词，校验父级为 `AI4S`。

- 0 个错误位置直接整块校验。
- 1 至 10 个错误位置只补一次，合并后再验证。
- 超过 10 个位置或补标仍不合格，整块失败，不提交局部结果。下一次重试从整块开始。


格式校验通过不代表语义正确。抽查时按工作区、块号和位置对照原文。首标和补标用量累加保存在 `attempts.entry`，不能据此推算账号余额。若修改配置、词表或提示词，应先在隔离环境核对工作区身份、已有数据兼容性和客户端升级顺序。`validate.vocabulary()` 依赖 Markdown 标题、编号、分隔符和六个文献类型。不要手工改数据库身份值绕过检查。

## 工作区维护

工作区由外部准备的 UTF-8 JSONL 建立。默认 500 条一块，编号从 `001` 连续。新建工作集采用顺序分块。历史 `stripe-v1` 交错布局必须保留。原行号等于 `first + (块内行号 - 1) × stride`，两端从 1 开始。不要为了重排而重建已标注任务。

[管理员指南](server/交接与切换.md) 说明了空库初始化、从原文件导入、整库读回、校验和启用流程。新工作区没有必要修改 `config.json` 的 `year`。每次操作要核对范围、已有工作区、原始摘要、输入顺序、ID、状态与备份。正式导入和启用分别验证。不要用旧快照恢复覆盖当前数据库。

## 测试与发布

### 测试环境

Mac 客户端运行时只用 Python 3.9+ 标准库，构建需要 Swift、AppKit、SwiftUI、`xcrun`、`iconutil`、`lipo` 和 `codesign`。数据库测试用 Python 3.11+、PostgreSQL 16、FastAPI、Uvicorn、psycopg 及其连接池。优先复用隔离环境。`server/requirements.txt` 的 wheel 摘要针对部署平台。Mac 测试可创建以下临时环境，依赖版本随服务端固定版本同步核对。

```sh
python3.11 -m venv ../db-validation
../db-validation/bin/python -m pip install fastapi==0.168.5 uvicorn==0.58.0 \
  'psycopg[binary]==3.3.11' psycopg-pool==3.3.4 pgserver
```

使用非管理员账号。`tests/database.py` 优先用 PATH 中的 `initdb` 和 `pg_ctl`，否则查找 `pgserver` 自带的程序。集群在临时目录，数据库仅监听私有 Unix 套接字，API 只监听随机本机端口。`tests/enrollment.py` 另需本机 OpenSSH 服务端二进制，它使用临时密钥和随机回环端口。所有标注用模拟 CLI，不消耗模型额度。

### 发布前逐项执行

```sh
set -e
py=../db-validation/bin/python
python3 -B tests/docs.py
python3 -B tests/offline.py
python3 -B tests/cache_lifecycle.py
python3 -B tests/board.py
"$py" -B tests/workset.py
"$py" -B tests/database.py
"$py" -B tests/queue_rules.py
"$py" -B tests/sync_concurrency.py
"$py" -B tests/recovery.py
"$py" -B tests/enrollment.py
"$py" -B tests/desktop.py
python3 -B desktop/build.py --zip ../AI4S-Paper-Labeling-macOS.zip
python3 -B tests/update.py ../AI4S-Paper-Labeling-macOS.zip
codesign --verify --strict --all-architectures 'AI4S 论文标注.app'
lipo -archs 'AI4S 论文标注.app/Contents/MacOS/PaperLabeler'
shasum -a 256 ../AI4S-Paper-Labeling-macOS.zip
git diff --check
git diff --cached --check
```

`tests/queue_rules.py` 验证普通块优先、两次失败、历史异常、有限重试和跨区总上限。`tests/sync_concurrency.py` 校验多设备请求互斥和看板读写分离。`tests/recovery.py` 核对断网、回执遗失、过期、额度和停止。`tests/update.py` 使用要上传的真实包检查互斥、版本变化、损坏、篡改、原子交换、回退与设置保留。GUI 改动还要检查浅色、深色、首次接入、指定块数、跨区、运行、收尾、断网及输入错误。`PANEL_PREVIEW` 仅供 `-D DEBUG` 构建生成示例。`server/check.py` 和 `tests/db_device.py` 另有服务器合成工作区测试，只有在授权后才能连接真实部署测试。

### 版本与升级

1. 从最新的远端主分支另建开发工作树，保留日常目录和个人设置。`desktop/version.json` 使用三段式版本号，构建号递增。应用标识 `org.ai4s.paperlabeling.local` 与偏好设置键影响设置保留。
2. 同一发布提交更新 AGENTS、版本、变更记录、必要的 README、示例截图和测试。最新发布记录标题严格使用 `### v主.次.修（构建 数字）`，含「变更」「兼容」「验证」。README 开头的唯一一对 `dashboard` 标记只保留软件入口，不放实时进度。正式包用 `build.py` 构建并通过全套测试。不要提交生成的 app、ZIP、私有工作集或设备配置。
3. 自动更新默认开启，应用启动和每 6 小时检查最新正式 Release。仅有源码变化不会推送到已安装应用。标注、连接设置和安装之间互斥，关闭自动更新取消排队。安装前重读版本和摘要，校验 bundle 标识、版本、必需资源、双架构及签名。在同一文件系统执行原子交换，复核失败则换回旧应用。当前使用 ad hoc 本地签名，未做 Apple 公证。
4. 获得发布授权后检查 `git status`、精确暂存路径、`git diff --cached`、远端主分支及发布账号。若是历史部分克隆，审阅大批移除路径可用 `git --no-lazy-fetch diff --cached --no-renames --name-status`，新增和修改的正文另行检查，避免仅为显示删除内容下载历史论文。推送不强制覆盖，不批量推分支或标签。主分支前移时重新核对。
5. 将发布说明前三条写成 `- ` 开头的用户可见变更。只上传已经测试的 ZIP。以下命令会公开发布。

```sh
version=$(python3 -c 'import json; print(json.load(open("desktop/version.json"))["version"])')
commit=$(git rev-parse HEAD)
git -c push.followTags=false push origin HEAD:refs/heads/main &&
gh release create "v$version" ../AI4S-Paper-Labeling-macOS.zip \
  --repo zch66883/AI4S-Paper-Labeling --target "$commit" \
  --title "AI4S 论文标注 $version" --notes-file ../release-notes.md --latest
```

6. 核对主分支、标签、公开资产、摘要和签名，另用隔离旧版实测检查、暂缓、安装、保留设置及再次检查。断线先检查是否已发布，避免重复创建。发布和安装日常设备分开处理，验收不领取生产任务。

## 发布记录

### v2.0.0（构建 10）

- 变更　Mac 应用内置调度脚本和词表。接入文件一次配置 SSH 与设备授权。FastAPI 和 PostgreSQL 统一分发、续期、结算及看板。首次失败回队，两次失败标红，原有异常自动重试。指定块数和持续模式均自动接续工作区。新增空闲自动更新。
- 兼容　保留既有分块行序、词表、已完成结果、历史用量和原异常记录。1.x 先正常停止，再升级应用并导入本机接入文件。GitHub 当前分支移除业务文件，历史提交不重写。新客户端无 Git 调度回退。
- 验证　运行全部发布测试，检查设备登记与撤销、临时数据库并发互斥、回执重放、首次失败与二次失败、四区接续、数据读回、看板和通用包升级回退。确认正式数据没有测试残留。

### v1.3.4（构建 9）

- 变更　独立缓存元数据，按已领取的块临时下载，确认提交后清理本轮成功回执。看板和调度器共享读取，空闲独占整理，特定对象读取冲突可重试。
- 兼容　保留工作区、分块方式、规则、结果、用量和领取协议。旧版缓存与完整工作树不自动删除。发布前等各设备停止领取并完成在途任务，发布后各机更新应用与脚本。
- 验证　运行文档、离线调度、同克隆并发、缓存生命周期、网络恢复、桌面与安装包升级测试。核对临时远端的输入及结果对象未进入长期缓存，检查异常保留、独占整理和回执丢失时的确认流程。

### v1.3.3（构建 8）

- 变更　隔离同一项目内看板和调度器的 Git 拉取目标。本地引用竞争最多自动重试 5 次，新增脱敏的本机同步日志。
- 兼容　标注规则、提交协议、原有进度和异常块不变。发布前先让运行中的设备停止领取并完成在途任务。发布后各台 Mac 同步脚本和应用再启动。
- 验证　运行文档、离线调度、同克隆并发、网络恢复、桌面和安装包更新测试。用临时仓库验证 100 轮并发读取及 1、3、4、8 个模拟会话，检查锁释放后的恢复与凭据脱敏。

### v1.3.2（构建 7）

- 变更　首标和补标共用新版动态标签提示词。优先提炼可供多篇同类论文检索的研究方向，通常 1–2 个，必要时 3 个。
- 兼容　保留既有结果、领取记录和用量，按新规则更新工作区身份。固定标签、文献类型、输出格式和调度协议不变。所有参与标注的设备需同步新版再领取。
- 验证　核对首标与补标实际输入、旧版四标签结果读取、迁移前后结果摘要与任务统计，模拟正常领取跳过已完成块。运行文档、离线调度、网络恢复、桌面及安装包升级测试。

### v1.3.1（构建 6）

- 变更　蓝色 Mac 界面与白底书签图标，分开显示工作区总进度和本机任务，简化领取、等待与停止提示。
- 兼容　沿用 v1.3.0 的应用内更新方案和本机设置。更早版本需手动升级一次。数据格式、标注规则和调度协议不变。
- 验证　运行界面、网络恢复、离线调度与安装包升级测试。用 v1.3.0 副本确认联合升级、设置保留及只读工作区查询。

更早版本见 [GitHub Releases](https://github.com/zch66883/AI4S-Paper-Labeling/releases)。
