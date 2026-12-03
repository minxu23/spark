# Spark Server 部署文档（云端第 1 步）

这份文档把 `docs/云端第1步方案.md` 第 9.2 节写成一步一步的命令。

- 标 **【用户】** 的步骤要用户本人做：涉及付费、身份、钥匙、邀请码。别的步骤由开发做。
- 文件里没有任何钥匙、令牌、真实域名、项目 id、邮箱。下面的命令一律用占位符，动手时换成真的。
- 这里的命令是清单，第 8 批没有执行过任何一条。标「未验证」的地方，第 9 批照着做时要核对。

## 0. 这个目录里的文件

| 文件 | 放到主机上哪里 | 做什么 |
|---|---|---|
| `make-release.sh` | 不上主机，只在开发机上用 | 用 `git archive` 打发布包 |
| `fetch-secrets` | `/opt/spark/bin/fetch-secrets`（root:root 0755） | 从 Secret Manager 取两条密钥，写 `/run/spark/secrets.env` |
| `backup-db` | `/opt/spark/bin/backup-db`（root:root 0755） | 用 SQLite 在线备份导出数据库 |
| `spark-api.service` | `/etc/systemd/system/` | 接口进程，只听 `127.0.0.1:8780` |
| `spark-worker.service` | `/etc/systemd/system/` | 处理进程，启动前取钥匙 |
| `spark-db-backup.service`、`spark-db-backup.timer` | `/etc/systemd/system/` | 每天 02:15（伦敦）导出数据库 |
| `Caddyfile` | `/etc/caddy/Caddyfile` | 只把 `/api/v1/*` 转给接口进程，其余 404 |

主机上的目录：

```
/opt/python3.15/                 自己编译的 Python 3.15（第 5 节）
/opt/spark/
├── releases/<提交号前12位>/     每个发布一个目录（root 所有，spark 只读）
│   ├── bin/ cloud/ core/ apps/ requirements.txt
│   └── venv/                    这个发布自己的虚拟环境
├── app -> releases/<提交号前12位>     当前版本（软链接）
├── app.prev -> releases/<…>     上一个版本（软链接，回滚用）
└── bin/fetch-secrets、bin/backup-db
/mnt/spark/                      数据盘（方案第 6 节），spark 所有，0700
/run/spark/secrets.env           钥匙（内存盘，root 0600，worker 停掉就删）
```

## 1. 占位符

下面的命令先在开发机的终端里设这几个变量（只在当前终端里，不写进文件）：

```bash
PROJECT='<项目id>'
REGION='europe-west2'
ZONE='europe-west2-a'
DOMAIN='<你的域名>'          # 例如 spark.<你的根域名>，不带 https://
ALERT_EMAIL='<告警邮箱>'
VM='spark-server'
SA="spark-vm@${PROJECT}.iam.gserviceaccount.com"
```

主机上的命令里也用到 `DOMAIN`。登上主机后同样设一次。

## 2. 准备

1. **【用户】** 在统一付费的 Google Cloud 账号下建项目，开通计费。把项目 id 告诉开发（项目 id 不是秘密，但不写进仓库）。
2. **【用户】** 买域名，定子域名。
3. **【用户】** 在 OpenRouter 建一把只给服务器用的钥匙，设一个小额度。准备转写 API 的钥匙。钥匙先留在自己手里，第 4 节第 12 步本人放进 Secret Manager。
4. **【用户】** 给开发的身份授权：项目里 Compute、Secret Manager、Monitoring、IAP 的管理权限。或者由用户本人照这份文档执行下面的 gcloud 命令。

开 API（一次）：

```bash
gcloud config set project "$PROJECT"
gcloud services enable compute.googleapis.com secretmanager.googleapis.com \
  monitoring.googleapis.com iap.googleapis.com oslogin.googleapis.com
```

## 3. 建资源

5. 建服务账号 `spark-vm`，只给写日志、写监控指标的权限：

   ```bash
   gcloud iam service-accounts create spark-vm --display-name="Spark Server VM"
   gcloud projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:${SA}" --role=roles/logging.logWriter
   gcloud projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:${SA}" --role=roles/monitoring.metricWriter
   ```

6. 建固定外网 IP：

   ```bash
   gcloud compute addresses create spark-ip --region="$REGION"
   gcloud compute addresses describe spark-ip --region="$REGION" --format='value(address)'
   ```

7. **【用户】** 在域名的 DNS 里加一条 A 记录：`<你的域名>` 指到上一步显示的 IP。

