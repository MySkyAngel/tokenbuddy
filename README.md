# 巴迪托肯 Token 消耗看板（TokenBuddy）

本地运行的单机 Windows 桌面看板，把本机 **WorkBuddy** 与 **CodeBuddy** 的模型 Token 消耗合并统计、可视化展示。
Python + 单页 HTML 实现，可打包成单个 exe，带系统托盘与本地 HTTP 服务（默认端口 `18866`），无任何云端依赖。

## 功能

- **两个数据源自动合并**
  - WorkBuddy（主源）：扫描 `~/.workbuddy/logs/**/*.log` 的 `prompt_tokens / completion_tokens / total_tokens`
  - CodeBuddy（附加源）：扫描 `~/.codebuddy/projects/**/*.jsonl` 的逐请求用量 `providerData.rawUsage`
- **KPI**：总计 Token、日均（活跃天）、会话数、轮次（请求）、模型数、输入/输出比、缓存读占比、预估金额（估算）
- **图表**（原生 SVG，无第三方库）：工作空间活跃分布、各模型 Token 消耗、活跃分布、模型用量比例（堆叠）、Token 消耗趋势；后三张随顶部「日 / 周 / 月」粒度联动，全部卡片随联动筛选重算
- **筛选**：顶部「时间粒度 日 / 周 / 月」统一开关（全页仅此一个，不在卡片内重复），切换一次三张图联动；数据固定取全部历史，不再有时间范围筛选。**联动筛选**：点击工作空间或模型条形，全页图表与 KPI 按所选工作空间 / 模型重算（单选、可叠加、再点取消）；来源「全部合并 / WorkBuddy / CodeBuddy」。也支持网址参数 `?gran=day|week|month&ws=&model=` 直达某个组合
- **数据源管理**：页面内启停 / 移除 / 添加附加数据源，自动发现可用日志目录，更换端口，开机自启，自动刷新
- **历史兜底**：日志被轮转删除后，从本地归档库 `files_archive.db` 补回统计；每 6 小时自动归档一次
- **增量缓存**：`usage_cache.json` 按文件 mtime + size 增量重扫，只重算有变化的文件

## 时间粒度（日 / 周 / 月）

顶部「时间粒度」一个开关同时控制三张图，标题、副标题、坐标轴、均值线、tooltip 随粒度一起变化：

| 粒度 | 活跃分布 | 模型用量比例（堆叠） | Token 消耗趋势 |
|---|---|---|---|
| 日 | 24 小时柱状，橙线为 24 格均值 | 按自然日堆叠 | 按自然日折线，日均线；无消耗日补 0 |
| 周 | 周一~周日 7 根柱，橙线为星期均值 | 按 ISO 周（周一起算）合并堆叠 | 按周折线，周均线 |
| 月 | 1 日~N 日柱状，橙线为日期均值 | 按自然月合并堆叠 | 按月折线，月均线 |

- 周/月粒度下的活跃分布由每日总量折算：周 = 把每天归到对应星期求和，月 = 把每天归到对应日期求和（后端 `/api/usage` 无需改动）。
- 当堆叠图桶数超过 10 个时，X 轴标签自动抽稀（约 8 个），柱顶数值只标峰值柱，避免拥挤。
- 也可在地址栏带 `?gran=day`、`?gran=week`、`?gran=month` 直接打开对应粒度，便于截图与分享。

## 联动筛选（工作空间 / 模型）

在「工作空间活跃分布」里点某个工作空间（如 `Wgateway`），或在「各模型 Token 消耗」里点某个模型，**全页立即按该条件重算**：8 个 KPI（总计、日均、会话数、轮次、模型数、输入/输出比、缓存读占比、预估金额）、工作空间、模型、活跃分布、模型用量堆叠、Token 消耗趋势全部跟着变；和顶部「日 / 周 / 月」粒度叠加生效。

- **单选**：每次只选一个工作空间、一个模型（可同时生效）；选中的条形高亮并出现「联动筛选」条，再点一次同一项，或点筛选条上的 `×` / 「清除筛选」即可取消。
- **交叉筛选**：点工作空间时，模型列表仍列出该工作空间下的全部模型（可继续点模型叠加）；点模型时，工作空间列表仍列出全部工作空间并显示它们在当前模型下的用量（可继续点工作空间叠加）。选中项如果排在前 7 / 前 8 之外，会自动补到列表末尾并高亮，不会「选了就点不到」。
- **模型配色**：按全局模型顺序固定配色，筛选前后同一模型颜色不变；KPI「模型数」随筛选结果变化（只选模型时为 1）。
- **空态**：筛选组合下没有消耗时，图表显示「暂无数据」，KPI 为 0，可随时取消筛选。
- **网址参数**：支持 `?ws=Wgateway&model=hy4flash&gran=week` 直接打开某个联动筛选 + 粒度组合；点击筛选或切换粒度时会实时写回地址栏（`history.replaceState`，不产生多余历史记录），刷新页面、收藏或复制链接都能还原同一视图。数据源切换、自动刷新、刷新数据都会保留当前筛选。

