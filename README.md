# Notion 委托图同步到 OneDrive

脚本从 Notion 数据库读取图片，通过 [Microsoft Graph v1.0](https://learn.microsoft.com/graph/api/resources/onedrive?view=graph-rest-1.0) 直连登录账号的 OneDrive。可以在本机运行，也可以交给 GitHub Actions 每天运行。无需 Koofr 或 WebDAV。

![Notion 委托数据库示例](fig/image-20241103205837469.png)

## 1. 准备本地环境

建议使用 Python 3.12。在项目根目录运行以下命令。已有的 `secrets.env` 会保留。

```sh
git submodule update --init --recursive
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
test -f secrets.env || cp secrets.env.example secrets.env
chmod 600 secrets.env
```

脚本自动读取项目根目录的 `secrets.env`。同名环境变量优先。请勿提交此文件、编辑器历史或任何令牌。只分享空白的 [secrets.env.example](secrets.env.example)。

## 2. 授权自己的 OneDrive

1. 在 [Microsoft Entra 管理中心](https://entra.microsoft.com/) 打开 **App registrations → New registration**，为同步脚本创建应用。个人 OneDrive 选择 **Personal Microsoft accounts only** 或同时支持组织和个人的类型。学校或公司账号在网盘所属组织注册时可以选择单租户。
2. 从应用 **Overview** 复制 **Application (client) ID** 到 `MS_CLIENT_ID`。根据**存放图片的账号**选择[登录入口](https://learn.microsoft.com/entra/identity-platform/v2-oauth2-device-code)。个人 OneDrive 填 `MS_TENANT_ID=consumers`，即使应用注册在自己的 Azure 目录中也一样。组织单租户填写网盘所属组织的 **Directory (tenant) ID**，组织多租户可填 `organizations`。
3. 在 **Authentication** 打开 **Allow public client flows** 并保存。脚本使用[设备代码登录](https://learn.microsoft.com/entra/identity-platform/v2-oauth2-device-code)，无需回调地址、客户端密钥或微软密码。
4. 在 **API permissions → Add a permission → Microsoft Graph → Delegated permissions** 添加 `Files.ReadWrite` 和 `offline_access`。前者允许应用以你的身份读写本人文件，权限覆盖范围大于同步目录。后者用于续期。如果组织禁止设备登录、应用注册或用户同意，请让管理员确认策略。
5. 保存并关闭 `secrets.env`，保留 `MS_REFRESH_TOKEN=` 空行，执行以下命令。

```sh
python3 sync.py --login
python3 sync.py --check
```

按终端提示，在微软网站输入本次命令生成的一次性代码。确认应用名称和 OneDrive 账号后授权。登录成功会自动将 `MS_REFRESH_TOKEN` 写入本地文件。检查命令只读取 OneDrive 目录，无需配置 Notion。

### 个人 OneDrive 登录排错

- 如果 `folder lookup` 返回 `HTTP 404`，请用授权时选择的账号打开 OneDrive 网页版，从“我的文件”逐层核对 `settings.py` 中的 `onedrive_outdir`。个人盘和组织盘各有独立的根目录。换到新盘时先创建目标文件夹，再执行 `--check` 和 `--dry-run`。空目录会把全部入选图片列为新增，预览不会自动建目录或上传图片。
- 如果出现 `HTTP 400` 和 `SPO` 许可提示，先确认 `MS_TENANT_ID=consumers`。填写 Azure 目录 ID 可能会让 Graph 访问该组织的网盘。更改入口后用存放图片的个人账号重新执行 `--login`，再执行 `--check`。
- 如果在个人入口出现 `AADSTS700016`，核对 `MS_CLIENT_ID` 和应用支持的账号类型。要[修改已有应用](https://learn.microsoft.com/entra/identity-platform/howto-modify-supported-accounts)，在 **App registrations → 应用 → Manifest** 将顶层 `signInAudience` 设为 `PersonalMicrosoftAccount`（仅个人）或 `AzureADandPersonalMicrosoftAccount`（组织和个人）。将 [`api.requestedAccessTokenVersion`](https://learn.microsoft.com/graph/api/resources/apiapplication?view=graph-rest-1.0) 设为数字 `2`，保留其他字段，保存并重新登录。若另建应用，记得更新 `MS_CLIENT_ID` 和上面的公共客户端、委托权限设置。

## 3. 连接 Notion 并预览

在 [Notion 集成管理](https://www.notion.so/my-integrations) 创建或选择具有读取权限的集成，将其连接到数据库。把集成令牌填入 `NOTION_TOKEN`，数据库 ID 填入 `DATABASE_ID`。这两项沿用原来的值。数据库链接里的 `?v=` 参数是视图 ID。

在 [settings.py](settings.py) 调整数据库过滤条件、标题和日期字段、目标目录和日志名。默认读取状态为“完成”、类型含“电绘”的页面。图片按“更新日期_标题_序号.扩展名”命名。目标目录 `/SWAP/Commissions/` 应已存在于当前账号自己的 OneDrive 中。

```sh
python3 sync.py --dry-run
```

默认模式预览跳过、新增、更新和待移除图片数量。不会写入 OneDrive，授权令牌仍可能在本地更新。

读取 Notion 时，脚本每处理 50 个页面显示一次进度。遇到超时、限流或临时服务错误时，最多重试当前请求 5 次。若重试后仍无法读完，脚本会在写入 OneDrive 前停止。

**确认目标文件夹专用于同步后再执行写入。** 正式同步会把目标目录内不在 Notion 筛选结果中的图片移入[回收站](https://learn.microsoft.com/graph/api/driveitem-delete?view=graph-rest-1.0)，包括手动放入的图片。不会递归处理子目录。任何图片下载或上传失败都会跳过清理，空结果、重名和目录读取失败也会阻止写入。已有图片按 ID 更新，无需先删除。

```sh
python3 sync.py --apply
```

文件详情追加到目标目录的 `workflow.log`。如果旧日志读取失败，脚本保留旧文件。终端输出失败环节、HTTP 状态码或异常类型，不输出图片链接和令牌。

### 增量查询

首次成功执行 `--apply` 后，脚本会在同步目录生成 `notion-sync-index.json`，供本地和 GitHub Actions 共用。索引存放页面和图片的标识摘要、编辑时间与扩展名，不保存令牌或下载链接。`--dry-run` 可以读取已有索引，但不会建立或更新索引。图片传输或清理失败时也不会更新索引。

每次仍会分页核对数据库中的页面清单和 OneDrive 中的文件清单，以识别删除、改名和不再符合条件的页面。脚本根据页面的 `last_edited_time` 和输出名判断能否复用图片信息。进度里的 `Fetched` 表示本次读取详情的页面数，`reused` 表示使用索引的页面数。最近两分钟编辑过的页面会再核对一次。正式同步发现文件缺失或需要补传时，也会读取对应页面获取新链接。

更换数据库、调整筛选或命名配置后会重新扫描。索引无法读取时，脚本回退到全量查询，并保留无法识别的同名文件。如果怀疑 Notion 的编辑时间漏掉了变化，可以强制读取全部页面详情。以下命令只做预览，改用 `--apply --full-scan` 才会写入。全量扫描仍会跳过未变化的图片。

```sh
python3 sync.py --dry-run --full-scan
```

## 4. GitHub Actions

在仓库 **Settings → Secrets and variables → Actions → Repository secrets** 中按下表逐项添加。填写值时不要包含键名、等号或额外引号。

| 名称 | 来源 |
| --- | --- |
| `NOTION_TOKEN` | 已有的 Notion 集成令牌 |
| `DATABASE_ID` | 已有的 Notion 数据库 ID |
| `MS_CLIENT_ID` | 微软应用的客户端 ID |
| `MS_TENANT_ID` | 同本地配置 |
| `MS_REFRESH_TOKEN` | 本地登录和验证完成后，从磁盘重新打开 `secrets.env` 复制最新值 |
| `GH_SECRETS_TOKEN` | 可选，仅用于在正式运行时自动更新仓库的 `MS_REFRESH_TOKEN` |

[工作流](.github/workflows/onedrive_sync.yml) 每日 UTC 00:00（北京时间 08:00）自动执行正式同步，默认启用增量查询。手动运行 **Actions → OneDrive Sync → Run workflow** 时，`dry_run` 默认勾选，取消后才会写入。`full_scan` 可单独勾选以读取所有页面详情。增量查询无需新增密钥。旧的 `WEBDAV_*` 密钥已不再使用。

### 每月自动提交

`main` 上首次成功的正式同步会由 `github-actions[bot]` 提交仓库根目录的 `sync-status.json`。此后按北京时间计算，从上次记录的日期起，到下月同日才会再次提交。若下月没有对应日期，取该月最后一天。例如 1 月 31 日的下一次记录在 2 月 28 日（闰年为 29 日）。到期当天没有成功同步时，下一次成功的正式同步会补上记录。预览、本地运行和失败的同步都不会生成提交。

文件只记录当次同步的时间、页面数、图片数、上传数、移除数和成功状态。即使图片没有变化，到期也会更新。提交历史对有权读取仓库的人可见。请保留这个文件，删除它会重置计时。

同步任务保持仓库只读权限。独立的 `monthly_commit` 任务使用内置 `GITHUB_TOKEN` 的 [`contents: write` 权限](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idpermissions)，只提交状态文件，无需额外密钥。如果分支保护规则禁止机器人直接推送，提交任务会失败，下一次正式同步会重试。

### 令牌续期

微软可能在换取访问令牌时签发[新的刷新令牌](https://learn.microsoft.com/entra/identity-platform/refresh-tokens)。从本地文件读入的令牌会在该文件中更新。从环境变量传入时，本地脚本不会改写文件。

GitHub 托管运行器不会保留本地文件。可以选择以下一种方式。

- **手动维护**。留空 `GH_SECRETS_TOKEN`。每次作业仍会自动换取访问令牌。仓库里保存的刷新令牌过期或被撤销后，在本地重新运行 `--login` 并更新仓库的 `MS_REFRESH_TOKEN`。
- **自动更新**。在 GitHub 创建仅限该仓库的 [fine-grained PAT](https://github.com/settings/personal-access-tokens/new)，授予 [Secrets 读写权限](https://docs.github.com/rest/actions/secrets#create-or-update-a-repository-secret)，保存到仓库的 `GH_SECRETS_TOKEN`。该权限能修改本仓库的其他密钥，请按需启用。工作流使用 [gh secret set](https://cli.github.com/manual/gh_secret_set) 从标准输入接收新令牌。令牌失效或组织要求重新认证时仍需重新授权。

## 验证

```sh
python3 -m unittest discover -s tests -v
```

测试使用模拟数据，无需真实凭据。覆盖 OAuth、Notion 限流、分页与超时重试、Graph 分页、同名覆盖、大文件分块、删除保护、日志追加和月度提交。
