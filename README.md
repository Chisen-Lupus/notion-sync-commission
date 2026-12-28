# Notion 委托图同步到 OneDrive

将 Notion 数据库中符合条件的委托图，按日期、标题和序号整理到 OneDrive。脚本通过 Microsoft Graph 直接读写登录账号的网盘，支持本地预览、增量同步和 GitHub Actions 每日定时运行，无需 Koofr 或 WebDAV。

[首次配置](#首次配置) · [运行命令](#运行命令) · [同步原理](#同步原理) · [部署到 GitHub Actions](#部署到-github-actions) · [常见问题](#常见问题) · [代码与测试](#代码与测试)

> [!WARNING]
> **为同步单独建一个 OneDrive 文件夹。** 同步方向是 Notion → OneDrive。正式同步会将目标目录这一层中不在当前结果里的图片移入[回收站](https://learn.microsoft.com/graph/api/driveitem-delete?view=graph-rest-1.0)，包括手动放进去的图片。改动筛选条件、文件名规则或目录后，请先运行 `python3 sync.py --dry-run`，核对 `obsolete images` 的数量。

## 首次配置

### 1. 安装项目

准备 Git 和 Python 3.12。以下命令适用于 macOS 和 Linux。已有本地仓库时，在项目根目录从 `git -c` 那一行开始执行。

```sh
git clone https://github.com/Chisen-Lupus/notion-sync-commission.git
cd notion-sync-commission
git -c 'url.https://github.com/.insteadOf=git@github.com:' submodule update --init --recursive

python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
test -f secrets.env || cp secrets.env.example secrets.env
chmod 600 secrets.env
```

[`notion-query`](https://github.com/Chisen-Lupus/notion-query) 是 Git 子模块。上面的 `-c` 只让本次命令通过 HTTPS 拉取它，不修改全局 Git 配置。

在本地填写 `secrets.env`，已有文件会保留。脚本优先使用同名环境变量。请勿提交密钥、登录码或编辑器历史，仓库只跟踪[配置模板](secrets.env.example)。

### 2. 连接 Notion

1. 按 [Notion 内部连接指南](https://developers.notion.com/guides/connections-and-tokens/internal-connections) 创建具有读取内容权限的连接，把令牌填入 `NOTION_TOKEN`。
2. 在连接的 **Content access** 中授权目标数据库，或在数据库的 **••• → Add connections** 中添加该连接。
3. 将数据库链接中 `?v=` 之前的数据库 ID 填入 `DATABASE_ID`。`v` 参数是视图 ID。当前客户端使用 Notion API `2022-06-28`，请使用[单数据源数据库](https://developers.notion.com/guides/get-started/upgrade-guide-2025-09-03)。

在 [settings.py](settings.py) 中让字段名与实际数据库一致。默认配置对应[这份委托列表](fig/image-20241103205837469.png)。

| Notion 属性 | 默认要求 | 对应配置 |
| --- | --- | --- |
| `Name` | 标题，不能为空 | `name_property` |
| `更新日期` | 日期，建议只填年月日 | `date_property` |
| `状态` | 状态为「完成」 | `page_filters` |
| `类型` | 单选为「电绘」，或多选包含「电绘」 | `page_filters` |

两个筛选条件需要同时满足。请将图片直接上传到页面正文的第一层，每个入选页面至少放一张。脚本只处理 Notion 托管的图片块，暂不支持外链图片、封面、附件属性和嵌套块中的图片。

### 3. 选择 OneDrive 目录

用准备授权的账号打开 OneDrive，从「我的文件」开始创建目标文件夹。同步路径和日志文件名都在 [settings.py](settings.py) 中设置。默认路径从网盘根目录算起。

```python
onedrive_outdir = '/SWAP/Commissions/'
onedrive_logname = 'workflow.log'
```

例如，标题为「雨巷」、更新日期为 `2026-03-08` 的页面中依次放了两张 PNG，正式同步后会得到这样的目录。

```text
SWAP/Commissions/
├── 2026_03_08_雨巷_01.png
├── 2026_03_08_雨巷_02.png
├── notion-sync-index.json
└── workflow.log
```

序号按页面内的图片顺序从 `01` 开始。标题取第一个文本片段。避免在标题中使用 `" * / : < > ? \ |` 等非法字符。同一日期、标题和序号生成的文件名若重复，脚本会停止，比较时忽略大小写。

### 4. 授权 Microsoft Graph

在 [Microsoft Entra 管理中心](https://entra.microsoft.com/) 打开 **App registrations → New registration**。根据存放图片的账号选择支持的账号类型，并在 `secrets.env` 中设置登录入口。

| 目标网盘 | 应用支持的账号 | `MS_TENANT_ID` |
| --- | --- | --- |
| 个人 OneDrive | 仅个人 Microsoft 账号，或组织和个人账号 | `consumers` |
| 工作或学校 OneDrive | 网盘所属组织的单租户应用 | 该组织的 Directory (tenant) ID |
| 工作或学校 OneDrive | 支持多个组织的应用 | `organizations` |

1. 从 **Overview** 复制 **Application (client) ID** 到 `MS_CLIENT_ID`。个人盘保留 `MS_TENANT_ID=consumers`，即使应用注册在自己创建的 Azure 目录中也一样。
2. 在 **Authentication** 中启用 **Allow public client flows**。脚本使用[设备代码登录](https://learn.microsoft.com/entra/identity-platform/v2-oauth2-device-code)，无需创建 Client Secret 或填写微软密码。
3. 在 **API permissions → Add a permission → Microsoft Graph → Delegated permissions** 中添加 `Files.ReadWrite` 和 `offline_access`。[文件读写权限](https://learn.microsoft.com/graph/permissions-reference#filesreadwrite)覆盖登录用户的文件，范围大于配置的同步目录。组织账号还可能需要管理员同意。
4. 首次登录时留空 `MS_REFRESH_TOKEN`，保存并关闭 `secrets.env`，运行下面的命令。

```sh
python3 sync.py --login
python3 sync.py --check
```

按终端提示在微软网站输入本次生成的代码，核对应用名称和账号后授权。登录成功会把 `MS_REFRESH_TOKEN` 写入本地文件。`--check` 只列出目标目录并显示条目数，不访问 Notion，也不会创建文件夹。

## 运行命令

**先预览**。不传参数时也会使用预览模式。

```sh
python3 sync.py --dry-run
```

例如，下面的计划表示跳过 80 张、新增 3 张、更新 2 张、移除 0 张。

```text
Plan: 80 unchanged, 3 new, 2 updates, 0 obsolete images.
Dry run. No OneDrive writes or deletions.
```

**确认计划后再正式同步**。正式运行会重新读取两端的最新状态。

```sh
python3 sync.py --apply
```

| 命令 | 用途 |
| --- | --- |
| `python3 sync.py --login` | 首次登录、切换账号或重新授权 |
| `python3 sync.py --check` | 验证 OneDrive 账号和目录读取权限 |
| `python3 sync.py --dry-run` | 读取两端信息并查看同步计划，不写入网盘 |
| `python3 sync.py --apply` | 上传变更、清理旧图、追加日志并按需更新索引 |
| `python3 sync.py --dry-run --full-scan` | 重新读取全部入选页面的详情并预览 |
| `python3 sync.py --apply --full-scan` | 重新读取全部详情后正式同步，仍会跳过未变化的图片 |

本地检查和预览都可能在 `secrets.env` 中更新微软刷新令牌。图片和索引只有在 `--apply` 模式下才会写入 OneDrive。

## 同步原理

```mermaid
flowchart TD
    N["Notion 页面清单与图片信息"] --> P["按文件名、来源和修改时间计算差异"]
    O["OneDrive 文件清单与增量索引"] --> P
    P -->|预览| R["显示计划后结束"]
    P -->|正式同步| U["下载并上传新增或变化的图片"]
    U -->|全部传输成功| D["清理不再匹配的图片"]
    U -->|传输失败| K["跳过清理，保留原索引"]
    D -->|清理成功| I["按需更新索引"]
    D -->|清理失败| F["保留原索引，供下次重试"]
```

### 增量查询

第一次成功执行 `--apply` 时，脚本会在目标目录建立 `notion-sync-index.json`。本地和 GitHub Actions 共用这份索引。它保存标识摘要、编辑时间和扩展名，不保存令牌或临时下载链接。**预览只读取索引**，因此在第一次正式同步之前，连续预览都会重新读取所有入选页面。

每次运行都会分页核对 Notion 页面清单和 OneDrive 文件清单，以发现已删除或移出筛选范围的页面。对于标题、日期和 `last_edited_time` 均未变化的页面，脚本可以直接复用索引。最近两分钟内编辑过的页面会重新核对。正式同步需要补传文件时，也会重新读取对应页面以获取有效的下载链接。

```text
Notion: 120/120 pages, 276 images. Fetched 2, reused 118 pages.
```

这表示已核对 120 个页面，其中 2 个读取了详情，118 个使用了索引。更换数据库、调整筛选或命名配置、索引缺失或不可用都会触发全量读取。需要主动核对页面内容时，加上 `--full-scan`。

### 写入与清理

- 没有入选图片、入选页面缺图、文件名冲突或清单读取失败时，在写入前停止。
- 同名文件按 OneDrive 文件 ID 更新。脚本会比较修改时间，也会通过索引识别同一序号上的图片替换或重排。
- 只清理目标目录当前层级中标记为 `image/*` 的多余文件，保留子目录和非图片文件。删除时校验 `eTag`，避免删除列出后又发生变化的文件。
- 传输失败会跳过清理。已上传的文件会保留，可直接重试。传输或清理失败时不更新索引。
- 正式运行会向 `workflow.log` 追加文件名和处理结果。日志或索引写入失败会显示警告，旧日志读取失败时不会覆盖它。

## 部署到 GitHub Actions

[OneDrive Sync](.github/workflows/onedrive_sync.yml) 每天 UTC 00:00（北京时间 08:00）计划执行一次正式增量同步。手动运行默认预览，推送代码不会直接触发图片同步。

1. 在自己的仓库中启用 Actions。若修改了 [settings.py](settings.py)，先将配置提交到运行工作流的分支。密钥只填在本地 `secrets.env` 和仓库 Secrets 中，旧版 `WEBDAV_*` 密钥已不再使用。
2. 打开 **Settings → Secrets and variables → Actions → New repository secret**，逐项填写下表的值，省略键名、等号和引号。
3. 打开 **Actions → OneDrive Sync → Run workflow**，选择 `main`，保留 `dry_run` 勾选并查看计划。确认后取消勾选再运行，或等待下次定时同步。`full_scan` 可以与任一模式搭配使用。

| Repository secret | 必需 | 取值 |
| --- | --- | --- |
| `NOTION_TOKEN` | 是 | 有目标数据库读取权限的 Notion 连接令牌 |
| `DATABASE_ID` | 是 | Notion 数据库 ID |
| `MS_CLIENT_ID` | 是 | Entra 应用的客户端 ID |
| `MS_TENANT_ID` | 是 | 与本地登录入口一致，个人盘填 `consumers` |
| `MS_REFRESH_TOKEN` | 是 | 完成本地验证后，重新打开 `secrets.env` 复制最新值 |
| `GH_SECRETS_TOKEN` | 否 | 仅在正式同步时用于回写 `MS_REFRESH_TOKEN` 的 GitHub 令牌 |

### 令牌续期

每次运行都用刷新令牌换取访问令牌。微软可能同时签发[新的刷新令牌](https://learn.microsoft.com/entra/identity-platform/refresh-tokens)。本地从文件加载的令牌会写回该文件，通过环境变量传入的令牌不会写回。

- **自动回写**。创建仅授权当前仓库的 [fine-grained PAT](https://github.com/settings/personal-access-tokens/new)，赋予 [Secrets 读写权限](https://docs.github.com/rest/actions/secrets#create-or-update-a-repository-secret)，存为 `GH_SECRETS_TOKEN`。该权限也能更新本仓库的其他密钥。PAT 到期后需要手动更换。
- **手动维护**。不设置 `GH_SECRETS_TOKEN` 时，Actions 仍能使用有效令牌，但不会保存新令牌。若授权失效或被撤销，重新运行本地 `--login`，再更新仓库的 `MS_REFRESH_TOKEN`。

### 每月自动提交

`sync_job` 执行离线测试和图片同步，对仓库只有读取权限。`main` 上首次成功的正式同步会触发 `monthly_commit`。该任务使用内置 `GITHUB_TOKEN` 的 [`contents: write` 权限](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idpermissions)，由 `github-actions[bot]` 只提交 [sync-status.json](sync-status.json)，无需额外 PAT。

- 以北京时间计算，从上次记录到下月同日才会再次提交。短月取月底，例如 1 月 31 日之后是 2 月 28 日或 29 日。到期日未成功同步时，由下一次成功的正式同步补上。
- 文件记录当次同步时间、页面数、图片数、上传数、移除数和成功状态。即使没有图片变化，到期也会提交。**公开仓库的这些统计对所有人可见**。
- 本地运行、预览和失败的同步不会提交。保留此文件以延续计时。分支保护规则需要允许机器人向 `main` 推送。

## 常见问题

| 现象 | 处理方法 |
| --- | --- |
| `No module named 'notion'` | 在仓库根目录重新执行安装步骤中的子模块初始化命令。 |
| Notion 返回 `401` 或 `404` | 检查令牌、数据库 ID 和连接的内容访问权限。确认传入了原始数据库 ID。 |
| `AADSTS700016` | 核对 `MS_CLIENT_ID` 和[应用支持的账号类型](https://learn.microsoft.com/entra/identity-platform/howto-modify-supported-accounts)。个人盘需要允许个人 Microsoft 账号登录。修改后重新执行 `--login`。 |
| `HTTP 400` 且提示 `SPO` 许可 | 个人盘请改用 `consumers` 并重新登录。工作或学校账号请核对网盘所属租户和许可。 |
| `folder lookup` 返回 `HTTP 404` | 在授权账号的「我的文件」中核对每一级目录。个人盘和组织盘各有独立的根目录。创建缺失目录后执行 `--check`。 |
| `No Notion index` 或反复全量读取 | 初次使用时正常。检查是否成功执行过 `--apply`、目标目录是否一致，以及日志中是否有索引读写警告。 |
| `HTTP 429` 或 `ReadTimeout` | Notion 查询会对限流、超时和部分临时错误最多重试 5 次。仍失败时，稍后重新运行。 |
| `Could not rotate MS_REFRESH_TOKEN` | 检查 `GH_SECRETS_TOKEN` 是否到期，是否授权当前仓库及 Secrets 写入权限。 |

已有的 Entra 应用若只支持组织账号，可在 **App registrations → 应用 → Manifest** 中将 `signInAudience` 改为 `PersonalMicrosoftAccount`（仅个人）或 `AzureADandPersonalMicrosoftAccount`（组织和个人），并将 [`api.requestedAccessTokenVersion`](https://learn.microsoft.com/graph/api/resources/apiapplication?view=graph-rest-1.0) 设为数字 `2`。保留其他字段，保存后重新执行 `--login` 和 `--check`。

## 代码与测试

| 文件 | 职责 |
| --- | --- |
| [sync.py](sync.py) | 命令行、命名、差异计算和同步顺序 |
| [notion_client.py](notion_client.py) · [notion-query](https://github.com/Chisen-Lupus/notion-query) | 数据库查询、分页重试、页面筛选和图片解析 |
| [notion_index.py](notion_index.py) | 索引校验、读取与更新 |
| [graph_auth.py](graph_auth.py) · [onedrive.py](onedrive.py) | OAuth 授权、目录分页、普通与分块上传、文件删除 |
| [monthly_status.py](monthly_status.py) | 月度提交日期判断与状态文件生成 |

[测试](tests/)使用模拟数据，无需真实密钥，不会读写网盘。

```sh
python3 -m unittest discover -s tests -v
```
