# 质检看板与质检流程（qcflow / qcboard）

`tools/qcflow/` 是质检流程的代码，`deploy/qcboard/` 是把它装到机器上的那套单元文件和 nginx 配置。这两个目录此前一直只存在于部署主机上，没进过仓库，这次是第一次入库。

入库的文件与部署主机上正在运行的版本逐字节一致（2026-12-19 核对）。但**下面的安装步骤不等于部署主机当前的状态**：那台机器是手工一步步搭起来的，有几处搭得不对，本文按「应该怎么装」写，和现状不一致的地方都列在最后一节。凭据不在仓库里，只点名它们该放的路径。

## 分工

| 进程 | 身份 | 做什么 |
|:---|:---|:---|
| `goldexp-qcboard.service` | `qcboard` | 常驻跑 `board.py`，渲染看板，监听 `127.0.0.1:8899` |
| `goldexp-qc-producer.timer` | `goldexp` | 每 15 秒跑一次 `production.py sync`，把编排库里的工单同步成质检记录 |
| `goldexp-qcboard-cert.timer` | root | 每 3 小时查一次短期证书要不要续，续完 reload nginx |
| `goldexp-qc-approvals.timer` | root（单元里没写 `User=`） | 每 15 秒跑一次 `production.py verify-receipts`，核对飞书里的预算和放行回执 |
| `goldexp-qc-ledger.timer` | `goldexp` | 每 2 分钟跑一次 `ledger.py sync`，把工单同步进飞书多维表格台账，再把表里的「项目（人工修正）」读回看板（见「飞书台账」一节） |

nginx 在 80 和 443 上对外，反代到 `127.0.0.1:8899`；看板进程自己不对外监听。

## 环境要求

- **Python ≥ 3.11**。三个 Python 单元（`goldexp-qcboard`、`goldexp-qc-producer`、`goldexp-qc-approvals`）和 `qcflow` 包装脚本都用 `python3 -P`（3.11 才有），`checks.py` 和 `runner.py` 还 `import tomllib`（3.11 才有）。没有第三方依赖，全是标准库。
- producer 读的是编排器的 SQLite 库，路径写死在 `production.py` 里：`/home/goldexp/gold-experience-deployment/state/orchestrator.sqlite`。**换部署目录要改代码**，单元文件里没有这个路径。
- 证书用 lego 签，二进制要自己下到 `/opt/goldexp-qcboard/lego`，**不在仓库里**（43 MB）。`goldexp-qcboard-cert` 没有锁版本和校验和，而且它以 root 跑。

## 代码装在哪

`/opt/goldexp-qc/` 是**扁平**目录：`tools/qcflow/` 里的 13 个文件全部平铺进去，没有包结构。模块之间是扁平 import（`import core`、`from briefs import ...`），所以不能改成子目录。`coarse-prompt.txt` 和 `board.css` 由代码用 `Path(__file__).with_name(...)` 定位，平铺布局正好能找到。

还有一个文件不在本目录下但必须一起装：**`tools/sampleqc.py`**，`checks.py` 和 `flow.py` 都 `from sampleqc import ...`（`find_tasks`、`scan_suspect`、`stats`）。它也平铺进 `/opt/goldexp-qc/`。

```sh
install -d -m 0755 /opt/goldexp-qc
install -m 0644 tools/qcflow/* /opt/goldexp-qc/
install -m 0644 tools/sampleqc.py /opt/goldexp-qc/

install -d -m 0755 /opt/goldexp-qcboard
install -m 0755 deploy/qcboard/goldexp-qcboard-cert deploy/qcboard/reload-nginx /opt/goldexp-qcboard/
install -m 0755 deploy/qcboard/qcflow /usr/local/bin/qcflow
```

`/usr/local/bin/qcflow` 是命令行入口，内容就是 `deploy/qcboard/qcflow`（设好 `PYTHONPATH` 后 exec `cli.py`）。

