---
name: guanghe-publisher-deploy
description: 发布电脑端部署：QianFan-Sync 千帆 + 淘宝光合批量发布（方案 A，供剪辑电脑通过 Tailscale 远程调用）。在发布电脑上部署、迁移、启动或排查 /batch 接口与光合自动化时使用。覆盖 Tailscale、0.0.0.0:5409 启动、防火墙、账号与创作者声明校验、演练/正式差异与排查。
---

# 发布电脑端部署：QianFan-Sync + 淘宝光合批量发布（方案 A）

## 架构（先理解再动手）

- **发布电脑（本项目）**：运行 QianFan-Sync 后端（`0.0.0.0:5409`）+ 前端（5173），由 CloakBrowser 打开可见浏览器操作淘宝光合「批量发布」页；账号 cookie、素材库、SQLite 台账都在本机 `data/`。
- **剪辑电脑**：自动剪辑工具出片后，用桥接脚本 `tools\guanghe\guanghe_auto_bridge.py` 经 Tailscale 调本机接口：
  - `POST /api/materials/upload`（上传成品到千帆素材库）
  - `POST /batch/preview`（生成分配计划 + digest）
  - `POST /batch/runs`（演练/正式执行）
  - `GET /batch/runs/<rid>`（轮询结果）
  - `GET /batch/options`（账号与声明校验）
- 本项目不负责监听剪辑目录；`scripts\guanghe_auto_bridge.py` 是桥接脚本的同步副本，仅用于本机联调。

## 关键文件与数据

| 路径 | 用途 |
|---|---|
| `scripts\start-local-tailscale.bat` | **发布电脑推荐启动器**：与 start-local 相同，但设 `SAU_LOCAL_ONLY=0`，后端监听 `0.0.0.0:5409` |
| `scripts\start_local.py` | 启动后端/Vite；`SAU_LOCAL_ONLY` 未设置时仍默认 `1`（仅本机） |
| `start.bat` | 完整启动脚本，后端默认监听 `0.0.0.0:5409` |
| `backend\app.py` | Flask 后端；`host = "127.0.0.1" if SAU_LOCAL_ONLY=="1" else "0.0.0.0"` |
| `backend\blueprints\guanghe_batch.py` | `/batch/*` 路由（options/import/preview/runs/...） |
| `backend\impl\taobao_guanghe\batch\plan.py` | 校验与分配（标题/文案长度、时长/大小、账号、声明、素材防重） |
| `backend\impl\taobao_guanghe\batch\runner.py` | 逐账号打开光合批量发布页、上传、填表、回读校验、提交 |
| `data\db\database.db` | SQLite：账号 `user_info(type=18)`、素材 `materials`、`guanghe_runs/guanghe_items`、发布历史 |
| `data\cookiesFile\` | 账号登录态；`data\materials\` 素材文件（local 存储） |
| `data\logs\guanghe\<rid>\` | 批量任务截图证据 |
| `scripts\guanghe_auto_bridge.json` | 本机联调用桥接配置（`api_base=http://127.0.0.1:5409`） |

## 部署步骤

### 1. Tailscale

1. 安装 Tailscale 并登录与剪辑电脑相同的 tailnet。
2. 执行 `tailscale ip -4` 得到本机 `100.x.y.z`，告知剪辑电脑填入其桥接配置的 `api_base`。
3. 确认 `tailscale status` 能看到剪辑电脑。

### 2. 准备 QianFan-Sync 运行环境

1. 把整个 `QianFan-Sync` 放到可写目录。
2. 确认 `backend\.venv\Scripts\python.exe`、前端依赖和 `dependency\cloakbrowser` / `%APPDATA%\cloakbrowser` 浏览器缓存存在；首次部署可用 `start.bat` 自动安装依赖。
3. 在千帆界面「账号管理」确认淘宝光合账号 `阿巴巴巴`（`user_info.id=2`，`type=18`）已登录且 `status=1`。当前数据库已有账号 id=1 `两千六千零七`、id=2 `阿巴巴巴`。
4. 确认创作者声明选项包含 `内容含营销信息`（`backend\impl\taobao_guanghe\batch\page.py` 的 `DECLARATION_OPTIONS`）。

### 3. 启动（必须允许远程访问）

- **推荐**：双击 `scripts\start-local-tailscale.bat`（内部设置 `SAU_LOCAL_ONLY=0` 后运行 `scripts\start_local.py`）。
- 或使用 `start.bat`（默认 `0.0.0.0:5409`）。
- **不要用 `start-local.bat`**：它走 `start_local.py` 默认 `SAU_LOCAL_ONLY=1`，后端只绑 `127.0.0.1`，剪辑电脑连不上。
- 必须在**已登录的桌面会话**里启动并保持窗口开启：`runner.py` 以 `headless=False` 打开可见浏览器，无桌面会话会失败。
- 验证监听：
  ```bat
  netstat -ano | findstr :5409
  ```
  应看到 `0.0.0.0:5409`（或 `[::]:5409`），不能只有 `127.0.0.1:5409`。

