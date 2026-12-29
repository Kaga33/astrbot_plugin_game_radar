# AGENTS.md — 项目开发规范

本项目 (`astrbot_plugin_game_radar` / `game-pulse-radar`) 采用**双模式共用内核**架构：既可作为 **AstrBot 插件**安装运行，也可独立通过 **GitHub Actions** 将定时抓取的 `latest.json` 与实时看板 `README.md` 发布到独立孤儿分支 `data`。所有改动必须同时保证两种模式正常。

进入项目时先读本规范，再读 [最新交接](docs/HANDOFF.md)。按任务核对 [数据源与快照约定](docs/DATA_SOURCES.md)、[用户说明](README.md) 和 [贡献指南](CONTRIBUTING.md)。`PLAN.md` 保留早期规划，交接中的待办不代表已授权执行。

## 1. 核心架构红线

1. **相对导入铁律**：`src/` 下所有跨模块导入**必须使用相对导入**（`from .xxx` / `from ..xxx`），严禁改回 `from src.xxx`，防止在 AstrBot 环境中与其他插件的 `src/` 目录产生命名空间冲突。
2. **依赖同步与隔离**：运行依赖必须在 `pyproject.toml` 与 `requirements.txt` 保持一致；**严禁将 `astrbot` 加入任何依赖清单**，确保非 AstrBot 用户独立可用。根目录 `__init__.py` 必须保留。
3. **AstrBot 插件规范（v3.5 / v4）**：
   - 根目录 `main.py` 中的插件类继承 `Star`，**不要使用已废弃的 `@register` 装饰器**。
   - 运行期缓存与订阅数据只能写入 `StarTools.get_data_dir()`（`cache.json`、`subscriptions.json`），禁止写入插件源码目录。
   - 运行期日志必须统一使用 `from astrbot.api import logger`（`src/` 内部统一通过 `from .logger import logger` / `from ..logger import logger` 导入，独立 CLI 模式自动降级为轻量 stderr 输出），严禁使用 Python 内置 `logging` 模块及 `logging.basicConfig`。
   - 后台异步任务与资源必须在 `terminate()` 中取消清理；新增或修改配置项需同步更新 `_conf_schema.json`；发布功能或修复更新时需同步递增 `metadata.yaml`、`pyproject.toml` 与 `uv.lock` 的版本号（并打对应 Git Tag），确保 AstrBot 用户能检测到更新；**正式提交版本更新、打附注 Tag 与发布 GitHub Release 时，必须附带简单明了的更新内容说明（Changelog / Release Notes）**。
   - 指令参数解析须兼容前置插件改写 `event.message_str`（如身份标记前缀 `[主人(uid)] `），手动截取指令尾部严禁使用 `^` 锚定行首，应按边界定位命令词后截取；游戏别名/区服解析须先做完整别名与区服后缀匹配，再以 `rsplit` 按冒号/斜杠拆分，避免破坏含中文冒号 `：` 的官方全称。
   - 兑换码消息投递规范：兑换码查询（`/兑换码`、`/radar codes`）、综合状态总览（`/radar <游戏> [区服]`、`/radar status`）与定时推送（`_push_once`）会彻底过滤已过期与 `[往期]` 历史码并按 `src/code_ranking.py` 的归一化等效抽数规则由高到低排序；无任何有效兑换码时直接回简短纯文本提示，**不渲染空卡片**；在 `aiocqhttp`（OneBot v11）**群聊**下采用“外层 1 句简短摘要 + 内层 `Nodes` 合并转发（第 1 条为总览卡片图，第 2~N 条为按价值降序排列的逐条纯兑换码文本，零多余标点前缀方便长按复制）”形态，合并转发内图异常则退回外发卡片+纯码转发，其余失败降级纯文本；在 **OneBot 私聊及非 OneBot 平台**自动降级为「1 张总览卡片 + 1 条纯兑换码汇总文本（每行一个纯码）」（渲染失败则降级纯文本）；维护更新优先渲染维护状态卡片并突出状态色块与倒计时，查无维护记录时直接回简短纯文本；`query_game_radar` LLM Tool 在 OneBot 群聊命中超过 5 条有效码时亦先合并转发图文总览与逐条纯码再返回精简摘要；`src/service.py` 仅输出纯 Python 的 `CodesForwardBundle` / `PushPayload`（严禁引入 `astrbot` 组件），`SubscriptionStore` 须保持 `compute_push_notifications()` 向后兼容并在 `subscriptions.json` 的 `session_meta` 中记录会话平台与 `self_id`。
   - 插件市场上架与运行期约束：根目录保留 `256×256` 透明 PNG `logo.png`（由 `assets/logo.svg` 生成，严禁将图片转换依赖写入依赖清单）；`metadata.yaml` 的 `version` 与 `astrbot_version` 均**不带 `v` 前缀**且同步更新 `pyproject.toml` 描述；`.gitattributes` 使用 `export-ignore` 排除非发布目录与文档以保证发行包 `< 16 MB`（目录路径**严禁带末尾斜杠**，新增非运行期顶层文件须同步补充，运行期引用的 `assets/` 与 `data/` 须保留）；运行期严禁引入同步阻塞网络请求（`requests`、`urllib.request`、`httpx.Client` 等），统一通过 `src/http_client.py` 的 `build_client()` 构建 `httpx.AsyncClient`，由 `build_ssl_context()` 同时信任系统根证书与 `certifi`（尊重 `SSL_CERT_FILE`/`SSL_CERT_DIR`，严禁 `verify=False`）。