8. 防火墙（结果：对公网只开 443，80 不开，22 只对 IAP 开）：

   ```bash
   # 443：来源任意，只到带 spark-server 标签的主机
   gcloud compute firewall-rules create spark-allow-https \
     --network=default --direction=INGRESS --action=ALLOW \
     --rules=tcp:443 --source-ranges=0.0.0.0/0 --target-tags=spark-server

   # 22：来源只限 Google IAP 的网段（SSH 走 IAP 隧道）
   gcloud compute firewall-rules create spark-allow-iap-ssh \
     --network=default --direction=INGRESS --action=ALLOW \
     --rules=tcp:22 --source-ranges=35.235.240.0/20 --target-tags=spark-server

   # 删掉默认网络里的默认规则：22、3389、ICMP 对公网开着；internal 对整个内网开全部端口
   gcloud compute firewall-rules delete default-allow-ssh default-allow-rdp default-allow-icmp default-allow-internal

   # 核对：只剩上面两条
   gcloud compute firewall-rules list --format='table(name,sourceRanges.list(),allowed[].map().firewall_rule().list(),targetTags.list())'
   ```

   IAP 隧道要求登录的人有 `roles/iap.tunnelResourceAccessor`，OS Login 要求有 `roles/compute.osAdminLogin`。

9. 建云主机：

   ```bash
   gcloud compute images describe-from-family debian-13 --project=debian-cloud --format='value(name)'   # 核对镜像名

   gcloud compute instances create "$VM" --zone="$ZONE" \
     --machine-type=e2-standard-2 \
     --image-family=debian-13 --image-project=debian-cloud \
     --boot-disk-size=20GB --boot-disk-type=pd-balanced \
     --address=spark-ip \
     --service-account="$SA" --scopes=cloud-platform \
     --tags=spark-server \
     --shielded-secure-boot --shielded-vtpm --shielded-integrity-monitoring \
     --metadata=enable-oslogin=TRUE,block-project-ssh-keys=TRUE
   ```

   `--scopes=cloud-platform` 只是放开范围，实际能做什么由服务账号的 IAM 权限管（第 5、11 步）。

10. 建数据盘，挂上去：

    ```bash
    gcloud compute disks create spark-data --zone="$ZONE" --size=50GB --type=pd-balanced
    gcloud compute instances attach-disk "$VM" --zone="$ZONE" --disk=spark-data --device-name=spark-data
    ```

    登上主机（以后都这样登）：

    ```bash
    gcloud compute ssh "$VM" --zone="$ZONE" --tunnel-through-iap
    ```

    在主机上格式化、挂载。警告：`mkfs` 会清空这块盘，先核对设备名是 `google-spark-data`。

    ```bash
    ls -l /dev/disk/by-id/google-spark-data
    sudo mkfs.ext4 -m 0 -E lazy_itable_init=0,lazy_journal_init=0,discard /dev/disk/by-id/google-spark-data
    # 挂载点本身 000：盘没挂上时谁也写不进去
    sudo install -d -o root -g root -m 000 /mnt/spark
    UUID="$(sudo blkid -s UUID -o value /dev/disk/by-id/google-spark-data)"
    echo "UUID=${UUID} /mnt/spark ext4 defaults,nofail,nodev,nosuid,noexec,discard 0 2" | sudo tee -a /etc/fstab
    sudo systemctl daemon-reload
    sudo mount /mnt/spark
    findmnt /mnt/spark
    ```

## 4. 钥匙

11. 建两条空的密钥，只给 `spark-vm` 读这两条（绑在密钥上，不绑在项目上）：

    ```bash
    for s in spark-openrouter-key spark-asr-key; do
      gcloud secrets create "$s" --replication-policy=user-managed --locations="$REGION"
      gcloud secrets add-iam-policy-binding "$s" --member="serviceAccount:${SA}" --role=roles/secretmanager.secretAccessor
    done
    ```

12. **【用户】** 把两把钥匙的值放进去。本人在自己的终端里做，或在控制台里粘贴。不经过聊天、不经过仓库、不写进任何文件。终端里这样做，钥匙不回显、不进命令历史：

    ```bash
    read -rs -p 'OpenRouter 钥匙：' K; echo
    printf '%s' "$K" | gcloud secrets versions add spark-openrouter-key --data-file=-
    read -rs -p '转写 API 钥匙：' K; echo
    printf '%s' "$K" | gcloud secrets versions add spark-asr-key --data-file=-
    unset K
    ```

    钥匙里只能有字母、数字和 `. _ ~ + / = -`。别的字符 `fetch-secrets` 会拒（它们在 systemd 的环境文件里有特殊含义）。
    两条都要有版本，worker 才起得来。暂时不用转写：在 `cloud.json` 里不写 `asr_api_base`，但 `spark-asr-key` 仍要放一个值（`fetch-secrets` 两条都取）。

