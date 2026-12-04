# Monitor Backend

Python 标准库实现的监控 API 与 Linux 采集器，无数据库服务器或前端构建依赖。建议 Python 3.9+、systemd、Nginx 和 SQLite。

## 文件与接口

| 文件 | 作用 |
| --- | --- |
| `server.py` | 仅监听 `127.0.0.1:18080`；管理员认证、静态资源、指标与任务 API |
| `agent.py` | 每 10 秒读取 `/proc`、根分区和默认网卡，向服务端主动上报 |
| `task_probe.py` | 采集 systemd timer 与 cron 状态，写到 `/run/vps-monitor-agent/tasks.json` |
| `maintenance.py` | Docker 构建缓存、悬空镜像与系统日志的保守清理 |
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

## 检查

```sh
python3 -m unittest discover -s monitor-backend -p 'test_auth.py' -q
node --check monitor-frontend/static/app.js
systemctl status vps-monitor vps-monitor-agent vps-monitor-tasks.timer
journalctl -u vps-monitor -n 30 --no-pager
nginx -t
```

不要把 `config.json`、`*.env`、私钥、证书或 `metrics.db` 提交到仓库。