4. **数据分支隔离与幂等**：
   - `main` 分支只保留插件源码、配置与 `data/manual_override.json`；`data/latest.json` 与 `data/latest_v2.json` 均已加入 `.gitignore`，严禁将其重新纳入 `main` 分支追踪或写入编造/测试假数据（本地手工补录请使用 `data/manual_override.json`）。
   - GitHub Actions 定时工作流通过 `git worktree` 将 `latest.json`、`latest_v2.json` 与 `--readme-out` 生成的独立看板 `README.md` 独占发布至孤儿分支 `data`（严禁向 `main` 提交或推送）；默认远程数据地址与 `_conf_schema.json` 指向 `data` 分支根目录，并由 `derive_jsdelivr_mirror()` 动态推导 `@<ref>/<path>` 镜像回退（禁止写死 `@main/data/`）；`src/service.py` 的 `LEGACY_DATA_URL_MAP` 须保持对本仓库旧版 `main/data/latest.json` 地址的向后兼容自动迁移，同时不得改写第三方 Fork 地址。
   - **双文件发布与老版兼容红线**：`data` 分支同时产出 `latest.json`（永久仅输出满足旧版 `^[A-Z0-9]{4,32}$` 的英文数字码，确保现网旧版插件与第三方下游 100% 兼容不报错）与 `latest_v2.json`（含中文兑换码的完整快照）；插件远程同步优先拉取 `latest_v2.json`，遇 404 或失败时静默回退 `latest.json`；涉及数据模型或快照改动须保留旧模型回读测试；常驻人工码（`manual_override.json` 中显式 `status="active"` 且 `expire_at=null`）豁免 14 天 TTL。
   - 内容未实质变化时保持 `generated_at` / `updated_at` 不变，避免产生空提交；`update_readme()` 需同时兼容占位符替换（`<!-- RADAR_START -->` / `<!-- RADAR_END -->`）与无占位符时的独立看板生成。
5. **数据源合规**：仅使用公开免登录接口，严禁硬编码私有 Cookie/Token 或绕过验证码/风控；多数据源必须各自捕获异常，单源失败不得影响其余数据源及游戏；仅当某款游戏的**全部**数据源均失败时抛出异常，以便上层识别失败并触发回退。HTTP 异常日志统一通过 `format_http_error()` 输出单行摘要（去除 MDN 链接），已知受地区/WAF 限制的海外或社区备源返回 403 时应短路并仅记一次 `INFO`（仍计为该源失败以保留全源失败抛异常语义），未命中有效期的兑换码明细保持 `DEBUG` 级别。
6. **图文卡片与离线零外链**：`src/render_card.py` 作为纯标准库独立 HTML 模板层负责帮助卡（`build_help_card_html`）、订阅看板卡（`build_subs_card_html`）、兑换码总览卡（`build_codes_card_html`）、停服维护情报卡（`build_maintenance_card_html`）与支持游戏清单卡（`build_games_card_html`），严禁引入 `astrbot`、`pydantic`/`.models`、第三方浏览器/绘图依赖或外部图片/CDN 链接（`radar_data` 采用鸭子类型读取）；`src/card_renderer.py` 作为非 AstrBot 独立运行可选渲染适配层，仅在调用且本地已安装可选渲染器（如 `playwright`）时延迟加载导出图片，否则自动降级输出静态 HTML 或纯文本（严禁将重型渲染依赖写入 `pyproject.toml`/`requirements.txt`）；卡片支持 `dark`（默认）/ `light` / `auto` 双主题（配置项 `card_theme` 及指令临时切换）；渲染帮助/订阅/游戏卡前须先调用 `service.get_data(force_refresh=False)`（带超时兜底降级为 `未知`）；Logo 与图标统一内联为 Base64 Data URI 并内置缺图 SVG 首字徽章兜底；胶囊徽章与指令框统一使用 `inline-flex` + `line-height: 1` 与纯 CSS 圆点/内联 SVG 保证跨平台垂直居中；卡片统一采用单列全宽瑞士高对比信息流（以粗细分割线与柔和背景带分层，禁用多层嵌套边框与弥散发光），游戏列表随适配器纵向扩展，分服列须采用双段式状态色块直显区服名（含订阅态）与该服实时状态（禁止仅用小圆点示意）并支持多区服网格换行；全卡最小字号 >= 11.5px，官方图标须配 1px 边界描边与底色衬底防深浅背景融合，维护中状态使用实底高对比告警块；卡片须在 `html` 元素铺背景并声明数值型 `viewport` 宽度以防白边或裁切；`main.py` 调用 `html_render` 必须显式传入高画质 `options`（避免 AstrBot 默认 `1x + JPEG q40` 模糊），并按“扩展参数 → 标准参数重试 → 降级纯文本”两级容错。
   - 值班兔主标以 `assets/logo.svg` 为源，同步导出 `assets/logo.png` 与根目录 `logo.png`。场景图放在 `assets/bunny/`，每张卡只内联本次展示的动作，缺图时回退到主标。按当前会话和卡片实际展示的区服、记录选图，保留文字状态、时间与原有纯文本回复。
