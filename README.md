# FastDeploy

FastRD 的 GitHub Actions 可复用发布流程。项目仓库执行测试、构建和上传；FastDeploy 校验产物，通过 SSH 上传、原子切换版本并重启 systemd。失败时恢复之前的版本和运行配置，再检查恢复结果。

已适配本地 FastRD 下的 12 个服务器应用仓库。每个项目的 `tag-ci.yml` 负责验证和打包，只有推送 `v*` **标签**才部署；`main` 普通提交、PR、手动验证均不部署。`rollback.yml` 从 `main` 手动恢复指定的当前版本。适配提交本身不会重启线上业务。

| 项目 | 运行时 / 服务 | 就绪检查 | 持久化目录 |
| --- | --- | --- | --- |
| FastResearch | Go 二进制 / fastresearch | 8787 /api/health | PostgreSQL `fastresearch`，/home/dev/FastResearch/data |
| FastNews | Go + React / fastnews | 8788 /api/health | /home/dev/.local/share/fastnews/corpus；/home/dev/FastNews/.fastnews-data |
| FastCAS | Go 二进制 / fastcas | 8900 /health/ready | /home/dev/FastCAS/.local；原 PostgreSQL |
| FastTask | Go + Node 24 sidecar / fasttask | 10000 /health/ready | /home/dev/FastTask/data |
| FastRead | Go + React / API + worker | 8584 /api/health，加两服务状态检查 | /home/dev/fastread-web-shared |
| FastWrite | Bun 1.4.0 / fastdeploy-fastwrite | 3003 /api/health | /home/dev/fastwrite-shared/data |
| FastInsight | Python 3.12 / fastinsight-feishu | 进程连续 10 秒存活，不发送验证消息 | /home/dev/fastinsight，含原 roster 和待确认任务 |
| FastLabs | Python 3.12 / fastdeploy-fastlabs | 8789 /api/health | /home/dev/fastlabs-shared/data |
| FastFigure | Go / fastdeploy-fastfigure | 5178 /api/health | PostgreSQL |
| FastPPT | Go + sandboxed Bun / fastdeploy-fastppt | 4318 /api/health | /home/dev/fastppt-shared/data + PostgreSQL |

服务仅监听 loopback。现有泛域名 DNS/TLS 配合 FastResearch 的固定 Host 路由提供独立预览入口，无需开放应用端口。FastLabs/FastFigure 的本机 Agent 接口由管理员 Basic 登录和 Origin 检查保护；FastInsight 的进程检查不发送飞书验证消息。

## PostgreSQL 数据库

FastResearch、FastRead、FastTask、FastNews、FastWrite 各有一个同名数据库和登录角色，使用现有实例 `127.0.0.1:5432`。各项目 profile 的 `postgres_env` 定义运行时连接变量。发布器从部署用户私有目录 `~/.local/state/fastdeploy/postgres/<app>` 读取 DSN。

首次切换时使用 `scripts/provision_postgres.py` 配置数据库，运行应用的迁移命令初始化目标 schema，再用 `scripts/import_sqlite_postgres.py` 验证预览。在源应用停止写入后取 SQLite 一致性备份并以 `--apply` 导入。FastWrite 使用 `storage:postgres:migrate --commit` 导入 JSON 快照。切换后恢复到文件存储需要独立的数据回迁步骤。

## 项目部署 Action 如何写 env

在项目的 `.github/workflows/tag-ci.yml` 中，将发布 job 接在构建 job 后面：

```yaml
deploy:
  needs: validate
  permissions:
    contents: read
    actions: read
  if: startsWith(github.ref, 'refs/tags/v')
  uses: FastR-D/FastDeploy/.github/workflows/deploy.yml@v2
  with:
    app: fastresearch
    artifact-name: release-${{ github.sha }}
    runtime-env: |
      HOST=127.0.0.1
      PORT=8787
      NODE_ENV=production
      FASTRESEARCH_PUBLIC_URL=https://fastrd.io
      FASTRESEARCH_DATA_DIR=/home/dev/FastResearch/data
  secrets:
    SSH_HOST: ${{ secrets.FASTRD_SSH_HOST }}
    SSH_PORT: ${{ secrets.FASTRD_SSH_PORT }}
    SSH_USER: ${{ secrets.FASTRD_SSH_USER }}
    SSH_PRIVATE_KEY: ${{ secrets.FASTRD_SSH_PRIVATE_KEY }}
    SSH_KNOWN_HOSTS: ${{ secrets.FASTRD_SSH_KNOWN_HOSTS }}
    runtime-secrets: |
      {
        "FASTRESEARCH_JWT_SECRET": ${{ toJSON(secrets.FASTRESEARCH_JWT_SECRET) }}
      }
```

