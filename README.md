# Monitor Backend

Python 标准库实现的监控 API 与 Linux 采集器，无数据库服务器或前端构建依赖。建议 Python 3.9+、systemd、Nginx 和 SQLite。

## 文件与接口

| 文件 | 作用 |
| --- | --- |
| `server.py` | 仅监听 `127.0.0.1:18080`；管理员认证、静态资源、指标与任务 API |
| `agent.py` | 每 10 秒读取 `/proc`、根分区和默认网卡，向服务端主动上报 |
| `task_probe.py` | 采集 systemd timer 与 cron 状态，写到 `/run/vps-monitor-agent/tasks.json` |
| `maintenance.py` | Docker 构建缓存、悬空镜像与系统日志的保守清理 |
| `backup.py` | Oracle AMD-1/2 应用数据快照、age 加密和可选 R2 异地上传 |
| `systemd/`、`nginx/` | 当前部署使用的服务单元、定时器和反向代理模板 |

| 路径 | 访问方式 |
| --- | --- |
| `GET /healthz` | 无需认证的健康检查 |
| `GET /api/me`、`GET /api/nodes`、`GET /api/tasks?node=<id>` | 仅 Home 管理员会话 |
| `POST /api/login`、`POST /api/logout` | 建立或结束管理员会话 |
| `POST /api/ingest` | 每台机器独立 Bearer token，并提供 `X-Node-Id` |

`/api/nodes` 返回的节点元数据不包含上报密钥。探针不上传 cron 命令、原始日志或 stdout/stderr。普通 cron 日志只能证明触发，无法证明成功；页面会明确显示“已触发，结果未知”。

## 配置

服务端配置默认读取 `/etc/vps-monitor/config.json`，结构见 `examples/config.example.json`。为每台机器生成不同的随机密钥，并只保存在本机配置中。采集器的 `/etc/vps-monitor-agent.env` 结构见 `examples/vps-monitor-agent.env.example`。

```sh
openssl rand -hex 32
```

后端默认把同一检出目录中 `../monitor-frontend/static/` 作为静态目录；旧部署仍可使用当前目录下的 `static/`。也可以通过 `VPS_MONITOR_STATIC_DIR` 指向其他静态目录。数据库默认是 `/var/lib/vps-monitor/metrics.db`，可通过 `VPS_MONITOR_DB` 调整。

Home 认证服务预期在同机 `127.0.0.1:8084/api/auth/session`。服务端会至少每 30 秒复核管理员权限：明确撤销时立即失效，Home 短暂不可用时最多沿用上次成功核验 15 分钟。监控 Cookie 最长 30 天，进程重启后可通过现有 Home 登录重新授权。

## 现有线上目录发布

当前生产环境沿用 `/opt/vps-monitor` 和 `/opt/vps-monitor-agent`。从主仓库检出后，可将文件复制到对应目录，再检查并重启服务：

```sh
sudo install -m 644 monitor-backend/server.py /opt/vps-monitor/server.py
sudo install -m 644 monitor-frontend/static/{index.html,app.css,app.js,world.svg} /opt/vps-monitor/static/
sudo install -m 644 monitor-backend/{agent.py,task_probe.py,maintenance.py} /opt/vps-monitor-agent/
sudo systemctl restart vps-monitor
sudo systemctl status vps-monitor --no-pager
curl -fsS http://127.0.0.1:18080/healthz
```

首次安装还需要创建非特权服务账号、部署 `systemd/` 和 `nginx/vps-monitor.conf`、配置 HTTPS 证书、Home 同源授权桥，并以最小权限创建 `/etc/vps-monitor/config.json` 与 `/etc/vps-monitor-agent.env`。不要覆盖已有生产配置或密钥。Nginx 只代理到本机 API；采集器由各机器主动出站连接，不需要在被监控机器开放入站端口。