**用 `goldexp` 跑它，不要用 `sudo` 直接跑**：`qcflow` 会经 `flow.py` 写 `/var/lib/goldexp-qc/private/`，而 `write_json` 默认 `0o600`，以 root 跑会在那个目录里留下 root 属主的记录文件，下一轮 producer（`goldexp`）就读不动了。

```sh
sudo -u goldexp qcflow <子命令>
```

## 两个系统用户

```sh
useradd --system --home-dir /home/qcboard --shell /usr/sbin/nologin qcboard
```

`goldexp` 是部署主机上本来就有的业务账号（编排器就跑在它名下），不用新建。

## 状态目录

`/var/lib/goldexp-qc/` 本身是 `root:root 0755`，下面四个子目录：

| 目录 | 属主属组 | 模式 | 谁写谁读 |
|:---|:---|:---|:---|
| `private/` | `goldexp:goldexp` | `0700` | 只有 producer；看板单元用 `InaccessiblePaths` 明确挡掉 |
| `events/` | `goldexp:qcboard` | `2750` setgid | producer 写，看板读 |
| `approvals/` | `root:qcboard` | `2750` setgid + ACL `user:goldexp:r-x`（含 default） | approvals 以 root 写，看板（`core.py` 的 `Store.approval`）读 |
| `budgets/` | `root:qcboard` | 同上 | approvals 以 root 写；读它的是 `flow.py`，也就是跑 `qcflow` 的那个身份，不是看板（`board.py` 不 import `flow`） |

```sh
install -d -m 0755 -o root    -g root    /var/lib/goldexp-qc
install -d -m 0700 -o goldexp -g goldexp /var/lib/goldexp-qc/private
install -d -m 2750 -o goldexp -g qcboard /var/lib/goldexp-qc/events
install -d -m 2750 -o root    -g qcboard /var/lib/goldexp-qc/approvals
install -d -m 2750 -o root    -g qcboard /var/lib/goldexp-qc/budgets
setfacl -m    u:goldexp:rx /var/lib/goldexp-qc/approvals /var/lib/goldexp-qc/budgets
setfacl -d -m u:goldexp:rx /var/lib/goldexp-qc/approvals /var/lib/goldexp-qc/budgets
```

单元文件里的 `ReadWritePaths` 只是放行，**不会创建目录**，所以这几行必须在 `systemctl enable` 之前跑。

`/var/lib/goldexp-qc-receipts` 不在上面：它是 approvals 调 feishu-cli 时给的 `HOME`，由 `goldexp-qc-approvals.service` 的 `StateDirectory=goldexp-qc-receipts` 自动创建。**不要手工建成别的属主**，systemd 会把属主不符的既有目录递归 chown 成单元的身份（这个单元没写 `User=`，所以是 root）。

记录文件的权限按用途分三档，不是一刀切：`write_json` 默认 `0o600`（`private/` 下的记录走这一档），跨身份要读的才显式给 `0o640`（`events/` 的投影、`approvals/` 和 `budgets/` 的回执、心跳），冻结后不该再改的产物给 `0o400`。跨身份只读靠上面的 setgid 和 ACL，没有把两个用户塞进同一个组。

## systemd

九个单元文件全装上。approvals 那个单元有三道 `Condition*` 闸门（见下一节），ledger 那个单元有一道（`private/ledger.json`），配置没齐之前 systemd 会直接跳过它们，不会报错，所以装上是安全的。

```sh
install -m 0644 deploy/qcboard/goldexp-qc*.service deploy/qcboard/goldexp-qc*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now goldexp-qcboard.service goldexp-qc-producer.timer \
                       goldexp-qcboard-cert.timer goldexp-qc-approvals.timer \
                       goldexp-qc-ledger.timer
```

## nginx

两份配置有先后：第一张证书还不存在时 `https.conf` 的 `ssl_certificate` 指向的文件是空的，`nginx -t` 过不去；而 lego 走的是 HTTP-01，又要先有 `http.conf` 才能应答挑战。所以**必须先只上 `http.conf`，签到证书，再上 `https.conf`**。

