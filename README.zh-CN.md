# agy-family-usage-server

[English](README.md) | 简体中文

[agy-family-usage](https://github.com/sprooc/agy-family-usage) 插件的自建看板服务：接收插件上报的用量和额度快照，并提供「AGY 用量排行」网页。

- 一个 Python 文件（`server.py`，只用标准库，Python 3.10+），数据存在 SQLite
- 一个静态页面（`index.html`，无需构建，不请求任何外部资源）
- 模型名称、价格和额度分组放在 `models_catalog.json`，文件修改后自动生效

## 看板

- 时间范围：今天、近 7 / 30 / 90 天或自定义日期；统计口径可选金额或 Token
- 用量图：按成员或按模型分层堆叠的柱状图（粒度 1 小时 / 5 小时 / 1 天），叠加所选额度分组的周剩余额度折线（右侧纵轴）；可切换为表格
- 排行、当前额度（周额度和 5 小时额度，带重置倒计时）、分时段热力图
- 中英文界面切换；群共享口令保存在浏览器本地

## 接口

所有路径都在 `BOARD_BASE_PATH`（默认 `/agy-board`）下。`/api/*` 需要带 `Authorization: Bearer <BOARD_SHARED_TOKEN>`。

| 路径 | 说明 |
|---|---|
| `GET /` | 看板页面 |
| `GET /healthz` | 健康检查（不需要口令） |
| `GET /api/board` | 排行、时间序列、分时段统计和额度。参数：`range=today\|7d\|30d\|90d` 或 `from=YYYY-MM-DD&to=YYYY-MM-DD`（最长 366 天），`gran=1h\|5h\|1d` |
| `GET /api/models` | 模型目录 |
| `POST /api/report` | 某台设备的用量。请求里的每一天都是这台设备当天的完整数据，会替换它之前上报的内容（空的一天表示清空） |
| `POST /api/quota` | 一次周额度 / 5 小时额度快照 |

日期和小时都按北京时间（`Asia/Shanghai`）计算。请求体上限 512 KiB。服务端不会收到邮箱、对话内容或文件路径，具体上报格式见插件的 README。

## 配置

环境变量：

| 变量 | 默认值 |
|---|---|
| `BOARD_SHARED_TOKEN` | 必填，未设置时服务不会启动 |
| `BOARD_BIND_HOST` / `BOARD_PORT` | `127.0.0.1` / `18787` |
| `BOARD_BASE_PATH` | `/agy-board` |
| `BOARD_DB_PATH` | `/opt/agy-family-board/data/board.db` |
| `BOARD_MODELS_PATH` | `/opt/agy-family-board/models_catalog.json` |
| `BOARD_INDEX_PATH` | `server.py` 同目录下的 `index.html` |

## 本地运行

```bash
BOARD_SHARED_TOKEN=dev BOARD_DB_PATH=./data/board.db BOARD_MODELS_PATH=./models_catalog.json python3 server.py
# 打开 http://127.0.0.1:18787/agy-board/，输入口令 dev
```

## 部署

`deploy.sh` 通过 SSH 把看板部署到带 systemd 和 Nginx 的 Linux 服务器上。它会保留已有的口令和数据库，升级时可以直接重复运行。

```bash
cat > deploy.env <<'CONF'           # 只在本地使用，已被 git 忽略
DEPLOY_HOST=root@board.example.com
NGINX_SITE_CONF="/etc/nginx/sites-enabled/default"
CONF
./deploy.sh
```

- 首次部署会生成 `/opt/agy-family-board/.env`，其中的 `BOARD_SHARED_TOKEN` 是随机口令。在服务器上读出来，连同 `https://<域名>/agy-board` 一起发给群友。
- Nginx 路由写在 `/etc/nginx/snippets/agy-board.conf`。`deploy.sh` 会在 `NGINX_SITE_CONF` 列出的每个文件的第一个 `server` 块里加上 `include /etc/nginx/snippets/agy-board.conf;`（会先备份）。`NGINX_SITE_CONF` 留空时，需要自己加这一行。
- 请通过 HTTPS 提供看板：每个请求都会携带口令。

## 模型目录

`models_catalog.json` 包括以下几部分：

- `enum_aliases`：上报的模型名或数字编号 → 规范的模型名。客户端按 Antigravity 的模型标签命名（`Gemini 4 Neon (XHigh)` → `gemini-4-neon`），所以这里主要用于不是模型名的标签（如 `orchestrator-neon`），以及以 `model-<编号>` 上报的记录。Google 会随时调整数字编号，编号条目只是尽力而为的兜底。修改后，已存的数据会立即重新归类和计价。
- `legacy_aliases`：只对 `before_client_version` 之前的旧版客户端上报的数据生效的改名规则，用来纠正旧客户端认错的模型名。1.3.0 之前的插件把 Gemini 4 Neon 报成 `gemini-3.8-flash`，把 Gemini 4 Carbon 报成 `gemini-3.1-flash-lite`。
- `models`：每个模型的显示名、提供方和价格（每百万输入 / 输出 / 缓存读取 / 思考 Token 的美元价格）。
- `quota_groups`：模型属于 `agy usage` 的哪个额度分组，先按提供方匹配，再按编号前缀匹配（也可以在模型条目里直接写 `quota_group`）。看板据此在某个分组的额度折线下只显示该分组的用量。

出新模型时只需更新这个文件，插件不用改。

## 测试

端到端测试在插件仓库里，测试会自动启动本服务。把两个仓库克隆到同一目录下，在插件仓库运行 `node tests/verify.mjs` 即可。