所有安装 Docker 的 VPS 启用 `vps-maintenance-docker.timer`，每天当地时间 04:30（随机延迟最多 10 分钟）清理超过 24 小时、未被容器使用的 Docker 构建缓存和悬空镜像。保留容器、卷和已标记镜像；不执行 `docker system prune -a`。野人说 Prod 和 Sandbox 另启用 `vps-maintenance-logs.timer`，执行 logrotate，并把 journal 归档日志控制在 30 天、1 GB 内。结果摘要写在 `/var/lib/vps-monitor-maintenance/`，由任务探针展示。

## Oracle 备份

AMD-1 每天 05:10（大阪时间）备份 3x-ui SQLite 快照、服务配置及证书。AMD-2 同时段备份两个 PostgreSQL 实例的逻辑导出、Home 与监控 SQLite 快照、Redis RDB、MinIO/上传文件，以及恢复所需的应用配置。定时器有最多 15 分钟的随机延迟。所有数据先用独立的 age 公钥加密，本机只保留最近 7 份加密归档；私钥不存放在任何被备份 VPS。备份脚本不会清理数据库、容器或卷。

`/etc/vps-backup/recipient.txt` 仅含 age 公钥；`/var/lib/vps-backup/archives/` 存加密文件。配置 R2 时，`/etc/vps-backup/rclone.conf` 应是权限 0600 的 rclone S3 配置，remote 名称为 `r2`，使用 Cloudflare R2 的 S3 endpoint 与仅限目标 bucket 的凭据，并设置 `no_check_bucket = true`（对象级权限无法执行建桶检查）；`/etc/vps-backup/target.json` 内容形如 `{"remote":"r2:bucket-name/"}`，权限 0600。两台机器应使用不同的对象前缀。R2 未配置或上传失败时，`/var/lib/vps-backup/result.json` 会写 `failed`，监控面板的对应定时任务显示异地备份未完成；仅有本机归档不算成功。

R2 备份桶使用 Standard 存储类，生命周期规则在 30 天后删除对象。脚本在上传前查询整个备份桶大小，限制单份归档 250 MB、备份桶加本次归档 2 GB；查询失败时拒绝上传，任务在监控中显示失败。这是备份桶的容量保护，不是 Cloudflare 账户的 10 GB 硬配额：其他存储桶（如 Starbud）、并发上传、R2 计费操作及生命周期延迟仍可能产生费用。Cloudflare 账户另设置美元用量提醒，提醒本身不会阻止计费。容量保护与备份连续性冲突时，先处理数据增长或调整备份方案，再恢复异地上传。

线上使用 rclone 1.76.0。Ubuntu 仓库中的 1.60.1 在首次 R2 上传时会出现 501 后重试；Cloudflare 的对象级令牌另需 `no_check_bucket = true`，否则上传会报 403。备份成功以 rclone 最终退出码与下载恢复验证为准，不以中途重试日志判断。

恢复时先从 R2 下载相应 `.tar.gz.age`，在可信设备上以独立 age 私钥解密，再检查 `manifest.json` 的节点与日期。SQLite 文件是在线快照；PostgreSQL 为 `pg_dumpall` 逻辑导出；Redis 是 `SAVE` 生成的 RDB。恢复生产前先在隔离环境验证，尤其要核对应用版本和数据库主版本。不要把 age 私钥、R2 凭据、明文归档或数据库导出提交到 Git。

```sh
age -d -i /path/to/identity.txt -o backup.tar.gz amd2-YYYYMMDDTHHMMSSZ.tar.gz.age
tar -tzf backup.tar.gz | head
```

## 检查

```sh
python3 -m unittest discover -s monitor-backend -p 'test_auth.py' -q
node --check monitor-frontend/static/app.js
systemctl status vps-monitor vps-monitor-agent vps-monitor-tasks.timer
journalctl -u vps-monitor -n 30 --no-pager
nginx -t
```

不要把 `config.json`、`*.env`、私钥、证书或 `metrics.db` 提交到仓库。
