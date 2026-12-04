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
| `scripts/gcp/release.sh` | 开发机 | 打包、经 IAP 上传、在主机上装好、切换到一个发布 |
| `scripts/gcp/rollback.sh` | 开发机 | 切回上一个（或指定的）发布 |
| `scripts/gcp/console-tunnel.sh` | 开发机 | 经 IAP 打开管理后台的隧道（本机 127.0.0.1:8781） |
| `scripts/gcp/status.sh` | 开发机 | 看主机、密钥、服务、健康检查（只读） |
| `scripts/gcp/gcp.sh` | 开发机 | gcp/ 下脚本共用的部分，不单独跑 |
| `scripts/ssh-tunnel.sh` | 开发机 | 用普通 `ssh -L` 打开管理后台的隧道（跟厂商无关） |
| `scripts/common.sh` | 开发机 | 开发机脚本共用的部分（预览、配置文件），不单独跑 |
| `scripts/host-install.sh` | 主机 | 首次安装：系统包、Python 3.15、用户、数据盘、目录、Caddy 的域名 |
| `scripts/host-release.sh` | 主机，装成 `/opt/spark/bin/spark-release` | 装发布、切换发布、重启服务 |
| `make-release.sh` | 开发机（release.sh 调它） | 用 `git archive` 打发布包 |
| `fetch-secrets` | 主机 `/opt/spark/bin/` | 取两把钥匙（钥匙文件或 Secret Manager），写 `/run/spark/secrets.env` |
| `backup-db` | 主机 `/opt/spark/bin/` | 用 SQLite 在线备份导出数据库 |
| `spark-api.service` | 主机 `/etc/systemd/system/` | 接口进程，只听 `127.0.0.1:8780`，不往外连 |
| `spark-worker.service` | 主机 `/etc/systemd/system/` | 处理进程。连不了元数据服务器和内网 |
| `spark-secrets.service` | 主机 `/etc/systemd/system/` | 给处理进程取钥匙（每次起 worker 前跑一遍） |
| `spark-db-backup.service`、`.timer` | 主机 `/etc/systemd/system/` | 每天 02:15（伦敦）导出数据库 |
| `Caddyfile` | 主机 `/etc/caddy/Caddyfile` | 只把 `/api/v1/*` 转给接口进程，其余 404 |

主机上的目录：

```
/opt/python3.15/                 自己编译的 Python 3.15
/opt/spark/
├── releases/<提交号前12位>/     每个发布一个目录（root 所有，spark 只读），带自己的 venv/
├── app -> releases/<…>          当前发布（软链接）
├── app.prev -> releases/<…>     上一个发布（回滚用）
└── bin/spark-release、fetch-secrets、backup-db
/etc/spark/keys.env              钥匙文件（不用 Secret Manager 时；root 0600）
/mnt/spark/                      数据盘，spark 所有，0700
/run/spark/secrets.env           给 worker 的钥匙（内存盘，root 0600，worker 起来以后就删）
```

## 1. 开始前要准备的

### 1.1 Google Cloud 权限

项目负责人在项目里给你的 Google 账号这些角色（见最后一节）：

- Compute Admin（`roles/compute.admin`）：主机、硬盘、IP、防火墙、快照。
- Service Account Admin（`roles/iam.serviceAccountAdmin`）和 Service Account User（`roles/iam.serviceAccountUser`）：建 `spark-vm`，把它绑到主机上。
- Project IAM Admin（`roles/resourcemanager.projectIamAdmin`）：给 `spark-vm` 写日志、写监控指标的权限。
- Secret Manager Admin（`roles/secretmanager.admin`）：建密钥、放钥匙。
- Monitoring Editor（`roles/monitoring.editor`）：存活检查和告警。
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

- OpenRouter 的钥匙：只给服务器用的那一把，带小额度。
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

下面的命令都在仓库根目录跑。每一步先不加 `--apply` 看一遍。

### 3.1 建云资源

```bash
cloud/deploy/scripts/gcp/cloud-setup.sh            # 预览
cloud/deploy/scripts/gcp/cloud-setup.sh --apply
```

它建这些（名字固定）：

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
sudo bash ~/spark-deploy/host-install.sh --domain <你的域名> \
  --data-device /dev/disk/by-id/google-spark-data --upstream-dns 169.254.169.254 --python-sha256 <SHA-256>
