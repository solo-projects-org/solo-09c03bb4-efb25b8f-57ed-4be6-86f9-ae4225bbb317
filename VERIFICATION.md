# 两月对账单功能 — 交付核对与实测报告

日期：2026-12-03　工作目录：`/workspace`（Flask 3.0.3 + SQLite + Docker Compose 既有工程）

## 一、需求理解与实现口径

需求：两个月实报用电量变化后，能耗员要区分**用电变化、少抄表、日历对不上**；
网页选前后两个自然月生成对账单；同一表号按“当月第几次出现的星期几 + 整点”跨月配对
（例：两月的第二个周一 8 点）；三类差额与恒等式；Wh、后月减前月；
下载逐小时 CSV（表号、两侧时刻读数、差额、归类）供追补；
每张账单冻结同一份已提交读数，生成时照常补报/更正，之后读数变化不影响已看/已下载账单；
重新生成失败时上一张仍可查可下载；Docker Compose 启动。

实现口径（与需求逐条对应）：

1. **配对键** `(weekday Mon=0..Sun=6, nth_occurrence=(day-1)//7+1, hour)`，
   时刻为北京墙上时间整点（既有导入已把带偏移时间换算到 UTC+8、且拒绝非整点）。
   例：`2026-11-09 08:00` = 周一第 2 次 08 → 与 `2026-12-14 08:00` 同键。
2. **归类**（按表逐键遍历两月日历键并集 + 读数键）：
   - 键在两月日历都存在且两侧都有读数 → `comparable` 可比差额；
   - 键在两月日历都存在但仅一侧有读数 → `missing` 缺报差额；
   - 键只在一个月日历存在（第 5 个星期几等）且有读数 → `calendar` 日历差额；
   - 两侧都无读数 → 不产生行。
   - `wh=0` 是有效读数：显式 0 与“无行（None）”严格区分，零照算。
3. **差额与恒等式**：每行 `diff = (late_wh ?? 0) - (early_wh ?? 0)`；
   每条读数恰好落入一行，故 `Σ行diff = 后月实报总量 − 前月实报总量`，
   三类合计之和恒等于总差（整数 Wh，无浮点）。引擎在构建后自检 `balance_gap==0`。
4. **冻结快照**：生成时一条 `SELECT ... WHERE month IN (?,?)` 取两个月全部读数
   （生成前的补报/更正已通过既有原子 upsert 生效），计算结果在一个事务内写入
   新表 `reconciliations`（头/汇总）与 `recon_rows`（逐行）。页面与 CSV 都只从
   快照表读取，不再接触 `readings`。
5. **失败保留**：校验（`YYYY-MM`、非同月、前早于后、两月合计读数为 0）在写库前抛出
   `ReconcileError`；HTML 路由 flash 危险提示并 302 回表单（提示“上一张仍可查看和下载”），
   JSON API 返回 400。成功的“重新生成”总是新增一张账单（版本化），旧单不动。
6. **界面与下载**：
   - `/reconcile` 生成表单（两个 `type=month`，默认预填最近两个有数据月份；
     月份快捷 chips）+ 历史账单表（总量/总差/三类合计/查看/CSV/重新生成）。
   - `/reconcile/<id>`：6 张汇总卡（两月 Wh 与 kWh、总差、三类行数与合计）、
     平衡等式面板（✓ 缺口 0 / ✕）、各表三类汇总表（可下钻）、
     逐小时表（表号+归类筛选、100 行/页分页）、冻结说明。
   - `/reconcile/<id>/csv`：UTF-8 BOM，11 列
     `表号,配对规则,配对星期,当月第几次出现,整点,前月时刻,前月读数(Wh),后月时刻,后月读数(Wh),差额(后月-前月,Wh),差额归类`；
     缺报侧读数为空单元格、显式零为 `0`；meter id 做了 CSV 公式注入转义。
   - JSON：`GET /api/reconciliations`、`POST /api/reconcile`（201）、
     `GET /api/reconciliations/<id>`（`meter/category/limit/offset`）。
   - 导航新增“③ 两月对账单”，首页新增对账入口卡片与新样表下载链接。
7. **交付方式不变**：`docker-compose.yml`（service `energy-trial`、`8000:8000`、
   命名卷 `energy-data:/data`、`DB_PATH=/data/energy.db`、healthcheck）无需改动即可
   承载新功能；新模块在 `app/` 内会被 Dockerfile 的 `COPY app ./app` 自动打包，
   新样表在 `samples/` 内被 `COPY samples ./samples` 打包；无新增第三方依赖（仅标准库 + Flask/SQLite）。