这是最小接口示例；生产使用各项目仓库中的完整映射，避免丢失 CAS/项目集成配置。生产调用应将 `@v2` 替换为审核过的 FastDeploy 完整提交 SHA。通用 workflow 通过 `job.workflow_repository` 和 `job.workflow_sha` 获取自身实现，保证脚本与 workflow 来自同一提交，不会误取调用方源码。

`runtime-env` 按行解析 `KEY=value`，忽略空行和整行注释，值按字面处理，不执行 shell、变量展开或 dotenv 转义。不要在值两侧添加作为语法的引号。复杂 JSON、含前后空格、多行内容放进 `runtime-secrets`，使用 `toJSON` 序列化。普通配置和密钥不能出现同名键，密钥不能为空。`VITE_*` 只能是公开配置，在调用方构建 job 的 `env` 中设置；仅传运行时不会改变已经构建的网页。

最终配置保存在各版本的 `.fastdeploy/runtime.json`，权限 `0600`。Python 启动器将其注入进程环境，再执行应用。它清除旧 systemd 环境继承，不生成可能改变密码字符的 `.env`，不覆盖原有线上 `.env.production`。应用继续使用原来的绝对数据目录。所有版本目录仅部署用户可访问；配置不进入 Actions artifact 或 cache。

## 产物传输与诊断

默认使用内容寻址增量传输：SSH 先上传配置和部署脚本，再协商服务器缺少的 SHA-256 blob，仅上传变化的文件与 delta manifest。服务器在 `~/ci-releases/.blobs`（目录权限 `0700`）缓存内容，校验每个上传和复用文件的 SHA-256、大小及 manifest 的归档标识，在切换服务前完成组装。相同内容只上传一次；无变化时仅上传 manifest。首次使用可从当前版本校验并填充缓存。

增量协商、上传或预组装失败会记录 `stage=delta event=fallback`，清除未完成的增量状态，再通过 HTTPS 下载完整 artifact；HTTPS 不可用时改为完整 SSH 上传。部署 job 需要 `contents: read` 和 `actions: read`；调用方也须声明这两项权限，以便按 `artifact-name` 获取当前 run 的短时下载地址。可通过复用工作流输入 `transport: full` 或本地环境变量 `FASTDEPLOY_TRANSPORT=full` 跳过增量传输。

下载地址仅通过加密 stdin 传递，不写入命令行或日志；GitHub token 不发送到服务器。服务器校验 artifact 文件名单、仓库、提交 SHA 和压缩包校验值后，才进入原有激活与回滚流程。回滚不下载产物，仍只通过 SSH 发送小型控制包。

日志记录 `delta_index`、`delta_negotiate`、`delta_upload`、`delta_assemble` 及原有的连接、激活和清理阶段；远程长步骤每 15 秒报告进度。增量指标包括文件数、复用/上传的唯一 blob 数、压缩后的 `uploaded_bytes` 和相对于完整 `release.tar.gz` 节省的 `saved_bytes`（最低为 0）。错误仅输出固定分类和数字，不回显路径、下载地址或 SSH 原始输出。所有传输方案均失败时不会开始激活；激活失败仍使用原有事务回滚。

blob 使用统一 `0644` 权限；目标权限相同时硬链接，否则复制并保留原权限（包括 `0755` 可执行文件），避免 chmod 影响其他版本。复制的文件通过私有引用链接保留对应缓存；跨文件系统时使用独立副本。健康部署后尽力清理超过 7 天且链接数为 1 的 blob，保留当前与历史版本引用的内容。

## SSH 与项目密钥