### 实现方式

- 解析阶段在 `by_date_cell` 里保存「日期 → 工作空间 → 模型 → {总量、输入、输出、缓存读、请求数、小时分布}」的交叉明细（`CACHE_VER = 6`，首次打开会对全部文件重扫一次，约 6~7 秒）。
- `GET /api/usage` / `POST /api/refresh` 新增 `&ws=&model=` 参数；未传时仍走原有快路径，数字与之前完全一致。带筛选时从交叉明细聚合，返回中新增 `filters`（后端实际生效的筛选）和 `modelOrder`（全局模型顺序）。
- **历史归档的交叉明细是重建值**：对于日志已被删除、只存在 `files_archive.db` 里的旧主源文件（旧版归档没有逐格明细），用当日各工作空间总量、各模型总量作行/列约束，以会话级证据为初值做矩阵调平（IPF）后取整。因此「按工作空间」或「按模型」单独筛选时与未筛选口径**逐 token 精确一致**；只有「工作空间 × 模型」同时筛选、且命中这批已删除旧文件时，是约束内的分配近似值；当日输入/输出/缓存读与小时分布按各格总量占比分摊。
- 前端 `FILTER={ws,model}` 状态 + `sourceQs()` 统一拼接参数；连续快速点击时带请求序号，只采用最后一次请求的结果，避免旧响应覆盖新筛选。

### 接口返回字段（筛选相关）

| 字段 | 含义 |
|---|---|
| `filters.workspace` / `filters.model` | 后端实际生效的筛选值（空串表示未筛选）。前端每次拿到响应后以此为准回填 `FILTER`，所选值不存在时自动清掉 |
| `modelOrder` | 全局模型顺序（不随筛选变化），前端据此固定模型配色与堆叠顺序 |
| `totals` | 当前筛选下的 8 个 KPI：`total / input / output / cached / requests / sessions / models / inputOutputRatio / estCost`；`totals.models` 是「当前筛选后的模型数」，只选模型时为 1 |
| `byWorkspace` | **工作空间分面列表**：只应用「模型」筛选，不应用「工作空间」筛选，所以选中某个工作空间后列表仍保留全部工作空间可切换 / 取消 |
| `byModel` | **模型分面列表**：只应用「工作空间」筛选，不应用「模型」筛选，同上 |
| `byDate` / `byDateModel` / `byHour` / `byConv` / `bySource` | 全部按「工作空间 + 模型」完整筛选后重算；`bySource` 中各数据源合计等于当前筛选总量 |

> 注意：筛选只选模型时，`byModel`（分面列表）之和会大于 `totals.total`（这是交叉筛选的预期行为：列表要保留全部模型选项）；`byDate`、`byDateModel`、`byHour`、`bySource` 之和始终等于 `totals.total`。

## 统计口径

| 数据源 | 解析对象 | 口径 |
|---|---|---|
| CodeBuddy | `*.jsonl` 中带 `rawUsage` 的行 | **总量 = `total_tokens`**（`prompt_tokens` 含缓存读 + `completion_tokens`），**含缓存读**，与 CodeBuddy 界面显示的「Tokens」一致；缓存命中 `prompt_cache_hit_tokens` 另记入「缓存读」，不再从总量中扣减 |
| WorkBuddy | `*.log` 中含 `prompt_tokens` 的响应行 | 逐请求累加 `prompt_tokens + completion_tokens`，日志无缓存字段 |

补充说明：

- **缓存读**：多轮对话中重复发送的上下文前缀命中服务端缓存，计为 `prompt_cache_hit_tokens`。它**同样计积分**，但单价低得多（实测 `deepseek-v4.1-flash`：未命中输入 ≈36、缓存读 ≈0.96、输出 ≈132.5 积分 / 百万 token，每条明细的 `rawUsage.credit` 为实际扣分）；免费模型（如 `hy4flash-free`）`credit` 为 0。
- **去重**：同一文件内按 `(id, messageId, timestamp)` 去重，避免同一次调用重复计数。
- **模型名归并**：`hy4-flash → hy4flash`、`hy4-flash-free → hy4flash-free`。
- **会话归属**：子代理文件 `.../<父会话>/subagents/*.jsonl` 归到父会话；工作空间取顶层 `cwd`。
- **预估金额**：模型总量 × 内置示意单价（`PRICING`，元 / 百万 token），仅供参考。

## 数据与配置位置

| 项目 | 位置 |
|---|---|
| WorkBuddy 主源 | `~/.workbuddy/logs/<YYYY-MM-DD>/*.log` |
| CodeBuddy 附加源 | `~/.codebuddy/projects/<项目>/<会话>.jsonl`（启动时自动注册，名为 `CodeBuddy`） |
| 配置文件 | `%LOCALAPPDATA%\BuddyTokenBoard\config.json` |
| 增量缓存 | `%LOCALAPPDATA%\BuddyTokenBoard\usage_cache.json` |
| 归档库 | `%LOCALAPPDATA%\BuddyTokenBoard\files_archive.db` |