## 二、改动文件清单

新增：

- `app/reconcile.py` — 日历配对、三类归类、恒等式、快照构建/持久化/读取、CSV 渲染与序列化。
- `app/recon_routes.py` — 对账页面/CSV 蓝图 `recon` 与三个 JSON API。
- `app/templates/reconcile.html` — 生成表单 + 历史账单页。
- `app/templates/recon_detail.html` — 账单详情（汇总/平衡/各表/逐小时筛选分页）。
- `tests/test_reconcile.py` — 12 个 pytest 用例。
- `scripts/generate_recon_demo.py` — 确定性生成 2026-12 与 M008 演示样表。
- `scripts/smoke_reconcile.sh` — 10 组 36 项端到端冒烟。
- `samples/sample_readings_2026-12.csv`（5949 行）、`samples/extra_meter_m008_2026-11.csv`（720 行）。
- `VERIFICATION.md`（本文件）。

修改：

- `app/__init__.py` — 注册 `recon` 蓝图；新增 `wh`/`swh` Jinja 过滤器。
- `app/db.py` — SCHEMA 增加 `reconciliations`、`recon_rows` 及索引（`CREATE TABLE IF NOT EXISTS`，
  对既有库与全新卷都自动建表）。
- `app/routes.py` — 样表下载白名单增加两个新 CSV。
- `app/templates/base.html` — 导航增加“③ 两月对账单”及高亮。
- `app/templates/index.html` — 新增对账入口卡片、导入卡增加新样表链接。
- `app/static/style.css` — 对账相关样式（类别徽章、平衡面板、筛选栏、分页、行底色等）。
- `README.md` — 新功能口径、样表、目录、流程、API、实测数字与限制。

未改动既有导入/计费逻辑与 `tests/test_trial.py`、`scripts/smoke_e2e.sh`、
`Dockerfile`、`docker-compose.yml`、`requirements*.txt`。

## 三、验过什么（均在本沙箱实际执行）

环境：Python 3.11.2；系统无 pip/ensurepip，用 get-pip 引导 pip 后把
Flask==3.0.3、gunicorn==23.0.0、pytest==8.3.3、pyyaml 装到被 `.gitignore`/`.dockerignore`
排除的 `/workspace/.pydeps/`；无 docker/podman 二进制与 `/var/run/docker.sock`（无 root）。

1. **单元/契约测试**：`PYTHONPATH=/workspace/.pydeps python3 -m pytest tests/ -q`
   → **24 passed**（原 12 + 新 12）。新用例覆盖：
   - 日历锚点：2026-11-09 08 与 2026-12-14 08 同键 `(0,2,8)`；
     11-30 周一第 5 次、12-29 周二第 5 次为单方日历键；月槽位数 720/744。
   - 手算小样例（2 表 8 行）：总量 前 930 / 后 220 / 差 −710；
     三类合计 可比 +30、缺报 −650、日历 −90，求和 −710；
     含两侧显式 0 的可比行、单侧缺报行（读数 None vs `0`）、两类日历行。
   - HTML 详情 200 且含平衡徽章/配对规则/截断时刻；CSV 带 BOM、11 列表头与逐锚点值
     （缺报空白、零报 `0`、日历单侧）。
   - **冻结**：生成后上传把 `MT@2026-11-09 08` 从 100 改 999 的更正，
     旧账单 CSV 与页面字节均不变、API 快照仍是 100/+30；重新生成的 #2 反映 999/−869，旧 #1 不变。
   - **失败保留**：同月、乱序、`2099-01/2099-02` 无数据均 400（API）/302+flash（表单），
     旧详情与 CSV 仍 200 且 8 行；未知 id 404。
   - API `meter/category/limit/offset` 筛选分页；20 组随机快照恒等式；
     随仓库全部样表导入后对账 **7008 行、9 表、`balance_gap_wh=0`**。
