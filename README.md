# game-pulse-radar (`astrbot_plugin_game_radar`)

> 游戏前瞻兑换码与版本更新维护雷达 —— **既可作为 AstrBot 插件一键安装使用，也可独立作为轻量 GitHub Actions 自动化数据看板**（免浏览器依赖）。

首批支持：
- **鸣潮** (`wuthering_waves`)
- **绝区零** (`zzz`)

下游机器人插件、前端页面或脚本可以直接拉取仓库内的标准化 JSON 数据文件：

```text
https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/main/data/latest.json
```

---

## 实时雷达看板

<!-- RADAR_START -->
> 最后更新：`2026-11-28 23:31:29 +0800`（东八区）

### 鸣潮 (`wuthering_waves`)

#### 版本更新维护

| 版本 | 公告标题 | 开始时间 (+08:00) | 结束时间 (+08:00) | 状态 | 补偿说明 |
| --- | --- | --- | --- | --- | --- |
| 3.8 | [《鸣潮》3.8版本更新维护预告](https://mc.kurogame.com/m/main/news/detail/5723) | 2026-11-12 04:00 | 2026-11-12 11:00 | 🟢 已完成 | 星声*300、结晶溶剂*2 |

#### 有效兑换码

暂无有效兑换码。

### 绝区零 (`zzz`)

#### 版本更新维护

| 版本 | 公告标题 | 开始时间 (+08:00) | 结束时间 (+08:00) | 状态 | 补偿说明 |
| --- | --- | --- | --- | --- | --- |
| 3.3 | [3.3版本「重返天空的旅程」更新公告](https://zzz.mihoyo.com/) | 2026-10-21 06:00 | 2026-10-21 11:00 | 🟢 已完成 | 菲林*300 补偿对象:2026/10/21 06:00(UTC+8)前绳网等级≥4级的绳匠。 ※领取时间截至3.3版本结束前,3.3版本结束时间为2026/12/02 06:00(UTC+8),该版本共持续42天,请绳匠注意。 |

#### 有效兑换码

暂无有效兑换码。
<!-- RADAR_END -->

---

## 数据结构 (`data/latest.json`)

所有时间字段均为 ISO-8601 格式且统一为东八区（`+08:00`）。

### 兑换码 (`RedeemCode`)

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `code` | `string` | 全大写兑换码 |
| `game_id` | `string` | 游戏标识（如 `wuthering_waves`、`zzz`） |
| `server` | `"cn" \| "global"` | 区服（国服 / 国际服） |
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
| `/兑换码 [鸣潮\|绝区零]` | 所有人 | 查询最新有效前瞻/活动兑换码 |
| `/维护 [鸣潮\|绝区零]` | 所有人 | 查询版本更新停服维护时间与补偿 |
| `/radar status [游戏]` | 所有人 | 查看维护状态 + 有效兑换码总览 |
| `/radar codes [游戏]` | 所有人 | 同 `/兑换码` |
| `/radar maint [游戏]` | 所有人 | 同 `/维护` |
| `/radar sub [游戏]` | 所有人 | 为当前群/私聊会话订阅新码与维护状态变化推送 |
| `/radar unsub [游戏]` | 所有人 | 取消当前会话订阅（不填参数则清空） |
| `/radar refresh` | 管理员 | 强制立即刷新雷达数据 |
| `/radar help` | 所有人 | 显示指令帮助 |

- **大模型 Tool**：内置 `query_game_radar` 工具，开启 AstrBot Agent/工具调用后，可直接用自然语言提问（例如“鸣潮最近什么时候维护？”、“绝区零有新兑换码吗？”）。

### 3. WebUI 插件配置说明

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `fetch_mode` | `auto` | `auto`（优先拉取 GitHub 仓库 `latest.json`，失败自动直连官方接口）、`direct`（始终直连官方接口）、`remote`（仅拉取远程 JSON） |
| `data_url` | 仓库 raw 地址 | 远程 `latest.json` 地址（支持逗号分隔多个候选地址；使用默认地址时会自动附带 jsDelivr 镜像回退） |
| `cache_ttl_minutes` | `15` | 本地缓存有效期（分钟），`0` 表示每次查询实时刷新 |
| `enable_push` | `false` | 是否启用后台定时轮询并向 `/radar sub` 会话主动推送新码/新维护（首次检查仅建立基线，不补推历史已有条目） |
| `push_interval_minutes` | `30` | 定时推送轮询间隔（最低 5 分钟） |
| `default_games` | `["wuthering_waves", "zzz"]` | `/radar sub` 不指定游戏时默认订阅列表 |
| `enable_llm_fallback` | `false` | 直连抓取时是否使用 OpenAI 兼容模型补全非标准公告（关闭时严格使用纯正则模式） |
| `llm_api_key` | `""` | 可选：大模型 API Key（仅 `enable_llm_fallback` 为 `true` 时生效） |
| `llm_base_url` | `https://api.openai.com/v1` | 可选：OpenAI 兼容接口 Base URL |
| `llm_model` | `gpt-4o-mini` | 可选：模型名称 |

---

## 使用方式二：非 AstrBot 用户独立使用

### 1. 直接读取仓库 JSON

仓库内置的 GitHub Actions 工作流会定时运行并更新 [data/latest.json](data/latest.json) 与本看板，其他机器人（NoneBot、Koishi 等）或前端网页可直接读取：

```text
https://raw.githubusercontent.com/Kaga33/astrbot_plugin_game_radar/main/data/latest.json
```

### 2. 本地独立运行与开发

本项目使用 `uv` 管理 Python 3.12 环境与锁定的依赖（`uv.lock`）。

```bash
# 1. 安装依赖（首次运行会自动配置好 Python 与虚拟环境）
uv sync

# 2. 执行一次完整抓取并更新 data/latest.json 与 README.md
uv run python -m src.main

# 仅模拟运行，不写入文件
uv run python -m src.main --dry-run

# 仅抓取单款游戏
uv run python -m src.main --only zzz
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

如果你希望在遇到自然语言维护公告或非标准兑换码文案时由大模型辅助补全缺失字段，可复制 `.env.example` 为 `.env`（本地）或在 GitHub Actions Secrets 中配置以下 3 个变量（任一未配置则自动降级为纯正则模式）：

- `LLM_API_KEY`
- `LLM_BASE_URL`（如 `https://api.openai.com/v1` 或任意 OpenAI 兼容接口地址）
- `LLM_MODEL`（如 `gpt-4o-mini`）

---

## 拓展其他游戏

新增游戏只需在 `src/adapters/` 下添加一个实现 `BaseGameAdapter` 的文件，无需修改主调度逻辑。详情请参阅 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [docs/DATA_SOURCES.md](docs/DATA_SOURCES.md)。

---

## 免责声明与开源许可

- 本项目为非官方开源工具，仅供学习交流与信息聚合使用。
- 抓取到的游戏公告、活动文本、兑换码及商标版权归各自游戏研发与发行厂商（库洛游戏、米哈游等）所有。
- 本项目代码基于 [GNU AGPL-3.0 License](LICENSE) 开源。
