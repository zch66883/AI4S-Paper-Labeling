# AI4S · 论文标注

<!-- dashboard:start -->

![总体进度 0.54%，已标注 1,000 / 185,804 篇，已完成 2 / 372 块，进行中 0 块，待领取 370 块，异常 0 块。更新于 2026-12-25 02:42 北京时间](monitor/progress.svg?v=5a987b33a204)

<details>
<summary>工作区 2026　·　2 / 372 块</summary>

![工作区进度 0.54%，已标注 1,000 / 185,804 篇，已完成 2 / 372 块，进行中 0 块，待领取 370 块，异常 0 块。更新于 2026-12-25 02:42 北京时间](monitor/workspaces/2026/progress.svg?v=8b29956a1eda)

</details>

<!-- dashboard:end -->

[下载 Mac 应用](https://github.com/zch66883/AI4S-Paper-Labeling/releases/latest/download/AI4S-Paper-Labeling-macOS.zip) · [首次接入](#首次接入) · [标签词表](rules/AI4S标签词表_v1.6.md)

仓库公开展示工作集和标注进度。运行标注需要仓库写入权限。提交后，标注结果、设备代号、任务时间、异常记录和用量也会公开。请使用不含个人信息的设备代号。

<details>
<summary><strong>使用说明与项目目录</strong></summary>

## 选择工作区

Mac 应用从 `origin/main` 的 `data/` 读取工作区列表及进度。每个子目录是一个工作区，例如 `data/2026/`。本机不需要预先下载这些目录。打开程序、点击刷新、运行结束和每隔约一分钟会重新读取线上进度。读取失败时暂停新的启动操作。只打开面板或切换工作区不会领取任务。

GitHub 首页顶部显示所有工作区的总体进度。展开工作区名称即可查看该区的完成率、篇数和各状态块数。刷新页面可查看最近一次提交后的数据。只有已通过校验并提交的结果计入完成率。

## 在 Mac 上使用

打开 **AI4S 论文标注.app**，首次打开时如有提示，选择本机可信的项目目录。选择工作区和参数后点击 **启动标注**。运行中可以切换查看其他工作区进度，本机继续处理启动时所选的工作区。每个项目副本同时只运行一个调度器。

| 控件 | 行为 |
|---|---|
| 并行 Agent 数 | 默认 4 个独立的 Astra 6.3 轻度会话。每个空位处理一块，余量不足时按实际数量启动 |
| 持续领取 | 有空位就补领，直到没有可领取的块、额度耗尽、停止或遇到系统异常 |
| 指定块数 | 限制本机本次合计领取块数，失败也占用名额。指定 1 块时最多处理 500 篇 |
| 重试异常块 | 默认关闭。打开后先取普通块，再取本次启动时已有的异常块。每块从头重跑，本次新失败的块不再自动领取 |
| 停止 | 停止补领，继续完成已经领取的块及必要的补标。等状态变为「已停止」后再退出 |
| 关闭窗口或退出应用 | 中断由此应用启动的本机模型会话，未提交的块登记为异常。已经成功提交的结果保留 |

应用支持 macOS 13 及以上的 Apple 芯片和 Intel Mac。解压随附的应用包，或安装 Swift 和 Mac 命令行开发工具后运行 `python3 desktop/build.py` 构建。运行还需要 Python 3.9+、Git 和已登录的 Codex CLI。

## 检查更新

从 v1.3.0 起，点击窗口顶部的 **检查更新** 查看版本和更新说明。选择 **稍后** 可继续使用当前版本。选择 **立即更新** 后，程序下载并校验正式版安装包，同步配套项目文件，再重新打开应用。如果只有脚本、词表或配置发生变化，只同步项目文件。进度、领取记录和结果变化不会触发软件更新。

每台电脑独立更新。本机标注期间可以查看版本，任务结束后再安装。更新沿用本机设置，只支持本仓库 `main` 分支的快进更新。遇到未提交的修改、分叉历史或文件冲突时会提示处理。安装包校验失败时保留旧应用。

**从 v1.2.1 及更早版本升级**　先等当前标注结束，在项目目录执行 `git pull --ff-only origin main`，然后[下载最新版应用](https://github.com/zch66883/AI4S-Paper-Labeling/releases/latest/download/AI4S-Paper-Labeling-macOS.zip)并替换旧应用。之后可直接在应用内检查更新。

## 标注与补标

每个工作区提供已整理好的论文记录，字段名称和数量由工作区决定。每块 500 篇，尾块按实际数量。首次标注和补标都将每篇论文的全部字段作为论文信息，连同块内位置、词表和提示词发送给模型。补标时只发送需要补标的记录，并附上次异常原因。

模型按行返回 `index`、`fixed` 和 `dynamic`。程序根据工作区、块编号和块内位置匹配原记录，复制原始 `id`，保留顺序和重复 ID。每个结果块独立保存在 `results/工作区/块编号.jsonl`，每行仅含 `id`、`fixed`、`dynamic`。详见[输出格式](rules/输出格式.md)。

保留的论文按主要贡献单选一种文献类型，统一写在 `fixed` 第一项。六类为研究论文、综述、数据资源、研究方案、观点评论和其他学术文献。后续各项为命中的主题标签。无主题命中时仍保留文献类型，排除项则保留原始位置和 ID，两个标签数组均为空。

程序逐位置核对缺失、重复、JSON 结构、文献类型、标签数组、表外固定词和父标签。首次有 1–10 篇异常时，在原并发名额内只补标这些位置一次。超过 10 篇，或补标后仍有异常，整块转为异常，不发布部分结果。单块失败不影响其他正常任务。

单个 Agent 断流或异常退出、会话超时、结果文件缺失或为空、输入块内容损坏时，只将该块标为异常。其他 Agent 继续，本机按剩余名额领取新块。本轮不会自动重跑整个异常块。模型登录失效或配置错误会停止补领，关闭应用和额度耗尽会中断本机所有在途任务。

同名覆盖只在同一工作区的同一结果块内生效。正常运行跳过已完成块。需要重做已完成块时，可从终端单独指定块号。程序保留旧文件直到新结果整块通过校验并提交，失败则保留旧文件并将该块标为异常。看板依据任务状态统计，重做期间及失败的块不计为完成。过期的领取记录不能替换新结果，原始输入保持不变。

## 多机协同

每台电脑使用独立副本，由 Python 统一领取空闲块，再按需读取已确认领取的文件。模型不负责 Git 操作。多台电脑竞争时，普通快进推送获胜者领取，其他设备从最新进度重新选择。领取编号用于拒绝过期提交。任务锁、结果和看板与进度同步提交。程序不会自动切换本机工作目录。

- 检测到额度耗尽时，本机终止尚未完成的模型会话，未提交块标为异常。单次会话上限 25 分钟。
- 领取时有效期为 10 分钟。调度器约每 3 分钟对本机进行中的块统一续期，每次成功续期都将到期时间推至该次续期时刻的 10 分钟后。断电或断网时无法立即写入远端，由该工作区调度器下一次领取、续期或对该块提交时检查，全部离线时延至下次启动。只读看板不修改任务。请保持各台机器的时钟同步。
- GitHub 暂时无法连接时，调度器暂停领取，保留正在运行的会话和待确认结果。读取短暂重试后仍然失败，应用显示“等待网络”。单次同步故障最多等待 5 分钟。看板刷新本身不会中断后台标注。
- 网络恢复后先核对提交记录和当前领取权。已提交的结果直接确认，仍然有效的任务继续处理，失效的结果不再提交。等待期间点击停止，程序只处理已领取的任务。
- 超时后本机停止调度，不再补交旧结果。断网时无法登记的任务在租约到期后，由下一次远端任务检查标为异常。权限错误、规则不一致等情况需先修复，再启动程序。
- 详细模型日志仅留本机 `.local/`。仓库记录块级错误、耗时及模型返回的用量。失败的会话也可能消耗额度。

## 首次接入

每台 Mac 先用有写入权限的 GitHub 账号登录 Git，并确认 Codex CLI 已登录。可用 `gh auth login` 选择 HTTPS 和浏览器授权，再用 `gh auth setup-git` 配置 Git。仓库使用同一个 `origin` 读写，允许直接快进推送到 `main`。

在终端执行以下命令，按需下载项目并检查线上工作区。这一步不会领取任务或调用模型。

```sh
git clone --filter=blob:none --sparse --single-branch --branch main --no-tags https://github.com/zch66883/AI4S-Paper-Labeling.git AI4S-Paper-Labeling
cd AI4S-Paper-Labeling
git sparse-checkout set --no-cone '/*' '!/*/' '/rules/' '/scripts/' '/desktop/' '/tests/'
python3 scripts/monitor.py --workspaces
```

将解压后的应用放入刚克隆的项目目录，或在应用中选择该目录。也可在项目目录运行 `python3 desktop/build.py` 从源码构建。GitHub 的源码压缩包不含 Git 仓库信息，无法直接用于多机调度。

## 工作区准备与命令行

准备电脑上保留既有工作区的完整副本。新工作区可以用 `python3 scripts/split.py --workspace 2027 --create 工作集.jsonl` 按行分块。若已有按顺序编号的分块，改用 `python3 scripts/split.py --workspace 2027 --index` 创建清单。再执行 `python3 scripts/monitor.py --workspace 2027 --init` 初始化该区进度。对应的分块、清单和看板一起进入远端 main 后，其他设备刷新即可看到。已有 2026 工作区无需重复初始化。

| 操作 | 命令 |
|---|---|
| 查看线上工作区列表 | `python3 scripts/monitor.py --workspaces` |
| 查看指定区线上进度 | `python3 scripts/monitor.py --workspace 2026 --remote` |
| 本地只读预览，需有该区清单和进度 | `python3 scripts/run.py --workspace 2026` |
| 启动独立终端调度器 | `python3 scripts/worker.py start --workspace 2026 --workers 4` |
| 限定块数，允许处理异常块 | `python3 scripts/worker.py start --workspace 2026 --blocks 2 --retry-errors` |
| 仅重标已完成的 037 块，成功后替换同名结果。前台运行，会消耗标注额度 | `python3 scripts/run.py --workspace 2026 --device mac-a --replace-block 037 --execute` |
| 查看本机运行状态 | `python3 scripts/worker.py status` |
| 停止补领 | `python3 scripts/worker.py stop` |
| 手动检查该区失联任务并写入远端 | `python3 scripts/claim.py --workspace 2026 --expire --apply` |
| 离线模拟测试 | `python3 tests/offline.py` |
| 网络恢复及单会话故障测试 | `python3 tests/recovery.py` |
| Mac 应用更新测试，使用临时仓库和本地安装包 | `python3 tests/update.py` |
| Mac 界面控制逻辑测试 | `python3 tests/desktop.py` |

直接从终端启动的调度器独立运行，不受 Mac 窗口关闭影响。只有启动标注会调用实际模型。离线测试使用临时本机 Git 仓库、合成记录和模拟会话。

## 发布 Mac 版本

维护者在 [desktop/version.json](desktop/version.json) 中填写三段式版本号并递增构建号，用 `python3 desktop/build.py --zip ../AI4S-Paper-Labeling-macOS.zip` 生成安装包，用 `python3 tests/update.py ../AI4S-Paper-Labeling-macOS.zip` 验证。将对应提交推送到 `main`，在 GitHub 创建与版本号一致的正式 Release（标签为 `v` 加版本号），附上同名 ZIP。更新说明优先显示发布说明的前三条列表项。

## 项目目录

| 目录 | 内容 |
|---|---|
| [data](data) | 各工作区的分块和清单 |
| [rules](rules) | [标签词表](rules/AI4S标签词表_v1.6.md)、[首次标注](rules/标注提示词.md)、[补标](rules/补标提示词.md) |
| [results](results) | 分工作区保存合格的整块结果 |
| [monitor](monitor) | 进度、锁、异常和用量。2026 沿用原有进度文件，其他工作区各用独立进度文件 |
| [desktop](desktop) | Mac 应用源代码和构建脚本 |
| [scripts](scripts) | 调度、领取、同步、校验和看板生成 |
| [tests](tests) | 离线测试 |

</details>