## 5. 装软件

13. 系统更新，装依赖，设时区：

    ```bash
    sudo apt-get update && sudo apt-get -y upgrade
    sudo apt-get install -y ffmpeg caddy sqlite3 ca-certificates
    sudo timedatectl set-timezone Europe/London
    caddy version     # 记下版本。Caddyfile 用到的写法要 2.6 以上
    ```

    Debian 的 caddy 包装完会马上起一个默认站点（听 80）。防火墙不开 80，外面连不上。第 19 步换成我们的配置。

    **Python 3.15：从 python.org 的源码编译到 `/opt/python3.15`。**

    理由：
    - Debian 13 自带的是 3.13，比开发机的 3.15 低。项目只在 3.15 上跑全量测试。
    - 不加第三方 apt 源（deadsnakes 只给 Ubuntu；别的源要多信一家）。
    - 不用别人编好的二进制（如 python-build-standalone）：多信一家，而且它的 SQLite、OpenSSL 跟系统的不是同一份，系统安全更新管不到。
    - 源码编译用的是 Debian 自己的 OpenSSL、SQLite、zlib，跟着 `apt upgrade` 拿安全更新。
    - 装到单独的前缀，用 `make altinstall`：不碰系统的 `/usr/bin/python3`（apt 和 gcloud 要用它）。
    - 代价：编译一次 20 到 40 分钟（e2-standard-2，开了优化）；Python 自己的安全更新要手动重编。

    在开发机上下载并核对（版本跟开发机的 `python3 -V` 一致）：

    ```bash
    PY_VER=3.15.2
    curl -fLO "https://www.python.org/ftp/python/${PY_VER}/Python-${PY_VER}.tgz"
    shasum -a 256 "Python-${PY_VER}.tgz"
    # 跟 python.org 上这个版本发布页「Files」表里的 SHA-256 逐字核对，对不上就删掉重下
    gcloud compute scp --zone="$ZONE" --tunnel-through-iap "Python-${PY_VER}.tgz" "$VM":~/
    ```

    在主机上编译（用自己的账号编，只有安装那一步用 sudo）：

    ```bash
    PY_VER=3.15.2
    sudo apt-get install -y build-essential pkg-config libssl-dev libsqlite3-dev libffi-dev zlib1g-dev \
      libbz2-dev liblzma-dev libreadline-dev libncurses-dev uuid-dev libgdbm-dev libzstd-dev libexpat1-dev libmpdec-dev
    # libmpdec-dev 如果 apt 找不到，去掉它重来（Python 会用自带的那份）
    tar -xzf "Python-${PY_VER}.tgz" && cd "Python-${PY_VER}"
    ./configure --prefix=/opt/python3.15 --enable-optimizations --with-lto --with-ensurepip=install
    make -j"$(nproc)"
    # 看输出最后几行：「Failed to build these modules」「Could not build the ssl module」这类要先解决
    sudo make altinstall
    /opt/python3.15/bin/python3.15 -V
    /opt/python3.15/bin/python3.15 -c 'import ssl, sqlite3, ctypes, lzma, bz2, zlib, decimal, uuid, readline; print(ssl.OPENSSL_VERSION, sqlite3.sqlite_version)'
    cd ~ && rm -rf "Python-${PY_VER}" "Python-${PY_VER}.tgz"
    ```

    SQLite 要 3.37 以上（表用了 STRICT）。Debian 13 的版本够（未验证，看上面打印的版本）。

    以后 Python 出安全更新：同样的步骤编新版本，装到同一个前缀，再给每个在用的发布重建虚拟环境（第 15 步）。

14. 建系统用户 `spark`（不能登录），数据盘归它：

    ```bash
    sudo useradd --system --user-group --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin spark
    sudo chown spark:spark /mnt/spark
    sudo chmod 0700 /mnt/spark
    sudo install -d -o root -g root -m 0755 /opt/spark /opt/spark/releases /opt/spark/bin
    ```

## 6. 放代码

