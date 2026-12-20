# Game Pulse Radar 迭代开发规划 (`PLAN.md`)

当前工作区覆盖 10 款游戏的国服与国际服。进入项目请先看 [项目规范](AGENTS.md) 和 [最新交接](docs/HANDOFF.md)，实际接口见 [数据源清单](docs/DATA_SOURCES.md)。初期按 9 款规划，后续加入异环。下文第 3 至 6 节保留历史方案及当时的里程碑，当前版本以[更新记录](docs/CHANGELOG.md)和[正式发布页](https://github.com/Kaga33/astrbot_plugin_game_radar/releases/latest)为准。

---

## 1. 目标概览

1. **覆盖 10 款游戏**。鸣潮、绝区零及随后接入的八款游戏共用抓取、合并和展示逻辑。
2. **多渠道兑换码采集与区分**：针对 NIKKE 等兑换码散落多渠道的游戏，引入公开免登录的社区聚合源 + `channel` / `tags` 渠道标签，清晰标注来源。
3. **区服差异化查询与订阅推送**：保持简洁的 `cn`（国服）/ `global`（国际服）双区服模型，其余细分渠道通过标签展示；支持用户按游戏指定订阅全服或单服。
4. **帮助卡片渲染与双模式兼容**：设计浅色/二次元清新风帮助卡片，展示插件指令与带小图标的支持游戏列表；AstrBot 模式优先调用内置 `html_render`，无环境/失败自动降级纯文本，且完全不破坏脱离 AstrBot 的独立 CLI 模式。
5. **项目品牌视觉**：为本项目设计原创 Logo，统一融入帮助卡片头部视觉风格与 `README.md` 展示。

---

## 2. 当前支持游戏清单（共 10 款）

| 状态 | 游戏名称 | `game_id` | 常用别名示例 | 适配器基类 / 数据源策略 | 支持区服 | 备注 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 已有 | 鸣潮 | `wuthering_waves` | 鸣潮, mc, ww | `BaseKuroAdapter`（官网 CDN + 库街区） | `cn`, `global` | 复用至新基类 |
| 已有 | 绝区零 | `zzz` | 绝区零, zzz, 绝 | `BaseHoyoverseAdapter`（游戏内公告、国服官网、米游社、miyolive、HoYoLAB、Gachage） | `cn`, `global` | 复用至新基类 |
| 已接入 | 原神 | `genshin` | 原神, ys, gi | `BaseHoyoverseAdapter`（含国服官网，`gids=2`） | `cn`, `global` | 中文码使用完整快照 |
| 已接入 | 崩坏：星穹铁道 | `hsr` | 星铁, 崩铁, 铁道 | `BaseHoyoverseAdapter`（含国服官网，`gids=6`） | `cn`, `global` | 同名码分服核实 |
| 已接入 | 战双帕弥什 | `pgr` | 战双, pgr | 库街区、官网 G144 / G167、TapTap、GachaFeed 官号转载、PocketTactics | `cn`, `global` | 排除台服等区服限定码 |
| 已接入 | 胜利女神：妮姬 | `nikke` | 妮姬, nikke, 胜利女神 | GameKee 福利及汇总帖、Prydwen、Hayasa、Nikke.gg、PocketTactics、TapTap | `cn`, `global` | 按来源核对分服、有效期及整表新鲜度 |
| 已接入 | 蔚蓝档案 | `blue_archive` | 蔚蓝档案, ba, 碧蓝档案 | 国服官网、Nexon Forum、日服公告、PocketTactics | `cn`, `global` | 日服归入 `global` 并标明日服 |
| 已接入 | 明日方舟 | `arknights` | 明日方舟, 方舟, 粥, ak | 官网、游戏内公告、国际服官号转载（Tumblr、RSS） | `cn`, `global` | 识别强制断线的闪断窗口 |
| 已接入 | 明日方舟：终末地 | `endfield` | 终末地, endfield, zmd | 双服官网、TapTap、Prydwen、PocketTactics | `cn`, `global` | 分开重试列表和详情 |
| 已接入 | 异环 | `nte` | 异环, nte, yh | 双服官网、四方上下、游侠网、Prydwen、NTEBuild、PocketTactics | `cn`, `global` | 长图识别需显式配置视觉模型 |

> **数据源合规原则**：所有新增游戏均须在接入前通过实测验证免登录公开接口，将 URL、请求头与实测状态记录到 `docs/DATA_SOURCES.md`；单源异常不得阻断其他源或游戏，仅当某游戏全部源均失败时抛异常触发历史回退。

---

## 3. 核心架构与数据模型升级

### 3.1 数据模型 (`src/models.py`)

遵循向后兼容原则，为新增字段提供安全默认值，确保旧版 `data/latest.json` 与 `data/manual_override.json` 无需手工改写即可正常加载：

1. **`RedeemCode` 与 `ManualCode`**：
   - `server: Literal["cn", "global"] = "cn"`（保持简洁的双区服枚举）。
   - 新增 `channel: str = ""`：标注发放渠道或细分来源（例如 `"前瞻直播"`、`"Discord"`、`"X/推特"`、`"TapTap"`、`"B站"`、`"媒体合作"`、`"日服"`、`"台服"`、`"社区聚合"`）。
   - 新增 `tags: list[str] = Field(default_factory=list)`：可选补充标签（例如 `["限额", "日服专属"]`、`["官服/B服互通"]`），便于展示提示而不污染 `server` 过滤逻辑。
2. **`MaintenanceInfo` 与 `ManualMaintenance`**：
   - 新增 `server: Literal["cn", "global"] = "cn"`，用于区分国服与国际服不同的停服维护时间（如蔚蓝档案、NIKKE）。
3. **适配器元数据 (`BaseGameAdapter`)**：
   - 在基类增加声明式类属性，供帮助卡片、游戏列表和订阅校验自动读取：
     - `game_id: ClassVar[str]`
     - `display_name: ClassVar[str]`
     - `aliases: ClassVar[tuple[str, ...]] = ()`（可逐步统一收敛 `GAME_ALIASES`）
     - `supported_servers: ClassVar[tuple[Literal["cn", "global"], ...]] = ("cn", "global")`
     - `icon_filename: ClassVar[str] = ""`（默认 `{game_id}.png`）

### 3.2 合并与去重策略 (`src/merger.py`)

- **兑换码去重键升级**：由 `code` 改为 `(code, server)`，解决国服与国际服出现同名兑换码或不同有效期时互相覆盖的问题。
- **合并字段保留**：`_merge_code` 中若新抓取的 `channel` 为空，保留历史已识别的 `channel`；`tags` 做有序去重合并。
- **维护去重键升级**：由 `ver:{version}` / `start:{iso}` 升级为包含 `server` 维度（如 `{server}:ver:{version}`），避免国服与国际服同版本号维护记录冲突。
- **空提交防护**：保持现有逻辑，仅在实质内容变更时更新 `updated_at` 与 `generated_at`。

### 3.3 多渠道码聚合与区分策略（以 NIKKE 为代表）

1. **多源并行抓取**：每个多渠道游戏适配器内部维护 2–3 个免登录公开数据源（官网公告 + 社区攻略站/Wiki 聚合页），各源独立 `try/except`。
2. **渠道识别规则**：
   - 解析器依据来源页分类/标注文本自动映射规范化 `channel`（如标题含 `Livestream/前瞻/直播` → `前瞻直播`，含 `Discord` → `Discord`，含 `Twitter/X` → `X/推特`，含 `TapTap` → `TapTap`，含 `B站/Bilibili` → `B站`，社区汇总未标明具体渠道 → `社区聚合`）。
   - 仅收录**公开通用兑换码**，过滤明显标注为“一人一码 / 限单账号”的礼包码（或无有效通码特征的文本）。
3. **展示格式**：
   - 文本/Markdown 表格在区服后附带渠道与标签，例如：
     `- NIKKE2026（国际服 · Discord）| 奖励：珠宝×300 | 过期：2026-12-10 23:59`

### 3.4 按区服查询与订阅推送 (`src/service.py` & `main.py`)

1. **区服参数解析 (`resolve_server`)**：
   - 支持自然语言别名：
     - `cn`：`国服` / `国` / `cn` / `简中`
     - `global`：`国际服` / `国际` / `外服` / `海外服` / `global` / `os` / `日服` / `台服`（若输入日服/台服可映射至 `global` 并在返回提示中说明）
     - `all`：留空 / `all` / `全部` / `全服`
2. **订阅存储结构升级 (`SubscriptionStore`)**：
   - 存储格式升级为：
     ```json
     {
       "schema_version": 2,
       "initialized": true,
       "targets": {
         "umo_example": {
           "nikke": ["cn", "global"],
           "wuthering_waves": ["cn"]
         }
       },
       "pushed_codes": ["nikke:global:CODE123"],
       "pushed_maintenance": ["nikke:cn:2026-12-01T06:00:00+08:00:upcoming"],
       "pushed_last_seen": {}
     }
     ```
   - **无损向后兼容**：
     - 读取旧版 `targets: dict[str, list[str]]` 时，自动在内存中转为 `{gid: ["cn", "global"]}`（全服）并在下次保存时写回新版格式。
     - 推送去重检查同时兼容旧键 `f"{gid}:{c.code}"` 与新键 `f"{gid}:{c.server}:{c.code}"`，防止老用户升级插件后被历史已推送过的旧码刷屏。
3. **指令交互扩展**：
   - 查询指令支持可选区服参数（顺序兼容，如 `/兑换码 妮姬 国际服`、`/兑换码 国际服`、`/维护 蔚蓝档案 国服`、`/radar status 妮姬 国服`）。
   - **批量订阅与解析规则（新增）**：
     - `/radar sub <条目1> [条目2 ...]`：支持**一次订阅多个游戏及各自区服**，兼容多种自然写法（空格或逗号分隔）：
       - 连写形态：`/radar sub 鸣潮 原神全服 明日方舟国际服`
       - 分隔符形态：`/radar sub 鸣潮, 原神:全服, 明日方舟:国际服`
       - 传统单游戏形态：`/radar sub 妮姬 国服`（相邻的“游戏名 + 区服词”自动合并解析）
       - 省略区服默认全服（如 `鸣潮` → `wuthering_waves: ["cn", "global"]`）；若整条命令仅传空参数则订阅 `default_games` 全服。
       - 多次执行为追加合并模式；若输入中包含无法识别的项，返回明确错误提示而不破坏既有订阅。
     - `/radar unsub [条目1 条目2 ...]`：与 `sub` 采用同一套批量解析器，支持同时退订多个游戏或指定区服（如 `/radar unsub 鸣潮 明日方舟国际服`）；全留空则清空当前会话订阅。
     - `/radar subs`（查看当前订阅）：展示当前会话已订阅的所有游戏及各自订阅的区服（例如 `• 鸣潮：国服 / 国际服`、`• 明日方舟：仅国际服`），并附带当前 `enable_push` 定时推送开关状态提示。
     - `/radar games`：查看当前支持的所有游戏、常用简称与支持区服。
     - `/radar help [text]`：默认渲染图文帮助卡片；带 `text` 参数时直接输出纯文本。
   - LLM 工具 `query_game_radar` 同步增加可选参数 `server: str = ""`（`cn` / `global` / `all`），并动态更新 docstring 中的支持游戏说明。
   - `_conf_schema.json` 中 `default_games` 默认值与描述同步更新。

---

## 4. 品牌 Logo、游戏图标与帮助卡片设计

### 4.1 视觉规范（浅色 / 二次元清新风）

- **色彩基调**：
  - 背景：清透浅色渐变（如 `#F4F8FF` → `#EEF4FF` → `#F9F5FF`），搭配柔和点阵/轻玻璃拟态白底卡片（`rgba(255, 255, 255, 0.88)` + 细淡蓝描边）。
  - 主强调色：晴空蓝 `#3B82F6` / 青碧 `#06B6D4` + 柔和樱粉/薰衣草紫点缀（呼应二次元清新感与“雷达脉冲”主题）。
  - 文字：深灰蓝 `#1E293B`（主标题）与 `#64748B`（辅助说明），确保高对比度与易读性。
- **项目自有 Logo (`assets/logo.svg` & `assets/logo.png`)**：
  - 原创设计：圆角方形/圆形雷达表盘，融合同心信号波纹、清透渐变扫描扇区与星芒光点（象征二次元游戏星光与实时信号捕捉）。
  - 应用位置：帮助卡片左上角 Header 徽标 + `README.md` 顶部居中展示。

### 4.2 游戏小图标资产 (`assets/icons/`)

- 存放路径：`assets/icons/{game_id}.png`（9 款游戏各 1 张）。
- 规格要求：统一 `64x64`（或 `96x96`）正方形 PNG/WebP，单张体积控制在 `5–15 KB`（总计 `< 120 KB`），渲染时通过 CSS `border-radius: 10px` 呈现统一圆角质感。
- **离线容错**：渲染卡片时由 `src/render_card.py` 直接读取本地文件转为 `data:image/png;base64,...` 内联，**零外链请求、永不裂图**；若某个新适配的游戏尚未放置图标，自动回退为基于 `game_id` 哈希色生成的清新首字 SVG 徽章。

### 4.3 帮助卡片信息布局 (`src/render_card.py`)

卡片宽度建议 `820px`（适配手机 QQ / 微信 / Discord / Telegram 竖屏清晰浏览），自上而下分为 4 个区块：
1. **Header 横幅**：项目 Logo + 标题「游戏前瞻雷达 · Game Pulse Radar」+ 副标题 + 当前版本徽章（如 `v0.2.0`）。
2. **支持游戏矩阵（3 列网格卡片）**：每个游戏格子包含：
   - 左侧：游戏小图标（36×36 圆角）
   - 右侧：游戏中文名 + 快捷别名提示 + 支持区服胶囊标签（`国服` / `国际服`）
3. **常用指令速查表（双列或清晰列表）**：
   - 查询类：`/兑换码 [游戏] [区服]`、`/维护 [游戏] [区服]`、`/radar status [游戏] [区服]`、`/radar games`
   - 订阅类：`/radar sub <游戏[区服] ...>`、`/radar unsub [游戏[区服] ...]`、`/radar subs`
   - 管理/帮助：`/radar refresh`（管理员）、`/radar help [text]`
4. **Footer 脚注**：数据来源说明 + 提示「支持自然语言直接问机器人（LLM Tool）」+ GitHub 仓库标识。

### 4.4 双模式解耦实现（核心架构保证）

为严格遵守“脱离 AstrBot 也可独立运行、零 `astrbot` 强依赖、不增加重型浏览器依赖”的约束：

- **`src/render_card.py`（纯标准库模块）**：
  - 仅依赖 Python 标准库（`base64`, `html`, `pathlib`）及项目内部 `discover_adapters()`。
  - 提供 `build_help_card_html(adapters, version) -> str` 与 `build_help_text(adapters, version) -> str`。
  - **独立 CLI 模式**：`src/main.py` 新增可选参数 `--export-help-html <path>`，允许无 AstrBot 环境下直接导出静态 HTML 卡片用于本地浏览器预览或自动化视觉验收。
- **AstrBot 插件层 (`main.py`)**：
  - `/radar help` 执行流程：
    1. 若用户传入 `text`，直接 `yield event.plain_result(build_help_text(...))`。
    2. 否则调用 `build_help_card_html(...)` 生成自包含 HTML，尝试调用 `await self.html_render(html_str, {})` 获取图片路径/URL 并 `yield event.image_result(img_url)`。
    3. 若 `html_render` 不可用（例如旧版本、未配置渲染服务或运行异常），记录 `logger.warning` 并**无缝降级**返回 `build_help_text(...)`，确保指令在任何环境下 100% 可用。

---

## 5. 分阶段实施路线图

### Phase 1：核心模型、去重与按服订阅升级
- [x] 更新 `src/models.py`：`RedeemCode` 增加 `channel`、`tags`；`MaintenanceInfo` 增加 `server`；`BaseGameAdapter` 增加 `aliases`、`supported_servers`、`icon_filename`。
- [x] 更新 `src/merger.py`：兑换码去重键升级为 `(code, server)`，维护去重键加入 `server`，保持幂等与旧数据兼容。
- [x] 更新 `src/service.py`：新增 `resolve_server()`、`parse_subscription_targets()`（支持 `鸣潮 原神全服 明日方舟国际服` 等多游戏批量与连写解析）、`format_games_message()`、`format_subscriptions_message()`；更新消息格式化展示 `channel`/`tags` 与按服过滤；升级 `SubscriptionStore` 支持按游戏+区服订阅及旧版无损迁移。
- [x] 更新 `src/render_readme.py`：Markdown 表格增加渠道/标签信息与多区服维护展示。
- [x] 更新 `main.py` 与 `_conf_schema.json`：指令参数支持 `[游戏] [区服]` 与多游戏批量订阅/退订，新增 `/radar subs` 与 `/radar games`，更新 LLM Tool。
- [x] 补全对应单元测试（`tests/test_merger.py`、`tests/test_service.py`、`tests/test_astrbot_plugin.py`）。

### Phase 2：同厂基类抽离与 T1 游戏接入（原神、星铁、战双）
- [x] 抽离 `src/adapters/hoyoverse_base.py`（`BaseHoyoverseAdapter`），将 `zzz.py` 迁移复用。
- [x] 新增 `src/adapters/genshin.py`（原神）与 `src/adapters/hsr.py`（崩坏：星穹铁道）。
- [x] 抽离 `src/adapters/kuro_base.py`（`BaseKuroAdapter`），将 `wuthering_waves.py` 迁移复用。
- [x] 新增 `src/adapters/pgr.py`（战双帕弥什）。
- [x] 实测上述接口，更新 `docs/DATA_SOURCES.md`，在 `tests/fixtures/` 与 `tests/test_adapters.py` 添加脱敏用例与容错测试。

### Phase 3：T2 多渠道与新厂商游戏接入（NIKKE、蔚蓝档案、明日方舟、终末地）
- [x] 逐一实测公开免登录数据源（含社区聚合源），结果记录至 `docs/DATA_SOURCES.md`。
- [x] 新增 `src/adapters/nikke.py`（实现多源社区聚合 + 渠道自动标注 + 国服/国际服区分）。
- [x] 新增 `src/adapters/blue_archive.py`（国服 + 国际服 Nexon Forum + 日服标签标注）。
- [x] 新增 `src/adapters/arknights.py`（鹰角官网公告 API 维护主力 + 偶发兑换码）。
- [x] 新增 `src/adapters/endfield.py`（终末地官网公告 + 社区聚合源容错）。
- [x] 补全 4 款游戏的脱敏 fixtures 与 `respx` 单元测试（正常解析、部分源失败容错、全源失败抛异常）。

### Phase 4：视觉资产、帮助卡片渲染与文档焕新
- [x] 原创设计并落盘项目 Logo：`assets/logo.svg` 与 `assets/logo.png`。
- [x] 准备并压缩 9 款游戏小图标：`assets/icons/{game_id}.png`（验证尺寸、清晰度与体积）。
- [x] 实现 `src/render_card.py`（浅色二次元清新风 HTML 卡片模板 + Base64 图标内联 + 缺图徽章降级 + 纯文本降级）。
- [x] 在 `main.py` 接入 `/radar help` 的 `html_render` 图片输出与降级逻辑；在 `src/main.py` 支持 `--export-help-html` 以便独立 CLI 预览。
- [x] 更新 `README.md`（顶部 Logo 展示、支持游戏清单、新指令说明与卡片效果说明）。
- [x] 补全卡片渲染与降级逻辑的单元测试。

### Phase 5：全量验证与发布准备
- [x] 执行代码检查与测试：
  - `.venv\Scripts\python.exe -m ruff check .`
  - `.venv\Scripts\python.exe -m pytest -q`
- [x] 执行独立 CLI 线上联调（不改写仓库数据）：
  - `.venv\Scripts\python.exe -m src.main --dry-run`
  - 导出帮助卡片 HTML 在浏览器中检查视觉排版与图标清晰度。
- [x] 同步递增 `metadata.yaml` 与 `pyproject.toml` 版本号（如 `0.2.0`），确认 `requirements.txt` 与 `pyproject.toml` 依赖一致且不含 `astrbot`。

---

## 6. 风险与应对清单

| 风险项 | 影响 | 应对措施 |
| :--- | :--- | :--- |
| **第三方攻略站/Wiki 页面结构变更**（尤其是 NIKKE、终末地） | 单源解析失效 | 每款游戏配置至少 2 个独立公开源 + 单源异常隔离 + `manual_override.json` 兜底 + 持续在 CI/定时任务日志中暴露源告警。 |
| **终末地早期官网/公告接口调整** | 抓取格式变动 | 先通过实测确认稳定 JSON/API，解析层增加防御性字段读取与可选 LLM 兜底。 |
| **AstrBot 环境差异导致 `html_render` 异常** | `/radar help` 报错无响应 | 捕获全部渲染异常并自动降级为纯文本帮助，并提供 `/radar help text` 手动开关。 |
| **旧版用户升级后订阅失效或重复推送** | 群聊被历史旧码刷屏 | `SubscriptionStore` 内置自动格式迁移与新旧去重键双重匹配，单元测试强制覆盖迁移路径。 |
| **独立 CLI 模式误引入 `astrbot` 依赖** | GitHub Actions 或独立脚本崩溃 | `src/` 下严禁导入 `astrbot`（`src/logger.py` 除外），卡片构建器纯标准库实现，CI 在无 `astrbot` 环境下全量跑通测试。 |
