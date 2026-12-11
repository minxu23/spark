# Spark Cloud 部署和运维手册（给管理员）

这份手册写给 Spark Cloud 的管理员：部署、运维、管理后台都由你操作。背景和设计取舍见 `docs/云端第1步方案.md` 第 9 节。

- 命令都已经写进 `cloud/deploy/scripts/` 里的脚本。你按顺序跑脚本，不用手动粘贴长命令。
- 现在用 Google Cloud。跟 Google Cloud 有关的脚本都在 `scripts/gcp/`。主机上跑的脚本跟云厂商无关：只假设是 Debian 系 Linux 加 systemd。
- 标 **【管理员本人】** 的步骤只能你自己做：涉及钥匙、密码、邀请码、邮箱验证。不要交给别人，也不要贴进聊天。
- 项目负责人要做的事（开计费、买域名、给你授权）单独列在最后一节「项目负责人要做的事」。
- 仓库里没有任何钥匙、令牌、真实域名、项目 id、邮箱。下面一律用 `<…>` 占位。
- **Spark Cloud 暂不处理需要转写的节目**（2026-12-03 项目负责人定）。转写（以及以后的 TTS）要不要做成公共服务、怎么部署，项目负责人先跟你商量；在那之前 Spark Cloud 只处理有文字或有字幕的内容。具体是：
  - 没字幕（或字幕不完整）的 YouTube 条目：不下载音频，不调转写接口，记成「等转写」。以后的轮次不再选它，不占每次的名额；`job list` 的「等转写」一栏照常计数。以后打开转写，可以接着做。
  - 只有音频的 RSS 播客：Spark 不认音频附件，只用节目简介或每期网页上的文字；什么文字都取不到的那期记成失败。`subscription add` 加这类订阅时会提醒一句，照样加上。
  - 配了转写（`--asr-api-base`、`--asr-model`、对应的环境变量，或者转写钥匙）也不用：worker 和 `admin init` 打印一句「Spark Cloud 暂不支持转写，转写配置被忽略」，照常启动；`init` 不把它们写进 `cloud.json`。

## 0. 这个目录里有什么

| 文件 | 在哪里用 | 做什么 |
|---|---|---|
| `spark-cloud.env.example` | 开发机 | 配置文件的样子。抄一份到仓库外面再填 |
| `scripts/gcp/cloud-setup.sh` | 开发机 | 建 Google Cloud 资源：API、服务账号、固定 IP、防火墙、数据盘、主机、空密钥、快照计划、存活检查 |
| `scripts/gcp/first-deploy.sh` | 开发机 | 首次部署向导：按第 3 节的顺序，一步一步带你做完。可用 `--from <步 id 或步号>` 接着做，`--ref <提交或标签>` 改要上线的版本（默认：当前检出提交所在的最新 `cloud-v*` 标签） |
| `scripts/gcp/release.sh` | 开发机 | 打包、经 IAP 上传、在主机上装好、切换到一个发布 |
| `scripts/gcp/rollback.sh` | 开发机 | 切回上一个（或指定的）发布 |
| `scripts/gcp/console-tunnel.sh` | 开发机 | 经 IAP 打开管理后台的隧道（本机 127.0.0.1:8781） |
| `scripts/gcp/change-domain.sh` | 开发机 | 换域名：查 DNS、在主机上改站点设置、等新域名的 HTTPS、改本机配置、换存活检查（第 4.8 节） |
| `scripts/gcp/status.sh` | 开发机 | 看主机、密钥、服务、健康检查（只读） |
| `scripts/gcp/gcp.sh` | 开发机 | gcp/ 下脚本共用的部分，不单独跑 |
| `scripts/ssh-tunnel.sh` | 开发机 | 用普通 `ssh -L` 打开管理后台的隧道（跟厂商无关） |
| `scripts/common.sh` | 开发机 | 开发机脚本共用的部分（预览、配置文件），不单独跑 |
| `scripts/host-install.sh` | 主机 | 首次安装：系统包、Python 3.15、用户、数据盘、目录、站点设置 `/etc/spark/site.env`、Caddy 的附加配置 |
| `scripts/host-release.sh` | 主机，装成 `/opt/spark/bin/spark-release` | 装发布、切换发布、重启服务、改域名（`set-domain`） |
| `make-release.sh` | 开发机（release.sh 调它） | 用 `git archive` 打发布包 |
| `fetch-secrets` | 主机 `/opt/spark/bin/` | 取两把钥匙（钥匙文件或 Secret Manager；密钥名 `<部署名>-…`，部署名读 `site.env`），写 `/run/spark/secrets.env`；带 `--mailer` 时只取 SMTP 密码，写 `/run/spark/mailer.env` |
| `backup-db` | 主机 `/opt/spark/bin/` | 用 SQLite 在线备份导出数据库 |
| `spark-admin` | 主机 `/opt/spark/bin/` | 管理命令的包装：在 `/` 下以 spark 用户跑 `spark-cloud admin --data-root /mnt/spark`。`spark-release switch` 装它（root 所有，0755） |
| `spark-api.service` | 主机 `/etc/systemd/system/` | 接口进程，只听 `127.0.0.1:8780`，不往外连 |
| `spark-worker.service` | 主机 `/etc/systemd/system/` | 处理进程。连不了元数据服务器和内网 |
| `spark-workbench.service` | 主机 `/etc/systemd/system/` | 私有工作台进程（v0.5）。要 `/etc/spark/report.key`（`root:spark-wb` 0640），不在就不起。日志告警目前只认 worker 和 mailer，不覆盖它 |
| `spark-console.service` | 主机 `/etc/systemd/system/` | 管理后台，只听 `127.0.0.1:8781`，不往外连，经隧道访问（第 2 步） |
| `spark-secrets.service` | 主机 `/etc/systemd/system/` | 给处理进程取钥匙（每次起 worker 前跑一遍） |
| `spark-mailer.service` | 主机 `/etc/systemd/system/` | 发信进程：发忘记密码的验证码邮件。地址限制跟 worker 一样，连不了元数据服务器和内网 |
| `spark-mailer-secrets.service` | 主机 `/etc/systemd/system/` | 给发信进程取 SMTP 密码（每次起 mailer 前跑一遍） |
| `mailer.conf.example` | 主机 `/etc/spark/mailer.conf`（管理员本人照它建） | SMTP 往哪儿登录（host、端口、加密方式、用户名）的示例，默认 SendGrid。root 所有，spark 用户不能写 |
| `ops-agent.yaml` | 主机 `/etc/google-cloud-ops-agent/config.yaml` | Ops Agent 的配置：把 Spark 服务的日志送进 Cloud Logging（告警要用）。【管理员本人】放，见第 3.11 节 |
| `spark-db-backup.service`、`.timer` | 主机 `/etc/systemd/system/` | 每天 02:15（伦敦）导出数据库 |
| `Caddyfile` | 主机 `/etc/caddy/Caddyfile` | 站点块是片段 `spark_site`，主域名加旧域名的站点地址由 `spark-release` 从 `site.env` 生成到 `/etc/caddy/spark-sites.caddy`（第 4.8 节）。只把 `/api/v1/*` 转给接口进程；另外只发找回密码网页（`GET`、`HEAD` 的 `/account/reset`，文件在发布里的 `cloud/web/reset/`），其余 404。没有通向管理后台的规则 |

主机上的目录：

```
/opt/python3.15/                 自己编译的 Python 3.15
/opt/spark/
├── releases/<提交号前12位>/     每个发布一个目录（root 所有，spark 只读），带自己的 venv/
├── app -> releases/<…>          当前发布（软链接）
├── app.prev -> releases/<…>     上一个发布（回滚用）
└── bin/spark-release、spark-admin、fetch-secrets、backup-db
/etc/spark/site.env              站点设置：主域名、旧域名（别名）、部署名（root 0644，不保密；只在这里改，用 spark-release set-domain；systemd 以 root 读，/etc/spark 保持 root 0700）
/etc/caddy/spark-sites.caddy     Caddy 的站点块（主域名加旧域名），spark-release 从 site.env 生成，不要手改
/etc/spark/keys.env              钥匙文件（不用 Secret Manager 时；root 0600）
/etc/spark/mailer.env            发信的 SMTP 密码文件（不用 Secret Manager 时；root 0600）
/etc/spark/mailer.conf           发信服务器：host、端口、加密方式、用户名（root 所有，0644 或 0640；示例 mailer.conf.example；管理员本人建）
/mnt/spark/                      数据盘，spark 所有，0700
/run/spark/secrets.env           给 worker 的钥匙（内存盘，root 0600，worker 起来以后就删）
/run/spark/mailer.env            给 mailer 的 SMTP 密码（内存盘，root 0600，mailer 起来以后就删）
```

## 1. 开始前要准备的

### 1.1 Google Cloud 权限

项目负责人在项目里给你的 Google 账号这些角色（见最后一节）：

- Compute Admin（`roles/compute.admin`）：主机、硬盘、IP、防火墙、快照。
- Service Account Admin（`roles/iam.serviceAccountAdmin`）和 Service Account User（`roles/iam.serviceAccountUser`）：建 `spark-vm`，把它绑到主机上。
- Project IAM Admin（`roles/resourcemanager.projectIamAdmin`）：给 `spark-vm` 写日志、写监控指标的权限。
- Secret Manager Admin（`roles/secretmanager.admin`）：建密钥、放钥匙。
- Monitoring Editor（`roles/monitoring.editor`）：存活检查和告警。
- Logs Configuration Writer（`roles/logging.configWriter`）：建立心跳日志指标。
- Logs Viewer（`roles/logging.viewer`）：在 Logs Explorer 核对日志。
- Service Usage Admin（`roles/serviceusage.serviceUsageAdmin`）：开 API。
- IAP-secured Tunnel User（`roles/iap.tunnelResourceAccessor`）：经 IAP 连主机。
- Compute OS Admin Login（`roles/compute.osAdminLogin`）：登上主机并用 sudo。

### 1.2 本机装 gcloud

1. 装 Google Cloud CLI（照 Google 的安装说明）。
2. 登录：`gcloud auth login`。
3. 不用 `gcloud config set project`：每个脚本都显式带 `--project`，不改你本机 gcloud 的默认项目。

脚本在 macOS 自带的 bash 3.2 上也能跑。

### 1.3 配置文件

1. 把 `cloud/deploy/spark-cloud.env.example` 抄到仓库外面：

   ```bash
   mkdir -p ~/.config/spark-cloud
   cp cloud/deploy/spark-cloud.env.example ~/.config/spark-cloud/spark-cloud.env
   ```

2. 换掉三个占位符：项目 id、域名、告警邮箱。区域、可用区一般不改（伦敦）。
   - `SPARK_NAME`（可选，默认 `spark`）：**部署名**。一个 Google Cloud 项目里放多套部署时，每套一个名字，云上的资源名都是 `<部署名>-<后缀>`（见第 4.9 节）。3 到 27 个字符：小写字母开头，只有小写字母、数字、连字符，不以连字符结尾。上限 27 是这样算的：服务账号 id 最长 30 个字符，名字是 `<部署名>-vm`，所以部署名最长 27；最短 3，因为服务账号 id 至少 6 个字符。不写就是 `spark`，名字跟以前逐字一样。建好云资源以后不要改它。
3. 主机规格（可选）：
   - `SPARK_MACHINE_TYPE`：机型。不写就用方案里的 `e2-standard-2`（2 核、8 GB）。
   - `SPARK_ACCELERATOR`、`SPARK_ACCELERATOR_COUNT`：显卡型号和块数。留空就是不要显卡（默认）。带显卡的主机维护时要停机，要选有这种显卡的可用区，项目要有显卡配额。
   - 这几项只在建主机时用。主机建好以后再改，脚本不会去改主机。
4. `SPARK_SSH_TARGET`（可选）：`ssh-tunnel.sh` 用的 `用户名@主机`。
5. 脚本默认读 `~/.config/spark-cloud/spark-cloud.env`。放别处就加 `--config <路径>`，或设环境变量 `SPARK_DEPLOY_CONFIG=<路径>`。

警告：真实的配置文件不要放进仓库，也不要提交。脚本发现配置文件在任何 git 仓库里面就停下。文件里没有钥匙，但有项目 id、域名和邮箱。

脚本不 `source` 这个文件，只按行解析：只认样例里的那几个键，每个值都核对格式；还是占位符就停下。

### 1.4 域名

项目负责人买好域名、定好子域名，告诉你。DNS 的 A 记录在第 3.2 步加。

### 1.5 钥匙

- OpenRouter 的钥匙：只给服务器用的那一把，在 OpenRouter 后台给它设硬额度（credit limit）。理由见第 4.3 节「预算」。
- 转写 API 的钥匙。眼下 Spark Cloud 不转写，这把钥匙不会被用到；但 `fetch-secrets` 仍要求它有值，先放一个占位值（只能用下面这些字符）。

钥匙从项目负责人那里当面拿，或者由他本人在第 3.3 步自己放。钥匙只能有字母、数字和 `. _ ~ + / = -`。

### 1.6 Python 源码包的 SHA-256

主机上要从源码编译 Python 3.15.2（跟开发机同一个版本）。打开 python.org 上这个版本的发布页，在 Files 表里找到 `Python-3.15.2.tgz` 的 SHA-256，第 3.5 步用。

## 2. 脚本的共同规矩

- **默认只预览**：打印将要执行的命令，一条都不执行，也不查询云上的东西。核对无误后加 `--apply` 再跑。
- **能重复跑**：`--apply` 时每一步先查，已有的资源跳过，不重建、不改。中途失败了，修好原因再跑一遍就行。
- **不删东西**：脚本里没有删除云资源的命令。要删的东西（比如恢复演练的临时主机）在本手册里写明，由你手动删。
- **不碰钥匙的值**：脚本只打印放钥匙的命令，由你本人在自己的终端里跑。
- **查询失败就停**：比如没登录、没权限。不会把「查不到」当成「没有」去重建。
- **退出码**：0 是做完了；1 是出错停下；3 是做完了但有警告（比如已有同名资源但设置不同，脚本不改它），要你人工核对。