15. **做法：在开发机上打包，经 IAP 传上去，解到 `/opt/spark/releases/<提交号前12位>`，再把 `/opt/spark/app` 软链接指过去。** 主机上不放 git，也不放任何部署钥匙。

    在开发机上（仓库里，只读）：

    ```bash
    REL_DIR="$(mktemp -d)"
    cloud/deploy/make-release.sh <提交> "$REL_DIR"
    # 输出提交号、包的位置、SHA-256。包名是 spark-<提交号前12位>.tar.gz
    REL=<提交号前12位>
    gcloud compute scp --zone="$ZONE" --tunnel-through-iap \
      "$REL_DIR/spark-${REL}.tar.gz" "$REL_DIR/spark-${REL}.tar.gz.sha256" "$VM":~/
    ```

    在主机上装这个发布（还不切换，正在跑的服务不受影响）：

    ```bash
    REL=<提交号前12位>
    D="/opt/spark/releases/${REL}"
    cd ~ && sha256sum -c "spark-${REL}.tar.gz.sha256"
    sudo mkdir "$D"                       # 已经有这个目录就会停下：不覆盖已装的发布
    sudo tar -xzf "spark-${REL}.tar.gz" -C "$D" --strip-components=1 --no-same-owner
    sudo /opt/python3.15/bin/python3.15 -m venv "$D/venv"
    sudo "$D/venv/bin/pip" install --no-cache-dir --root-user-action=ignore -r "$D/requirements.txt"
    sudo "$D/venv/bin/python" -m compileall -q "$D"
    sudo chown -R root:root "$D" && sudo chmod -R go-w "$D"
    rm -f "spark-${REL}.tar.gz" "spark-${REL}.tar.gz.sha256"
    ```

    切换到这个发布（`mv -T` 是一次改名，软链接不会有「不在」的一刻）：

    ```bash
    if [ -L /opt/spark/app ]; then sudo ln -sfn "$(readlink /opt/spark/app)" /opt/spark/app.prev; fi
    sudo ln -sfn "releases/${REL}" /opt/spark/app.new
    sudo mv -T /opt/spark/app.new /opt/spark/app
    readlink /opt/spark/app /opt/spark/app.prev
    ```

    装两个 root 跑的脚本（每次发布都重装一次，跟当前版本保持一致）：

    ```bash
    sudo install -o root -g root -m 0755 /opt/spark/app/cloud/deploy/fetch-secrets /opt/spark/bin/fetch-secrets
    sudo install -o root -g root -m 0755 /opt/spark/app/cloud/deploy/backup-db /opt/spark/bin/backup-db
    ```

    管理命令的写法（以后都这样用；`--data-root` 写在 `admin` 后面）：

    ```bash
    spark_admin() { (cd / && sudo -u spark /opt/spark/app/venv/bin/python /opt/spark/app/bin/spark-cloud admin --data-root /mnt/spark "$@"); }
    ```

16. 建数据根目录（先预览，再 `--apply`）。模型名、转写地址、模型名写进 `cloud.json`，钥匙不写：

    ```bash
    spark_admin init --domain "$DOMAIN" --model '<模型名>' --asr-api-base '<转写地址>' --asr-model '<转写模型名>' --max-items 5
    # 看清要建的目录和权限，再加 --apply
    spark_admin init --domain "$DOMAIN" --model '<模型名>' --asr-api-base '<转写地址>' --asr-model '<转写模型名>' --max-items 5 --apply
    sudo ls -la /mnt/spark
    ```

    暂时不转写就不写 `--asr-api-base`、`--asr-model`。检查间隔默认 3600 秒，要改加 `--check-interval`。

## 7. 服务

17. 取钥匙的脚本已在第 15 步装到 `/opt/spark/bin/fetch-secrets`。先手动跑一次，核对权限能读到。警告：不要 `cat` 这个文件，不要把内容贴到任何地方。

    ```bash
    sudo /opt/spark/bin/fetch-secrets
    sudo stat -c '%U:%G %a %n' /run/spark /run/spark/secrets.env    # 要是 root:root 700 和 root:root 600
    sudo cut -d= -f1 /run/spark/secrets.env                        # 只看变量名，不看值
    sudo rm -f /run/spark/secrets.env
    ```