组织级 Secrets，授权给实际调用的项目仓库：

| 名称 | 内容 |
| --- | --- |
| `FASTRD_SSH_HOST` | 服务器地址 |
| `FASTRD_SSH_PORT` | `22` |
| `FASTRD_SSH_USER` | `dev` |
| `FASTRD_SSH_PRIVATE_KEY` | 已授权的 Actions 专用 SSH 私钥 |
| `FASTRD_SSH_KNOWN_HOSTS` | 通过可信渠道核验的 known_hosts 条目 |

强制检查固定的 SSH 主机公钥，不在首次连接时运行 `ssh-keyscan` 信任新密钥。服务器 SSH 别名不会自动出现在 GitHub runner 中，workflow 会生成自己的临时配置。私钥和上传配置仅存在于临时私有目录；正常完成和失败都会清理。runner 强制终止或网络中断可能留下服务器 incoming 目录，恢复后由管理员核对并清理超过一天的孤立目录。

项目密钥保存在调用方仓库 Secrets，确切清单见各项目的 `runtime-secrets` 映射。可用 `python3 scripts/provision_secrets.py` 检查 FastResearch 的计划；其他项目需同时指定 `--repository FastR-D/FastRead --workflow ../FastRead/.github/workflows/tag-ci.yml`，执行时加 `--apply`。FastLabs、FastFigure 当前无运行时密钥。项目配置按服务器现值迁移，直接通过 stdin 交给 `gh secret set`，不输出密钥值、不落盘。默认拒绝覆盖同名已有 Secret；显式更新使用 `--overwrite`。

已有组织私钥默认保留。初次设置或轮换私钥时，必须显式传 `--ssh-key-file /安全目录/部署私钥`，并提前将对应公钥加入服务器的 `authorized_keys`。脚本会核对公钥已授权，不再从服务器读取旧 CI 私钥，避免将已轮换的组织 Secret 改回旧密钥。

### 当前部署密钥

当前使用独立的 Ed25519 部署密钥，公开指纹记录在 `config/deployment-key.json`。私钥只保存在组织 Secret；生成及验证时的本地私钥文件已删除，服务器没有新私钥副本。原 `github-actions-fast-cd` 公钥已从服务器授权中撤销，日常 SSH 公钥保留。

公钥在 `dev` 的 `authorized_keys` 中使用 `restrict`，禁用 PTY、端口/agent/X11 转发及用户 ssh rc，仍允许部署需要的非交互命令。它仍具有 `dev` 的命令权限；`restrict` 不是只能调用发布命令的沙箱。若后续要求命令级隔离，需要另建部署账户及可信的强制命令入口，并适配现有服务权限。

轮换顺序：本地生成新的 Ed25519 密钥 → 仅上传公钥并添加 `restrict` → 使用新私钥及固定 known_hosts 验证登录和限制 → 更新组织 Secret，保留原来的仓库授权范围 → 再次验证后撤销旧 CI 公钥 → 删除本地新私钥。不要覆盖或撤销日常 SSH 公钥。

配置组织 Secrets 的 GitHub CLI 凭据需要 `admin:org`（或等效细粒度权限）。若组织 API 返回 403，在本机执行 `gh auth refresh -h github.com -s admin:org` 并完成 GitHub 授权，然后再执行配置脚本。已有旧名称的 Secrets 不会被删除。

GitHub Free 组织的私有仓库无法使用组织 Secrets；私有调用项目需要同名仓库 Secrets，或升级套餐。公开调用项目无法复用私有 FastDeploy：正式启用前需将只含部署代码的 FastDeploy 发布为公开仓库，或另行设计私有中央发布入口。

## 构建产物约定

调用方必须在**同一 workflow run** 中上传一个包含以下两个文件的 artifact：

- `release.tar.gz`：按 `config/apps.json` 中各项目的 artifact_roots 白名单打包；通过固定 SHA 的 `scripts/package.py` 产生。FastResearch 保留现有打包步骤。
- `manifest.json`：`repository`、准确的 `sha`、`archive_sha256`。示例可见 FastResearch 的打包步骤。