## 3. 首次部署（按顺序）

也可以在仓库根目录运行首次部署向导：

```bash
cloud/deploy/scripts/gcp/first-deploy.sh
# 中断后接着做，例如从主机首次安装（hostinstall）开始。步 id 和步号见 --help；
# 向导每步有固定的英文 id，--from 认 id，也认步号：
cloud/deploy/scripts/gcp/first-deploy.sh --from hostinstall
# 用另一份配置部署：
cloud/deploy/scripts/gcp/first-deploy.sh --config /仓库外的目录/spark-cloud.env
```

向导有 16 步。每次更改云资源或主机前会要求确认。SendGrid 可跳过。首次运行默认部署当前检出提交所在的最新 `cloud-v*` 标签（`git describe --tags --match 'cloud-v*' --abbrev=0 HEAD`），取不到就要求你用 `--ref` 指定。第 1 步显示将用的版本，要你确认，并把它解析为固定提交，续跑仍部署同一提交。要换版本，使用 `--ref <标签或提交>` 并从第 1 步开始。

向导把非敏感的进度写在配置文件旁的 `<配置文件>.wizard.state`，权限为 0600。进度按步 id 记（`DONE_IDS=`），文件里有 `WIZARD_FORMAT=2`；旧版本向导留下的状态文件（记步号、没有这一行）不会自动换算，向导会要你用 `--from` 指定从哪一步接着做。钥匙只通过隐藏输入送入 Secret Manager，不写入进度文件。每份配置的进度独立。云资源建好以后（第 5 步 `cloud` 的 `--apply` 成功），状态文件记下 `TARGET=<项目>/<可用区>/<部署名>`，不能再用同一份配置换项目、可用区或部署名，请为另一个部署另建配置；域名不在里面，可以换（第 4.8 节）。`TARGET` 在云资源建好以前不写，所以前面的步骤里改配置不受限制。`--from` 跳过之前的步骤，不代表向导验证过它们。不要并行运行同一份配置的向导。

向导的常量（资源名后缀、密钥名后缀、Python 版本、路径）、README 的小节、发信样例，都从**要上线的提交**里读（`git show <提交>:<路径>`），不读工作区：主机上跑的版本和向导读到的是同一份。默认版本（最新的 `cloud-v*` 标签）比向导旧、缺向导要的文件时（`spark-admin`、`cloud/admin/mail.py`、`cloud/admin/site.py`、`change-domain.sh` 等），第 1 步停下，要你用 `--ref` 指定更新的版本。没给 `--ref`、状态文件里也没有版本时，不能用 `--from` 跳过第 1 步。向导的临时文件在退出、出错、Ctrl-C 时都会删。

向导会在 DNS、告警和发信认证处停下等你操作。主机编译 Python 需要 20–40 分钟。安装后仍须执行第 6 节核对清单，并做恢复演练。手工部署照下面的步骤。

下面的命令都在仓库根目录跑。每一步先不加 `--apply` 看一遍。

### 3.1 建云资源

```bash
cloud/deploy/scripts/gcp/cloud-setup.sh            # 预览
cloud/deploy/scripts/gcp/cloud-setup.sh --apply
```

它建这些（下面写的是默认部署名 `spark` 时的名字；配置里的 `SPARK_NAME` 不是 `spark` 时，名字开头的 `spark` 换成部署名，见第 4.9 节。数据盘挂到主机时的设备名固定是 `spark-data`，不跟部署名走）：

- 开 API：Compute、Secret Manager、Monitoring、Logging、IAP、OS Login。
- 服务账号 `spark-vm`：只能写日志、写监控指标，另外只能读两条密钥。
- 固定外网 IP `spark-ip`。
- 防火墙，只作用于带 `spark-server` 标签的主机：
  - `spark-allow-https`：tcp:443，来源任意。
  - `spark-allow-iap-ssh`：tcp:22，来源只有 Google IAP 的网段 35.235.240.0/20。
  - `spark-deny-other-ingress`：其余入站一律拒，优先级 2000。默认网络里的 `default-allow-*` 规则优先级是 65534，被它压住，所以不用删。想删就在控制台里删。
  - 结果：对公网只开 443。80 不开。
- 数据盘 `spark-data`：50 GB，pd-balanced。
- 主机 `spark-server`：机型和显卡照配置文件（默认 e2-standard-2、没有显卡），Debian 13，伦敦，OS Login，Shielded VM，开了删除保护。数据盘挂上时设了 `auto-delete=no`：就算删了主机，数据盘也留着。
- Secret Manager 两条空密钥：`spark-openrouter-key`、`spark-asr-key`，只有 `spark-vm` 能读。
- 快照计划，存储位置 `eu`（多地区，伦敦整个地区出事也取得回来）：数据盘每天 03:00 UTC，留 14 天；系统盘每周日 04:00 UTC，留 28 天。

最后它打印固定 IP 和接下来要做的事。

刚建的服务账号有时要等一会儿才能授权。授权那一步报「不存在」，等一分钟再跑一遍。

### 3.2 加 DNS 记录

在域名的 DNS 里加一条 A 记录：`<你的域名>` 指到第 3.1 步打印的固定 IP。DNS 由谁管就由谁加（你有权限就自己加，没有就请项目负责人加）。

### 3.3 【管理员本人】放钥匙

钥匙有两种来源，选一种。`fetch-secrets` 先看主机上有没有钥匙文件 `/etc/spark/keys.env`：有就只用它；没有才去 Secret Manager 读。

警告：下面的命令要在 bash 里跑。macOS 默认的 zsh 里 `read -p` 是别的意思：命令会直接失败，你接着把钥匙粘到命令行上，钥匙就进了 zsh 的命令历史。所以命令都写成 `bash -c '…'` 的一整行，在 zsh 里粘贴也没问题。不要把钥匙直接粘到命令行上。

**做法一：Secret Manager（Google Cloud）。** 第 3.1 步最后打印了命令（项目 id 已填好）。在你自己的终端里整行粘贴，在提示后输入钥匙。钥匙不回显，不进命令历史，也不出现在命令行参数里；空值会被拒绝：

```bash
bash -c 'read -rs -p "spark-openrouter-key 的值：" K; echo; [ -n "$K" ] || { echo 空值，没放 >&2; exit 1; }; printf %s "$K" | gcloud --project=<项目id> secrets versions add spark-openrouter-key --data-file=-'
```

`spark-asr-key` 同样做一遍（第 3.1 步打印了两条）。放完跑 `cloud/deploy/scripts/gcp/status.sh --apply`，看两条都是「有值」（它只看有没有版本，不读值）。

**做法二：钥匙文件（跟厂商无关）。** 第 3.5 步做完以后，在主机上把两把钥匙写进 `/etc/spark/keys.env`（root 0600）。`/etc/spark` 由 host-install.sh 建好（root 0700）。主机上的登录 shell 是 bash；不是的话先输入 `bash` 进到 bash 里：

```bash
read -rs -p 'OpenRouter 钥匙：' K1; echo
read -rs -p '转写 API 钥匙：' K2; echo
[ -n "$K1" ] && [ -n "$K2" ] && printf 'SPARK_CLOUD_OPENROUTER_API_KEY=%s\nSPARK_CLOUD_ASR_API_KEY=%s\n' "$K1" "$K2" \
  | sudo sh -c 'umask 077 && cat > /etc/spark/keys.env.new && chown root:root /etc/spark/keys.env.new && mv /etc/spark/keys.env.new /etc/spark/keys.env'
unset K1 K2
sudo stat -c '%U:%G %a' /etc/spark/keys.env     # 要是 root:root 600
```

`printf` 是 shell 内建命令，钥匙不出现在进程列表里。文件不是普通文件、不归 root、权限不是 0600（或 0400）、有不认识的行，`fetch-secrets` 都会拒绝，worker 不起。

两种做法都要注意：

- 不要把钥匙贴进聊天、文件（除了上面的钥匙文件）、仓库。
- 两把都要有值，worker 才起得来。Spark Cloud 暂不转写，转写钥匙放一个占位值就行；worker 起来时会打印「Spark Cloud 暂不支持转写，转写配置被忽略」，这是正常的。

### 3.4 上传第一个发布

```bash
cloud/deploy/scripts/gcp/release.sh HEAD            # 预览；也可以写分支名、标签或提交号
cloud/deploy/scripts/gcp/release.sh --apply HEAD
```

- 只打包已提交的内容。包放在 `~/.cache/spark-cloud/releases/`（仓库外面）。
- 第一次 `gcloud compute ssh` 会在你本机生成 SSH 密钥，并登记到你的 OS Login 账号。
- 主机还没做首次安装，所以它传完文件就停下，打印第 3.5 步的命令。

### 3.5 主机的首次安装

登上主机：

```bash
gcloud --project=<项目id> compute ssh spark-server --zone=europe-west2-a --tunnel-through-iap
```

在主机上先预览，再加 `--apply`（第 3.4 步打印的就是这条，参数已经填好）：

```bash
sudo bash ~/spark-deploy/host-install.sh --domain <你的域名> --deploy-name <部署名> \
  --data-device /dev/disk/by-id/google-spark-data --upstream-dns 169.254.169.254 --python-sha256 <SHA-256>
# 核对无误后在末尾加 --apply 再跑
```

`--deploy-name` 是配置里的 `SPARK_NAME`（默认 `spark`），写进站点设置 `/etc/spark/site.env`。fetch-secrets 按它拼密钥名，所以要跟配置里的 `SPARK_NAME` 一样。

两个跟云厂商有关的参数：

- `--data-device`：数据盘的设备路径。GCE 上是 `/dev/disk/by-id/google-spark-data`（挂盘时的设备名 `spark-data`）。
- `--upstream-dns`：systemd-resolved 的上游 DNS。GCE 上是元数据服务器 169.254.169.254。别家云不给这个参数，就用 DHCP 拿到的 DNS。

它做这些（已经是这样的就跳过）：

1. 系统更新；装 ffmpeg、caddy、sqlite3、systemd-resolved 和编译要的包。
2. 时区设成 Europe/London。
3. systemd-resolved：worker 只问 127.0.0.53（见第 5 节）。给了 `--upstream-dns` 就写成它的上游。
4. 从 python.org 下载 Python 源码，核对 SHA-256，编译装到 `/opt/python3.15`。编译要 20 到 40 分钟。
5. 建系统用户 `spark`（不能登录）。
6. 数据盘：警告：盘完全空白才格式化成 ext4；已经是 ext4 就跳过；有别的东西就停下；`/mnt/spark` 已经挂着盘就不碰。按 UUID 写进 `/etc/fstab`（改之前存一份 `/etc/fstab.spark-orig`），挂到 `/mnt/spark`，归 spark，0700。
   数据根目录必须在本地盘上（像这里的挂载盘），不能放在 NFS、Filestore 这类网络盘上：私有区的写锁靠 `flock`，网络盘上不可靠。
7. 建 `/opt/spark` 的目录和 `/etc/spark`（root 0700），装 `/opt/spark/bin/spark-release`。
8. 站点设置：写 `/etc/spark/site.env`（root 0644，不保密）：`SPARK_CLOUD_DOMAIN=<域名>`、`SPARK_CLOUD_DOMAIN_ALIASES=`（旧域名，空格分隔，一开始为空）、`SPARK_DEPLOY_NAME=<部署名>`。已经有 `site.env` 就不改它（换域名用 `spark-release set-domain`，第 4.8 节）。Caddy：建日志目录；单元附加配置有 `EnvironmentFile=-/etc/spark/site.env`（行首的 `-`：文件不在也不报错，跟 api、mailer 一致）、`Environment=SPARK_DOMAIN=<域名>`（兼容 v0.1.1 的 Caddyfile，回滚用）和 `ExecReload=`。接口进程（`spark-api`）和发信进程（`spark-mailer`）也用 `EnvironmentFile` 读它：systemd 以 root 读，`/etc/spark` 保持 root 0700，不用放宽权限。

主机上的脚本不调 gcloud，不连元数据服务器（上游 DNS 除外，那是 systemd-resolved 在连）。

### 3.6 装发布、第一次切换

回到开发机，再跑一次：

```bash
cloud/deploy/scripts/gcp/release.sh --apply HEAD
```

这次它在主机上装发布（解包、建虚拟环境、装依赖），再切换：放好 `fetch-secrets`、`backup-db`、`spark-admin`、六个 systemd 单元和 Caddyfile。数据根目录还没建，所以服务先不起。它打印第 3.7 步的命令。

不用 gcp/release.sh 时（比如换了云）：把 `make-release.sh` 打的包传到主机，在主机上跑 `sudo spark-release install <提交号前12位> --sha256 <包的SHA-256> --from <目录> --apply`，再跑 `sudo spark-release switch <提交号前12位> --apply`。

### 3.7 建数据根目录

在主机上，照第 3.6 步打印的命令跑（先预览，再加 `--apply`）。模型名写进 `/mnt/spark/cloud.json`，钥匙不写。`spark-admin` 是 `spark-release switch`（第 3.6 步）装在 `/opt/spark/bin/spark-admin` 的包装（root 所有，0755，内容见 `cloud/deploy/spark-admin`），它自己用 `sudo -u spark` 跑 `spark-cloud admin`，不用再 sudo。`/opt/spark/bin` 不在登录用户的 PATH 里，所以命令写全路径：

```bash
/opt/spark/bin/spark-admin init --domain <你的域名> --model '<模型名>' --max-items 5
```