7. **开源协议**：本项目使用 **GNU AGPL-3.0**（`AGPL-3.0-or-later`），新增文件与文档切勿误写为 MIT。

## 2. 新增游戏适配器

1. 在 `src/adapters/` 下新建单个 `.py` 文件，继承 `BaseGameAdapter`（同厂游戏优先复用 `BaseHoyoverseAdapter` / `BaseKuroAdapter`；抽象基类不设有效 `game_id`，共享工具模块须以下划线开头如 `_web_utils.py`，以免被 `discover_adapters()` 误注册），声明 `game_id`、`display_name`、`aliases`、`supported_servers`、`icon_filename`，并实现 `fetch_codes()` 与 `fetch_maintenance()`。
2. 优先复用基类的 `build_codes_from_text()`（内置 4 层有效期确认链：API 字段 → 主帖正则 → 同期关联帖正则 → 可选 LLM）与 `build_maintenance_from_text()`；维护公告解析须显式跳过「不停服更新公告」等非停服热更通告，避免误报停服维护；社区聚合源须过滤单账号限用码与已过期码，并将海外时区（UTC / JST / UTC-7 等）统一换算为 `CN_TZ`（`+08:00`）；若适配器接入权威聚合主源且该源下架无明确过期时间的条目需自动退役，须声明 `authoritative_code_sources` 并在 `merge()` 中按前缀匹配处理，且须遵守以下约束：
   - **权威源分服退役与幂等**：下架退役必须按当次**实际成功请求且返回有效数据结构**的 `(source_prefix, server)` 范围执行（严禁因超时、HTTP 200 缺字段异常对象或单服备源成功而误退役另一服历史码，亦不得把未请求的备源标为成功）；无新活跃证据的二次合并严禁复活已 `expired` 条目。
   - 无期限码只在同来源、同服、同码被当轮有效清单确认时续期。缓存回读、其他码变动和部分失败都不能成为续期证据。明确归档可以跨来源作用于同服同码，来源冲突只暂缓无期限码，不能推造截止时间。记录成功范围时区分有效空清单、不可解析响应和仅用来查冲突的备源。
   - 整份清单解析完成后，用 `mark_authoritative_code_scope(..., codes=...)` 传入跨源去重前的分服条目。保留官方展示链接时也要保留本轮逐码证据。不得从适配器声明、空白响应或其他来源的同名码推断本轮验证成功。
   - 混列多区服的汇总表须逐码核对适用区服。空白行不得继承上一行的区服和期限。按官号转载补录时核对原帖链接、发布身份、时间和正文。滚动消息列表不能作为整服下架证据，同站多种展示形式只算一个来源。
   - 公告以区服和维护窗口匹配。延期时撤回失效的原结束时间，保留已知补偿和追加条件。不得以补偿领取期限或提醒停止时刻代替实际开服时间。迟到的原公告不得覆盖已确认的修订。
   - 新来源和局部失败在 `run_adapter()` 统一汇总。核对可见码使用 `is_valid_active_code()`，对照带历史的 CLI、空缓存直连、远程快照二次合并及查询、卡片、推送。OneBot 群消息超过单批容量时分批发送全部纯码。
   - **游侠网共享源限速与分服隔离**：多游戏共用游侠网（`so.ali213.net`）须统一走 `src/adapters/_web_utils.py` 全局限速器（防 HTTP 429），并按单码子句严格分服隔离（含否定语义与部分标注列表守卫）。
   - **官方长图识图触发边界**：`LLMParser.parse_images()` 仅在显式配置 `LLM_VISION_MODEL` 时触发（绝不复用纯文本 `LLM_MODEL`），且仅对官方回顾长图确实刊登兑换码的游戏启用（如异环；鸣潮官方长图不含码故不启用）。