18. 放 systemd 单元，先核对语法：

    ```bash
    for f in spark-api.service spark-worker.service spark-db-backup.service spark-db-backup.timer; do
      sudo install -o root -g root -m 0644 "/opt/spark/app/cloud/deploy/$f" /etc/systemd/system/
    done
    sudo systemctl daemon-reload
    sudo systemd-analyze verify /etc/systemd/system/spark-api.service /etc/systemd/system/spark-worker.service \
      /etc/systemd/system/spark-db-backup.service /etc/systemd/system/spark-db-backup.timer
    sudo systemd-analyze security spark-api.service spark-worker.service   # 看加固的打分，只参考
    ```

    两个单元的共同点（方案 9.2 节第 18 步）：`User=spark`、`WorkingDirectory=/opt/spark/app`、
    `SPARK_CLOUD_DATA=/mnt/spark`、`TZ=Europe/London`、`PYTHONUNBUFFERED=1`、`Restart=on-failure`、`RestartSec=5`、
    `NoNewPrivileges`、`ProtectSystem=strict`、`ReadWritePaths=/mnt/spark`、`PrivateTmp`、`ProtectHome`，另加了一批加固。
    数据盘没挂上时两个单元都不起（`RequiresMountsFor`、`AssertPathIsMountPoint`）。
    接口单元没有钥匙文件，并且有自己的 PID 命名空间（看不到 worker 的环境变量）。
    处理单元用 `ExecStartPre=+/opt/spark/bin/fetch-secrets` 取钥匙，进程起来以后和停掉以后都删掉钥匙文件。

19. 放 Caddy 配置。域名不写进 `Caddyfile`，由 caddy 单元的附加配置给：

    ```bash
    sudo install -o root -g root -m 0644 /opt/spark/app/cloud/deploy/Caddyfile /etc/caddy/Caddyfile
    sudo install -d -o caddy -g caddy -m 0750 /var/log/caddy
    sudo install -d -m 0755 /etc/systemd/system/caddy.service.d
    # ExecReload= 清空：Caddyfile 关了管理接口，reload 用不了，改配置一律 restart
    printf '[Service]\nEnvironment=SPARK_DOMAIN=%s\nExecReload=\n' "$DOMAIN" | sudo tee /etc/systemd/system/caddy.service.d/spark.conf >/dev/null
    sudo systemctl daemon-reload
    sudo -u caddy SPARK_DOMAIN="$DOMAIN" caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
    ```

    `caddy validate` 用 caddy 用户跑：用 root 跑会以 root 身份建日志文件，之后 caddy 进程写不进去。

20. 启动，设成开机自启：

    ```bash
    sudo systemctl restart caddy
    sudo systemctl enable --now spark-api.service spark-worker.service spark-db-backup.timer
    systemctl status spark-api spark-worker caddy --no-pager
    curl -fsS -H "Host: ${DOMAIN}" http://127.0.0.1:8780/api/v1/health        # 本机直连接口
    sudo journalctl -u caddy -n 50 --no-pager                                   # 看证书申请到了没有
    ```

    从开发机核对（第 9 批的验收会再扫一遍端口）：

    ```bash
    curl -sS -o /dev/null -w '%{http_code}\n' "https://${DOMAIN}/"                 # 要 404
    curl -fsS "https://${DOMAIN}/api/v1/health"                                   # 要 {"ok": true}
    curl -sSI "https://${DOMAIN}/api/v1/health" | grep -i strict-transport-security
    ```

## 8. 账号和订阅

21. 发邀请码，注册测试账号。

    **【用户】** 本人登上主机发邀请码。邀请码只显示这一次，不要贴到聊天里：

    ```bash
    spark_admin invite create '<测试账号邮箱>'
    ```

    **【用户】** 在自己的电脑上注册。密码和邀请码用 `read -s` 读，不回显、不进命令历史、不出现在命令行参数里：

    ```bash
    read -r  -p '邮箱：' SPARK_EMAIL
    read -rs -p '邀请码：' SPARK_CODE; echo
    read -rs -p '密码：' SPARK_PW; echo
    export SPARK_EMAIL SPARK_CODE SPARK_PW
    python3 -c 'import json, os; print(json.dumps({"invite_code": os.environ["SPARK_CODE"], "email": os.environ["SPARK_EMAIL"], "password": os.environ["SPARK_PW"], "device_name": "curl"}))' \
      | curl -sS -H 'Content-Type: application/json' --data-binary @- "https://${DOMAIN}/api/v1/auth/register"
    unset SPARK_EMAIL SPARK_CODE SPARK_PW
    ```

    回的 JSON 里有令牌。它只显示在你自己的终端里，不要贴到聊天里。登录用 `/api/v1/auth/login`，写法同上（不要 `invite_code`）。

