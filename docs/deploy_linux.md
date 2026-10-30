# Linux 服务器部署指南

目标：把本项目部署到自己的云服务器 + 域名，客户通过网页链接使用。
适用：Debian / Ubuntu（主流）；CentOS/Rocky 差异在附注中说明。全程不使用 Docker。

## 0. 前置要求

- 一台有公网 IP 的云服务器（1核2G 起步即可）
- 一个已解析到该服务器的域名（A 记录指向服务器 IP）
- 服务器可 SSH 登录（root 或 sudo 用户）

## 1. 上传代码

本地打包后传到服务器（在项目根目录执行）：

```powershell
# 本地（Windows PowerShell）
tar -czf ai-excel-service.tar.gz ai-excel-service --exclude data --exclude .venv --exclude logs
scp ai-excel-service.tar.gz user@服务器IP:/opt/
```

```bash
# 服务器
cd /opt && tar -xzf ai-excel-service.tar.gz   # 解出 /opt/ai-excel-service
```

> 注意：**不要上传本地的 config.yaml / data/**（含个人调试状态），服务器上重新从模板创建。

## 2. 创建专用非 root 用户 + Python 环境

```bash
# 创建专用用户（跑服务用，绝不给 root）
sudo useradd -r -m -s /bin/bash aiexcel

# 安装 Python3 与 venv（Ubuntu/Debian）
sudo apt update && sudo apt install -y python3 python3-venv python3-pip
# CentOS 附注：sudo dnf install -y python3 python3-pip

cd /opt/ai-excel-service
sudo python3 -m venv .venv                 # 依赖装进项目目录，自包含、可整体复制
sudo .venv/bin/pip install -r requirements.txt

sudo chown -R aiexcel:aiexcel /opt/ai-excel-service
```

## 3. 配置 config.yaml

```bash
cd /opt/ai-excel-service
sudo -u aiexcel cp config.example.yaml config.yaml
sudo -u aiexcel nano config.yaml           # 或 vi
```

必改项：

| 字段 | 说明 |
|---|---|
| `site.*` | 改成你自己的品牌（标题/logo/主色/页脚），客户看到的就是这些 |
| `llm.api_base_url` | OpenAI 兼容接口地址，如 `https://api.deepseek.com/v1` |
| `llm.model_name` | 模型名，如 `deepseek-chat` |
| `llm.api_key` | 填 Key；**或不填而用环境变量**（见下方 systemd 注释，避免落盘） |
| `server.host` | 保持 `127.0.0.1`（只监听本机，由 nginx 对外） |
| `server.session_secure` | **HTTPS 生效后改为 `true`** |
| `server.register_mode` | **上线必改**：`invite`（配合 `invite_code`）或 `closed`；`open` 只用于本地演示，否则陌生人都能开户 |
| `server.invite_code` | `register_mode: invite` 时的邀请码（也可用环境变量 `INVITE_CODE` 传入） |

### 管理员账号（上线必做）

第一个注册的账号会自动成为管理员（仅当库里还没有管理员时）。若库已有用户需要指定管理员：

```bash
sudo -u aiexcel .venv/bin/python scripts/make_admin.py 用户名     # 设为管理员
sudo -u aiexcel .venv/bin/python scripts/make_admin.py 用户名 --demote  # 撤销
```

管理员登录后，顶部会出现「管理」页：查看每个用户的会话/消息/文件用量、停用/启用、
重置密码、设置角色。停用后该账号立即无法登录，已有会话同时失效。

## 4. systemd 注册服务

```bash
sudo cp deploy/ai-excel.service /etc/systemd/system/
# 如项目路径或 venv python 路径不同，编辑 ExecStart / WorkingDirectory
sudo systemctl daemon-reload
sudo systemctl enable --now ai-excel
systemctl status ai-excel                  # 应显示 active (running)
curl http://127.0.0.1:8000/api/health      # {"ok":true,...}
```

使用环境变量提供 Key（可选，推荐）：编辑 `/etc/systemd/system/ai-excel.service`，
取消 `Environment=LLM_API_KEY=...` 注释并填值，然后 `sudo systemctl restart ai-excel`。

## 5. nginx + HTTPS

```bash
sudo apt install -y nginx
sudo cp deploy/nginx.conf /etc/nginx/conf.d/ai-excel.conf
# 编辑其中 server_name 改为你的域名
sudo nginx -t && sudo systemctl enable --now nginx
```

签发免费 HTTPS 证书（certbot）：

```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d excel.example.com    # 换成你的域名，按提示确认
# 证书自动续期由 certbot timer 负责，可用 sudo certbot renew --dry-run 验证
```

HTTPS 生效后：编辑 config.yaml 把 `session_secure: true`，重启服务：

```bash
sudo systemctl restart ai-excel
```

### 5.1 没有域名怎么办（三种方案，任选其一）

| 方案 | 做法 | 效果 |
|---|---|---|
| A. 免费域名（推荐） | 注册一个免费二级域名（duckdns.org、is-a.dev、eu.org 等），把 A 记录指到服务器 IP，再走上面的 certbot | 正规 https:// 地址，浏览器完全不报警告，证书免费自动续期 |
| B. 直接给 IP 签证书 | Let's Encrypt 已支持 IP 地址证书（短期证书，需自动续期脚本）；或用自签名证书 | 地址栏是 IP，自签名方案浏览器会提示"不安全"，客户观感差 |
| C. 暂用纯 HTTP | nginx 只配 80 端口转发 | **不建议用于收费服务**：账号密码和客户表格在公网明文传输 |

结论：能搞到免费域名就走 A，一步到位且客户看到的是正常 https 网址。

### 5.2 反向代理加固（nginx）

- 项目自带模板：`deploy/nginx.conf`（确认 `client_max_body_size` ≥ `server.max_upload_mb`、
  `proxy_read_timeout` ≥ `server.exec_timeout_sec + 30`，否则大文件/长计算会被 502）
- 应用只监听 `127.0.0.1:8000`，**防火墙和云安全组都不放行 8000**，外部只进 80/443
- 启用 fail2ban 防密码爆破：`sudo apt install -y fail2ban`（默认配置即可拦 nginx 404/登录失败）

## 6. 防火墙

```bash
# ufw（Ubuntu 默认）
sudo ufw allow OpenSSH && sudo ufw allow 'Nginx Full' && sudo ufw enable
# CentOS 附注：
# sudo firewall-cmd --permanent --add-service=http --add-service=https --add-service=ssh && sudo firewall-cmd --reload
# 云厂商安全组里同样只放行 22 / 80 / 443，**不要放行 8000**
```

## 7. 数据备份与恢复演练

所有数据在项目 `data/` 目录：`app.db`（账号/会话/记录）、`users/`（上传与结果文件）、
`config.yaml`（LLM Key）、`secret_key`（会话签名密钥——**丢失会导致所有客户被强制重新登录**，务必一起备份）。

项目自带备份脚本（SQLite 一致性备份，**服务运行中也可安全执行**）：

```bash
# 手动备份一份（数据库 + 客户文件 + 配置，自动保留最近 14 份）
sudo -u aiexcel .venv/bin/python scripts/backup.py

# 每天凌晨 3 点自动备份到 /var/backups（root crontab -e，异地再同步一份）
0 3 * * * cd /opt/ai-excel-service && .venv/bin/python scripts/backup.py --out /var/backups/ai-excel
# 异地同步示例（rsync 到另一台机器 / 对象存储挂载点）：
10 3 * * * rsync -a /var/backups/ai-excel/ 异地目录/
```

**恢复演练（没验证过的备份等于没有备份，至少每季度跑一次）**：

```bash
sudo -u aiexcel .venv/bin/python scripts/backup.py --verify data/backups/app_日期_时间.db \
    --zip data/backups/users_日期_时间.zip     # 通过输出 PASS 即备份可用
```

**恢复步骤（数据误删 / 换服务器通用）**：停服务 → 用备份 `app_*.db` 覆盖
`data/app.db`（同时删掉 `data/app.db-wal` 和 `data/app.db-shm`）→ 解压 `users_*.zip`
覆盖回 `data/` → 启动服务 → 先跑 `--verify` 再登录核对记录与文件。

## 8. 上线验证

1. 浏览器打开 `https://你的域名` → 登录页正常、标签页标题是你的品牌名
2. 注册一个测试账号 → 上传 `sample.xlsx`（本地 `python scripts/make_sample_xlsx.py` 生成）→ 提需求处理 → 下载核对数字
3. `curl https://你的域名/api/health` → `llm_configured: true`
4. 手机微信里打开链接测试一遍（客户主要用手机）

## 9. 常见问题

| 现象 | 排查 |
|---|---|
| 502 Bad Gateway | 服务没起：`systemctl status ai-excel`；或 nginx `proxy_read_timeout` 被改小 |
| 页面提示"未配置大模型" | config.yaml 的 llm 三字段没填 / 填后没 `systemctl restart ai-excel` |
| 处理时报"执行超时" | 数据量大或逻辑死循环，调 `server.exec_timeout_sec`；看 `logs/app.log` |
| 上传失败 413 | nginx `client_max_body_size` 小于文件大小 |
| 客户说登录失效 | 是否重建了 `data/secret_key`；确认 `session_secure` 与协议（http/https）匹配 |

## 安全说明（如实告知）

生成代码的执行采用"AST 静态检查 + 受限 builtins 子进程 + 超时强杀 + 专用非 root 用户"
四层防护，目标是**防误用**（客户是付费半信任用户）。这不是对抗恶意攻击的硬沙箱；
如果未来面向完全陌生的公网用户开放，请在此基础上再加容器隔离（如 Docker + 无网络 + 只读挂载）。

收费服务上线安全清单（逐项打勾）：

- [ ] `register_mode` 已改为 `invite` 或 `closed`（否则陌生人可自行开户）
- [ ] 第一个管理员账号已用 `scripts/make_admin.py` 确认，知道其密码
- [ ] HTTPS 已生效且 `session_secure: true`（免费域名方案见 5.1）
- [ ] 防火墙/安全组只放行 22 / 80 / 443，8000 不对外
- [ ] `config.yaml` 权限 600（含 LLM Key），且不进代码仓库
- [ ] 备份定时任务已跑通一次，并做过一次 `--verify` 恢复演练
- [ ] 异地备份至少一份（另一台机器 / 对象存储）
- [ ] LLM Key 轮换或泄露应急：Key 放环境变量而非落盘更佳

## 换服务器迁移（老服务器 → 新服务器）

本项目是绿色便携结构（纯 Python + 单文件 SQLite，无数据库服务、无构建步骤），
迁移 = 拷目录 + 装依赖 + 启动，数据全部跟着 `data/` 走。

**标准步骤：**

```bash
# 1) 老服务器：先打一份最新备份（并跑演练确认可恢复）
cd /opt/ai-excel-service && .venv/bin/python scripts/backup.py
.venv/bin/python scripts/backup.py --verify data/backups/app_最新.db --zip data/backups/users_最新.zip

# 2) 打包整个项目目录（含 data/、config.yaml、data/secret_key）
tar -czf /root/ai-excel-migrate.tar.gz /opt/ai-excel-service
# 传到新服务器并解压到同样路径 /opt/ai-excel-service
scp /root/ai-excel-migrate.tar.gz user@新IP:/opt/

# 3) 新服务器：按本文第 2 节装 Python 环境与依赖（venv 路径保持一致最省事）
# 4) 启动 systemd + nginx + HTTPS，逐项跑第 8 节上线验证
# 5) 全部验证通过前，老服务器保持只读不关（回滚 = 切回老地址）
```

**迁移注意：**

- **路径要一致**（都放 `/opt/ai-excel-service`）：venv、systemd、脚本里的相对路径全部免改
- `data/secret_key` 必须一起搬：丢了所有客户被强制重新登录（数据不丢，但观感差）
- 搬迁期间客户有新操作也没关系：迁完做**最后一次增量备份**再覆盖即可
- 若只想搬数据不搬程序：停服后只备份 `data/` + `config.yaml`，新机按第 1-4 节全新部署再还原
- 验证清单：登录 → 看使用记录（历史天数齐全）→ 下载一个历史文件 → 新上传处理一次

## Docker（可选部署方式）

不想在服务器上装 Python 环境时可用，**数据卷必须挂载 `data/`，否则数据会随容器丢失**：

```bash
# 项目根目录（config.yaml 先从模板创建好）
docker compose up -d --build
curl http://127.0.0.1:8000/api/health
```

- `docker-compose.yml` 已把 `./data` 挂载为持久卷、`./config.yaml` 只读挂载
- 备份：在宿主机跑 `python scripts/backup.py`（`data/` 在宿主机可见）或在容器内执行同一脚本
- nginx/HTTPS 仍在容器外按第 5 节配置（容器只映射 127.0.0.1:8000）
- 迁移 = 拷 `data/` + `config.yaml` + compose 文件到新机 `docker compose up -d`