```sh
# 0. ACME 的 webroot，http.conf 和 goldexp-qcboard-cert 都指向它，必须先建
install -d -m 0755 /var/lib/goldexp-qcboard/acme

# 1. 先只上 http.conf。它带 default_server，和 Debian/Ubuntu 自带的 default 站点冲突，先摘掉
rm -f /etc/nginx/sites-enabled/default
install -m 0644 deploy/qcboard/http.conf /etc/nginx/sites-available/goldexp-qcboard-http
ln -s ../sites-available/goldexp-qcboard-http /etc/nginx/sites-enabled/
nginx -t && systemctl reload nginx

# 2. 签第一张证书
systemctl start goldexp-qcboard-cert.service

# 3. 证书到位后再上 https.conf
install -m 0644 deploy/qcboard/https.conf /etc/nginx/sites-available/goldexp-qcboard
ln -s ../sites-available/goldexp-qcboard /etc/nginx/sites-enabled/
nginx -t && systemctl reload nginx
```

`http.conf` 只负责 ACME 的 `/.well-known` 和跳转，webroot 是 `/var/lib/goldexp-qcboard/acme`。`https.conf` 里 `ssl_certificate` 指向 `/etc/goldexp-qcboard/acme/certificates/`，和 `goldexp-qcboard-cert` 的 `--path` 对得上；它还会剥掉入站请求里的 `Authorization` 头。

**换机器要改八处**，主机地址在这些文件里是写死的：`http.conf` 的 3、12 行，`https.conf` 的 3、5、6、26 行，`goldexp-qcboard-cert` 的 10 行，以及 `tools/qcflow/core.py` 的 19 行（`BOARD_URL`，看板发出去的链接用它）。只改 nginx 那几处会让看板继续发旧地址的链接。

## 四个手工配置文件

都放在 `/etc/goldexp-qcboard/`。前三个有 `.example`，照着填：

| 文件 | 谁读 | 内容 | 不填会怎样 |
|:---|:---|:---|:---|
| `flow-mode` | producer、`qcflow` | 一行 `enforce` 或 `advisory` | 读不到就按 `advisory` 走 |
| `people.json` | producer | 飞书 `open_id` 到真名的花名册 | 认不出人，只能从工单标题里猜 |
| `approvers.json` | approvals | 谁的回执算数，按 `budget` / `release` 两类列 `open_id` | 文件不存在时整个 approvals 单元被 `ConditionPathExists` 跳过，一条回执也不核；文件在但某一类是空列表，才是「那一类不认」 |
| `feishu-cli.yaml` | approvals | feishu-cli 的应用凭据 | 同上，整个单元被跳过；**带密钥，永远不进仓库** |

`goldexp-qc-approvals.service` 的三道闸门是 `ConditionPathExists=…/approvers.json`、`ConditionPathExists=…/feishu-cli.yaml`、`ConditionPathIsExecutable=/usr/local/bin/feishu-cli`。任一不满足，单元被静默跳过（`systemctl status` 显示 condition failed，不是失败）。

目录权限要让 **producer（`goldexp`）能读进去**，否则花名册和 `flow-mode` 填了也不生效——`people_roster()` 和 `production_mode()` 都把 `OSError` 吞掉当成「没配」，不会报错：

```sh
install -d -m 0750 -o root -g goldexp /etc/goldexp-qcboard
install -d -m 0700 -o root -g root    /etc/goldexp-qcboard/acme
```

`acme/` 单独收紧成 `0700`：里面是 ACME 账号私钥和证书私钥，nginx **master** 以 root 启动时就把证书读进内存了，worker 不需要进这个目录（worker 只需要 `/var/lib/goldexp-qcboard/acme` 那个 webroot）。

`open_id` 是按飞书应用隔离的，换应用要重新取一遍，不能从别的应用抄。

## 飞书台账