### 4. 防火墙（管理员 PowerShell 执行一次）

```powershell
New-NetFirewallRule -DisplayName "QianFan Tailscale 5409" -Direction Inbound -Protocol TCP -LocalPort 5409 -RemoteAddress 100.64.0.0/10 -Action Allow
```

如已有其他内置规则可跳过；只放行 Tailscale CGNAT 网段 `100.64.0.0/10`，不要对公网开放。

### 5. 验证（本机与剪辑电脑）

```bat
curl http://127.0.0.1:5409/api/health
curl http://<本机Tailscale IP>:5409/batch/options
```

`/batch/options` 应返回：

- `accounts` 含 `{"id": 2, "name": "阿巴巴巴", "status": 1}`
- `declarations` 含 `"内容含营销信息"`

在剪辑电脑上执行 `curl http://<本机Tailscale IP>:5409/api/health` 应返回 JSON（不再是连接拒绝/超时）。

### 6. 批量发布说明（实际执行时）

- 首次访问 `/batch/*` 时 `ledger.recover()` 会自动建 `guanghe_runs` / `guanghe_items` 表（当前库可能尚未创建）。
- 计划校验（`plan.build`）：标题 1–`title_limit`（桥接传 30）字、文案 1–1000 字、视频 5–1800 秒且 ≤1.5GB、账号必须有效、声明必须合法；素材已发布/提交中/待核实会被排除。
- 演练 `dry_run=true`：真实上传素材并填写表单，**不点击发布**，可能在光合留下草稿；正式 `dry_run=false` 必须 `confirm=true` 才提交，提交后不可撤回。
- 同一时间只允许一个未完成的批量任务；失败/待核实不会自动重发，需人工处理。
- 结果：成功同步到 `publish_batches/publish_details`；截图在 `data\logs\guanghe\<rid>\`；任务状态通过 `GET /batch/runs/<rid>` 查询。

## 安全要求

- 千帆接口**没有登录鉴权**，靠 Tailscale 内网与防火墙限制访问：
  - 不要启用 Tailscale Funnel 或把 5409 映射到公网；
  - 在 Tailscale ACL 中只允许剪辑电脑访问本机 5409；
  - 关闭系统睡眠，保持 Tailscale 在线与 Tailscale 密钥不过期（或设置 key expiry 关闭/定期重登）；
  - `data\cookiesFile`、`config` 与账号密钥属于敏感数据，不要外传。

## 常见问题排查

| 现象 | 处理 |
|---|---|
| 剪辑电脑连接被拒绝/只有 127.0.0.1 监听 | 用了 `start-local.bat` 或手动设了 `SAU_LOCAL_ONLY=1`；改用 `scripts\start-local-tailscale.bat` 或 `start.bat` |
| 连接超时 | 防火墙未放行 5409 / Tailscale 不在线或 ACL 拦截 / 发布机睡眠 |
| `/batch/options` 里账号 status=0 或没有账号 | 千帆「账号管理」重新登录淘宝光合 `阿巴巴巴` |
| 批量任务报“已有批量任务正在执行或排队” | 等上一任务完成，或在千帆「光合批量发布」页面取消/核实 |
| 报“上传清单不一致/页面有残留草稿” | 到光合批量发布页清空残留草稿后重试 |
| 任务 `unknown` | 到淘宝光合后台核实是否已发布，必要时在千帆运行记录里「核实结果」 |
| 浏览器自动化失败/看不到浏览器 | 确认在桌面会话运行、CloakBrowser 浏览器缓存存在、账号 cookie 有效 |

## 交付检查清单

- [ ] Tailscale 在线，剪辑电脑可 `tailscale ping` 本机
- [ ] 使用 `scripts\start-local-tailscale.bat` 或 `start.bat` 启动，保持窗口开启
- [ ] `netstat` 显示 `0.0.0.0:5409` / `[::]:5409`
- [ ] 防火墙规则已添加且只放行 `100.64.0.0/10`
- [ ] 从剪辑电脑 `curl http://<本机Tailscale IP>:5409/batch/options` 成功且返回账号 `阿巴巴巴(2)` 与声明 `内容含营销信息`
- [ ] 剪辑电脑 `--check` 全部通过，再按演练 → 正式顺序运行