构建和部署目标均为 Ubuntu 24.04 x86_64。FastNews 使用静态链接的 Go 二进制与 React dist，发布包不包含 Python 服务或 vendor。Python 应用的依赖在 CI 安装到产物 `vendor/`，与线上 Python 次版本一致；Node 依赖或 Bun server bundle 也在 CI 准备，不在服务器安装依赖。FastTask 同时构建 sidecar 并携带 libfx 的生产依赖。FastCAS 在启动同一版本服务前执行其受锁保护、事务化的 migrate 命令；数据库备份独立保留，代码回滚不会逆向恢复数据库。打包时解引用链接与硬链接；完整 tar 解包继续拒绝所有链接，增量 manifest 只允许不越界、不循环且不穿过写入路径的符号链接。两种方式均拒绝归档硬链接、设备/FIFO 文件、重复路径、越界路径、`.env*`、`.git`、`.ssh` 和 `.fastdeploy`，并保留项目文件白名单和展开大小限制（默认 2 GiB，项目可配置）。部署前后验证归属、SHA 和校验值，不在服务器重新 npm install/build。系统运行时版本、共享数据目录和必需应用文件均在切换前检查。

## 首次上线顺序

1. 审核并发布 FastDeploy，先建立共享版本 `v2`，把调用方改为它的完整提交 SHA；再发布调用方配置。共享 `v1` 保持原始提交；新增适配通过 `v2` 发布，不移动旧版本标签。
2. 设置组织 SSH Secrets、项目 Secrets，以及调用方的 `production` Environment。环境允许 `v*` tag；手动回滚从主分支执行，环境规则还需允许该分支。Environment 功能受 GitHub 套餐和仓库可见性限制。
3. 核对项目 YAML 的普通配置，特别是绝对共享目录、域名和客户端 ID。各项目配置中密钥均以引用表示，缺少任意一个已声明密钥会在 SSH 上传前失败。
4. 当前 `fastrd` 已停用并屏蔽旧发布 timer/service，不需要再执行接管脚本。其他仍运行旧轮询的服务器，可将 `scripts/remote.py` 与 `scripts/migrate_legacy.py` 放在同一临时目录，以部署用户执行 `python3 migrate_legacy.py --app research`，仅让出该项目。它持有旧发布器相同的项目锁，并保存旧脚本备份；等待项目锁最多 120 秒。
5. 确认数据库变更向后兼容；首次接入先用兼容当前数据版本的 tag 验证。创建并推送版本 tag（如 `git tag v2026.11.11-deploy.1`，再 `git push origin v2026.11.11-deploy.1`）。普通提交信息包含 `v` 不触发部署。版本 tag 不应移动或复用。
6. 验证 Actions 输出、服务健康及公网页面/登录/集成。发布会短暂重启，原子切换不代表零停机。原服务定义和原配置文件保留，以便首版回退。

新流程在旧 timer/service 仍拥有项目时拒绝发布。新旧发布器共用 `/home/dev/ci-releases/locks/research.lock`；GitHub job 同时使用独立 concurrency group，构建取消不会取消已开始的发布。仓库管理员仍应限制可创建生产版本 tag 的人员。

### 当前服务器切换状态

`fast-tag-deploy.timer`、`fast-tag-deploy.service`、`fast-cd.timer`、`fast-cd.service` 均为 `inactive / masked`，原单元保存在 `/home/dev/.local/state/fastdeploy/legacy-retired/20261111T135607Z`。停用前等待了当前轮询结束，没有中断版本切换。业务服务的 systemd 单元继续保留，由 FastDeploy 调用重启；资讯定时任务和证书续期 timer 继续运行。

全部应用已具备新的发布 workflow，现有业务服务继续运行。不要恢复旧发布器作为并行发布入口。

FastRead/FastWrite 的旧业务单元属于系统级 systemd，首次标签发布时通过 root 安装的固定 helper 停止并禁用旧单元，再启动用户级新服务。helper 仅允许 `fastread` / `fastwrite` 各自的 check/quiesce/restore 六条命令，不接受任意单元或 shell 命令。安装方式为 `sudo bash scripts/bootstrap-system.sh`（脚本和 system_services.py 必须同目录）；安装本身不停止业务。当前服务器已完成安装。失败或回滚首版时会恢复旧系统级单元的运行和开机状态。