2. **真实 HTTP 端到端（最终代码、全新临时 DB）**：
   以 Dockerfile CMD 等价命令
   `DB_PATH=/tmp/recon-smoke/energy.db PYTHONPATH=/workspace/.pydeps python3 -m gunicorn -b 127.0.0.1:8000 -w 2 --timeout 60 wsgi:app`
   起服务（`/healthz` 200），依次运行：
   - `DB_PATH=... bash scripts/smoke_e2e.sh` → **SMOKE RESULT: ALL CHECKS PASSED**
     （原 13 组流程无回归：导入原子回滚、更正、补报、计费、导出、留痕等）。
   - `BASE_URL=http://127.0.0.1:8000 bash scripts/smoke_reconcile.sh`
     → **SMOKE RECON RESULT: ALL CHECKS PASSED**（10 组、36 项 PASS）。
     关键实测（确定性样表，生成时含 11 月更正+补报）：
     - 账单 #1：前月 25,493,925 Wh、后月 26,649,648 Wh、总差 **+1,155,723 Wh**；
       可比 4701 行/合计 −751,507；缺报 1347 行/合计 +512,010；
       日历 960 行/合计 +1,395,220；**三项和 = 总差，gap=0**。
     - 锚点：M002 第二周一 08（11-09 3123 ↔ 12-14 缺报）→ 缺报 −3123；
       M006 第一周六 03（11-07 5062 ↔ 12-05 显式 0）→ 可比 −5062；
       M008 仅 11 月：672 缺报 + 48 日历；M009 仅 12 月：672 缺报 + 72 日历。
     - 生成后导入 `M001@2026-11-03 09=7777` 更正：#1 CSV 四次下载 SHA-256 相同、
       页面无 `7,777`；失败生成后 #1 仍可查下载；重新生成 #2 的 CSV 含 7777 且哈希不同，
       历史列表 2 张、#1 仍冻结。
     - 筛选 `?meter=M008&category=missing` 显示“当前筛选共 672 行”；
       默认明细分页“第 1 / 71 页 · 每页 100 行”。
3. **静态/配置核对**：所有新增/修改 Python 文件 `py_compile` 通过；
   两个 shell 脚本 `bash -n` 通过；`docker-compose.yml` PyYAML 解析通过，
   服务/端口/卷/环境变量/健康检查符合预期；Dockerfile 各 `COPY` 源路径存在。
4. **改动核对**：完成后重新运行全量测试与两套冒烟（最终代码、全新 DB）均通过；
   服务器验证后已停止，端口 8000 释放，避免影响后续 `docker compose up` 映射。

## 四、怎么试（有 Docker 的环境）

```bash
cd /workspace
docker compose up --build        # 打开 http://localhost:8000
# 首页下载并依次导入：sample_readings_2026-11.csv
#   （可选 correction_2026-11.csv、supplement_2026-11.csv、extra_meter_m008_2026-11.csv）
#   以及 sample_readings_2026-12.csv
# 导航“③ 两月对账单” → 默认 2026-11 → 2026-12 → 生成对账单 → 查看平衡与明细、下载 CSV
```

无 Docker 时的本地等价验证：`pip install -r requirements.txt pytest` 后
`PYTHONPATH=. python3 -m pytest tests/ -q`；或 `python3 wsgi.py` 后跑两个 smoke 脚本。

## 五、还没完成 / 限制

1. **未实跑 `docker compose build/up`**：本沙箱没有 Docker CLI/守护进程/socket、无 root，
   无法真正构建镜像与编排；已用镜像 CMD 的同一 Gunicorn 命令在本地对最终代码跑通
   全部测试与两套冒烟，Compose YAML 与 Dockerfile 源路径已核对。
   镜像构建/Compose 起服务需在有 Docker 的环境做最后一次确认（预期无新依赖、无额外步骤）。
2. **无浏览器自动化/截图**：页面交互由 Flask Test Client 断言 + curl 真实 HTTP 冒烟
   （含 HTML 内容、重定向、cookie flash、CSV 字节哈希）覆盖，未做真实浏览器点击与视觉检查。
3. 对账账单为**只增快照**，暂无账单删除/归档 UI；无登录/多用户隔离（沿用原工具定位）。
4. 配对口径严格按题目规则（星期几第几次出现 + 整点）；跨月“第 5 个星期几无对应”
   归入日历差额是规则的直接结果，样例中该类金额较大，属日历效应而非错误。
5. 新增 2026-12/M008 样表为固定种子合成数据，仅用于演示与核验；真实使用上传实际 CSV。
6. 未执行 git commit（用户未要求）；工作区沿用会话开始时的 git 索引状态
   （基线文件在索引中为删除、工作树为完整文件），所有交付文件均在 `/workspace` 工作树中。