`ledger.py` 把看板上的每张工单写成飞书多维表格里的一行，按「工单号」对齐，只改有变化的字段，从不删行。表里比看板多一列「小样名称」（送检时的原始标题，可能带客户名、包名，所以只进有权限控制的表，不上公开看板）。

| 方向 | 内容 |
|:---|:---|
| 看板 → 表 | 项目、项目来源、当前关卡、阶段、状态、进度、等谁、送检人、出题人、题数、质检结论、结论摘要、下一步、飞书原消息、看板详情、收件时间、最后更新；每次写入顺带刷新「同步时间」 |
| 表 → 看板 | 只有「项目（人工修正）」：填了就写进 `events/project-overrides.json`，看板按它分组并标「人工指定」；清空就恢复自动推断 |

配置是 `/var/lib/goldexp-qc/private/ledger.json`（`goldexp 0600`，**不含密钥**），文件不存在时单元被 `ConditionPathExists` 跳过：

```json
{"base": "<base_token>", "table": "<table_id>", "cli": ["/home/goldexp/.local/bin/lark-bot"], "extra": []}
```

`cli` 是调飞书开放平台的命令行，按 `<cli> api <METHOD> <path> --params <json> --data <json> <extra...>` 调用。部署主机上用的是黄金体验机器人自己的 `lark-bot`（独立配置目录、只允许机器人身份），所以表由机器人建、所有权转给负责人，机器人保留编辑权限。换成 feishu-cli 时写 `"cli": ["/usr/local/bin/feishu-cli"], "extra": ["--as", "bot"]`，前提是那个应用的机器人身份开了多维表格权限、并且是这张表的协作者。

lark-cli 运行时会写自己的令牌缓存和 DPoP 密钥，所以单元在 `ProtectHome=read-only` 之外单独放行了 `/home/goldexp/.lark-cli-gold-experience-bot` 和 `/home/goldexp/.local/share/lark-cli`。换 cli 要同步改这一行。

手工跑一轮（先 `--dry-run` 只读表、算差异）：

```sh
sudo -u goldexp env PYTHONPATH=/opt/goldexp-qc python3 -P /opt/goldexp-qc/ledger.py sync --dry-run
```

## 已知的未完成项

入库时这几条还没解决。前三条是部署主机的现状与上面装法不一致的地方：

1. **approvals 那条管线根本没装**。部署主机 `/etc/systemd/system/` 下只有五个单元，`goldexp-qc-approvals.service` 和 `.timer` 从来没装过（`systemctl is-enabled` 报 `not-found`）。它依赖的 `/usr/local/bin/feishu-cli` 也不存在，`/var/lib/goldexp-qc/budgets` 没建。也就是说飞书回执核对目前完全没在跑，看板上不会出现任何已签署的放行记录。
2. **`/etc/goldexp-qcboard` 在部署主机上是 `root:www-data 0750`**，`goldexp` 不在 `www-data` 组里，所以 producer 进不去这个目录。眼下还没暴露，因为 `flow-mode` 和 `people.json` 这两个文件在那台机器上压根不存在；但照现状补上花名册是**不会生效**的，得先按上一节把属组改成 `goldexp`。
3. **`approvals` 单元没有 `User=`**，会以 root 跑。另外两个常驻单元都显式指定了身份，这里是漏了还是有意为之，没有结论。
4. **`BOARD_CUTOVER` 写死在 `board.py` 里**，早于这个时间点建的工单不在看板上显示。换环境要改代码。
5. **首批采样的 cohort 和张数写死在 `core.py` 里**。
6. **`briefs.py` 里的 `HISTORICAL` 表是不可达代码**：`board.py` 在调到 `describe()` 之前就把老工单过滤掉了，所以这张表里的条目永远取不到。是该删掉这张表，还是该放宽那道过滤，要先确认哪个才是本意。
7. **`production.py` 的 `__main__` 没有兜异常**。`cli.py` 把 `OSError`/`ValueError`/`CalledProcessError` 之类收成一行错误，`production.py` 没有，所以编排库不在、`approvers.json` 格式不对时，单元日志里是一整条 traceback。