# 核对无误后在末尾加 --apply 再跑
```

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
8. Caddy：建日志目录；把域名写进 caddy 单元的附加配置。

主机上的脚本不调 gcloud，不连元数据服务器（上游 DNS 除外，那是 systemd-resolved 在连）。

### 3.6 装发布、第一次切换

回到开发机，再跑一次：

```bash
cloud/deploy/scripts/gcp/release.sh --apply HEAD
```

这次它在主机上装发布（解包、建虚拟环境、装依赖），再切换：放好 `fetch-secrets`、`backup-db`、五个 systemd 单元和 Caddyfile。数据根目录还没建，所以服务先不起。它打印第 3.7 步的命令。

不用 gcp/release.sh 时（比如换了云）：把 `make-release.sh` 打的包传到主机，在主机上跑 `sudo spark-release install <提交号前12位> --sha256 <包的SHA-256> --from <目录> --apply`，再跑 `sudo spark-release switch <提交号前12位> --apply`。

### 3.7 建数据根目录

在主机上，照第 3.6 步打印的命令跑（先预览，再加 `--apply`）。模型名写进 `/mnt/spark/cloud.json`，钥匙不写：

```bash
cd / && sudo -u spark /opt/spark/app/venv/bin/python /opt/spark/app/bin/spark-cloud admin --data-root /mnt/spark \
  init --domain <你的域名> --model '<模型名>' --max-items 5
```

Spark Cloud 暂不转写，不用给 `--asr-api-base`、`--asr-model`；给了也不出错，只提示一句「转写配置被忽略」，不写进 `cloud.json`。检查间隔默认 3600 秒，要改加 `--check-interval`。

以后在主机上跑管理命令，可以先定义一个简写：

```bash
spark_admin() { (cd / && sudo -u spark /opt/spark/app/venv/bin/python /opt/spark/app/bin/spark-cloud admin --data-root /mnt/spark "$@"); }
```

### 3.8 起服务

回到开发机，再跑一次 `gcp/release.sh --apply HEAD`。这次它起服务，并在主机上核对：本机 `http://127.0.0.1:8780/api/v1/health` 回 200，worker 在跑，钥匙文件 `/run/spark/secrets.env` 已删。最后从你的电脑访问 `https://<你的域名>/api/v1/health`。

证书第一次申请要一两分钟。访问失败就等一会儿，再跑 `gcp/status.sh --apply`。

### 3.9 【管理员本人】注册测试账号

在主机上发邀请码。邀请码只显示这一次，不要贴进聊天：

```bash
spark_admin invite create '<测试账号邮箱>'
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
spark_admin subscription add '<RSS 地址>' --kind podcast
spark_admin subscription list
spark_admin job list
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

它建存活检查 `spark-health`（每分钟探一次 `https://<你的域名>/api/v1/health`）、邮件通道 `spark-alert-email`、告警策略 `spark-health-failing`（连续 3 分钟失败就发邮件）。

**【管理员本人】** 告警邮箱会收到 Google 的验证邮件，你本人点确认，告警才会发。

这几条监控命令的参数名要跟当时的 gcloud 版本核对（未验证）。命令报错就在控制台里照同样的设置建；脚本再跑时会认出同名的资源并跳过。

### 3.12 第一次恢复演练

照第 4.5 节做一遍。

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
   - 有新迁移：先提醒你回滚的限制（见第 4.2 节），然后在主机上先导出一次数据库（backup-db；导出失败就不往下做），再停两个服务，打一个数据盘快照 `spark-data-before-<提交号前12位>`（已有同名的就不再打），最后切换。接口大约停 1 分钟。
   - 没有新迁移：直接切换。
4. 切换时先停 worker：当前这一条做完才退，最长 10 分钟。然后改链接、重装脚本和单元（内容变了才装）、重启服务、核对。

只想先装好、晚点再切：加 `--no-switch`。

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
- 还有一处：`cloud.json` 遇到不认识的项会报错。新版本加过配置项、又写进了 `cloud.json`，回滚到旧代码时也会起不来。回滚前先核对 `cloud.json` 里有没有旧代码不认识的项。

恢复升级前的数据库导出（只退数据库，文件不退）：

1. 在主机上停服务：`sudo systemctl stop spark-worker spark-api spark-db-backup.timer`。
2. 找到上线前那次导出：`sudo ls -lt /mnt/spark/db/backup | head`（release.sh 在停服务前刚导出过一份）。
3. 把现在的库挪开（不删）：`sudo -u spark mv /mnt/spark/db/spark.sqlite3 /mnt/spark/db/spark.sqlite3.after-<提交号前12位>`；同目录下的 `-wal`、`-shm` 文件一起挪开。
4. 拷回导出：`sudo -u spark cp /mnt/spark/db/backup/<导出文件> /mnt/spark/db/spark.sqlite3`。
5. 切回旧发布：`sudo /opt/spark/bin/spark-release switch <旧发布> --apply`。再 `sudo systemctl start spark-db-backup.timer`。