Spark Cloud 暂不转写，不用给 `--asr-api-base`、`--asr-model`；给了也不出错，只提示一句「转写配置被忽略」，不写进 `cloud.json`。检查间隔默认 3600 秒，要改加 `--check-interval`。

以后在主机上跑管理命令都用 `/opt/spark/bin/spark-admin`（下面各节同）。它等于下面这一行（旧写法，没有 `spark-admin` 的老主机上可以先定义成函数用）：

```bash
spark_admin() { (cd / && sudo -u spark /opt/spark/app/venv/bin/python /opt/spark/app/bin/spark-cloud admin --data-root /mnt/spark "$@"); }
```

### 3.8 起服务

回到开发机，再跑一次 `gcp/release.sh --apply HEAD`。这次它起服务，并在主机上核对：本机 `http://127.0.0.1:8780/api/v1/health` 回 200，worker 和管理后台在跑，钥匙文件 `/run/spark/secrets.env` 已删。最后从你的电脑访问 `https://<你的域名>/api/v1/health`。

证书第一次申请要一两分钟。访问失败就等一会儿，再跑 `gcp/status.sh --apply`。

### 3.9 【管理员本人】注册测试账号

在主机上发邀请码。邀请码只显示这一次，不要贴进聊天：

```bash
/opt/spark/bin/spark-admin invite create '<测试账号邮箱>'
```

在你自己的电脑上注册。邮箱、邀请码、密码用 `read` 读，不回显，不进命令历史，不出现在命令行参数里。警告：macOS 默认是 zsh，先输入 `bash` 回车进到 bash 里再粘贴（理由见第 3.3 步），做完输入 `exit`：

```bash
read -r  -p '邮箱：' SPARK_EMAIL
read -rs -p '邀请码：' SPARK_CODE; echo
read -rs -p '密码：' SPARK_PW; echo
export SPARK_EMAIL SPARK_CODE SPARK_PW
python3 -c 'import json, os; print(json.dumps({"invite_code": os.environ["SPARK_CODE"], "email": os.environ["SPARK_EMAIL"], "password": os.environ["SPARK_PW"], "device_name": "curl"}))' \
  | curl -sS -H 'Content-Type: application/json' --data-binary @- "https://<你的域名>/api/v1/auth/register"
unset SPARK_EMAIL SPARK_CODE SPARK_PW
```

回的 JSON 里有令牌。它只显示在你的终端里，不要贴进聊天。登录用 `/api/v1/auth/login`，写法同上（去掉 `invite_code`）。

### 3.10 加公共订阅

在主机上：

```bash
/opt/spark/bin/spark-admin subscription add '<RSS 地址>' --kind podcast
/opt/spark/bin/spark-admin subscription list
/opt/spark/bin/spark-admin job list
sudo systemctl restart spark-worker      # worker 一起来就先检查一轮
sudo journalctl -u spark-worker -f
```

`subscription check` 只检查、列出新内容，不处理，也不要钥匙。处理只由 worker 做。

### 3.11 存活检查和告警

服务能从外面访问以后，加 `--monitoring` 再跑一次：

```bash
cloud/deploy/scripts/gcp/cloud-setup.sh --monitoring
cloud/deploy/scripts/gcp/cloud-setup.sh --monitoring --apply
```

它建存活检查 `spark-health`（每分钟探一次 `https://<你的域名>/api/v1/health`）、邮件通道 `spark-alert-email`、日志指标 `spark-worker-heartbeat`、三条告警策略：

- `spark-health-failing`：存活检查连续 3 分钟失败就发邮件。
- `spark-alert-lines`：日志里出现 `SPARK_ALERT kind=` 就发邮件，一小时最多一封（`alertStrategy.notificationRateLimit`）。告警邮件不经过我们的 SMTP，也不要钥匙：进程只打一行日志，Cloud Monitoring 发邮件。
  过滤条件只认**行首**，并且只认 `spark-worker`、`spark-mailer` 两个单元：`jsonPayload.MESSAGE =~ "^SPARK_ALERT kind=" AND jsonPayload._SYSTEMD_UNIT =~ "^spark-(worker|mailer)[.]service$"`。原因：以前是全文搜，任何人访问 `/SPARK_ALERT%20kind=budget_pause`，接口的访问日志就会打出这串字，能伪造告警。现在接口进程的日志对不上单元，worker 和 mailer 的普通日志行都以 `[时间]` 开头、对不上行首，`alerts.emit` 打的行没有任何前缀。（单元名里的点写成 `[.]`，免得过滤条件里再套反斜杠转义。）
- `spark-worker-heartbeat-missing`：worker 每小时打一行固定的心跳 `SPARK_HEARTBEAT worker`（行首没有前缀，同告警行），日志指标 `spark-worker-heartbeat` 数它；2 小时数不到就发邮件。用处：字段名写错、Ops Agent 停了、worker 没在跑，都会让上面那条日志告警悄悄失效，这条会把它们报出来。注意：缺失告警要先收到过一次心跳才会开始盯，所以装好以后要先看到第一行心跳（见下面的核对）。

**告警行**的格式固定：`SPARK_ALERT kind=<种类> <说明>`，不带钥匙、邮箱、验证码（代码在 `cloud/alerts.py`）。种类和处理办法：

| 种类 | 谁打 | 什么时候 | 怎么处理 |
|---|---|---|---|
| `budget_warn` | worker | 本月模型花费到提醒线（默认 80%），一个月一次 | 管理后台的费用页看是哪个订阅花得多 |
| `budget_pause` | worker | 到上限、暂停处理，一个月一次 | 调高上限（后台费用页），或等下个月自动恢复 |
| `disk_full` | worker | 数据盘用了超过 90%，一天最多一次 | 清理或扩数据盘 |
| `job_failures` | worker | 同一个订阅连着 3 次处理失败 | 后台任务页看错误；订阅源坏了就拿掉 |
| `mail_failed` | mailer | 验证码邮件连发 3 次都没发出去，一小时最多一行 | `journalctl -u spark-mailer` 看异常类名；核对第 3.14 节的发信配置和密码 |

**【管理员本人】装 Ops Agent**（日志要进 Cloud Logging，日志告警才有东西可匹配）。不放进 `host-install.sh` 的理由：主机脚本跟云厂商无关；官方安装脚本要从网上下载直接跑，没法核对 SHA-256，要你本人看过再跑。在主机上照 Google 官方文档「Install the Ops Agent」做：

```bash
curl -sSO https://dl.google.com/cloudagents/add-google-cloud-ops-agent-repo.sh
less add-google-cloud-ops-agent-repo.sh        # 先看一遍
# 首次安装先禁止代理按默认配置启动；已有代理时保留配置并人工合并。
sudo systemctl mask google-cloud-ops-agent.service google-cloud-ops-agent-fluent-bit.service google-cloud-ops-agent-opentelemetry-collector.service
sudo bash add-google-cloud-ops-agent-repo.sh --also-install
# 临时屏蔽可能使安装器的启动步骤报错。先核对软件包已装好，再继续。
sudo install -o root -g root -m 0644 /opt/spark/app/cloud/deploy/ops-agent.yaml /etc/google-cloud-ops-agent/config.yaml
sudo systemctl unmask google-cloud-ops-agent.service google-cloud-ops-agent-fluent-bit.service google-cloud-ops-agent-opentelemetry-collector.service
sudo systemctl restart google-cloud-ops-agent"*"
sudo systemctl status google-cloud-ops-agent"*" --no-pager
```