`config.json` 示例：

```json
{
  "port": 18866,
  "logsDir": "C:\\Users\\<你>\\.workbuddy\\logs",
  "extraSources": [
    { "id": "codebuddy", "dir": "C:\\Users\\<你>\\.codebuddy\\projects", "name": "CodeBuddy", "enabled": true }
  ],
  "archiveDb": "C:\\Users\\<你>\\.workbuddy\\restored-2026-11-06\\workbuddy.db",
  "removedDirs": []
}
```

> 修改解析逻辑或统计口径后，需要递增 `app.py` 里的 `CACHE_VER`，让旧的 `usage_cache.json` 整体失效并强制重扫。

## 运行

```powershell
# 源码直接运行（托盘 + 自动打开浏览器）
python app.py

# 只起 HTTP 服务，不开托盘 / 不自动开浏览器
python app.py --server-only
```

依赖：Python 3.10+（实测 3.13）。`pystray`、`Pillow`、`pywin32` 仅托盘与图标需要，缺失时仍可作为纯服务运行。

### 打包 exe

```powershell
pip install pyinstaller pystray pillow pywin32
pyinstaller --noconfirm --clean 巴迪托肯.spec
```

产物为 `dist/巴迪托肯.exe`（`index.html`、`app.ico` 已打进单文件）。

## HTTP API

| 方法与路径 | 说明 |
|---|---|
| `GET /api/usage?range=0&source=all` | 统计结果。`range`：`0` 全部，`N` 近 N 天（页面固定传 `0`）；`source`：`all` 或数据源 id；可选 `&ws=工作空间&model=模型` 联动筛选（未传则该维度不过滤） |
| `POST /api/refresh?range=&source=&ws=&model=` | 强制重扫并返回统计（保留当前筛选） |
| `GET /api/sources` | 数据源列表 |
| `POST /api/sources` | `{"action":"add\|toggle\|remove","id":"…","dir":"…"}` |
| `GET /api/source` / `POST /api/set_source` | 查看 / 切换主源目录 |
| `GET /api/discover?root=` | 从根目录向下发现可用日志目录 |
| `GET /api/archive` | 会话档案（上下文占用，不计入 Token 总量） |
| `POST /api/set_port` | 更换端口 |
| `GET /api/health` | 健康检查 |

## 目录结构

```
app.py            主程序：HTTP 服务、日志扫描与解析、聚合、缓存、归档、托盘
index.html        前端页面：KPI、SVG 图表、数据源管理（零外部依赖）
巴迪托肯.spec      PyInstaller 打包配置（内嵌 index.html 与 app.ico）
app.ico           程序图标
README.md         使用说明与口径文档
```

## 排查提示

- **CodeBuddy 数字对不上**：先看 `~/.codebuddy/projects/<项目>/<会话>.jsonl` 里的 `providerData.rawUsage`，核对 `timestamp`（毫秒）、`model`、`rawUsage.total_tokens` / `prompt_cache_hit_tokens`。
- **CodeBuddy 换了存储位置或字段**：修改 `app.py` 中 `_looks_like_codebuddy_session`（路径判定）、`_scan_codebuddy_session`（字段解析）、`auto_register_codebuddy`（自动注册目录），并递增 `CACHE_VER`。
- **界面「添加数据源」**：只校验含 `.log` 文件的目录；纯 `.jsonl` 的 CodeBuddy 源由启动时自动注册，或直接编辑 `config.json` 的 `extraSources`。
- **误点了「移除」**：被移除的目录会记入 `config.json` 的 `removedDirs`，下次启动不会自动挂回；要恢复请从 `removedDirs` 中删掉该路径后重启。
- **核对联动筛选的数字**：`GET /api/usage?range=0&source=all&ws=<工作空间>` 的 `totals.total`、`sum(byDate)`、`sum(byDateModel)`、`sum(byHour)`、`sum(bySource)` 应完全相等；`byModel` 是分面列表，只选模型时不参与对账（见上节说明）。当日日志仍在追加，两次请求之间总量会自然增长，对比时请以响应内自洽为准。
- **筛选后模型归属有偏差**：只影响「已删除的旧主源归档文件」在 `工作空间 × 模型` 同时筛选下的分配值，重建逻辑在 `app.py` 的 `_synth_cells()`（以 `by_date_workspace` 为行和、`by_date_model` 为列和做 IPF 调平后取整）；工作空间或模型单独筛选是精确值。
- **改了统计口径 / 解析逻辑后**：递增 `build_global_data()` 内的 `CACHE_VER`（当前为 `6`），旧 `usage_cache.json` 会整体失效并重扫全部文件；如果改了归档结构，再递增 `ARCHIVE_VER`（当前为 `2`），旧版归档行不再参与合并。
- **刷新页面后筛选状态**：筛选状态存在网址参数里（`?ws=&model=&gran=`），刷新或收藏链接都会还原；切换来源、自动刷新、点「刷新数据」都会保留当前筛选。