3. 需在 `assets/icons/{game_id}.png` 配备官方 `96×96` 轻量量化 PNG 图标（单张 `<= 15 KB`，全游戏总计 `< 120 KB`），在 `src/service.py` 的 `GAME_ALIASES` 中补充常用中文/英文简称，在 `src/code_ranking.py`（`_REWARD_RULES`）补充该游戏的抽卡券、核心抽卡货币（按 1 抽 = 1000 分归一化）、养成材料与基础货币关键词，并同步将实测可用接口记录到 `docs/DATA_SOURCES.md`。
4. 在 `tests/fixtures/` 添加脱敏模拟响应；适配器单测按厂商/分组拆分至独立测试文件（如 `tests/test_adapters_hoyoverse.py`、`tests/test_adapters_kuro.py`、`tests/test_adapters_t2.py`），使用 `respx` 覆盖正常解析、部分源失败容错及全源失败抛异常，并同步更新 `tests/test_adapters.py`（`discover_adapters()` 全量断言）、`tests/test_render_card.py`（`EXPECTED_GAME_IDS`）、`tests/test_astrbot_plugin.py`（统一 `logger` 模块清单）、`tests/test_code_ranking.py` 与 `tests/test_service.py`（别名与区服解析）。
5. 按需同步更新 `_conf_schema.json`（`default_games.description`）、`README.md`、`main.py`（`query_game_radar` 文档字符串）、`metadata.yaml`（`short_desc` / `desc`）、`pyproject.toml`（`description`）中的支持游戏列表与数量描述，以及 GitHub 仓库的 About 描述与 Topics。

## 3. Windows 与运行环境约定

- **时区**：统一使用 `src/config.py` 中的 `CN_TZ = timezone(timedelta(hours=8))`，**禁止使用 `zoneinfo("Asia/Shanghai")`**（Windows 默认缺少 `tzdata`）。
- **编码与换行**：所有文本与 JSON 文件统一使用 UTF-8 + LF（遵循 `.gitattributes`）。
- **命令执行**：本机系统 `python`/`py` 为 WindowsApps 存根，统一使用 `.venv\Scripts\python.exe` 或 `uv run`；Windows PowerShell 5.1 不支持 `&&`，请使用 `;` 配合 `$LASTEXITCODE` 或分步执行。
- **沙盒限制**：Windows 标准沙盒会阻断网络及 Python `asyncio` loopback `socketpair`（导致 `WinError 10013` 或挂起）。`tests/conftest.py` 已内置异步测试的 `0.5s` loopback 快速失败探测（配合 `pyproject.toml` 的 `faulthandler_timeout = 30` 防挂起）：`ruff check` 与纯同步单测可在沙盒内执行，含异步测试的完整 `pytest` 与 `--dry-run` 需在允许 loopback/网络的环境中执行。

## 4. 改动后必跑校验

涉及过期、保留期或缓存的测试应固定项目时钟。验证远程地址选择与回退时，隔离随包人工规则并断言返回码仍然有效。验证人工规则时使用独立样本，分别覆盖截止前后和重复合并。

```powershell
.venv\Scripts\python.exe -m ruff check .
.venv\Scripts\python.exe -m pytest -q
# 涉及适配器或解析逻辑改动时，额外执行一次线上联调（dry-run 不改写仓库文件）：
.venv\Scripts\python.exe -m src.main --dry-run
```

## 5. 版本与线上验收

- 发布时同步三个版本字段并执行 `uv lock --check`。将面向使用者的变更记录到 [更新记录](docs/CHANGELOG.md)，在版本提交、附注标签和 GitHub Release 中保留同一份更新说明。核对标签指向已通过 CI 的版本提交。
- 对数据更新工作流做线上验收时，记录触发方式、运行链接、源码提交和实际的 `data` 提交。分别检查两份 JSON、由完整快照生成的看板和插件远程回读。区分 Actions 成功、局部抓取失败和镜像缓存延迟。无变化跳过提交时，应核实线上文件内容。
- 将实测结果和限制写入 [交接文档](docs/HANDOFF.md)。后续纯文档提交保留原发布标签的位置，勿把抓取快照或实时看板提交到 `main`。