`ops-agent.yaml` 用 `exclude_logs` 排除不匹配 `jsonPayload._SYSTEMD_UNIT =~ "^spark-"` 的 journald 日志，并关闭默认 syslog 管线。sshd、sudo 这些不送出主机。配置方式已按 [Google 官方文档](https://docs.cloud.google.com/stackdriver/docs/solutions/agents/ops-agent/configuration) 核对；主机上的字段名仍待核对。主机的服务账号 `spark-vm` 已有写日志的权限（第 3.1 步）。

装好以后发一行测试告警，核对整条链路（日志进了 Cloud Logging、告警策略匹配上、邮件发到）：

```bash
sudo systemd-run --unit=spark-alert-test --wait /bin/echo 'SPARK_ALERT kind=disk_full 测试告警，不用处理'
```

几分钟内在控制台的 Logs Explorer 里搜 `SPARK_ALERT` 能看到这一行。注意：这条测试行的单元是 `spark-alert-test.service`，**对不上**告警策略的过滤条件（只认 worker、mailer），所以不会发邮件，这是预期的。要核对整条链路，看下面的字段名核对和心跳。

**启用告警前，先在 Logs Explorer 核对两个字段名（未验证）**：

1. 点开上面那条测试日志（或 worker 的任何一行日志），看 JSON：正文字段是不是 `jsonPayload.MESSAGE`，单元字段是不是 `jsonPayload._SYSTEMD_UNIT`。在 Logs Explorer 的查询框里试：`jsonPayload._SYSTEMD_UNIT = "spark-worker.service"` 要能搜到 worker 的日志。
2. worker 起来一小时内，搜 `jsonPayload.MESSAGE = "SPARK_HEARTBEAT worker"` 要看到心跳行（每小时一行）。
3. 字段名不对：同时改 `cloud/deploy/ops-agent.yaml` 和 `cloud/deploy/scripts/gcp/cloud-setup.sh` 里的 `ALERT_FILTER`、`HEARTBEAT_FILTER`，重新放配置、重启 Ops Agent；告警策略已经建过的，在控制台里把过滤条件改成同样的（脚本遇到同名的会跳过，不会改它）。
4. `systemctl status google-cloud-ops-agent"*"` 不应报配置错；使用支持 `systemd_journald` 和 `exclude_logs` 的 Ops Agent。不要删除过滤器来绕过错误。
5. 同一个项目里放多套部署时，日志告警和心跳指标的过滤条件都带本部署的主机名：`labels."compute.googleapis.com/resource_name"="<部署名>-server"`（`cloud-setup.sh` 的 `ALERT_FILTER`、`HEARTBEAT_FILTER`），别的部署的日志不算。这个字段名**未验证**：在 Logs Explorer 里点开 worker 的一行日志，看 `labels` 里有没有 `compute.googleapis.com/resource_name`、值是不是主机名；查询 `labels."compute.googleapis.com/resource_name"="<部署名>-server"` 要能搜到 worker 的日志。字段名不对就跟第 3 条一样改两处过滤条件。

核对完以后才算启用：字段名对了，心跳在 Logs Explorer 里每小时有一行，`spark-worker-heartbeat-missing` 才不会误报；之后停掉 Ops Agent 2 小时多，应收到缺失告警邮件，可以拿它测一次。

**【管理员本人】** 告警邮箱会收到 Google 的验证邮件，你本人点确认，告警才会发。

这几条监控命令的参数名要跟当时的 gcloud 版本核对（未验证）。**未验证的项**：日志过滤条件里的字段名 `jsonPayload.MESSAGE`、`jsonPayload._SYSTEMD_UNIT`（journald 的正文和单元名在 Cloud Logging 里叫什么，核对办法见上）；`gcloud logging metrics create --log-filter` 这几个参数；缺失告警的 `conditionAbsent`（`duration`、`aggregations` 的写法）；`notificationRateLimit` 的最小值、`autoClose` 的写法。命令报错就在控制台里照同样的设置建；脚本再跑时会认出同名的资源并跳过。

### 3.12 第一次恢复演练

照第 4.5 节做一遍。

### 3.13 【管理员本人】建第一个管理员、登录管理后台

管理员账号只能在主机上用命令建，管理后台里没有建管理员、改角色、重设密码的功能（第 2 步方案 4.3 节）。

1. 在主机上建账号（`spark-admin` 见第 3.7 步）。命令会问两次密码，不回显，不进命令历史。密码至少 10 个字符，只收英文键盘的字母、数字、符号（v0.4 起；`reset-password` 同样）：

   ```bash
   /opt/spark/bin/spark-admin account add '<你的邮箱>' --role admin
   /opt/spark/bin/spark-admin account list
   ```

   已经用邀请码注册过的账号，也可以改成管理员：`/opt/spark/bin/spark-admin account set-role '<你的邮箱>' admin`。改角色会作废这个账号的全部会话（手机、电脑上要重新登录）。
2. 在你的电脑上开隧道，用单独的浏览器配置打开管理后台，用这个账号登录。步骤见第 4.3 节。

### 3.14 发信（忘记密码的验证码）

用户在客户端点「忘记密码」，接口进程只往库里记一行请求；发信进程 `spark-mailer` 生成 8 位验证码、库里只存加盐的散列，经 SMTP 发出去。验证码 15 分钟内有效、只能用一次、错 5 次作废。管理员账号不能用这个功能，仍用主机上的 `/opt/spark/bin/spark-admin account reset-password`。

管理员账号不能用接口（`/api/v1`）登录或改密码，只能用管理后台和主机上的 `spark-admin` 命令。管理员用对的密码从接口登录，也回「邮箱或密码不对」，并计入限速。

**已知代价：第一封邮件的验证码可能已经作废。** 有两种情况会让用户收到多封邮件，输第一封的码时看到「验证码无效」：

- SMTP 已经投递但等回应超时：mailer 当作没发出去，过一会儿换新码重发。第一封其实到了，它的码已经作废。
- 用户连点两次「发送验证码」：第二次的新码生成后，第一封的码作废。

代码不改，只在文案里提示：邮件正文写「如果收到多封，以最新一封为准」，网页第二步写「请用最新一封邮件里的验证码。验证码不对的话，等几分钟看有没有新邮件」。

代码只有一个通用的 SMTP 发信器（`cloud/mailer/smtp.py`），换哪家发信服务都只改 `/etc/spark/mailer.conf` 和 SMTP 密码。**SMTP 往哪儿登录不能由 spark 用户决定**：`host`、端口、加密方式、用户名放在 root 管的 `/etc/spark/mailer.conf`；`cloud.json` spark 用户能改，所以只放 `enabled`、`from_addr`、`from_name`。GCE 挡 25 端口，所以只支持 587（STARTTLS）和 465（SSL），证书一律校验。

**默认：GCP Marketplace 里的 SendGrid。** 下面四件事只能 **【管理员本人】** 做：

1. **【管理员本人】** 在 Google Cloud 控制台的 Marketplace 里搜 SendGrid，用项目的计费账号开通（选套餐会产生费用，先跟项目负责人确认）。
2. **【管理员本人】** 在 SendGrid 后台做发件域名认证（Domain Authentication）：SendGrid 给出几条 DNS 记录（SPF、DKIM 用的 CNAME），加到发件域名的 DNS 里，等 SendGrid 显示认证通过。DNS 由谁管就由谁加。没做认证的邮件多半进垃圾箱。
3. **【管理员本人】** 在 SendGrid 后台建一把 API 钥匙，权限选「Restricted Access」，只开 Mail Send。不要用全权限的钥匙。钥匙只显示一次。
4. **【管理员本人】** 把这把钥匙存进 Secret Manager 的 `spark-smtp-password`（`cloud-setup.sh` 第 7b 步建好了这条空密钥，只给 `spark-vm` 读，并打印了这条命令）：

   ```bash
   bash -c 'read -rs -p "spark-smtp-password 的值：" K; echo; [ -n "$K" ] || { echo 空值，没放 >&2; exit 1; }; printf %s "$K" | gcloud --project=<项目id> secrets versions add spark-smtp-password --data-file=-'
   ```

   不用 Secret Manager 时，在主机上写 `/etc/spark/mailer.env`（root 0600，只认一行 `SPARK_CLOUD_SMTP_PASSWORD=<钥匙>`；写法照第 3.3 步做法二）。有这个文件就只用它，不读 Secret Manager。

然后配两处（发件地址换成第 2 步认证过的域名下的地址）。

**（a）【管理员本人】建 `/etc/spark/mailer.conf`**（root 所有，0644 或 0640；spark 用户不能写）。示例在 `cloud/deploy/mailer.conf.example`，默认就是 SendGrid：去掉注释行，剩下的就是 SendGrid 的默认值（首次部署向导就是这样生成的）。找回密码网页的地址默认是 `https://<主域名>`，不用写 `SPARK_CLOUD_PUBLIC_URL`。`host-install.sh`、`spark-release` 不建它、不写真实值，文件不存在只提示：

```bash
sudo install -o root -g root -m 0644 /opt/spark/app/cloud/deploy/mailer.conf.example /etc/spark/mailer.conf
sudoedit /etc/spark/mailer.conf
```

内容（SendGrid；一行一个 `KEY=value`，不加引号）：

```
SPARK_CLOUD_SMTP_HOST=smtp.sendgrid.net
SPARK_CLOUD_SMTP_PORT=587
SPARK_CLOUD_SMTP_SECURITY=starttls
SPARK_CLOUD_SMTP_USERNAME=apikey
```

`spark-mailer.service` 用 `EnvironmentFile=-/etc/spark/mailer.conf` 读它（systemd 以 root 读，只有 mailer 进程拿到这几个变量，接口进程和 worker 拿不到）。`spark-release` 每次起 mailer 前核对：文件在不在、是不是 root 所有、group/other 能不能写（只提示，不改）。

**（b）主机的 `/mnt/spark/cloud.json` 里加 `mail` 段**，只有 `enabled`、`from_addr`、`from_name` 三项。用管理命令写，不要手改：它先按 `cloud/config.py` 的校验核对，核对不过就不写；原子写，保留文件权限和 cloud.json 里的其他项；写一条审计（`mail.set`）：

```bash
/opt/spark/bin/spark-admin mail set --from-addr '<发件地址>' --from-name 'Spark Cloud' --enable
```

没给的项保持原值；`--disable` 关发信。`cloud.json` 的 `mail` 里已经有 `host` 这类项时，命令报错、不写（先删掉那几项，改到 `mailer.conf`）。写完核对（只读：读 `cloud.json` 的 `mail` 段加 `/etc/spark/mailer.conf`，打印生效的值，不连 SMTP，不看密码）：

```bash
d=$(sudo sed -n 's/^SPARK_CLOUD_DOMAIN=//p' /etc/spark/site.env | tail -n 1)
sudo cat /etc/spark/mailer.conf | /opt/spark/bin/spark-admin mail check --mailer-conf - --domain "$d"
```

`--domain` 是主域名，从 `/etc/spark/site.env` 读（mailer 实际用的就是它）。`spark-admin` 以 spark 身份跑，读不到 `site.env`。不给 `--domain` 时 `mail check` 用 `cloud.json` 的 `domain`，并在输出里写明「按 cloud.json 估计，跟 site.env 可能不同」。

`/etc/spark` 是 root 0700，spark 用户读不到 `mailer.conf`，所以由 root 读出来，经标准输入交给 `mail check`（`--mailer-conf -`）。不这样跑，读不到时它报错并提示这条命令。`mail set` 不能以 root 跑（它往数据根目录写文件，root 跑会被符号链接利用）：用 `spark-admin`，它以 spark 身份跑。`mail set` 的顺序：开事务、写审计、原子换名、提交；提交失败时用原内容把 `cloud.json` 还原，没有审计。

- **邮件里的找回密码网页地址**：默认是 `https://<主域名>/account/reset`（主域名取自 `/etc/spark/site.env` 的 `SPARK_CLOUD_DOMAIN`，换域名后自动跟着变）。验证码邮件里多一行「也可以直接在网页上重设：`<地址>/account/reset`」。要覆盖默认值（比如网页放在别的域名下）：在第（a）步的 `/etc/spark/mailer.conf` 里加一行 `SPARK_CLOUD_PUBLIC_URL=https://<域名>`（可选的覆盖项）。只认 https 加小写域名，不带端口、路径（结尾的 `/` 也不要）、查询串。写错了 mailer 拒绝启动。**它不放 `cloud.json`**：spark 用户能改 `cloud.json`，被攻破时可以把邮件里的网址改成钓鱼站；放在 root 管的 `mailer.conf`，spark 用户改不了。`cloud.json` 的 `mail` 里写 `public_url`，接口进程和 mailer 都拒绝启动，并提示改到 `/etc/spark/mailer.conf`。改完重启 mailer：`sudo systemctl restart spark-mailer`。

- `username` 就写 `apikey` 这几个字母，不是钥匙本身；密码是第 3 步的钥匙。这几个值按 SendGrid 官方文档 2026-12-05 核对过（服务器 `smtp.sendgrid.net`，587 走 TLS、465 走 SSL，用户名 `apikey`，密码是 API 钥匙，钥匙要有 Mail Send 权限）。
- 要用 465：`SPARK_CLOUD_SMTP_PORT=465`、`SPARK_CLOUD_SMTP_SECURITY=ssl`。端口和加密方式要配对，写错了 mailer 拒绝启动。
- **`cloud.json` 的 `mail` 里出现 `host`、`port`、`security`、`username`、`public_url` 任何一项，接口进程和 mailer 都拒绝启动**，并提示改到 `/etc/spark/mailer.conf`。接口进程只看 `mail.enabled`。
- SMTP 密码不写进 `cloud.json`：`mail` 里出现 `password` 这类项，启动时报错。
- 改完重启两个进程（接口进程只在启动时读 `mail.enabled`）：`sudo systemctl restart spark-api spark-mailer`。
- 没开（没有 `mail` 段，或 `enabled` 不是 `true`）时，忘记密码的接口一律回「现在不能自助找回密码，请联系管理员」，mailer 照常在跑，只是不发信；这时 `/etc/spark/mailer.conf` 可以没有。开了却没有 `SPARK_CLOUD_SMTP_HOST`，mailer 拒绝启动。

**可选：Brevo。** 只改 `/etc/spark/mailer.conf` 里这几项，别的同上：

- `SPARK_CLOUD_SMTP_HOST`：Brevo 后台「SMTP & API」页给的 SMTP 服务器。
- `SPARK_CLOUD_SMTP_PORT`、`SPARK_CLOUD_SMTP_SECURITY`：587 和 `starttls`。
- `SPARK_CLOUD_SMTP_USERNAME`：同一页给的 SMTP 登录名。
- 密码（放 `spark-smtp-password`）：同一页生成的 SMTP 钥匙。
- 发件域名认证在 Brevo 后台做（SPF、DKIM 的 DNS 记录）。

以上按 Brevo 后台显示的为准；具体的服务器名和登录名格式未验证。

**可选：Mailjet。** 只改 `/etc/spark/mailer.conf` 里这几项，别的同上：

- `SPARK_CLOUD_SMTP_HOST`：Mailjet 后台 SMTP 设置页给的服务器。
- `SPARK_CLOUD_SMTP_PORT`、`SPARK_CLOUD_SMTP_SECURITY`：587 和 `starttls`。
- `SPARK_CLOUD_SMTP_USERNAME`：Mailjet 的 API Key。
- 密码（放 `spark-smtp-password`）：Mailjet 的 Secret Key。
- 发件域名认证在 Mailjet 后台做（SPF、DKIM 的 DNS 记录）。

以上按 Mailjet 后台显示的为准；用户名、密码对应哪两个值未验证。

几条共同的规矩：

- SMTP 密码只能有字母、数字和 `. _ ~ + / = -`（跟别的钥匙一样，`fetch-secrets` 拒别的字符）。
- `SPARK_CLOUD_SMTP_USERNAME` 留空表示不登录（按 IP 授权的服务）。这时 SMTP 密码可以没有：不用 Secret Manager，写一个只有注释的 `/etc/spark/mailer.env`。用户名不为空、密码却没取到，mailer 拒绝启动。
- worker 拿不到 SMTP 密码，mailer 拿不到 OpenRouter 钥匙：两个单元各有自己的取密钥单元和环境文件（`/run/spark/secrets.env`、`/run/spark/mailer.env`）。
- 发失败会换新码重试，一共 3 次，之后标失败并打告警行 `mail_failed`（第 3.11 节）。重发有上限：mailer 领到已发满 3 次的请求（比如发到一半进程被杀、租约过期后又被领）时，直接标失败、打 `mail_failed`，不再发。

**已知代价（知道受害人邮箱的人能干扰）**：每个邮箱每天最多 5 次找回申请、每个码最多错 5 次。所以知道某人邮箱的人，可以在当天用掉这个邮箱的 5 次申请名额（受害人当天就申请不了新码），或者连错 5 次，把受害人手上那个码作废。账号不会因此被盗（验证码仍然只发到邮箱里），管理员仍可在主机上用 `/opt/spark/bin/spark-admin account reset-password` 重设。这是限速要换的安全：不限速，8 位码就能被猜。

**找回密码网页**：`https://<你的域名>/account/reset`，两步：填邮箱点「发验证码」；收到邮件后填验证码和新密码两遍，点「重设密码」。网页是三个静态文件（`cloud/web/reset/` 的 `index.html`、`reset.js`、`reset.css`），由 Caddy 直接发，不经接口进程；网页用同源的 `POST /api/v1/auth/password/forgot` 和 `/reset` 两条接口。

- Caddy 这一段只认 `GET`、`HEAD` 的 `/account/reset`、`/account/reset/` 和这三个文件，别的路径照旧 404。响应头：`Content-Security-Policy`（`default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'`，没有 `'unsafe-inline'`、没有外部域名）、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`Cache-Control: public, max-age=300`。
- 没开发信（`mail.enabled` 不是 `true`）时，网页仍能打开，点按钮会显示「现在不能自助找回密码，请联系管理员」。
- 邮箱、验证码只放在请求体里，不进网址，不存浏览器本地。
- 发布目录的实际路径：`/opt/spark/app`（指向 `releases/<提交号前12位>`），所以 Caddy 的根目录写 `/opt/spark/app/cloud/web/reset`，切换发布不用改 Caddyfile。`/opt/spark` 和 `releases` 是 root 0755，发布目录装完是 `root:root`、`go-w`，文件 0644，caddy 用户本来读得到。`spark-release switch` 在装好 Caddyfile 以后用 caddy 用户核对这三个文件，读不到只打印「警告」，不改权限。
- **网页读不到时**（`/account/reset` 回 404 或 403，别的功能不受影响）：先 `sudo -u caddy test -r /opt/spark/app/cloud/web/reset/index.html && echo ok` 看是哪一层挡住；再 `namei -l /opt/spark/app/cloud/web/reset/index.html` 看路径上哪一层没有 o+x 或 o+r。只改挡住的那一层：目录要 `o+rx`，文件要 `o+r`。**不要**放宽 `/opt/spark` 的整体权限（比如 `chmod -R o+rX /opt/spark`，或把 caddy 加进 spark 组）；发布目录里别的东西（`venv/`、迁移文件）caddy 也不需要读。回滚到没有 `cloud/web/reset` 的旧发布时，`/account/reset` 回 404，这是正常的。
- 已知代价：网页和接口同源，网页文件是发布里的，换发布才会变。缓存 5 分钟，换发布后各处最多 5 分钟才换成新的。

核对：用一个普通用户的邮箱在客户端点「忘记密码」（客户端界面还没做时用 `curl` 调 `POST /api/v1/auth/password/forgot`，见 `docs/cloud-api.md`），看 `sudo journalctl -u spark-mailer -n 20` 有「验证码邮件已发出」，邮箱收到验证码。日志里不会有邮箱和验证码。

## 4. 日常

### 4.1 上线新版本

```bash
cloud/deploy/scripts/gcp/release.sh HEAD             # 预览
cloud/deploy/scripts/gcp/release.sh --apply HEAD
```

它做的事：

1. 打包（包已经有就不重打）。
2. 主机上没有这个发布就上传、装好。还不切换，正在跑的服务不受影响。
3. 比较主机上现在的发布和新发布的 `cloud/db/migrations/`：
   - 有新迁移：先提醒你回滚的限制（见第 4.2 节），然后在主机上先导出一次数据库（backup-db；导出失败就不往下做），再停三个服务（worker、接口、管理后台），打一个数据盘快照 `<部署名>-data-before-<提交号前12位>`（已有同名的就不再打），最后切换。接口大约停 1 分钟。
   - 没有新迁移：直接切换。
4. 切换时先核对单元没有被 mask（`systemctl mask` 过的单元会被装单元悄悄盖掉，所以碰到就停下报错，什么都不停、不装；是有意停用的先弄清原因，要恢复就 `sudo systemctl unmask <单元>` 再跑）。然后停 worker（当前这一条做完才退，最长 10 分钟）和管理后台，改链接、重装脚本和单元（内容变了才装）、重启服务、核对。管理后台最后起：它起不来时脚本报错，但 worker、接口、Caddy 已经起来了。
5. 主机上原来的 `spark-release` 跟这个发布里的不一样时（第 4 步装上了新的），对同一个发布自动再切换一次：只装文件、起服务。不这样的话，旧版本的 `spark-release` 不认识新加的单元，装不上。

只想先装好、晚点再切：加 `--no-switch`。

**只上线 origin/main 的最新提交**：用包装脚本 `gcp/update.sh`（先 `git fetch`，提交不在 origin/main 里就拒绝；不加 `--apply` 只预览；加了先跑 `status.sh` 再跑 `release.sh --apply`）。

```bash
cloud/deploy/scripts/gcp/update.sh             # 预览
cloud/deploy/scripts/gcp/update.sh --apply
```

切换前先在管理后台的活动页确认「在跑的任务」是 0：切换会停 worker。

**第一次升到第 2 步第 9 批（有管理后台单元的版本）**：主机上的 `spark-release` 还是旧的，它不认识 `spark-console.service`。

- 用 `gcp/release.sh`：上面第 5 条会自动再切换一次。看输出里有「再跑一次切换」。
- 不用 `gcp/release.sh`（自己在主机上切）：切完对同一个发布再跑一次 `sudo /opt/spark/bin/spark-release switch <提交号前12位> --apply`。
- 两种都要核对：`systemctl is-active spark-console` 是 `active`，`systemctl is-enabled spark-console` 是 `enabled`。

**从 v0.1.1（提交 `3267d93`）升级到 v0.2（站点设置 site.env）**

v0.1.1 主机的实际状态：caddy 单元附加配置 `/etc/systemd/system/caddy.service.d/spark.conf` 是 `[Service]`、`Environment=SPARK_DOMAIN=<域名>`、`ExecReload=`；`/mnt/spark/cloud.json` 有 `domain`、`port`、`model`、`check_interval`、`max_items`（可能还有 `mail`）；`/opt/spark/bin` 里只有 `spark-release`、`fetch-secrets`、`backup-db`，没有 `spark-admin`；八个单元（api、worker、console、secrets、db-backup 加 timer、mailer、mailer-secrets）都不读 site.env；没有 `/etc/spark/site.env`。

升级前核对（都只读）：

1. `gcp/status.sh --apply`：现在是 v0.1.1 的发布，服务都在跑，`https://<域名>/api/v1/health` 回 200。
2. 在主机上：`sudo cat /etc/systemd/system/caddy.service.d/spark.conf`（`SPARK_DOMAIN` 是对的域名）、`sudo cat /mnt/spark/cloud.json`（`domain` 跟它一样；不一样时迁移会停下，先改成一样）。
3. 密钥名：Secret Manager 里是 `spark-openrouter-key` 等（部署名 `spark`，v0.2 迁移默认就是 `spark`）。不是这个名字的，先在迁移后把 `site.env` 的 `SPARK_DEPLOY_NAME` 改成对的，再起服务。
4. 这一版带不带数据库迁移（`release.sh` 自动判断，有就先导出、停服务、打快照）。

升级命令（开发机上，先预览，再 `--apply`）：

```bash
cloud/deploy/scripts/gcp/release.sh <v0.2 的提交>             # 预览
cloud/deploy/scripts/gcp/release.sh --apply <v0.2 的提交>
```

`spark-release switch` 在改发布链接、停 worker **之前**做迁移，顺序固定，每步先查后做，**可以重复跑**：

1. 没有 `site.env` 就生成：主域名取自 caddy 附加配置的 `SPARK_DOMAIN`，没有就取 `cloud.json` 的 `domain`；两处都有又不一样就停下（什么都没改）。旧域名为空，部署名 `spark`。写法：同目录临时文件、`chmod`、`mv` 原子换名（root 0644）。
2. 重写 caddy 附加配置和 `/etc/caddy/spark-sites.caddy`。改之前把原文件备份到同目录，名字带时间戳（`spark.conf.bak-YYYYmmddHHMMSS`），再原子换名。
3. 用 caddy 用户对新发布的 Caddyfile 跑 `caddy validate`。**过了才往下走**（后面才停 worker、改链接、装脚本和单元、装 `spark-admin`、重启 caddy 等）。**不过**：把这一趟改过的文件全部还原（有备份的用备份，新建的删掉），停下，写明「发布链接没动，服务没动」，修好后再跑同一条命令。
4. `cloud.json` 的 `domain` 不删、不改。

升级后核对：

- `sudo cat /etc/spark/site.env`：`SPARK_CLOUD_DOMAIN` 是原来的域名，`SPARK_CLOUD_DOMAIN_ALIASES=` 空，`SPARK_DEPLOY_NAME=spark`；`ls -l` 是 `root root 0644`。
- `sudo cat /etc/systemd/system/caddy.service.d/spark.conf`：`EnvironmentFile=-/etc/spark/site.env`、`Environment=SPARK_DOMAIN=<域名>`、`ExecReload=`；旁边有一个 `spark.conf.bak-<时间戳>`，是 v0.1.1 的原文件。
- `sudo cat /etc/caddy/spark-sites.caddy`：`<域名> { import spark_site }`。
- `ls -l /opt/spark/bin/spark-admin` 存在（root 0755）。
- `curl -sS https://<域名>/api/v1/health` 回 `{"ok":true,"api":1}`；`systemctl is-active spark-api spark-worker spark-mailer caddy spark-console` 都是 active。
- 第二次跑同一条 `release.sh --apply` 不改任何文件，不产生新备份。

**第一次升级会停一次，要马上重跑同一条命令。** 主机上还是 v0.1.1 的 `spark-release`：它装好新发布的脚本和单元以后，核对新 Caddyfile 时因为 `/etc/caddy/spark-sites.caddy` 还不存在而停下（预期的，未在真主机上验证）。`/opt/spark/bin/spark-release` 这时已经是新的了，**马上再跑一次同一条命令**（`gcp/release.sh --apply <提交>`，或在主机上 `sudo /opt/spark/bin/spark-release switch <提交号前12位> --apply`），这次的迁移照上面的顺序做。停下到重跑之间：worker、管理后台、发信进程都是停着的（旧脚本在核对之前已经停了它们），接口进程还在用旧代码的内存镜像跑；**这段时间不要重启主机**，也不要手动重启 spark-api、spark-mailer、caddy。万一重启了：新单元的 `EnvironmentFile=-/etc/spark/site.env` 带 `-`，`site.env` 还没有也不报错，接口进程退回用 `cloud.json` 的 `domain`，所以接口和发信进程仍起得来；只是 Caddy 的新 Caddyfile 还没装，用的是旧的。

回滚到 v0.1.1：`gcp/rollback.sh --apply <v0.1.1 的提交号前12位>`（带了数据库迁移的升级要照第 4.2 节从导出或快照恢复）。`site.env`、`spark-sites.caddy` 留在主机上，对 v0.1.1 没有影响：它的单元不读 `site.env`，它的 Caddyfile 读 `{$SPARK_DOMAIN}`，而 caddy 附加配置里还有 `Environment=SPARK_DOMAIN=<域名>`，所以 Caddy 照样拿得到域名（旧域名别名在 v0.1.1 下不生效，只服务主域名）。`switch` 回旧发布时仍会核对 Caddyfile，用 `SPARK_DOMAIN` 给旧写法。

升级后以 `cloud.json` 的 `domain` 跟 `site.env` 对不上（也不在旧域名里）为由，接口进程拒绝启动并写明原因：别手改 `cloud.json` 的 `domain`，用第 4.8 节的 `set-domain`。

升级前先核对三件事：

1. **有没有新迁移**：release.sh 会自动比较，有就先导出、停服务、打快照（上面第 3 条）。警告：带迁移的版本上线以后，回滚只能靠这次的导出或快照（第 4.2 节）。比如迁移 0004（第 2 步第 8 批，费用统计）以后，第 8 批以前的代码打不开新库。
2. **有没有新的配置项**：`cloud.json` 的新项都有默认值，不写也能起。要改默认值才写进去。第 2 步加的项：

   | 项 | 默认 | 哪一批加的 | 说明 |
   |---|---|---|---|
   | `private_quota_mb` | 2048 | 第 2 步第 2 批 | 每个账号私有区的总量（MB） |
   | `private_file_mb` | 8 | 第 2 步第 2 批 | 私有区单个 `.md` 文件的上限（MB）。v0.4 起只管 `.md` |
   | `private_image_mb` | 20 | v0.4 第 2 批 | 私有区单张图片（png、jpg、jpeg、gif、webp）的上限（MB）。环境变量 `SPARK_CLOUD_PRIVATE_IMAGE_MB` |
   | `private_pdf_mb` | 50 | v0.4 第 2 批 | 私有区单个 PDF 的上限（MB）。环境变量 `SPARK_CLOUD_PRIVATE_PDF_MB`。三项里最大的要跟 Caddyfile 的 `max_size` 一致，见下面「v0.4 上传」和第 5 节 |
   | `private_max_entries` | 50000 | 第 2 步第 4 批 | 每个账号私有区的条目数（文件加文件夹，含回收区） |
   | `private_trash_days` | 30 | v0.4 第 3 批 | 私有区回收区保留几天，最少 1。worker 每天清一次过期的。环境变量 `SPARK_CLOUD_PRIVATE_TRASH_DAYS` |
   | `console_port` | 8781 | 第 2 步第 6 批 | 管理后台的端口。改了以后隧道脚本的远端端口（`scripts/common.sh` 的 `CONSOLE_PORT`）也要改；不建议改 |
   | `budget_usd` | 500 | 第 2 步第 8 批 | 每月模型花费的上限（美元）。后台改的值优先 |
   | `budget_warn_percent` | 80 | 第 2 步第 8 批 | 到上限的百分之多少在后台提醒一次 |
   | `asr_usd_per_minute` | 0 | 第 2 步第 8 批 | 转写单价。眼下不用（Spark Cloud 暂不转写） |

   **v0.4 上传（私有区收图片和 PDF）**：
   - 每个账号的总量 `private_quota_mb` 默认值仍是 2048，不改。要加大：先核对数据盘，**账号数 × 上限 ≤ 数据盘可用空间**，再改。回收区和 `tmp/` 都算进总量。
   - Caddyfile 有两处改动，**重启服务之前**核对：`PUT /api/v1/private/file` 的 `max_size` 是 `50MiB`（原来 8MiB）；读请求的时限 `read_body` 是 `300s`（原来 120s），写回应的时限 `write` 是 `330s`（原来 150s）。核对：`grep -nE 'max_size 50MiB|read_body 300s|write 330s' /etc/caddy/Caddyfile`，三行都要有。
   - 时限是整个站点一个值：Caddy 不能只对上传这一条路径放长。这个取舍已接受（v0.4 第 2 批审查）：别的接口的请求体由 Caddy 收完再转，最多 64 KiB，只占 Caddy 的连接；没登录的 PUT 在读请求体之前就回 401；大文件上传全进程最多 2 个、每个账号最多 1 个。
   - 改过三项上限的：`max_size` 跟着改成三项里最大的那个，改仓库里的 Caddyfile 再发版本。
   - 回滚到 v0.4 以前：Caddyfile 跟着发布退回 8MiB、120 秒。已经传上去的图片、PDF 留在用户的库里，不删；旧版本照样列、照样能下载（PDF 退回 `application/octet-stream` 加 attachment），但删不掉、覆盖不了（回 400 `not_markdown`），重新升级后恢复。`cloud.json` 里写了 `private_image_mb`、`private_pdf_mb` 的，回滚前删掉（旧代码不认）。

   **v0.4 回收区（私有区的列出、恢复、彻底删除、自动清理）**：
   - 不加数据库迁移。回收区信息来自删除时已经写好的 `.origin`，以前删的也能列、能恢复。
   - worker 每天（UTC）一次：清掉进回收区满 `private_trash_days` 天的，每个写一行审计 `private.trash_expired`（`actor` 是 `worker`）；同时清掉每个账号 `tmp/` 里一小时以前的临时文件。做过的日子记在 `worker_state` 的 `private_clean_day`。日志只写条数，例「私有区清理：回收区过期 3 个，过时临时文件 0 个，出错的账号 0 个」。
   - 用户自己彻底删除写审计 `private.trash_purged`。两种审计的 `detail` 只有原路径和大小，不记文件内容。
   - 管理员没有删用户某个文件的命令，也不读用户的私有文件。账号用量出问题时，停用账号或调这个账号的上限，不替用户删。
   - 回滚到 v0.4 第 3 批以前：直接切发布链接退回，不用恢复快照。回收区格式没变，旧版本照样往里放；旧版本不会自动清理。`cloud.json` 里写了 `private_trash_days` 的，回滚前删掉。

   `admin init` 不写这些项。改 `cloud.json` 以后重启用到它的进程：`budget_*` 不用重启（worker 每次处理前重读）；`private_*` 要重启 `spark-api`（`private_trash_days` 还要重启 `spark-worker`）；`console_port` 要重启 `spark-console`。
3. **单元文件或 Caddyfile 变没变**：`spark-release switch` 自动装，变了才装，装完 `systemd-analyze verify` 和 `caddy validate`（见第 6 节）。

自己在主机上切换带迁移的版本时，同样先导出、再停服务、再打快照：`sudo spark-release stop --apply` 会先跑一次 backup-db（或者确认当天的导出已经在 `/mnt/spark/db/backup/` 里），然后在开发机上打快照，最后 `sudo spark-release switch <发布> --after-snapshot --apply`。

不要在主机上直接改代码。

### 4.2 回滚

先看要回滚的版本带没带新的数据库迁移。

**没动过数据库**（新版本没有新迁移）：

```bash
cloud/deploy/scripts/gcp/rollback.sh --apply                    # 切回上一个发布
cloud/deploy/scripts/gcp/rollback.sh --apply <提交号前12位>     # 切到更早的、还在主机上的发布
```

旧发布的目录和虚拟环境都还在，所以回滚不联网、不重装依赖。单元文件和 Caddyfile 也跟着退回旧发布里的版本。

**动过数据库**（新版本带新迁移，而且已经上线过）：

- 数据库升到新的迁移版本以后，旧代码起不来，会报「库的版本比代码认得的新」。`spark-release` 发现目标发布比现在的少了迁移文件，也会直接拒绝切换。
- 所以只有两条路：**恢复升级前的数据库导出**（或数据盘快照），再切回旧发布；或者**留在新代码上**，修好问题再上线。
- 警告：不要用手删 `schema_migrations` 行的办法降级。旧代码不认会话种类，会把管理后台的会话当成接口令牌放行。
- 还有一处：`cloud.json` 遇到不认识的项会报错。新版本加过配置项、又写进了 `cloud.json`，回滚到旧代码时也会起不来：服务以退出码 2 停下，不再自动重启，日志里是「不认识的项」。回滚前先核对 `cloud.json`（`sudo -u spark cat /mnt/spark/cloud.json`，里面没有钥匙），把目标版本不认识的项删掉：
  - 回滚到 v0.4 第 3 批以前：删 `private_trash_days`。
  - 回滚到 v0.4 第 2 批以前：再删 `private_image_mb`、`private_pdf_mb`。
  - 回滚到第 2 步第 8 批以前：删 `budget_usd`、`budget_warn_percent`、`asr_usd_per_minute`。
  - 回滚到第 2 步第 6 批以前：再删 `console_port`。
  - 回滚到第 2 步第 4 批以前：再删 `private_max_entries`。
  - 回滚到第 2 步第 2 批以前：再删 `private_quota_mb`、`private_file_mb`。
  - 恢复数据盘快照时，`cloud.json` 跟着退回快照那一刻，一般不用改；只恢复数据库导出时，`cloud.json` 还是新的，要照上面删。

恢复升级前的数据库导出（只退数据库，文件不退）：

1. 在主机上停服务：`sudo systemctl stop spark-worker spark-api spark-console spark-db-backup.timer`。
2. 找到上线前那次导出：`sudo ls -lt /mnt/spark/db/backup | head`（release.sh 在停服务前刚导出过一份）。
3. 把现在的库挪开（不删）：`sudo -u spark mv /mnt/spark/db/spark.sqlite3 /mnt/spark/db/spark.sqlite3.after-<提交号前12位>`；同目录下的 `-wal`、`-shm` 文件一起挪开。
4. 拷回导出：`sudo -u spark cp /mnt/spark/db/backup/<导出文件> /mnt/spark/db/spark.sqlite3`。
5. 照上面核对 `cloud.json`，删掉旧代码不认识的项。
6. 切回旧发布：`sudo /opt/spark/bin/spark-release switch <旧发布> --apply`。再 `sudo systemctl start spark-db-backup.timer`。旧发布里没有 `spark-console.service` 时，spark-release 会停掉并 disable 管理后台（单元文件留着）。警告：切回旧发布时，`/opt/spark/bin/spark-release` 也换成了旧版本，它不认识管理后台；以后再切回新版本：用 `gcp/release.sh` 会自动再切换一次；自己在主机上切，就照第 4.1 节「第一次升到第 2 步第 9 批」再跑一次 switch，管理后台才会装上并起来。

恢复数据盘快照（数据库和笔记库一起退到上线前那一刻）。这要卸盘、换盘，不写进脚本，你手动做：

1. 在主机上停服务：`sudo systemctl stop spark-worker spark-api spark-console spark-db-backup.timer`，再 `sudo umount /mnt/spark`。
2. 在开发机上卸下数据盘：`gcloud --project=<项目id> compute instances detach-disk spark-server --zone=europe-west2-a --disk=spark-data`。
3. 从上线前打的快照建新盘：`gcloud --project=<项目id> compute disks create spark-data-restored --zone=europe-west2-a --source-snapshot=spark-data-before-<提交号前12位> --type=pd-balanced`。
4. 挂上去：`gcloud --project=<项目id> compute instances attach-disk spark-server --zone=europe-west2-a --disk=spark-data-restored --device-name=spark-data`。设备名不变，文件系统的 UUID 跟快照一样，`/etc/fstab` 不用改。
5. 在主机上 `sudo mount /mnt/spark`，再 `sudo /opt/spark/bin/spark-release switch <旧发布> --apply`（这时库和旧代码一致，不会再拒绝）。再 `sudo systemctl start spark-db-backup.timer`。
6. 把快照计划挂到新盘（cloud-setup.sh 只认 `spark-data` 这个名字，不会替你挂）：`gcloud --project=<项目id> compute disks add-resource-policies spark-data-restored --zone=europe-west2-a --resource-policies=spark-data-daily`。
7. 旧盘 `spark-data` 留几天，确认无误后在控制台里删。警告：它跟新盘的文件系统 UUID 一样，不要把两块同时挂在一台主机上。

### 4.3 管理后台（第 2 步才有）

管理后台是单独的进程 `spark-console`，只听主机的 `127.0.0.1:8781`。默认 Caddy 里没有通向它的规则（公网入口见本节后面，默认关），防火墙也不开这个端口，从外网连不到。你要先开隧道，再登录：隧道和登录是两道。

**开隧道**（在你自己的电脑上，仓库根目录）。两种都行，先不加 `--apply` 看一遍命令：

```bash
# Google Cloud：经 IAP（主机的 22 端口只对 IAP 开）。要 gcloud 已登录，有第 1.1 节的 IAP 和 OS Login 权限
cloud/deploy/scripts/gcp/console-tunnel.sh --apply                      # 本机 127.0.0.1:8781
cloud/deploy/scripts/gcp/console-tunnel.sh --apply --local-port 18781   # 8781 被占了就换一个

# 普通 ssh -L（主机的 22 端口对你开着时；跟厂商无关）。主机也可以写在配置文件的 SPARK_SSH_TARGET 里
cloud/deploy/scripts/ssh-tunnel.sh --apply --target <用户名>@<主机地址>
```

隧道开着时命令不退出。用完回到这个终端按 Ctrl-C。隧道只绑你本机的回环地址，同一网络里的别人连不上。普通 ssh 第一次连会问主机指纹，要跟主机上 `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` 的输出核对。

**用单独的浏览器配置打开。** 警告：浏览器的 Cookie 按主机名分，不按端口分。`127.0.0.1` 上别的端口的服务（本机开发用的服务、个人版 Spark 这类）能收到管理后台的登录 Cookie；`HttpOnly` 只挡页面里的脚本，挡不住请求头。所以：

1. 在浏览器里新建一个配置（Chrome、Edge 叫「个人资料」，Firefox 叫「配置文件」），只用来开管理后台。不装扩展，不登录浏览器账号。
2. 在这个配置里打开 `http://127.0.0.1:8781/`（换了本地端口就用你换的那个）。
3. 这个配置里不打开别的 `127.0.0.1`、`localhost` 页面。
4. 用完点「退出」，再关掉隧道。会话 30 分钟不用就失效，最长 12 小时。

用 `127.0.0.1` 打开，不要用局域网 IP 或别的名字：管理后台只认 `127.0.0.1`、`localhost`、`[::1]` 这几种写法的 Host。

**Cookie 的现状（核对过 `cloud/console/guard.py`）**：会话 Cookie 叫 `spark_console`，登录页另有一个只给 `/login` 的 `spark_console_login`。属性都是 `HttpOnly`、`SameSite=Strict`、写明 `Path`。经隧道走的是 http，所以不加 `Secure`。没有用 `__Host-` 前缀：这个前缀要求带 `Secure`，浏览器在 http 的 `127.0.0.1` 上收不收带 `Secure` 的 Cookie 各家不同（Safari 未验证），用了可能整个登录不上；而且它也不按端口隔离。别的端口的页面不能替你提交表单：非 GET 请求要带跟本页一样的 Origin（含端口）和 CSRF 令牌。

**登录**：用第 3.13 步建的管理员账号。不是管理员、已停用、密码不对、邮箱不存在，都回同一句话。

**两种管理员（v0.3 第 d 批）**：`admin` 是系统管理员，隧道里全开。`editor` 是内容管理员：管理后台里只有订阅、广场审核、任务（只读）、本月花费（只读），别的页面 404；接口里跟普通用户一样（手机、Mac 照常登录、订阅、推荐）。角色只在主机上改：`spark-admin account set-role <邮箱> editor`（全部会话作废，写审计）。

**公网入口 `https://<主域名>/admin/`（v0.3 第 d 批，默认关）**：不开隧道就能管订阅。公网上不管是谁登录，都只有 editor 那几页；账号、邀请码、预算、发信一律 404。登录要邮箱、密码加 6 位动态码。打开的步骤：

1. 给每个要用公网入口的管理员设两步验证（`/etc/spark` 是 root 0700，钥匙经标准输入交给它）：`sudo cat /etc/spark/console-totp.key | /opt/spark/bin/spark-admin admin totp-setup <邮箱> --key-file -`。设置码和二维码只显示这一次（主机上装了 `qrencode` 才画二维码），用手机上的验证器 App 扫或手输。丢了手机：同一条命令加 `--reset` 换新的；不用了：`spark-admin admin totp-clear <邮箱> --yes`。两条都作废这个人的管理后台会话，写审计。
2. 在 `/etc/spark/site.env` 里加一行 `SPARK_CONSOLE_PUBLIC=1`（只认 `1`；关就删掉这一行）。
3. `sudo spark-release switch <现在的发布> --apply`：它重新生成 `/etc/caddy/spark-sites.caddy`（多 `import spark_console_public`），重启 Caddy。

规矩：没设动态码的管理员公网登录直接拒绝。所有失败都回同一句「邮箱、密码或动态码不对。还没设两步验证的，先在主机上设。」，不透露是哪一步错；哪一步错写在审计里（来源 IP、邮箱、`step=`）。一个动态码只能用一次。

限速（四层）：
- 同一来源加邮箱：15 分钟错 5 次（密码错、动态码错都算）锁到窗口过去。记在库里。
- 同一个账号：24 小时里动态码错（含重放）到 10 次，公网登录锁住这个账号（回同一句话，审计 `step=totp_locked`），直到在主机上解锁：`spark-admin admin totp-unlock <邮箱>`，或者 `totp-setup <邮箱> --reset`。次数从审计表数，重启不清零。
- 同一个来源 IP：15 分钟 10 次，先查这一层；再查进程里的总数（所有公网来源合计 15 分钟 20 次）。一个 IP 用不完大家共用的总数。
- 警告：后两层（按 IP、总数）只在内存里，`spark-console` 重启就清零。大量来源一起刷时，总数会满，公网登录暂时全被挡住，到窗口过去为止；隧道登录另记，不受影响。

公网的 Cookie 带 `Secure`、`Path=/admin`，会话 30 分钟不用就失效，最长 12 小时；隧道登录发的会话在公网上无效，反过来也一样。公网上的每个改动审计里带 `via=public ip=<来源>`。加密钥匙 `/etc/spark/console-totp.key`（root:spark 0640）由 `spark-release switch` 在没有时生成，以后不覆盖；它跟数据盘快照分开，要单独备份，丢了就要所有人重新 `totp-setup`。

**预算**：后台的费用页显示本月模型花费和上限，改上限也在这里。警告：worker 向 OpenRouter 查用量一直失败时，预算闸门按本月最后一次成功查到的值判断；本月一次都没查到就照常处理（第 2 步方案 6.4 节「已知取舍」）。这时只有 OpenRouter 后台给钥匙设的硬额度兜底，所以服务器用的那把钥匙一定要设硬额度（第 1.5 节、第 6 节）。后台告警条变红（24 小时没查到用量）时先查 `journalctl -u spark-worker`。

### 4.4 看状态和日志

开发机上：

```bash
cloud/deploy/scripts/gcp/status.sh --apply
```

它看主机状态、固定 IP、两条密钥有没有值、主机上的当前和上一个发布、六个服务的状态、数据盘用量、最近一次数据库导出、健康检查。

主机上：

```bash
systemctl status spark-api spark-worker spark-console spark-mailer caddy --no-pager
sudo journalctl -u spark-worker --since today --no-pager
sudo journalctl -u spark-secrets -n 20 --no-pager      # worker 起不来时先看这个
sudo journalctl -u spark-api -n 50 --no-pager
sudo journalctl -u spark-console -n 50 --no-pager      # 管理后台（日志里没有 Cookie 和网址参数）
sudo journalctl -u spark-mailer-secrets -u spark-mailer -n 50 --no-pager   # 发信（日志里没有邮箱和验证码）
sudo journalctl -u caddy -n 50 --no-pager              # 证书
sudo tail -n 20 /var/log/caddy/spark-access.log        # 访问日志（不记请求头和查询串）
/opt/spark/bin/spark-admin job list
systemctl list-timers --no-pager
```

worker 起不来时：多半是 `spark-secrets` 没取到钥匙（密钥没有版本、钥匙文件权限不对、或钥匙里有不许的字符）。修好以后 `sudo systemctl start spark-worker`。警告：不要 `cat` 钥匙文件或 `/run/spark/secrets.env`，不要把内容贴到任何地方。

### 4.5 备份和恢复演练

备份是自动的：

- 每天 02:15（伦敦）导出一份数据库到 `/mnt/spark/db/backup/`（SQLite 在线备份，0600，留 14 天）。
- 每天 03:00 UTC 给数据盘打快照，留 14 天；每周日给系统盘打快照，留 28 天。存储位置都是 `eu`。

手动导出一次：`sudo systemctl start spark-db-backup.service`，再 `sudo ls -la /mnt/spark/db/backup`。

恢复演练（每季度一次）：从快照建一块新盘，挂到一台临时主机上核对，完了删掉。这一步有删除，所以不写进脚本，你手动做：

```bash
gcloud --project=<项目id> compute snapshots list --filter="sourceDisk~spark-data" --sort-by=~creationTimestamp --limit=3
gcloud --project=<项目id> compute disks create spark-restore-test --zone=europe-west2-a --source-snapshot=<快照名> --type=pd-balanced
# 临时主机：没有外网 IP，只能经 IAP 登；不带服务账号
gcloud --project=<项目id> compute instances create spark-restore-vm --zone=europe-west2-a --machine-type=e2-small \
  --image-family=debian-13 --image-project=debian-cloud --no-address --tags=spark-server \
  --no-service-account --no-scopes --metadata=enable-oslogin=TRUE \
  --disk=name=spark-restore-test,device-name=spark-restore-test,mode=ro
gcloud --project=<项目id> compute ssh spark-restore-vm --zone=europe-west2-a --tunnel-through-iap
```

在临时主机上：

```bash
sudo mkdir -p /mnt/restore
sudo mount -o ro,noload /dev/disk/by-id/google-spark-restore-test /mnt/restore
B="$(sudo ls -1 /mnt/restore/db/backup | tail -n 1)"
sudo python3 -c 'import sqlite3, sys; c = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True); print(c.execute("PRAGMA integrity_check").fetchone()[0], c.execute("SELECT count(*) FROM accounts").fetchone()[0])' "/mnt/restore/db/backup/$B"
sudo find /mnt/restore/public/vault -type f | wc -l
sudo find /mnt/restore/public/vault -type f -name '*.md' | head -n 3 | sudo xargs -d '\n' sha256sum
```

在正式主机上跑同样的 `find … | wc -l` 和 `sha256sum`，对比结果（快照之后新处理的文件会多出来，老文件的指纹要一样）。然后删掉两样临时资源（先核对名字是 `spark-restore-vm` 和 `spark-restore-test`，不是正式的）：

```bash
gcloud --project=<项目id> compute instances delete spark-restore-vm --zone=europe-west2-a
gcloud --project=<项目id> compute disks delete spark-restore-test --zone=europe-west2-a
```

### 4.6 换钥匙

1. **【管理员本人】** 照第 3.3 步换钥匙：Secret Manager 放一个新版本，或者重写 `/etc/spark/keys.env`。
2. 在主机上 `sudo systemctl restart spark-worker`：每次起 worker 都重新取一遍。
3. 确认 worker 起来了，再到 OpenRouter 或转写服务那边作废旧钥匙。
4. Secret Manager 里的旧版本可以在控制台里停用。

换 SMTP 密码同样：**【管理员本人】** 给 `spark-smtp-password` 放一个新版本（或重写 `/etc/spark/mailer.env`），`sudo systemctl restart spark-mailer`，确认发得出去，再到发信服务后台作废旧钥匙。

### 4.7 清理旧发布

`/opt/spark/releases` 留最近 5 个。删之前核对不是 `app` 和 `app.prev` 指着的那两个。脚本不删发布目录。

### 4.8 换域名

站点设置（主域名、旧域名、部署名）只放在主机的 `/etc/spark/site.env`。换域名用开发机上的脚本，它先预览，再 `--apply`：

```bash
cloud/deploy/scripts/gcp/change-domain.sh <新域名>             # 预览：列出每一步
cloud/deploy/scripts/gcp/change-domain.sh <新域名> --apply
```

它做这些，每一步失败都停下，写明停在哪一步，修好原因后再跑同一条命令（每一步先查后做）：

1. 查新域名的 DNS：A 记录要指到部署的固定 IP。没指到就停下，写明要加的 A 记录。`--skip-dns-check` 只警告（证书申请会失败，直到 DNS 生效）。
2. 经 IAP 在主机上跑 `sudo /opt/spark/bin/spark-release set-domain <新> --keep-alias <旧> --apply`：新域名成为主域名，旧域名留作别名，**新旧都能用**。主机上它做：改 `site.env`（原子写，root 0644）、重写 `/etc/caddy/spark-sites.caddy`、`caddy validate`（不过就还原）、把 `cloud.json` 的 `domain` 同步成新的、重启 caddy、spark-api、spark-mailer，再在本机用新 Host 头核对 `http://127.0.0.1:8780/api/v1/health`。
3. 从本机循环访问 `https://<新域名>/api/v1/health`，等它回 200（Caddy 要先申请证书），最多等 5 分钟。
4. 改本机部署配置的 `SPARK_DOMAIN`（原子写，只改这一行）。
5. 存活检查换到新域名：先试原地改 host（`gcloud monitoring uptime update`，**参数未验证**）；失败就新建一个带新域名的检查 `<部署名>-health-<新域名，点换成连字符>`，并提示你在控制台里把告警策略 `<部署名>-health-failing` 的条件换成新检查、删掉旧检查。脚本照规矩不删云资源。
6. 提示：确认新域名没问题（浏览器、手机端、告警邮件）以后，去掉旧域名：

```bash
cloud/deploy/scripts/gcp/change-domain.sh <新域名> --drop-old --apply
```

它读主机上 `site.env` 的旧域名，对每个跑 `set-domain <新> --drop-alias <旧>`。旧域名去掉以后，用它访问接口回 400（Host 不对），Caddy 也不再为它服务。

要点：

- 客户端（手机、电脑端）里填的服务器地址要换成新域名；发信邮件里的网页地址自动跟主域名走（`mailer.conf` 里写过 `SPARK_CLOUD_PUBLIC_URL` 的要手工改）。
- `set-domain` 也可以直接在主机上跑：`sudo /opt/spark/bin/spark-release set-domain <新域名> [--keep-alias <旧域名>]... [--drop-alias <旧域名>]... [--apply]`，不加 `--apply` 只预览。现在的主域名不会自动变成别名：要留着它就写 `--keep-alias <它>`。
- `site.env` 以后只在这里改（`set-domain`），不要手改；`cloud.json` 的 `domain` 跟 `site.env` 对不上（也不在旧域名里），接口进程拒绝启动并写明原因。
- Caddy 的站点地址是主机上从 `site.env` 生成的 `/etc/caddy/spark-sites.caddy`：`<主域名> <旧域名>… { import spark_site }`。不用环境变量展开做站点地址，是因为旧域名为空时空值怎么处理没法在开发机上验证；生成文件的写法永远不会出现空地址。这个写法本身（Caddyfile 里的片段 `spark_site`、`import` 一个生成的文件）也没在真 Caddy 上跑过，见第 6 节。

### 4.9 一个项目放多套部署

一个 Google Cloud 项目里可以放多套部署：在配置文件里给每套一个不同的 `SPARK_NAME`（第 1.3 节），每套用自己的一份配置文件（`--config`）。云上的资源名都是 `<部署名>-<后缀>`；`SPARK_NAME=spark`（默认）时跟以前逐字一样，现有部署不受影响。

| 资源 | 名字 |
|---|---|
| 服务账号 | `<部署名>-vm` |
| 固定 IP | `<部署名>-ip` |
| 主机、网络标签 | `<部署名>-server` |
| 数据盘 | `<部署名>-data`（挂到主机时的设备名固定是 `spark-data`，主机侧 `/dev/disk/by-id/google-spark-data` 不变；一台主机只有一套部署） |
| 密钥 | `<部署名>-openrouter-key`、`<部署名>-asr-key`、`<部署名>-smtp-password` |
| 防火墙规则 | `<部署名>-allow-https`、`<部署名>-allow-iap-ssh`、`<部署名>-deny-other-ingress` |
| 快照计划 | `<部署名>-data-daily`、`<部署名>-boot-weekly`；上线前的快照 `<部署名>-data-before-<提交号前12位>` |
| 监控 | 存活检查 `<部署名>-health`、告警通道 `<部署名>-alert-email`、告警策略 `<部署名>-health-failing`、`<部署名>-alert-lines`、`<部署名>-worker-heartbeat-missing`、日志指标 `<部署名>-worker-heartbeat` |

- 部署名的规则和上限在第 1.3 节（3 到 27 个字符）。
- 主机侧只有一份站点设置 `site.env`，里面的 `SPARK_DEPLOY_NAME` 决定 `fetch-secrets` 取哪几条密钥：`<部署名>-openrouter-key` 等。每台主机一套部署，部署名要跟配置里的 `SPARK_NAME` 一样（`host-install.sh --deploy-name`）。
- 名字拼接的规则在三处：`gcp/gcp.sh`（`rname`）、首次部署向导、主机上的 `fetch-secrets`。测试核对三处在几个部署名下拼出同一个名字。
- 其余写死的地方（有意的）：数据盘的设备名 `spark-data`（主机侧固定）、systemd 单元名 `spark-*.service`（一台主机一套）、主机上的目录 `/opt/spark`、`/mnt/spark`、`/etc/spark`、用户 `spark`。
- 4.2 节的恢复步骤里的资源名，部署名不是 `spark` 时也按这张表换。

## 5. 安全设计要点

- **对公网只开 443。** 22 只对 IAP 开，其余入站一律拒。80 不开：证书走 TLS-ALPN 验证。
- **接口进程**只听 `127.0.0.1:8780`，`IPAddressDeny=any`，只能跟本机说话。它有自己的 PID 命名空间，读不到 worker 的环境变量。
- **管理后台**只听 `127.0.0.1:8781`，加固项跟接口进程一样：`IPAddressDeny=any`、自己的 PID 命名空间、没有钥匙文件。Caddyfile 里没有通向它的规则（测试核对），只能经 SSH 隧道访问。worker 的地址限制也挡着 127.0.0.1，worker 连不到它。
- **请求体上限**：Caddy 对 `PUT /api/v1/private/file` 放到 50 MiB（v0.4 第 2 批，原来 8 MiB），对剪藏推荐的 `POST /api/v1/square/clips` 放到 13 MiB、`PUT /api/v1/square/clips/<id>/images/<名>` 放到 20 MiB（跟 `cloud/api/square_clips.py` 的 `CREATE_BODY_MAX`、`IMAGE_BODY_MAX` 一样，测试核对），其余一律 64 KiB；接口进程自己再按扩展名限一遍（`.md` 8 MiB、图片 20 MiB、PDF 50 MiB）。50 MiB 跟三项里最大的 `private_pdf_mb` 默认值 50 对齐（测试核对）。调小任何一项不用改 Caddyfile；把哪一项调到 50 以上要改仓库里的 Caddyfile 再发版本，不要直接改主机上的 `/etc/caddy/Caddyfile`（下次切换会被盖掉）。除私有区写文件和剪藏的两条以外，`/api/v1/*` 的请求体由 Caddy 先收完再转给接口进程（`request_buffers 64KiB`），慢慢发请求体占不住接口进程的线程；私有区写文件和剪藏的两条不缓冲，接口进程同时最多 8 个在读请求体、读完才进写盘的闸门（同时最多 4 个）；私有区大于 8 MB 的边收边写进临时文件，不进内存，同时最多 2 个。接口进程和管理后台的单元都设了 `TasksMax=256`，线程越堆越多时到这里为止。Caddy 读请求体的时限是 300 秒（v0.4 第 2 批，原来 120 秒；50 MiB 的 PDF 要约 1.4 Mbit/s 上行），写回应的时限是 330 秒（含读请求体的时间，所以要更长）。这两个时限对所有路径都生效。
- **处理进程（worker）连不了元数据服务器和内网。** 它要抓订阅链接，链接可能被人指到云主机的内网地址，比如元数据服务器 169.254.169.254（能拿到服务账号的令牌）。worker 单元用 `IPAddressDeny` 挡住这些网段：链路本地 169.254.0.0/16、内网 10.0.0.0/8、172.16.0.0/12、192.168.0.0/16、100.64.0.0/10、本机 127.0.0.0/8 和 0.0.0.0/8、IPv6 的 ::1、fc00::/7、fe80::/10。公网照常放行。按 IP 判断：域名解析成什么都一样挡，ffmpeg、yt-dlp 这些子进程也挡。
- **worker 只放行两个本机地址**：127.0.0.53（systemd-resolved）和 127.0.0.2（预留给以后的本机转写服务，暂未启用；启用后听 `127.0.0.2:<转写端口>`）。`IPAddressAllow` 只认地址不认端口，放行 127.0.0.1 就等于放行接口进程和管理后台，所以转写服务单独用 127.0.0.2。
- **DNS**：GCE 默认的 DNS 就是 169.254.169.254，已经被挡。所以 worker 看到的 `/etc/resolv.conf` 换成 systemd-resolved 的那份（`nameserver 127.0.0.53`）；systemd-resolved 不受限制，替它去问上游。
- **取钥匙拆成单独的单元 `spark-secrets.service`。** `IPAddressDeny` 对整个单元生效，原来的 `ExecStartPre=+` 也会被挡住，而 gcloud 要连元数据服务器拿身份。所以取钥匙放进一个没有地址限制的 oneshot 单元，worker 用 `Requires=` 加 `After=` 依赖它：每次起 worker（含自动重启）都先取一遍，取不到 worker 就不起。用钥匙文件时它不联网。
- **发信进程（mailer）**的地址限制跟 worker 一样（挡元数据服务器和内网，公网放行），只多放行 127.0.0.53（解析域名）；有自己的 PID 命名空间。SMTP 密码只在它自己的环境文件里，读完就从环境变量里删掉，Linux 上关掉进程转储。接口进程不联网，只往库里写请求，不生成验证码。验证码原文不落盘、不进日志。
- **钥匙**只在 Secret Manager（或 `/etc/spark/keys.env`）、`/run/spark/secrets.env`（root 0600，worker 起来就删）和 worker 进程的内存里。worker 读完就从自己的环境变量里删掉。
- **主机上不放 git，也不放部署钥匙。** 代码是开发机打好的包，主机上核对 SHA-256 才装。

## 6. 要在主机上核对的（都还没有验证）

- 管理后台公网入口（v0.3 第 d 批，都还没有验证）：`LoadCredential=console-totp.key:…` 在主机的 systemd 上能读到（`spark-console` 起得来，公网登录不报「钥匙」类失败）；片段 `spark_console_public` 过 `caddy validate`；`header_up X-Spark-Via public` 盖掉客户端自己带的同名头（`curl -H 'X-Spark-Via: x' https://<主域名>/admin/login` 仍是公网登录页）；没开 `SPARK_CONSOLE_PUBLIC` 时 `curl -sS -o /dev/null -w '%{http_code}' https://<主域名>/admin/` 是 404。

这一节也是第 2 步第 10 批和上线时要跑的清单。语法检查只在主机上做：开发机上不装 caddy，测试里只做静态核对。

- `systemd-analyze verify` 八个单元文件不报错（`spark-release switch` 会跑）。
- 站点设置 `site.env`（都还没有验证）：
  - systemd 以 root 读 `EnvironmentFile=/etc/spark/site.env`，`/etc/spark` 是 root 0700 也读得到：`sudo systemctl restart spark-api` 起得来；`sudo cat /proc/$(systemctl show -p MainPID --value spark-api)/environ | tr '\0' '\n' | grep '^SPARK_CLOUD_DOMAIN'` 看得到主域名（只看域名，不看别的变量）。值里有空格的 `SPARK_CLOUD_DOMAIN_ALIASES=<旧域名1> <旧域名2>` 被当成一个值（systemd 的 EnvironmentFile 对没加引号的值保留中间的空格；没在实机上验证）。
  - `sudo ls -l /etc/spark/site.env` 是 `root root 0644`；`ls -ld /etc/spark` 仍是 `drwx------ root root`。
  - Caddyfile 写法（片段 `spark_site`、`import /etc/caddy/spark-sites.caddy`、生成的站点块里 `import spark_site`）：`runuser -u caddy -- caddy validate` 通过（`switch` 和 `set-domain` 都会跑）；没验证过的是这种写法本身，开发机上没有 caddy。
  - 带别名时两个域名都能访问：`curl -sS https://<主域名>/api/v1/health` 和 `https://<旧域名>/api/v1/health` 都回 200，两个域名的证书都申请得到；去掉旧域名以后旧域名不再回 200。
  - 用别名访问接口进程：`curl -H 'Host: <旧域名>' http://127.0.0.1:8780/api/v1/health` 回 200；去掉别名以后回 400。
  - `cloud.json` 的 `domain` 跟 `site.env` 对不上时接口进程拒绝启动（`journalctl -u spark-api` 里写明原因）；`set-domain` 以后 `cloud.json` 的 `domain` 是新主域名。
  - `fetch-secrets` 在 `SPARK_DEPLOY_NAME` 不是 `spark` 时取的是 `<部署名>-…` 的密钥（`sudo systemctl start spark-secrets` 成功）。
  - `gcloud monitoring uptime update` 能不能原地改存活检查的 host：未验证（不行时 change-domain.sh 改为新建一个检查）。
- 发信进程在加固下能起来并连上 SMTP：`systemctl is-active spark-mailer` 是 active；按第 3.14 节的核对发一封，收到验证码；mailer 起来以后 `sudo ls /run/spark/mailer.env` 报不存在（ExecStartPost 删掉了）。
- worker 的环境里没有 SMTP 密码：`sudo cat /proc/$(systemctl show -p MainPID --value spark-worker)/environ | tr '\0' '\n' | cut -d= -f1` 里没有 `SPARK_CLOUD_SMTP_PASSWORD`（只看变量名，不看值）。
- mailer 的地址限制生效：`sudo systemd-run --pty -p IPAddressDeny=169.254.0.0/16 curl -m 5 http://169.254.169.254/` 要失败（同 worker 那一条）；mailer 照常连得上 587 或 465。
- SendGrid 的 SMTP 在 GCE 上 587 端口能连通（GCE 只挡 25；未验证）。
- Ops Agent 收得到 journald：第 3.11 节的测试告警在 Logs Explorer 里搜得到；字段名 `jsonPayload._SYSTEMD_UNIT`、`jsonPayload.MESSAGE` 核对过，worker 的心跳每小时一行。`ops-agent.yaml` 的实机字段名、`spark-alert-lines` 的过滤条件、日志指标和缺失告警的 gcloud 参数都未验证。
- 伪造不了告警：访问一次 `https://<域名>/SPARK_ALERT%20kind=budget_pause`，不会收到告警邮件（接口进程的单元对不上过滤条件）。
- `/etc/spark/mailer.conf` 是 root 所有、spark 用户写不了：`sudo -u spark sh -c 'echo x >> /etc/spark/mailer.conf'` 要失败。
- 日志告警策略 `spark-alert-lines` 建得出来（`notificationRateLimit` 3600 秒、`autoClose` 86400 秒，gcloud 和 API 接不接受未验证）。
- 找回密码网页（都还没有验证；开发机上没有 caddy，Caddyfile 只做了静态核对）：
  - `curl -sI https://<你的域名>/account/reset` 回 200，响应头里有 `content-security-policy`（含 `script-src 'self'`、没有 `unsafe-inline`）、`x-content-type-options: nosniff`、`referrer-policy: no-referrer`、`cache-control: public, max-age=300`、`strict-transport-security`，没有 `server`。
  - 同样 `curl -sI` 看 `/account/reset/`、`/account/reset/index.html`、`/account/reset/reset.js`（`content-type` 是 javascript）、`/account/reset/reset.css`（`text/css`）：都是 200，不是跳转。
  - 浏览器打开 `https://<你的域名>/account/reset`：能看到两步表单，样式和脚本都加载了（开发者工具的控制台没有 CSP 报错），浅色、深色、窄屏都能用。
  - 别的路径还是 404：`https://<你的域名>/account`、`/account/`、`/account/reset/other.js`、`/account/reset/../x`、`/account/reset/` 加任何别的文件名都回 404；`curl -s -o /dev/null -w '%{http_code}\n' -X POST https://<你的域名>/account/reset` 回 404（只认 GET、HEAD）。
  - `/api/v1/health` 仍回 200，`/` 和 `/login` 仍回 404。
  - caddy 用户读得到这三个文件：`sudo -u caddy test -r /opt/spark/app/cloud/web/reset/index.html`；`spark-release switch` 没有打印「警告：caddy 用户读不到」。
  - 配了 `SPARK_CLOUD_PUBLIC_URL` 以后，收到的验证码邮件里有 `<public_url>/account/reset` 那一行；没配的邮件没有。
  - `file_server` 对 `/account/reset`（不带结尾 `/`）、`/account/reset/index.html` 直接回 200，不回 301、308（Caddyfile 里改成了请求 `/` 来避开它的跳转规则；这条没在真 Caddy 上跑过）。
- `caddy validate` 通过（`spark-release switch` 用 caddy 用户跑）。Debian 13 的 caddy 版本支持 Caddyfile 里的每一条写法（要 2.6 以上；`request_body` 带命名匹配器、`not` 块）。
- 私有区的请求体上限生效：登录后 `PUT /api/v1/private/file` 传一个 7 MiB 的 `.md` 成功，9 MiB 的回 413；剪藏推荐：登录后 `POST /api/v1/square/clips` 带 1 MiB 正文的请求成功（不回 413），`PUT /api/v1/square/clips/<id>/images/<名>` 传一张 15 MiB 的图不回 413；别的路径（比如 `POST /api/v1/auth/login`）超过 64 KiB 回 413。超限时 Caddy 回什么状态码跟 caddy 版本有关（413 或 502，未验证），记下实际结果；不能是 2xx。
- 管理后台在加固下能起来：`systemctl is-active spark-console` 是 active，`sudo ss -tlnp | grep 8781` 只有 `127.0.0.1:8781`。
- 外网连不到管理后台：从你的电脑访问 `https://<你的域名>/` 和 `https://<你的域名>/login` 都回 404。
- 隧道能用：开 `gcp/console-tunnel.sh --apply`，在单独的浏览器配置里打开 `http://127.0.0.1:8781/` 能看到登录页，用第 3.13 步的账号能登录。
- 慢网络传大文件：用 `curl --limit-rate 80k` 登录后 PUT 一个 7 MiB 的 `.md`（要传 90 秒左右），回 2xx，不是连接被断开。核对 `read_body 120s`、`write 150s` 生效。
- Safari 经 `http://127.0.0.1` 能不能登录（Cookie 不带 `Secure`，应该能）。
- 第一次升到第 9 批以后：`spark-console` 是 active 和 enabled（release.sh 会自动再切换一次）。
- `TasksMax=256` 到上限时接口进程不退出，只是新连接被关掉（未验证）：可以临时把单元的 TasksMax 调小，用 `curl` 并发连几十个慢连接看日志。
- `request_buffers` 生效：对 `POST /api/v1/auth/login` 用 `curl --limit-rate 1` 慢慢发请求体，接口进程的日志里在请求体发完以前没有这一行请求。
- 回滚到没有 `spark-console.service` 的发布：spark-release 停掉并 disable 管理后台，别的服务照常起。
- **【管理员本人】** OpenRouter 后台里，服务器用的那把钥匙设了硬额度（credit limit），数额不高于 `budget_usd`。预算闸门在查用量一直失败时会放行，只有这个硬额度兜底（第 4.3 节「预算」）。
- `spark-secrets.service` 在它的加固项下能跑 gcloud，也能读 `/etc/spark/keys.env`：`sudo systemctl start spark-secrets`，看 `journalctl -u spark-secrets`，`sudo stat -c '%U:%G %a' /run/spark/secrets.env` 是 `root:root 600`，再 `sudo rm -f /run/spark/secrets.env`。
- worker 自动重启（`Restart=on-failure`）时会再拉起一次 `spark-secrets`：`sudo systemctl kill -s KILL spark-worker`，看 `journalctl -u spark-secrets` 多了一次运行。
- worker 的地址限制生效：`sudo systemd-run --pty -p IPAddressDeny=169.254.0.0/16 -p IPAddressAllow=127.0.0.53/32 curl -m 5 http://169.254.169.254/` 要失败；或者看 worker 抓到内网地址的条目报连接错误。
- worker 能解析域名：`sudo journalctl -u spark-worker` 里没有解析失败。`/run/systemd/resolve/stub-resolv.conf` 存在。
- systemd-resolved 装上以后主机自己的 DNS 正常（`resolvectl status`，`getent hosts metadata.google.internal`）。
- `systemctl --version` 是 257 以上：接口单元和管理后台单元的 `PrivatePIDs=yes` 要它。
- 三个服务在加固下能起来：Python 3.15、ffmpeg、yt-dlp 不被 `SystemCallFilter=@system-service` 挡住。
- 访问日志里没有请求头，网址里没有查询串。`https://<你的域名>/` 回 404，`/api/v1/health` 回 200，有 HSTS 头，没有 `Server: Caddy`。
- `ss -ulpn` 里 Caddy 没有听 UDP 443。
- gcp/cloud-setup.sh 用到的 gcloud 输出格式（防火墙规则的 describe、资源策略列表）跟脚本的预期一致。不一致时脚本只报警告，不改资源。

## 项目负责人要做的事

这一节写给项目负责人（不是管理员）。

1. **开计费**：在统一付费的 Google Cloud 账号下建一个项目，开通计费。把项目 id 告诉管理员（项目 id 不是秘密，但不写进仓库）。
2. **买域名**：买域名，定一个子域名，告诉管理员。DNS 的 A 记录由管理员加；他没有 DNS 的权限，就由你照他给的 IP 加。
3. **给管理员授权**：在项目的 IAM 里给管理员的 Google 账号第 1.1 节列的角色。管理员换人时，收回旧账号的这些角色。
4. **钥匙**：在 OpenRouter 建一把只给服务器用的钥匙，在 OpenRouter 后台给它设硬额度（不高于每月预算 `budget_usd`，默认 500 美元）；准备转写 API 的钥匙。当面交给管理员，或者你本人照第 3.3 步放。不要经过聊天、邮件或仓库。
5. **定主机规格**：e2-standard-2、没有显卡（2026-12-03 已定不用显卡，`SPARK_ACCELERATOR` 留空）。
6. **定告警邮箱**：存活检查失败时发给谁。
7. **核对异地备份的范围**：快照存在 `eu` 多地区（欧盟境内，由 Google 定具体地区）。确认可以接受。