22. 加两三个公共订阅（先选有 RSS 的），立刻检查一次：

    ```bash
    spark_admin subscription add '<RSS 地址>' --kind podcast
    spark_admin subscription list
    spark_admin job list                     # 没有 running 的任务
    sudo systemctl restart spark-worker      # worker 一起来就先检查一轮
    sudo journalctl -u spark-worker -f
    ```

    `spark_admin subscription check` 只检查、列出新内容，不处理，也不要钥匙，可以用来排查一个订阅能不能抓。处理只由 worker 做：要马上处理，跑 `sudo systemctl restart spark-worker`。重启时 worker 先停在两个条目之间（SIGTERM），起来以后先跑一轮。

## 9. 备份和监控

23. 快照计划。存储位置用多地区 `eu`：

    ```bash
    # 数据盘：每天 03:00 UTC，保留 14 天
    gcloud compute resource-policies create snapshot-schedule spark-data-daily \
      --region="$REGION" --daily-schedule --start-time=03:00 \
      --max-retention-days=14 --on-source-disk-delete=keep-auto-snapshots \
      --storage-location=eu
    gcloud compute disks add-resource-policies spark-data --zone="$ZONE" --resource-policies=spark-data-daily

    # 系统盘：每周日 04:00 UTC，保留 28 天（4 份）
    gcloud compute resource-policies create snapshot-schedule spark-boot-weekly \
      --region="$REGION" --weekly-schedule=sunday --start-time=04:00 \
      --max-retention-days=28 --on-source-disk-delete=keep-auto-snapshots \
      --storage-location=eu
    gcloud compute disks add-resource-policies "$VM" --zone="$ZONE" --resource-policies=spark-boot-weekly
    ```

24. 每天导出数据库的定时器在第 20 步已经开了（02:15 伦敦时间，比快照早 45 分钟到 1 小时 45 分钟）。核对：

    ```bash
    systemctl list-timers spark-db-backup.timer --no-pager
    sudo systemctl start spark-db-backup.service
    sudo journalctl -u spark-db-backup -n 5 --no-pager
    sudo ls -la /mnt/spark/db/backup
    ```

    导出用 SQLite 的在线备份（`.backup`），不直接拷库文件。副本 0600，保留 14 天，跟着数据盘快照走。

25. 每周异地导出：**不另建存储桶，用快照的多地区存储位置 `eu`。**
    第 23 步两个快照计划都写了 `--storage-location=eu`。多地区位置的快照分散存在欧盟的不止一个地区，伦敦这个地区整个出事也取得回来。
    这样就满足方案第 6 节「另一个地区有一份」，而且是每天一份，比每周一次还勤。
    代价：多地区存储比单地区贵一点；具体放在欧盟哪几个地区由 Google 定，不能指定。
    **【用户】** 核对 `eu` 这个范围可以接受（方案第 13 节第 7 项「异地导出的地区」）。

26. 存活检查：每分钟探一次 `https://<你的域名>/api/v1/health`，连续失败发邮件。**【用户】** 给收件邮箱，收到验证邮件后本人点确认。

    ```bash
    gcloud monitoring uptime create spark-health \
      --resource-type=uptime-url --resource-labels=host="$DOMAIN",project_id="$PROJECT" \
      --protocol=https --port=443 --path=/api/v1/health --validate-ssl=true \
      --period=1 --timeout=10 --status-codes=200 \
      --matcher-type=contains-string --matcher-content='"ok"'
    gcloud monitoring uptime list-configs --format='value(name)'     # 记下检查 id（最后一段）

    gcloud beta monitoring channels create --display-name='Spark 告警' --type=email \
      --channel-labels=email_address="$ALERT_EMAIL"
    gcloud beta monitoring channels list --format='value(name)'      # 记下通道名
    ```

    告警策略（把 `<检查id>`、`<通道名>` 换成上面记下的）：

    ```bash
    cat > /tmp/spark-uptime-alert.json <<'JSON'
    {
      "displayName": "Spark 存活检查失败",
      "combiner": "OR",
      "conditions": [{
        "displayName": "health 连续 3 分钟失败",
        "conditionThreshold": {
          "filter": "metric.type=\"monitoring.googleapis.com/uptime_check/check_passed\" AND resource.type=\"uptime_url\" AND metric.label.check_id=\"<检查id>\"",
          "comparison": "COMPARISON_GT",
          "thresholdValue": 1,
          "duration": "180s",
          "aggregations": [{
            "alignmentPeriod": "60s",
            "perSeriesAligner": "ALIGN_NEXT_OLDER",
            "crossSeriesReducer": "REDUCE_COUNT_FALSE",
            "groupByFields": ["resource.label.*"]
          }],
          "trigger": {"count": 1}
        }
      }],
      "notificationChannels": ["<通道名>"]
    }
    JSON
    gcloud alpha monitoring policies create --policy-from-file=/tmp/spark-uptime-alert.json
    rm -f /tmp/spark-uptime-alert.json
    ```

    这几条命令的参数名要按当时的 gcloud 版本核对（未验证）。命令对不上就在控制台里建，设置照上面。

