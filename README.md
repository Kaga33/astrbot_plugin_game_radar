<p align="center">
  <img src="assets/logo.svg" width="96" alt="游戏动态雷达 · 捧星的值班兔" />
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

查看 [最新正式版与更新说明](https://github.com/Kaga33/astrbot_plugin_game_radar/releases/latest)。

下游机器人、前端页面或脚本可直接读取 `data` 分支的 JSON。需要中文兑换码时请使用完整快照。

```text
# GitHub Raw 完整快照
https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/data/latest_v2.json

# GitHub Raw 旧版兼容快照
https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/data/latest.json

# jsDelivr 镜像
https://cdn.jsdelivr.net/gh/Kaga33/astrbot_plugin_game_radar@data/latest_v2.json
https://cdn.jsdelivr.net/gh/Kaga33/astrbot_plugin_game_radar@data/latest.json
```

---

## 实时雷达看板

> GitHub Actions 将两份快照和实时看板托管在独立的 [`data` 分支](https://github.com/Kaga33/astrbot_plugin_game_radar/tree/data)。看板使用完整快照，显示筛选后的有效码和维护记录。

- 📊 **在线查看实时看板（维护与兑换码表格）**：[前往 `data` 分支看板](https://github.com/Kaga33/astrbot_plugin_game_radar/tree/data)
- 📦 [完整快照](https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/data/latest_v2.json) · [旧版兼容快照](https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/data/latest.json)
- ⚡ [完整快照镜像](https://cdn.jsdelivr.net/gh/Kaga33/astrbot_plugin_game_radar@data/latest_v2.json) · [旧版兼容镜像](https://cdn.jsdelivr.net/gh/Kaga33/astrbot_plugin_game_radar@data/latest.json)

---

## 数据结构 (`latest.json` 和 `latest_v2.json`)

所有时间字段均为 ISO-8601 格式且统一为东八区（`+08:00`）。

### 兑换码 (`RedeemCode`)

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `code` | `string` | 兑换码中的英文字母统一为大写，完整快照也支持中文 |
| `game_id` | `string` | 游戏标识（如 `wuthering_waves`、`zzz`、`genshin`、`nikke` 等） |
| `server` | `"cn" \| "global"` | 区服（国服 / 国际服） |
| `channel` | `string` | 发放渠道或细分来源（如 `前瞻直播`、`Discord`、`X/推特`、`TapTap`、`B站`、`日服`、`社区聚合`） |
| `tags` | `list[string]` | 可选补充标签（如 `["限额"]`、`["日服"]`） |
| `rewards` | `string` | 奖励描述 |
| `source_title` | `string` | 来源公告或活动标题 |
| `source_url` | `string` | 来源链接 |
| `expire_at` | `string \| null` | 过期时间（`+08:00`），4 层确认后仍未公布则为 `null` |
| `status` | `"active" \| "expired"` | 有效状态（每次运行按东八区当前时间自动流转） |
| `first_seen_at` | `string` | 首次收录时间，重复抓取不重置 |
| `updated_at` | `string` | 标注“在架”的无期限码记录上次续期时间，其他条目记录最近一次实质更新 |

展示时同时检查 `status` 和“往期”标记。普通无期限码默认保留 14 天。只有原来源再次在同一区服的有效清单中列出该码，才能在期满后续期。读缓存、改奖励说明和其他来源收录都不会续期。人工确认的常驻码豁免这项时限。

明确归档的无期限码会标注“已归档”。来源有分歧时，已有记录可标注“来源冲突暂缓”并停止展示，保留原来源以便复核。这两类记录都可能显示 `status="expired"` 且 `expire_at=null`，表示目前不推荐使用，实际截止时间未知。兑换资格以游戏内结果为准。

### 维护信息 (`MaintenanceInfo`)

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `game_id` | `string` | 游戏标识 |
| `server` | `"cn" \| "global"` | 区服（国服 / 国际服） |
| `version` | `string \| null` | 版本号（如 `"3.3"`） |
| `title` | `string` | 维护公告标题 |
| `start_time` | `string` | 维护开始时间（`+08:00`） |
| `end_time` | `string \| null` | 维护结束时间（`+08:00`） |
| `end_time_estimated` | `bool` | 按默认时长推算时为 `true`。公告明确延期且开服待定时为 `true`，同时 `end_time` 留空 |
| `compensation` | `string` | 停服维护补偿说明 |
| `status` | `"upcoming" \| "ongoing" \| "completed"` | 维护状态（自动流转） |
| `source_url` | `string` | 来源链接 |
| `updated_at` | `string` | 最近一次实质性更新时间 |

每服保留最近一条维护记录，历史记录默认保留 30 天。公告明确延期但未给新时间时，原结束时间作废。为兼容既有三种状态，距开始 24 小时后停止该轮维护提醒，快照状态转为 `completed`。若仍为延期且结束时间为空，看板、卡片和文字继续标注“开服时间未确认”。补偿按公告列出的基础值和追加规则显示。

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
| `/兑换码 [游戏] [国服\|国际服] [dark\|light\|text]` | 所有人 | 按奖励价值降序展示有效码。OneBot 群聊发送摘要与合并转发，私聊和其他平台发送总览卡片和每行一码的文字。附加 `text` 可只看文字 |
| `/维护 [游戏] [国服\|国际服] [dark\|light\|text]` | 所有人 | 查看停服时间、倒计时与补偿。没有近期维护记录时返回简短提示 |
| `/radar [游戏] [区服]` | 所有人 | 快捷查看游戏维护状态卡片与有效兑换码总览（等价于 `/radar status [游戏] [区服]`） |
| `/radar status [游戏] [区服]` | 所有人 | 查看维护状态卡片 + 有效兑换码总览 |
| `/radar codes [游戏] [区服]` | 所有人 | 同 `/兑换码`，也可用 `/radar 兑换码` |
| `/radar maint [游戏] [区服]` | 所有人 | 同 `/维护`，也可用 `/radar 维护` |
| `/radar games [dark\|light\|text]` | 所有人 | 查看支持的游戏、简称与实时状态卡片（带 `text` 输出纯文本） |
| `/radar sub [游戏[区服] ...]` | 所有人 | 批量订阅推送（如 `/radar sub 鸣潮 原神全服 明日方舟国际服`；留空订阅默认列表） |
| `/radar unsub [游戏[区服] ...]` | 所有人 | 批量退订指定游戏或区服。留空或单独填写“双服”“全区服”会清空当前会话的全部订阅 |
| `/radar subs [dark\|light\|text]` | 所有人 | 查看当前会话订阅看板卡片（展示分服实时状态与有效码数，带 `text` 输出纯文本） |
| `/radar refresh` | 管理员 | 强制立即刷新雷达数据 |
| `/radar help [dark\|light\|text]` | 所有人 | 渲染深色/浅色帮助卡片，高亮本会话已订阅游戏并显示实时状态（带 `text` 输出纯文本） |

试试 `/radar 兑换码 绝区零 国际服 text`、`/radar 维护 鸣潮 国服 light` 或 `/radar 崩坏：星穹铁道/global`。开启 AstrBot 工具调用后，也可以问“妮姬国际服最近有什么兑换码？”。内置的 `query_game_radar` 接受 `game`、`topic` 和 `server` 参数。在 OneBot 群聊中，超过 5 条有效码时会先尝试合并转发，再返回摘要。

卡片左上角的值班兔会随内容换动作。看维护卡时，闹钟表示即将维护，安全帽表示正在维护，放大镜表示维护延期、开服时间还没确认。时间统一按北京时间显示。多个区服同屏时，请以各服的状态和时间为准。

奖励排序按已识别的道具和数量估算。无法估价的奖励仍会显示。手工填写奖励时，建议用顿号隔开道具，例如 `高级招募券×10、珠宝×600`。数字中的英文逗号会按千位分隔符处理。

### 3. WebUI 插件配置说明

OneBot 群聊每批最多发送 50 条纯码，总览卡片只在首批发送。平台明确拒收或抛出异常时，插件会尝试用文字补发受影响的内容。推送会先记下已处理条目，所有发送方式都失败时，下一轮不会自动重发。此时可主动查询。

推送途中退订部分游戏或区服后，尚未发出的内容只保留仍在订阅的条目。已经交给平台的消息无法撤回。最后一个会话退订后，轮询会暂停抓取。再次有订阅时，首次成功检查只记录已有内容，避免集中推送停订期间的旧消息。

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `fetch_mode` | `auto` | `auto` 优先读取远程完整快照，再试兼容快照，失败后直连。选 `direct` 直连公开官方与社区来源，选 `remote` 只用远程 JSON |
| `data_url` | 仓库 raw 地址 | 可用逗号分隔多个快照地址。单个 GitHub Raw 地址可自动推导 jsDelivr 镜像，带查询参数或片段的地址不会自动生成镜像 |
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

工作流计划在每小时第 03、23、43 分钟检查。两份快照和看板都没有变化时跳过发布。GitHub 调度、镜像缓存与订阅轮询会增加时差，短时维护仍可能来不及预告。插件默认关闭推送，开启后默认每 30 分钟检查一次。维护者若配置了可选模型，请留意抓取频次对调用量的影响。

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

# 2. 更新本地 data/latest.json 和 data/latest_v2.json，主 README 无标记块时自动跳过
uv run python -m src.main

# 导出独立实时雷达看板 Markdown（例如用于 data 分支或本地预览）
uv run python -m src.main --readme-out dashboard.md

# 只更新两份快照
uv run python -m src.main --no-readme

# 把两份快照和看板导出到独立目录
uv run python -m src.main --out preview/latest.json --full-out preview/latest_v2.json --readme-out preview/README.md

# 从本地完整快照重建看板，缺少可读完整版时回退到兼容版
uv run python -m src.render_readme --readme-out preview/dashboard.md

# 仅模拟运行，不写入文件
uv run python -m src.main --dry-run

# 仅抓取单款游戏
uv run python -m src.main --only zzz

# 从本地快照导出卡片。订阅预览使用示例订阅
uv run python -m src.main --export-help-html help_preview.html
uv run python -m src.main --export-subs-html subs_preview.html --card-theme light
uv run python -m src.main --export-codes-html codes_preview.html --game 绝区零 --server global
uv run python -m src.main --export-maint-html maint_preview.html
uv run python -m src.main --export-games-html games_preview.png --render-image
```

省略 `--full-out` 时，完整快照放在 `--out` 同目录的 `latest_v2.json`。请为两份快照和看板指定不同路径。所有选定游戏的兑换码与维护来源全部失败时返回退出码 1 并保留原文件。输出路径冲突或游戏 ID 无效时返回 2。缺少一部分来源会在日志中显示 `partial`。

`--card-theme` 支持 `dark`、`light` 和 `auto`。本机有可用的 Playwright 和浏览器时，`--render-image` 按后缀导出 PNG 或 JPEG。传入 `.html` 路径时图片写到同名 `.jpg`。渲染不可用时回退到 HTML。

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

插件直连时读取随包发布的规则。读取本项目远程快照时只校正已存在的活跃条目，避免把已删除的码重新加回去。独立 Fork 的远程数据只使用本机规则。插件数据目录中的同游戏、同服、同码记录优先。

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
  "suppress_codes": ["pgr:global:FALSECODE123"],
  "hold_undated": ["hsr:global:UNCERTAINCODE"]
}
```

- 对已确认误收或串服的码，用 `suppress_codes` 指定 `游戏ID:区服:码`。也兼容旧的 `区服:码` 和全局码。
- 对来源冲突的码，用 `hold_undated` 指定 `游戏ID:区服:码`。只在缺少截止时间时暂缓展示，得到明确有效期后再按期判断。
- 手工确认的常驻码使用 `status="active"` 和 `expire_at=null`。快照中的“人工常驻”标记便于安装了不同规则的客户端识别。已有明确截止时间的码仍会按期下架。
- 同服同码再次发放时，只有符合[重发核验条件](docs/DATA_SOURCES.md#从来源到展示)的新公告才能替代随包的旧截止时间。插件数据目录里的本地截止时间、明确的 `status="expired"` 和 `suppress_codes` 仍然生效。
- 给已有条目补充平台限制等信息时，可在该条人工记录设置 `only_if_present: true`。它不会凭空新增兑换码，也不会阻止正常的清单下架。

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