恢复数据盘快照（数据库和笔记库一起退到上线前那一刻）。这要卸盘、换盘，不写进脚本，你手动做：

1. 在主机上停服务：`sudo systemctl stop spark-worker spark-api spark-db-backup.timer`，再 `sudo umount /mnt/spark`。
2. 在开发机上卸下数据盘：`gcloud --project=<项目id> compute instances detach-disk spark-server --zone=europe-west2-a --disk=spark-data`。
3. 从上线前打的快照建新盘：`gcloud --project=<项目id> compute disks create spark-data-restored --zone=europe-west2-a --source-snapshot=spark-data-before-<提交号前12位> --type=pd-balanced`。
4. 挂上去：`gcloud --project=<项目id> compute instances attach-disk spark-server --zone=europe-west2-a --disk=spark-data-restored --device-name=spark-data`。设备名不变，文件系统的 UUID 跟快照一样，`/etc/fstab` 不用改。
5. 在主机上 `sudo mount /mnt/spark`，再 `sudo /opt/spark/bin/spark-release switch <旧发布> --apply`（这时库和旧代码一致，不会再拒绝）。再 `sudo systemctl start spark-db-backup.timer`。
6. 把快照计划挂到新盘（cloud-setup.sh 只认 `spark-data` 这个名字，不会替你挂）：`gcloud --project=<项目id> compute disks add-resource-policies spark-data-restored --zone=europe-west2-a --resource-policies=spark-data-daily`。
7. 旧盘 `spark-data` 留几天，确认无误后在控制台里删。警告：它跟新盘的文件系统 UUID 一样，不要把两块同时挂在一台主机上。

### 4.3 管理后台（第 2 步才有）

管理后台只听主机的 `127.0.0.1:8781`，不对外开端口。用隧道访问，两种都行：

```bash
# Google Cloud：经 IAP（主机的 22 端口只对 IAP 开）
cloud/deploy/scripts/gcp/console-tunnel.sh --apply                      # 本机 127.0.0.1:8781
cloud/deploy/scripts/gcp/console-tunnel.sh --apply --local-port 18781   # 8781 被占了就换一个

# 普通 ssh -L（主机的 22 端口对你开着时；跟厂商无关）
cloud/deploy/scripts/ssh-tunnel.sh --apply --target <用户名>@<主机地址>
```

隧道开着时命令不退出。浏览器打开 `http://127.0.0.1:8781/`，用完按 Ctrl-C。隧道只绑你本机的回环地址，同一网络里的别人连不上。普通 ssh 第一次连会问主机指纹，要跟主机上 `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` 的输出核对。

### 4.4 看状态和日志

开发机上：

```bash
cloud/deploy/scripts/gcp/status.sh --apply
```

它看主机状态、固定 IP、两条密钥有没有值、主机上的当前和上一个发布、四个服务的状态、数据盘用量、最近一次数据库导出、健康检查。

主机上：