FastRead 前端只把公开 dist 复制到现有 Nginx 根目录的 `.fastdeploy/releases/`，同时切换 `/Read/` 和 3015 根入口；运行配置不进入公开目录。原 vendor 目录留有不可变副本用于回滚，旧哈希 assets 持续保留，避免打开中的页面出现 404。FastNews 将版本内静态资源与原目录生成的报告、账户数据库分离，FastInsight 则显式设置原状态目录，避免版本切换丢失待确认任务。

## 发布与回滚记录

FastResearch 使用以下目录：

```text
/home/dev/ci-releases/research/
  current -> fastdeploy-releases/<tag>-<sha12>-<run_id>
  fastdeploy-releases/
  fastdeploy-active.json
  fastdeploy-run-watermark
  fastdeploy-transaction.json    # 仅未完成事务存在
```

成功日志输出准确 release ID。调用方的 `rollback.yml` 提供手动入口，填入当前 ID；若当前版本已变化，回滚会拒绝执行。回滚使用版本中保存的前态，恢复链接、systemd drop-in、环境与原服务；首次发布也可恢复尚未接入 FastDeploy 的旧服务。数据库和业务文件不会自动恢复。架构不兼容的数据库迁移需要项目独立的备份、迁移和恢复流程，不能依赖代码回滚。

重启或就绪检查失败会自动恢复；如果恢复也失败，保留事务记录，并使 Actions 失败。下一次请求在相同项目锁内先恢复未完成事务。旧 run 不能覆盖更新的发布或回滚；同一 run、同一内容可幂等重试。失败版本目录保留诊断，需重新发起 workflow 获得新 run ID；“Re-run jobs” 仍使用旧 run ID，不用于覆盖失败目录。

当前不自动清理版本，避免误删回滚所需文件。需要定期检查磁盘，在核对 `current`、active、transaction 和前态引用后清理历史版本；版本私有配置也随版本保留。

## 本地检查

