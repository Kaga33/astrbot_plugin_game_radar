<p align="center">
  <img src="assets/logo.svg" width="96" alt="Game Pulse Radar Logo" />
</p>

# game-pulse-radar (`astrbot_plugin_game_radar`)

> 游戏前瞻兑换码与版本更新维护雷达 —— **既可作为 AstrBot 插件一键安装使用，也可独立作为轻量 GitHub Actions 自动化数据看板**（免浏览器依赖）。

目前支持 **10 款**热门二次元游戏（均支持 `国服` / `国际服` 区分）：
- **鸣潮** (`wuthering_waves`) · 别名：`鸣潮` / `mc` / `ww`
- **绝区零** (`zzz`) · 别名：`绝区零` / `zzz` / `绝`
- **原神** (`genshin`) · 别名：`原神` / `ys` / `gi`
- **崩坏：星穹铁道** (`hsr`) · 别名：`星铁` / `崩铁` / `铁道` / `hsr`
- **战双帕弥什** (`pgr`) · 别名：`战双` / `pgr`
- **胜利女神：妮姬** (`nikke`) · 别名：`妮姬` / `nikke` / `胜利女神`
- **蔚蓝档案** (`blue_archive`) · 别名：`蔚蓝档案` / `ba` / `碧蓝档案`
- **明日方舟** (`arknights`) · 别名：`明日方舟` / `方舟` / `粥` / `ak`
- **明日方舟：终末地** (`endfield`) · 别名：`终末地` / `zmd` / `endfield`
- **异环** (`nte`) · 别名：`异环` / `nte` / `yh`

下游机器人插件、前端页面或脚本可以直接拉取仓库 `data` 分支内的标准化 JSON 数据文件：

```text
# GitHub Raw
https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/data/latest.json

# jsDelivr 镜像回退
https://cdn.jsdelivr.net/gh/Kaga33/astrbot_plugin_game_radar@data/latest.json
```

---

## 实时雷达看板