27. 恢复演练：从快照建一块新盘，挂到一台临时主机上核对，完了删掉。

    ```bash
    gcloud compute snapshots list --filter="sourceDisk~spark-data" --sort-by=~creationTimestamp --limit=3
    SNAP=<快照名>
    gcloud compute disks create spark-restore-test --zone="$ZONE" --source-snapshot="$SNAP" --type=pd-balanced
    # 临时主机：没有外网 IP（外面连不上），只能经 IAP 登
    gcloud compute instances create spark-restore-vm --zone="$ZONE" --machine-type=e2-small \
      --image-family=debian-13 --image-project=debian-cloud --no-address --tags=spark-server \
      --no-service-account --no-scopes --metadata=enable-oslogin=TRUE \
      --disk=name=spark-restore-test,device-name=spark-restore-test,mode=ro
    gcloud compute ssh spark-restore-vm --zone="$ZONE" --tunnel-through-iap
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

    在正式主机上跑同样的 `find … | wc -l` 和 `sha256sum`，对比结果（快照之后新处理的文件会多出来，老文件的指纹要一样）。然后删掉临时资源：

    ```bash
    gcloud compute instances delete spark-restore-vm --zone="$ZONE"
    gcloud compute disks delete spark-restore-test --zone="$ZONE"
    ```

## 10. 更新和回滚（方案 9.3 节）

**更新**

1. 开发机上打新包、传上去、在主机上装好（第 15 步的前两段）。这时还没切换。
2. 看有没有任务在跑：`spark_admin job list`。有 `running` 的就等它跑完。
3. 停 worker：`sudo systemctl stop spark-worker`。
4. 这次更新带数据库迁移（`cloud/db/migrations/` 有新文件）：把接口进程也停掉，写盘，再手动打一个数据盘快照。
   这样快照的时间点就是停服的时间点，回滚时不丢东西。接口大约停 1 分钟。

   ```bash
   sudo systemctl stop spark-api
   sync
   gcloud compute disks snapshot spark-data --zone="$ZONE" --snapshot-names="spark-data-before-<提交号前12位>" --storage-location=eu
   ```

5. 切换软链接，重装两个脚本，再起服务：

   ```bash
   # 第 15 步「切换到这个发布」和「装两个 root 跑的脚本」两段
   sudo systemctl restart spark-api          # 接口进程启动时把数据库迁移到最新
   sudo systemctl start spark-worker
   systemctl status spark-api spark-worker --no-pager
   curl -fsS "https://${DOMAIN}/api/v1/health"
   ```

6. 单元文件、Caddyfile 有改动时，照第 18、19 步重装，`daemon-reload`，再重启对应的服务。
7. 不在主机上直接改代码。

**回滚（没动过数据库）**

把软链接指回上一个版本，重装两个脚本，再重启两个服务：

```bash
PREV="$(readlink /opt/spark/app.prev)"; echo "$PREV"     # 例如 releases/<上一个提交号前12位>
sudo systemctl stop spark-worker
sudo ln -sfn "$PREV" /opt/spark/app.new
sudo mv -T /opt/spark/app.new /opt/spark/app
sudo install -o root -g root -m 0755 /opt/spark/app/cloud/deploy/fetch-secrets /opt/spark/bin/fetch-secrets
sudo install -o root -g root -m 0755 /opt/spark/app/cloud/deploy/backup-db /opt/spark/bin/backup-db
sudo systemctl restart spark-api
sudo systemctl start spark-worker
```

旧版本的目录和它的虚拟环境都还在，所以回滚不用联网、不用重装依赖。
回滚不会自动退回单元文件和 Caddyfile。新版本改过它们时，从 `/opt/spark/app`（这时已经指着旧版本）照第 18、19 步重装，`daemon-reload`，再重启。
退错了（旧代码遇到比自己新的库）：接口进程启动时迁移会报错停下，不会带着错的表跑。这时照下面「动过数据库」做。`app.prev` 只记上一个版本；要退到更早的，直接 `ls /opt/spark/releases` 选一个目录。

**回滚（动过数据库）**

迁移只往前走。旧代码配新表的结果没验证过，所以要连数据一起退：

1. 停两个服务和导出定时器：`sudo systemctl stop spark-worker spark-api spark-db-backup.timer`。
2. 卸下数据盘：`sudo umount /mnt/spark`，再 `gcloud compute instances detach-disk "$VM" --zone="$ZONE" --disk=spark-data`。
3. 从更新前打的快照建新盘：`gcloud compute disks create spark-data-restored --zone="$ZONE" --source-snapshot=spark-data-before-<提交号前12位> --type=pd-balanced`。
4. 挂上去：`gcloud compute instances attach-disk "$VM" --zone="$ZONE" --disk=spark-data-restored --device-name=spark-data`。设备名不变，`/dev/disk/by-id/google-spark-data` 还是这个名字；文件系统的 UUID 跟快照一样，`/etc/fstab` 不用改。
5. `sudo mount /mnt/spark`，照上面「没动过数据库」的步骤切回旧版本。再 `sudo systemctl start spark-db-backup.timer`。
6. 把快照计划挂到新盘上：`gcloud compute disks add-resource-policies spark-data-restored --zone="$ZONE" --resource-policies=spark-data-daily`。
7. 旧盘 `spark-data` 留几天再删。它跟新盘的文件系统 UUID 一样：不要把两块同时挂在一台主机上。

**清理旧发布**

`/opt/spark/releases` 留最近 5 个。删之前核对不是 `app` 和 `app.prev` 指着的那两个。

## 11. 核对清单

第 8 批在开发机上做不了、要在主机上核对的（都还没验证）：

- `systemd-analyze verify` 四个单元文件不报错（第 18 步）。
- `caddy validate` 通过（第 19 步）。Debian 13 的 caddy 版本支持 Caddyfile 里的每一条写法。
- worker 的 `ExecStartPre=+` 能以 root 跑 gcloud、写 `/run/spark`（`+` 不受 `ProtectSystem=strict` 限制）。
- `fetch-secrets` 没传 `--project`：gcloud 在 GCE 上从元数据服务器推出项目。第 17 步手动跑一次就能核对。
- `systemctl --version` 是 257 以上：接口单元的 `PrivatePIDs=yes` 要它。低于 257 时 systemd 只警告、不生效，接口进程就能读到 worker 环境变量里的钥匙；那时要改成接口进程用单独的用户。
- worker 读完两把钥匙就从自己的环境变量里删掉，ffmpeg、yt-dlp 这类子进程继承不到。代码在 Linux 上还会调 `prctl(PR_SET_DUMPABLE, 0)`：同一用户的别的进程读不了 worker 的 `/proc/<pid>/environ`，也不能 ptrace 它（py-spy、gdb attach 要用 root），进程崩了不写 core 文件。这是第二道保险，不能替代 `PrivatePIDs`。
- worker 日志里如果出现「没能关掉进程转储」，说明 `prctl` 失败了。worker 照常运行，但少了这道保险，要查原因。
- worker 起来以后 `/run/spark/secrets.env` 已经被删掉（`ExecStartPost`），`systemctl show spark-worker -p Environment` 里没有钥匙（钥匙来自环境文件，不在这一项里）。
- 两个服务在加固下能起来：Python 3.15、ffmpeg、yt-dlp 不被 `SystemCallFilter=@system-service` 挡住。
- 访问日志 `/var/log/caddy/spark-access.log` 里没有请求头，网址里没有查询串。
- `https://<你的域名>/` 回 404，`/api/v1/health` 回 200，响应里有 HSTS 头，没有 `Server: Caddy`。
- 请求体超过 64 KiB 被拒。Caddy 2.6 经反代时可能回 502 而不是 413，记下实际的状态码。
- `ss -ulpn` 里 Caddy 没有听 UDP 443（Caddyfile 只开了 h1、h2）。

## 12. 日常

```bash
systemctl status spark-api spark-worker caddy --no-pager
sudo journalctl -u spark-worker --since today --no-pager
spark_admin job list
systemctl list-timers --no-pager
```