控制器测试使用 Python 3.10+，无需第三方 Python 依赖；CI 打包器使用 Python 3.11+：

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q scripts tests
actionlint -ignore 'property "workflow_(repository|sha)" is not defined'
```

测试使用临时目录、模拟 systemd，覆盖配置保真、敏感输入不回显、恶意包、幂等、旧 run 拒绝、重启/健康检查失败恢复、事务恢复、手动回滚、旧轮询接管、启动器环境、多服务失败恢复、首次创建清理以及 Nginx 两入口回滚。不会连接生产或修改真实 systemd。actionlint 1.7.12 尚未识别 GitHub 已支持的 `job.workflow_*` 字段，仅忽略这两项字段错误，其他检查保留。

FastFigure 的生产进程使用 Go 二进制，数据存入 PostgreSQL；图形生成和浏览器缓存按用户与项目隔离。生产产物只包含 `bin` 与 `dist`，不再依赖 Bun 或 SQLite。Node 仅用于前端构建工具。

独立入口：

| 项目 | 地址 |
| --- | --- |
| FastCAS | https://cas.fastrd.io/ |
| FastTask | https://task.fastrd.io/ |
| FastRead | https://read.fastrd.io/ |
| FastWrite | https://write.fastrd.io/ |
| FastNews | https://news.fastrd.io/ |
| FastUI | https://fastr-d.github.io/FastUI/ （GitHub Pages） |
| FastFigure | https://figure.fastrd.io/ |
| FastLabs | https://fastlabs.fastrd.io/ |
| FastResearch | https://fastrd.io/ （research 子域名跳转到主站） |
| FastInsight | https://insight.fastrd.io/ （飞书机器人说明页） |

`labs.fastrd.io` 是 `agenthost.fastrd.io` 的另一个入口，共用同一 AgentHost 进程和数据。Figure 和 FastLabs 预览登录使用 FastResearch 管理员凭据，网关不会把 Basic 凭据传给应用。Read/Write/News 的 CAS 回调改为各自域名，使用 `scripts/register_subdomain_redirects.sql` 在备份后追加白名单；旧回调及客户端凭证均保留。服务器部署使用 `v*-deploy.*` 标签，CAS/UI 包发布及 Read 桌面端/Docker 发布排除此类标签。

FastUI 文档仅部署到 GitHub Pages，不在应用配置、服务器打包器或 SSH Secrets 仓库名单中。`ui.fastrd.io` 仅跳转到 Pages；服务器不再运行 FastUI 服务。

### FastNews 原生部署

FastNews profile 使用 `{release}/bin/fastnews serve`，只接收 `bin/fastnews` 和 `web/dist`。`FASTNEWS_WEB_DIR` 指向当前版本内的 dist；语料和归档报告使用 `/home/dev/.local/share/fastnews/corpus`；账号与采集状态使用 `/home/dev/FastNews/.fastnews-data`，均不进入发布包。服务的环境注入仍使用通用 FastDeploy launcher，应用进程本身为 Go。旧业务 timer 和向 Git 提交数据的工作流已删除，由应用内定时/手动采集任务保存资料。

FastNews 的 `ci.yml` 完成 Go / React / 浏览器检查并上传原生包，推送 `v*` 标签后通过 HTTPS 接收端调用本仓库固定版本的发布器；普通 main 提交仍只验证。迁移前先对 SQLite 使用在线 backup，原生包激活失败时遵循同一发布事务恢复前态。归档数据与账号库独立于代码回滚。

### FastNews 新加坡采集账号

`fastnews-fetch` 是专用 SSH 强制命令账号：只能经 HTTPS 读取 `config/fastnews-fetch-allowlist.json` 中的公开订阅端点，禁止终端、命令执行与端口/agent 转发。程序和 allowlist 由跳板机 root 管理，账号无 sudo 权限；每次请求限时、限大小，重定向仍须命中 allowlist，拒绝私网目标。普通运维 SSH 账号不变。

```bash
python3 scripts/provision_fetch_relay.py --allowlist config/fastnews-fetch-allowlist.json
python3 scripts/provision_fetch_relay.py --allowlist config/fastnews-fetch-allowlist.json --apply
```

使用已核验主机公钥的本地 `fastrd-proxy` 和 `fastrd` SSH 别名。脚本首次生成独立 Ed25519 密钥，后续复用应用机现有密钥；私钥仅通过 stdin 传输，不写日志。应用机持久化到 `~/.config/fastnews-fetch/`（目录 0700、文件 0600），本地临时副本完成后删除。生产 profile 固定 `FASTNEWS_FETCH_RELAY_SSH_CONFIG` 路径，发布及回滚都保留该目录。

FastNews 的 GitHub `production` Environment 保存 `FASTNEWS_RELAY_SSH_HOST`、`FASTNEWS_RELAY_SSH_PORT`、`FASTNEWS_RELAY_SSH_USER`、`FASTNEWS_RELAY_SSH_KNOWN_HOSTS`、`FASTNEWS_RELAY_SSH_PRIVATE_KEY`。这些 Secrets 用于灾难恢复，不打入发布包、不下发给浏览器；正常 HTTPS 发布使用服务器已经配置的凭据。轮换应另行生成新密钥，先验证新授权，再更新 Secrets 并撤销旧公钥；本脚本日常执行不会隐式轮换。

FastNews 信源配置的 `transport` 可为 `direct`、`relay`、`auto`。只有单个选定信源走跳板机，不设置系统全局代理；`auto` 不对 401/403/429 进行换出口重试。信源目录纳入采集时由管理员选择直连或新加坡，选择持久化并用于后续定时采集。allowlist 覆盖当前已核验订阅端点及 arXiv 官方查询 API，默认线路不因此改变。添加采集端点时先更新 allowlist 并实测，再启用信源。仍受访问限制或需要第三方账号的来源保留待接入。

## Go 产品与渲染依赖

FastPPT、FastFigure 使用独立 PostgreSQL 数据库（`provision_postgres.py` 支持两者），CAS 客户端与 SESSION_KEY 通过私密运行配置注入。FastFigure 只打包 bin/dist。FastPPT 增加 Bun 渲染依赖、主题、已构建 render-worker；服务器需预装固定版本 Bun 1.4.5、Bubblewrap 及字体。默认导出使用用户浏览器捕获；仅可选无人值守捕获模式需要 Chromium。PPT profile 允许 8 GiB 解包容量，其他应用保留 2 GiB。

PPT 打包保留 pnpm 版本图：归档本身仍禁止符号链接，依赖关系保存在 runtime-links.json；解包完成后，仅为显式启用此功能的 profile 重建指向本发布目录内现有实体文件/目录的 node_modules 相对链接。路径逃逸、私密配置、缺失目标、链式链接与覆盖均拒绝。

先将更新的服务 profile 安装到部署主机，再发布产品标签。产品 CI 的 FastDeploy 固定提交必须包含新 Go profiles；旧 Bun Figure profile 不可用于新构建。

## 云端 Harness 与 AgentHost

`fastharness` 和 `agenthost` 使用 `ssh fastrd-agenthost` 对应主机上的 dev 用户服务。Runtime 监听 `127.0.0.1:4781`，AgentHost 监听 `127.0.0.1:8081`。两个仓库的 `AGENTHOST_DEPLOY_SSH_*` Secrets 分别配置部署密钥，预先验证服务器 host key。标签部署使用同一次 CI 构建的产物，手动回滚使用 FastResearch 部署记录中的当前 release ID。

Harness 发布包包括 Bun 运行文件及 CI 构建、通过隔离测试的 Docker 镜像；激活前导入该镜像，运行配置使用其不可变 image ID。云端总并发固定为 1，持久数据目录应挂载在独立限容文件系统上。预装 Bun 1.4.5、Docker，并为 dev 启用 user systemd；管理 token 和 profile 密钥使用私密配置，不进入产物和日志。

`fastrd-proxy` 的 Nginx 使用 `config/nginx/agenthost.conf` 为 `agenthost.fastrd.io` 终止 TLS。`config/systemd/fastdeploy-agenthost-tunnel.service` 在代理主机转发本机 18081 和 18090，并从 `/etc/fastdeploy/agenthost-upstream.env` 读取 `AGENTHOST_SSH_HOST`。独立 SSH 账号 `fastdeploy-edge` 的授权公钥仅允许这两个目的端口。确认目标主机与隧道的健康检查后，安装 Nginx 配置，执行 `nginx -t` 并 reload。AgentHost 的纯文本健康响应使用 `#http200`，Runtime 的 JSON 健康检查验证固定 Docker 镜像可用。首次镜像导入允许较长就绪窗口。

