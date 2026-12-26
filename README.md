# AI4S 论文标注

**标注进度**　点击图下的工作区名称，可分别查看各工作区进度。

<!-- dashboard:start -->

![总体进度 66.20%，已标注 123,000 / 185,804 篇，已完成 246 / 372 块，进行中 10 块，待领取 111 块，异常 5 块。更新于 2026-12-26 13:32 北京时间](monitor/progress.svg?v=c2004488f196)

<details>
<summary>工作区 2026　·　246 / 372 块</summary>

![工作区进度 66.20%，已标注 123,000 / 185,804 篇，已完成 246 / 372 块，进行中 10 块，待领取 111 块，异常 5 块。更新于 2026-12-26 13:32 北京时间](monitor/workspaces/2026/progress.svg?v=6c9179b701c2)

</details>

<!-- dashboard:end -->

**[下载 Mac 应用](https://github.com/zch66883/AI4S-Paper-Labeling/releases/latest/download/AI4S-Paper-Labeling-macOS.zip)**　·　[首次安装](#首次安装)　·　[开始标注](#开始标注)　·　[查看结果](#查看结果)　·　[常见问题](#常见问题)

在 Mac 上给论文批量打标签。多台电脑可以同时处理同一个工作区，程序自动分配任务，按块保存结果。只看进度，刷新这个页面即可。

**一块通常是 500 篇，最后一块按实际篇数计算。** 进度百分比按已提交的篇数计算，只有整块通过校验并提交成功才计入。总进度覆盖所有工作区。

## 首次安装

每台 Mac 安装一次。已安装 v1.3.0 或更高版本的用户可直接[检查更新](#更新应用)。

| 准备项 | 需要什么 |
|---|---|
| 电脑 | macOS 13 或更高版本，支持 Apple 芯片和 Intel |
| GitHub | 能直接向本仓库的 `main` 分支推送。只查看进度无需写权限 |
| 标注账号 | 本机 Codex CLI 已登录，有 Astra 6.3 轻度的使用权限和可用额度 |
| 本机工具 | Git、Python 3.9 或更高版本。下面用 GitHub CLI（`gh`）完成浏览器授权 |

> 仓库公开。工作集、结果、匿名设备代号、任务时间、异常原因和用量记录均可公开查看。只上传适合公开的数据，详细运行日志留在本机。

### 1. 配置账号

自己的几台 Mac 可以分别登录同一 GitHub 账号。团队成员各用自己的账号，由仓库所有者[邀请协作者](https://github.com/zch66883/AI4S-Paper-Labeling/settings/access)，接受邀请后再继续。每台电脑独立登录标注账号。

<details>
<summary>还没有 Git、Python、GitHub CLI 或 Codex CLI</summary>

如果已安装 [Homebrew](https://brew.sh/)，在「终端」中安装缺少的工具。使用预编译应用无需安装完整的 Xcode。

```sh
brew install git gh python
brew install --cask codex
```

如果 ChatGPT 桌面端已提供可用的 Codex CLI，应用也会尝试直接使用它。下文的 `codex` 命令适用于终端可以找到该命令的情况。

</details>

在「终端」中执行以下命令，按提示用浏览器登录 GitHub。已配置好 Git 推送凭据的电脑可跳过授权。

```sh
gh auth login --hostname github.com --git-protocol https --web
gh auth setup-git --hostname github.com
gh api repos/zch66883/AI4S-Paper-Labeling --jq '.permissions.push'
```

最后一条命令返回 `true`，表示当前 GitHub 账号有仓库推送权限。若返回 `false`，确认登录账号和协作者邀请。程序运行时需要 Git 能直接推送，无需临时输入密码。

再检查标注账号。尚未登录时执行 `codex login`，按提示完成登录。

```sh
codex login status
```

### 2. 下载项目

在存放项目的目录打开终端。每台 Mac 各自克隆一份，领到任务后再下载对应的论文块。

```sh
git clone --filter=blob:none --sparse --single-branch --branch main --no-tags \
  https://github.com/zch66883/AI4S-Paper-Labeling.git
cd AI4S-Paper-Labeling
git sparse-checkout set --no-cone '/*' '!/*/' '/rules/' '/scripts/' '/desktop/' '/tests/'
python3 scripts/monitor.py --workspaces
```

最后一条命令会列出线上工作区，例如 `2026`。它只读进度，不领取任务，也不调用模型。本地没有 `data` 文件夹是正常的。GitHub 的 **Download ZIP** 缺少多机协作所需的 Git 信息，请保留刚克隆的目录。

### 3. 打开应用

1. [下载最新版 Mac 安装包](https://github.com/zch66883/AI4S-Paper-Labeling/releases/latest/download/AI4S-Paper-Labeling-macOS.zip)，解压得到 **AI4S 论文标注.app**。
2. 将应用放进刚克隆的 `AI4S-Paper-Labeling` 文件夹，与 `README.md` 同级。也可以放在其他可写目录，首次打开时选择项目文件夹。
3. 双击应用，确认能看到工作区和进度。打开窗口、刷新进度和检查更新都不会启动标注。

应用采用本地签名，尚未经过 Apple 公证。若系统限制打开，可在安装 Swift 和命令行开发工具后，在项目目录运行 `python3 desktop/build.py` 从源码构建。

## 开始标注

选择工作区，设置并行数和领取方式，点击 **启动标注**。每台电脑只需要打开一个应用窗口，设备代号由程序自动生成。

| 想做什么 | 怎样设置 |
|---|---|
| 先跑 1 块 | 选「指定块数」，填 `1`。即使并行数为 4，也只领 1 块 |
| 最多处理 2,000 篇 | 选「指定块数」，填 `4`。并行数为 2 时，最多同时处理 2 块 |
| 持续处理 | 选「持续领取」。有空位就领新块，直到没有可领任务、额度用尽、手动停止或发生需要处理的故障 |
| 处理历史异常 | 打开「重试异常块」。先领普通块，再从头处理启动时已有的异常块。本次新失败的块留到下次 |
| 让另一台 Mac 加入 | 在另一台电脑选择相同工作区并启动。程序自动避开已被领取的块 |

**并行数**决定同时工作的 Agent 数，默认 4。**指定块数**限制这台电脑本次领取的总块数，失败的块也占名额。剩余 3 块时，4 个 Agent 最多领 3 块。

### 看进度和停止

- **工作区**显示所有电脑的合计进度。点击刷新即可更新，应用也会约每分钟刷新一次。运行中切换工作区只切换看板，本机继续处理原工作区。
- **本机任务**只显示当前电脑的运行状态。想做完手头的块再退出，点 **停止**，等状态变为「已停止」。
- **直接关闭窗口或退出应用**会中断由该应用启动的任务。未提交的块将转为异常，已经提交的结果保留。

## 查看结果

打开 [results](results/)，选择工作区，再按块编号查看 `.jsonl` 文件。例如，`results/2026/001.jsonl` 第 8 行对应 `data/2026/001.jsonl` 第 8 行。要追溯一篇论文，先按工作区、块编号和行号定位，再核对 `id`。

```jsonl
{"id":"paper-01","fixed":["综述","AI","机器学习"],"dynamic":["模型评测"]}
{"id":"paper-02","fixed":["观点评论"],"dynamic":[]}
{"id":"paper-03","fixed":[],"dynamic":[]}
```

| 字段 | 怎样读 |
|---|---|
| `id` | 输入记录的原始 ID，可重复。缺少这个字段时保存为 `null` |
| `fixed` | 第一项是文献类型，其后是命中的全部固定主题。只保留类型表示没有命中主题 |
| `dynamic` | 适合归类和检索同类论文的研究方向，通常 1–2 个，必要时 3 个。两个标签数组都为空表示该条已排除 |

每块各存一份结果。重新标注失败时可能仍有旧文件，当前进度以看板为准。详见[标签词表](rules/AI4S标签词表_v1.6.md)和[输出格式](rules/输出格式.md)。

## 更新应用

v1.3.3 修复了刷新进度与后台标注同时进行时可能导致的 Git 引用冲突。遇到短暂的本地引用竞争时，应用会自动重试。请在本机任务结束后更新应用和项目文件。更新不会自动重试已有异常块。

从 v1.3.2 起，新标注的论文使用更粗粒度的动态标签。已完成的块保留原标签，继续计入进度，无需重跑。参与标注的每台 Mac 都需更新后再领取新块。

点击 **检查更新**，查看更新说明，再选 **立即更新** 或 **稍后**。每台 Mac 分别更新。运行期间可以检查版本，安装要等本机任务结束。程序会保留设置，遇到本地文件冲突会提示处理。

v1.2.1 及更早版本需要手动升级一次。等任务结束、退出应用，确认没有本地修改后，在项目目录执行 `git pull --ff-only origin main`，再用[最新版应用](https://github.com/zch66883/AI4S-Paper-Labeling/releases/latest/download/AI4S-Paper-Labeling-macOS.zip)替换旧应用。

## 常见问题

| 现象 | 怎么处理 |
|---|---|
| 能看到进度，启动后却不能提交 | 公开仓库允许只读访问。检查 Git 登录账号、推送权限和 `main` 分支限制 |
| 找不到工作区 | 确认选择了克隆的项目根目录，检查网络及 `git remote -v`，再点刷新 |
| 只有一个 Agent 失败 | 该块标为异常，其他 Agent 可继续。要重做时在下一次启动前打开「重试异常块」 |
| Git 同步失败 | 在项目目录运行 `tail -n 20 .local/sync.jsonl` 查看最近的同步诊断。`ref_conflict` 表示本地引用冲突，最多自动重试 5 次。若仍失败，等其他 Git 操作结束后刷新进度，不要手动删除锁文件 |
| 显示「等待网络」 | 暂停领新块，最多等 5 分钟。恢复后自动核对任务归属。超时停止后，先刷新看板再决定是否重启 |
| 电脑关机后仍显示进行中 | 任务有效期为 10 分钟，运行中约每 3 分钟续期。过期后由该工作区下一次调度检查标为异常。只刷新页面不会改变状态 |
| 额度用尽 | 本机停止，已提交的块保留。恢复额度后重新启动，按需重试异常块 |
| 提示本地与线上脚本不同 | 本机任务结束后检查更新。若有自己修改的文件，先保留修改并解决冲突 |

<details>
<summary>用终端检查状态，不启动标注</summary>

在项目目录执行。前两条读取 GitHub，最后一条仅查看本机。

```sh
python3 scripts/monitor.py --workspaces
python3 scripts/monitor.py --workspace 2026 --remote
python3 scripts/worker.py status
```

</details>

[版本记录](https://github.com/zch66883/AI4S-Paper-Labeling/releases)　·　[Agent 交接文档](AGENTS.md)