```bash
systemctl status spark-api spark-worker caddy --no-pager
sudo journalctl -u spark-worker --since today --no-pager
sudo journalctl -u spark-secrets -n 20 --no-pager      # worker 起不来时先看这个
sudo journalctl -u spark-api -n 50 --no-pager
sudo journalctl -u caddy -n 50 --no-pager              # 证书
sudo tail -n 20 /var/log/caddy/spark-access.log        # 访问日志（不记请求头和查询串）
spark_admin job list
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

### 4.7 清理旧发布

`/opt/spark/releases` 留最近 5 个。删之前核对不是 `app` 和 `app.prev` 指着的那两个。脚本不删发布目录。

## 5. 安全设计要点

- **对公网只开 443。** 22 只对 IAP 开，其余入站一律拒。80 不开：证书走 TLS-ALPN 验证。
- **接口进程**只听 `127.0.0.1:8780`，`IPAddressDeny=any`，只能跟本机说话。它有自己的 PID 命名空间，读不到 worker 的环境变量。
- **处理进程（worker）连不了元数据服务器和内网。** 它要抓订阅链接，链接可能被人指到云主机的内网地址，比如元数据服务器 169.254.169.254（能拿到服务账号的令牌）。worker 单元用 `IPAddressDeny` 挡住这些网段：链路本地 169.254.0.0/16、内网 10.0.0.0/8、172.16.0.0/12、192.168.0.0/16、100.64.0.0/10、本机 127.0.0.0/8 和 0.0.0.0/8、IPv6 的 ::1、fc00::/7、fe80::/10。公网照常放行。按 IP 判断：域名解析成什么都一样挡，ffmpeg、yt-dlp 这些子进程也挡。
- **worker 只放行两个本机地址**：127.0.0.53（systemd-resolved）和 127.0.0.2（预留给以后的本机转写服务，暂未启用；启用后听 `127.0.0.2:<转写端口>`）。`IPAddressAllow` 只认地址不认端口，放行 127.0.0.1 就等于放行接口进程和管理后台，所以转写服务单独用 127.0.0.2。
- **DNS**：GCE 默认的 DNS 就是 169.254.169.254，已经被挡。所以 worker 看到的 `/etc/resolv.conf` 换成 systemd-resolved 的那份（`nameserver 127.0.0.53`）；systemd-resolved 不受限制，替它去问上游。
- **取钥匙拆成单独的单元 `spark-secrets.service`。** `IPAddressDeny` 对整个单元生效，原来的 `ExecStartPre=+` 也会被挡住，而 gcloud 要连元数据服务器拿身份。所以取钥匙放进一个没有地址限制的 oneshot 单元，worker 用 `Requires=` 加 `After=` 依赖它：每次起 worker（含自动重启）都先取一遍，取不到 worker 就不起。用钥匙文件时它不联网。
- **钥匙**只在 Secret Manager（或 `/etc/spark/keys.env`）、`/run/spark/secrets.env`（root 0600，worker 起来就删）和 worker 进程的内存里。worker 读完就从自己的环境变量里删掉。
- **主机上不放 git，也不放部署钥匙。** 代码是开发机打好的包，主机上核对 SHA-256 才装。

## 6. 要在主机上核对的（都还没有验证）

- `systemd-analyze verify` 五个单元文件不报错（`spark-release switch` 会跑）。
- `caddy validate` 通过（`spark-release switch` 用 caddy 用户跑）。Debian 13 的 caddy 版本支持 Caddyfile 里的每一条写法（要 2.6 以上）。
- `spark-secrets.service` 在它的加固项下能跑 gcloud，也能读 `/etc/spark/keys.env`：`sudo systemctl start spark-secrets`，看 `journalctl -u spark-secrets`，`sudo stat -c '%U:%G %a' /run/spark/secrets.env` 是 `root:root 600`，再 `sudo rm -f /run/spark/secrets.env`。
- worker 自动重启（`Restart=on-failure`）时会再拉起一次 `spark-secrets`：`sudo systemctl kill -s KILL spark-worker`，看 `journalctl -u spark-secrets` 多了一次运行。
- worker 的地址限制生效：`sudo systemd-run --pty -p IPAddressDeny=169.254.0.0/16 -p IPAddressAllow=127.0.0.53/32 curl -m 5 http://169.254.169.254/` 要失败；或者看 worker 抓到内网地址的条目报连接错误。
- worker 能解析域名：`sudo journalctl -u spark-worker` 里没有解析失败。`/run/systemd/resolve/stub-resolv.conf` 存在。
- systemd-resolved 装上以后主机自己的 DNS 正常（`resolvectl status`，`getent hosts metadata.google.internal`）。
- `systemctl --version` 是 257 以上：接口单元的 `PrivatePIDs=yes` 要它。
- 两个服务在加固下能起来：Python 3.15、ffmpeg、yt-dlp 不被 `SystemCallFilter=@system-service` 挡住。
- 访问日志里没有请求头，网址里没有查询串。`https://<你的域名>/` 回 404，`/api/v1/health` 回 200，有 HSTS 头，没有 `Server: Caddy`。
- `ss -ulpn` 里 Caddy 没有听 UDP 443。
- gcp/cloud-setup.sh 用到的 gcloud 输出格式（防火墙规则的 describe、资源策略列表）跟脚本的预期一致。不一致时脚本只报警告，不改资源。

## 项目负责人要做的事

这一节写给项目负责人（不是管理员）。

1. **开计费**：在统一付费的 Google Cloud 账号下建一个项目，开通计费。把项目 id 告诉管理员（项目 id 不是秘密，但不写进仓库）。
2. **买域名**：买域名，定一个子域名，告诉管理员。DNS 的 A 记录由管理员加；他没有 DNS 的权限，就由你照他给的 IP 加。
3. **给管理员授权**：在项目的 IAM 里给管理员的 Google 账号第 1.1 节列的角色。管理员换人时，收回旧账号的这些角色。
4. **钥匙**：在 OpenRouter 建一把只给服务器用的钥匙，设一个小额度；准备转写 API 的钥匙。当面交给管理员，或者你本人照第 3.3 步放。不要经过聊天、邮件或仓库。
5. **定主机规格**：e2-standard-2、没有显卡（2026-12-03 已定不用显卡，`SPARK_ACCELERATOR` 留空）。
6. **定告警邮箱**：存活检查失败时发给谁。
7. **核对异地备份的范围**：快照存在 `eu` 多地区（欧盟境内，由 Google 定具体地区）。确认可以接受。