目标主机安装 `scripts/agenthost_status.py` 至 `/usr/local/lib/fastdeploy/`，启用 `config/systemd/fastdeploy-agenthost-status.service`。它从本机活跃发布文件和 `fastdeploy-history.jsonl` 读取两个云端项目的记录。HTTPS 网关只转发固定的状态和健康路径，返回版本、提交、运行编号、时间和结果。FastResearch 合并这些记录与本机记录。

生产前置条件：dev 用户及 user systemd linger、Docker 访问权限、Bun 1.4.5；`.local` 与 `.local/state/fastdeploy` 必须归 dev 所有。Runtime 共享目录放在有容量上限的独立文件系统中；当前首发配置总并发为 1。初始 profile 文件为 `/home/dev/fastharness-shared/profiles.json`，只用于创建缺失配置，后续在 AgentHost 管理台修改；不要用重启覆盖已有版本。模型凭据只在管理台填写，不写入仓库或产物。

AgentHost 首发管理员令牌保存于服务器 `/home/dev/agenthost-shared/admin-token`（dev 所有、0600），通过运维 SSH 读取后登录管理台。`labs.fastrd.io` 使用 `config/caddy/agenthost.Caddyfile`，与 `agenthost.fastrd.io` 共用 8081 的 AgentHost 服务。安装 `config/systemd/caddy-agenthost.conf` 到 `/etc/systemd/system/caddy.service.d/agenthost.conf`，由 `/etc/fastdeploy/agenthost-edge.env` 提供 `AGENTHOST_EDGE_IP`。两个环境文件均由 root 持有，权限为 0600。现有控制台和节点密钥通过 `AGENTHOST_RUNTIME_SECRETS` 保留，两个域名各自使用注册到 FastCAS 的回调。