> 本项目已将 GitHub Actions 定时抓取产出的实时看板与 `latest.json` 拆分托管至独立孤儿分支 [`data`](https://github.com/Kaga33/astrbot_plugin_game_radar/tree/data)，以保持 `main` 分支纯净。

- 📊 **在线查看实时看板（维护与兑换码表格）**：[前往 `data` 分支看板](https://github.com/Kaga33/astrbot_plugin_game_radar/tree/data)
- 📦 **GitHub Raw JSON**：`https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/data/latest.json`
- ⚡ **jsDelivr 镜像**：`https://cdn.jsdelivr.net/gh/Kaga33/astrbot_plugin_game_radar@data/latest.json`

---

## 数据结构 (`latest.json`)

所有时间字段均为 ISO-8601 格式且统一为东八区（`+08:00`）。

### 兑换码 (`RedeemCode`)

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `code` | `string` | 全大写兑换码 |
| `game_id` | `string` | 游戏标识（如 `wuthering_waves`、`zzz`、`genshin`、`nikke` 等） |
| `server` | `"cn" \| "global"` | 区服（国服 / 国际服） |
| `channel` | `string` | 发放渠道或细分来源（如 `前瞻直播`、`Discord`、`X/推特`、`TapTap`、`B站`、`日服`、`社区聚合`） |
| `tags` | `list[string]` | 可选补充标签（如 `["限额"]`、`["日服"]`） |
| `rewards` | `string` | 奖励描述 |
| `source_title` | `string` | 来源公告或活动标题 |
| `source_url` | `string` | 来源链接 |
| `expire_at` | `string \| null` | 过期时间（`+08:00`），4 层确认后仍未公布则为 `null` |
| `status` | `"active" \| "expired"` | 有效状态（每次运行按东八区当前时间自动流转） |
| `first_seen_at` | `string` | 首次收录时间（用于无明确过期时间码的 14 天 TTL 过期判定） |
| `updated_at` | `string` | 该条目最近一次实质性更新的时间 |

### 维护信息 (`MaintenanceInfo`)

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `game_id` | `string` | 游戏标识 |
| `server` | `"cn" \| "global"` | 区服（国服 / 国际服） |
| `version` | `string \| null` | 版本号（如 `"3.3"`） |
| `title` | `string` | 维护公告标题 |
| `start_time` | `string` | 维护开始时间（`+08:00`） |
| `end_time` | `string \| null` | 维护结束时间（`+08:00`） |
| `end_time_estimated` | `bool` | 若公告既未写结束时间也未写预计时长，按默认时长推算时为 `true` |
| `compensation` | `string` | 停服维护补偿说明 |
| `status` | `"upcoming" \| "ongoing" \| "completed"` | 维护状态（自动流转） |
| `source_url` | `string` | 来源链接 |
| `updated_at` | `string` | 最近一次实质性更新时间 |

---

## 使用方式一：作为 AstrBot 插件直接部署

### 1. 安装插件

在 AstrBot WebUI 中打开 **插件管理 -> 安装插件**，填入本仓库地址：

```text
https://github.com/Kaga33/astrbot_plugin_game_radar
```

或者手动克隆到 AstrBot 的插件目录并重启/重载插件：

```bash
cd data/plugins
git clone https://github.com/Kaga33/astrbot_plugin_game_radar.git
```

AstrBot 会根据根目录的 [requirements.txt](requirements.txt)、[metadata.yaml](metadata.yaml) 与 [_conf_schema.json](_conf_schema.json) 自动完成依赖安装与配置面板渲染；运行期缓存与订阅数据保存在 AstrBot 隔离数据目录（`StarTools.get_data_dir()`）中。

### 2. 聊天指令与大模型工具

| 指令 | 权限 | 说明 |
| --- | --- | --- |
| `/兑换码 [游戏] [国服\|国际服] [text]` | 所有人 | 查询有效兑换码（自动过滤过期与 `[往期]` 码并按奖励价值降序；OneBot 群聊投递「外层摘要 + 合并转发（总览卡片 + 逐条纯码）」，私聊与其他平台自动降级「总览卡片 + 每行一码纯文本」，附加 `text` 输出纯文本） |
| `/维护 [游戏] [国服\|国际服] [text]` | 所有人 | 查询版本更新停服维护时间、倒计时与补偿卡片（无近期维护记录时直接返回简短纯文本） |
| `/radar [游戏] [区服]` | 所有人 | 快捷查看游戏维护状态卡片与有效兑换码总览（等价于 `/radar status [游戏] [区服]`） |
| `/radar status [游戏] [区服]` | 所有人 | 查看维护状态卡片 + 有效兑换码总览 |
| `/radar codes [游戏] [区服]` | 所有人 | 同 `/兑换码` |
| `/radar maint [游戏] [区服]` | 所有人 | 同 `/维护` |
| `/radar games [dark\|light\|text]` | 所有人 | 查看支持的游戏、简称与实时状态卡片（带 `text` 输出纯文本） |
| `/radar sub [游戏[区服] ...]` | 所有人 | 批量订阅推送（如 `/radar sub 鸣潮 原神全服 明日方舟国际服`；留空订阅默认列表） |
| `/radar unsub [游戏[区服] ...]` | 所有人 | 批量退订指定游戏/区服（留空清空当前会话全部订阅） |
| `/radar subs [dark\|light\|text]` | 所有人 | 查看当前会话订阅看板卡片（展示分服实时状态与有效码数，带 `text` 输出纯文本） |
| `/radar refresh` | 管理员 | 强制立即刷新雷达数据 |
| `/radar help [dark\|light\|text]` | 所有人 | 渲染深色/浅色帮助卡片，高亮本会话已订阅游戏并显示实时状态（带 `text` 输出纯文本） |

- **大模型 Tool**：内置 `query_game_radar` 工具（支持 `game`、`topic`、`server` 参数），开启 AstrBot Agent/工具调用后，可直接用自然语言提问（例如“妮姬国际服最近有什么兑换码？”、“蔚蓝档案国服什么时候维护？”）。在 OneBot/QQ 会话中若命中超过 5 个有效兑换码，工具会自动先通过合并转发发送完整列表，再返回精简摘要给模型以防刷屏。

### 3. WebUI 插件配置说明

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `fetch_mode` | `auto` | `auto`（优先拉取 GitHub 仓库 `latest.json`，失败自动直连官方接口）、`direct`（始终直连官方接口）、`remote`（仅拉取远程 JSON） |
| `data_url` | 仓库 raw 地址 | 远程 `latest.json` 地址（支持逗号分隔多个候选地址；使用默认地址时会自动附带 jsDelivr 镜像回退） |
| `cache_ttl_minutes` | `15` | 本地缓存有效期（分钟），`0` 表示每次查询实时刷新 |
| `enable_push` | `false` | 是否启用后台定时轮询并向 `/radar sub` 会话主动推送新码/新维护（首次检查仅建立基线；维护推卡片，新兑换码推「总览卡片 + 逐条纯码」） |
| `push_interval_minutes` | `30` | 定时推送轮询间隔（最低 5 分钟） |
| `default_games` | `["wuthering_waves", "zzz"]` | `/radar sub` 不指定游戏时默认订阅列表 |
| `card_theme` | `dark` | 各类卡片视觉主题（`dark` 深色护眼 / `light` 浅色 / `auto` 东八区昼夜自动切换） |
| `enable_llm_fallback` | `false` | 直连抓取时是否使用 OpenAI 兼容模型补全非标准公告（关闭时严格使用纯正则模式） |
| `llm_api_key` | `""` | 可选：大模型 API Key（仅 `enable_llm_fallback` 为 `true` 时生效） |
| `llm_base_url` | `https://api.openai.com/v1` | 可选：OpenAI 兼容接口 Base URL |
| `llm_model` | `gpt-4o-mini` | 可选：文本模型名称 |
| `llm_vision_model` | `""` | 可选：多模态视觉模型名称（留空则不触发官网长图识别，绝不复用纯文本 `llm_model` 发图） |

---

## 使用方式二：非 AstrBot 用户独立使用

### 1. 直接读取仓库 JSON

仓库内置的 GitHub Actions 工作流会定时运行并将双文件快照（`latest.json` 与 `latest_v2.json`）及 [data 分支实时看板](https://github.com/Kaga33/astrbot_plugin_game_radar/tree/data) 推送到独立 `data` 分支，其他机器人（NoneBot、Koishi 等）或前端网页可直接读取：

- **`latest.json`**：永久向后兼容旧版严格 ASCII 模型（仅含 `^[A-Z0-9]{4,32}$` 兑换码），老版本插件及既有第三方消费方零报错；
- **`latest_v2.json`**：完整快照（包含原神 / NIKKE 等中文兑换码），保持与 `latest.json` 完全一致的 `schema_version: 1` 字段结构。新版插件配置以 `/latest.json` 结尾的地址时会自动优先拉取同目录 `latest_v2.json`，不可用时无缝回退 `latest.json`。

```text
# 完整快照（含中文兑换码，推荐新消费方使用）
https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/data/latest_v2.json
https://cdn.jsdelivr.net/gh/Kaga33/astrbot_plugin_game_radar@data/latest_v2.json

# 旧版兼容快照（仅 ASCII 英文数字兑换码）
https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/data/latest.json
https://cdn.jsdelivr.net/gh/Kaga33/astrbot_plugin_game_radar@data/latest.json
```

### 2. 本地独立运行与开发

本项目使用 `uv` 管理 Python 3.12 环境与锁定的依赖（`uv.lock`）。

```bash
# 1. 安装依赖（首次运行会自动配置好 Python 与虚拟环境）
uv sync

# 2. 执行一次完整抓取并更新本地 data/latest.json（主 README 无标记块时自动跳过写入）
uv run python -m src.main

# 导出独立实时雷达看板 Markdown（例如用于 data 分支或本地预览）
uv run python -m src.main --readme-out dashboard.md

# 明确跳过看板写入（仅更新 data/latest.json）
uv run python -m src.main --no-readme

# 仅模拟运行，不写入文件
uv run python -m src.main --dry-run

# 仅抓取单款游戏
uv run python -m src.main --only zzz

# 导出静态 HTML 帮助/兑换码/维护/游戏卡片（用于离线浏览器预览；附加 --render-image 可在装有 playwright 时导出图片）
uv run python -m src.main --export-help-html help_preview.html
uv run python -m src.main --export-codes-html codes_preview.html --game 绝区零
uv run python -m src.main --export-maint-html maint_preview.html
uv run python -m src.main --export-games-html games_preview.html
```

运行测试与代码规范检查：

```bash
uv run ruff check .
uv run pytest -q
```

---

## 人工兜底 (`manual_override.json`)

当官方接口临时变更、或前瞻直播期间需要手动补充/修正条目时：
- **独立运行 / GitHub Actions 模式**：编辑仓库内的 [data/manual_override.json](data/manual_override.json)。
- **AstrBot 插件模式**：在插件数据目录（`StarTools.get_data_dir()`，通常位于 `data/plugin_data/astrbot_plugin_game_radar/`）下放置 `manual_override.json`。

人工录入的数据优先级最高，**不会被自动爬虫覆盖**。

```json
{
  "codes": [
    {
      "code": "ZZZ34LIVE",
      "game_id": "zzz",
      "server": "cn",
      "rewards": "菲林×300",
      "source_title": "3.4 前瞻特别节目（人工补充）",
      "source_url": "https://www.miyoushe.com/zzz/",
      "expire_at": "2026-12-06T23:59:59+08:00"
    }
  ],
  "maintenance": [
    {
      "game_id": "wuthering_waves",
      "version": "3.5",
      "title": "《鸣潮》3.5版本更新维护预告",
      "start_time": "2026-12-10T06:00:00+08:00",
      "end_time": "2026-12-10T11:00:00+08:00",
      "compensation": "星声×300"
    }
  ],
  "suppress_codes": ["FALSECODE123"]
}
```

- `suppress_codes`：用于屏蔽自动抓取中可能出现的误识别词条。

---

## 可选：启用 LLM 辅助解析

默认情况下使用**纯正则 + 结构化接口**解析，零外部 API 依赖即可正常运行。

如果你希望在遇到自然语言维护公告或非标准兑换码文案时由大模型辅助补全缺失字段，可复制 `.env.example` 为 `.env`（本地）或在 GitHub Actions Secrets 中配置以下变量（未配置则自动降级为纯正则模式）：

- `LLM_API_KEY`
- `LLM_BASE_URL`（如 `https://api.openai.com/v1` 或任意 OpenAI 兼容接口地址）
- `LLM_MODEL`（如 `gpt-4o-mini`，用于纯文本公告补全）
- `LLM_VISION_MODEL`（可选，如 `gpt-4o-mini` / `qwen-vl-max`；仅显式配置非空时才对官方长图兑换码发起多模态识别，未配置时 0 报错、0 延迟并自动降级为纯文本备源）

---

## 拓展其他游戏

新增游戏只需在 `src/adapters/` 下添加一个实现 `BaseGameAdapter` 的文件，无需修改主调度逻辑。详情请参阅 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [docs/DATA_SOURCES.md](docs/DATA_SOURCES.md)。

---

## 免责声明与开源许可

- 本项目为非官方开源工具，仅供学习交流与信息聚合使用。
- 抓取到的游戏公告、活动文本、兑换码及商标、游戏图标版权归各自游戏研发与发行厂商（库洛游戏、米哈游等）所有。
- 本项目代码基于 [GNU AGPL-3.0 License](LICENSE) 开源。
