# 贡献指南：新增游戏适配器

`game-pulse-radar` 采用插件化适配器模式（`BaseGameAdapter`）。新增一款游戏**不需要修改主调度逻辑**，只需在 `src/adapters/` 下新增一个 `.py` 文件。

## 步骤

### 1. 创建适配器文件与配套配置

在 `src/adapters/` 目录下新建 `<game_id>.py`（例如 `genshin.py`），继承 `BaseGameAdapter` 并定义类属性 `game_id`、`display_name`、`aliases`、`supported_servers` 与 `icon_filename`：

```python
from .base import BaseGameAdapter
from ..models import MaintenanceInfo, RedeemCode


class GenshinAdapter(BaseGameAdapter):
    game_id = "genshin"
    display_name = "原神"
    aliases = ("原神", "ys", "gi")
    supported_servers = ("cn", "global")
    icon_filename = "genshin.png"

    async def fetch_codes(self) -> list[RedeemCode]:
        # 请求公开接口后，可复用 self.build_codes_from_text(...)
        return []

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        # 请求公开接口后，可复用 self.build_maintenance_from_text(...)
        return []
```

`src/adapters/__init__.py` 会自动扫描 `src/adapters/` 下的所有模块并注册非抽象子类。同时请补充以下配套项：
- **图标资源**：在 `assets/icons/<game_id>.png` 放置官方 `96×96` 轻量量化 PNG 图标（单张 `<= 15 KB`，全游戏总计 `< 120 KB`）。
- **别名与奖励评分**：在 `src/service.py` 的 `GAME_ALIASES` 中补充中英文别名，在 `src/code_ranking.py` 的 `_REWARD_RULES` 中补充抽卡券、核心抽卡货币与养成/基础货币关键词。
- **文档与清单**：在 `docs/DATA_SOURCES.md` 记录实测公开接口，并按需同步 `_conf_schema.json`、`README.md`、`main.py`（`query_game_radar`）、`metadata.yaml` 与 `pyproject.toml`。

### 2. 数据源与安全规范

- 仅用公开免登录的官方或社区 JSON、HTML、RSS。禁止硬编码私有 Cookie、Token 或绕过验证码、风控。社区转载标明出处，不能只凭语言或时区推断区服。
- **多个来源各自捕获异常**：单个数据源失败时记录 `logger.warning(...)`（已知受 Cloudflare/WAF 限制的海外备源返回 403 时短路并记一次 `INFO`）并继续尝试其他来源，不要让单个接口阻断整款游戏；**但若该游戏的全部数据源均失败，请抛出异常**，以便上层识别失败并触发 `stale` / `bundled` 兜底回退。
- **时间统一东八区 (`+08:00`)**：使用相对导入（如 `from ..config import CN_TZ` 与 `from ..extractors import ...`），严禁在 `src/` 内使用 `from src.xxx`。
- 维护解析跳过不停服更新，区分预告、延期、开服时间修订和补偿领取条件。按服验证起止、时区和补偿。仅能核实延期时保留空结束时间。
- 需要自动下架时声明 `authoritative_code_sources`，每轮先清空范围。确认整份清单可解析后，调用 `self.mark_authoritative_code_scope(url, "global", codes=listing)`，按实际区服传入跨来源去重前的清单。清单中途失败时不登记成功。用 `note_issue` 报告局部失败，用 `record_expired` 传递明确归档。社区说法冲突时只暂缓对应的无期限码，详见[数据源约定](docs/DATA_SOURCES.md)。
- **优先使用父类辅助方法**：
  - `self.build_codes_from_text(...)` 内置 4 层兑换码有效期确认链（接口结构化字段 → 主帖正则 → 同期关联帖正则 → 可选 LLM）。
  - `self.build_maintenance_from_text(...)` 内置正则 + 可选 LLM 补全 + 预计时长/默认 5 小时推算。
  - 英文维护公告可复用 `build_english_maintenance(...)` 校验停服语境、时区和时间范围。PocketTactics 清单可复用 `fetch_pockettactics_codes(...)`，各适配器负责选择备源和登记分服范围。

### 3. 添加单元测试

适配器改动应覆盖错误的 200 响应、单服失败、有效空表、过期和历史码、错服、已过期记录再合并及同一输入重复运行。涉及固定日期的样本时，固定测试时钟并隔离人工规则。对照真实抓取时，将同一份历史快照复制到仓库外，使用 `--dry-run --out` 和 `--full-out` 指向副本。另在隔离的空目录走插件直连与远程路径。历史回放、模拟响应和真实在线结果应分别记录。

1. 在 `tests/fixtures/` 中添加裁剪后的真实接口返回样例（不要包含敏感或个人数据）。
2. 在对应分组测试文件（如 `tests/test_adapters_t2.py`、`tests/test_adapters_hoyoverse.py`、`tests/test_adapters_kuro.py`）中使用 `respx` 模拟 HTTP 请求并验证 `fetch_codes()`、`fetch_maintenance()`、部分来源失败容错与全源失败抛异常。
3. 同步更新 `tests/test_adapters.py`、`tests/test_render_card.py`、`tests/test_astrbot_plugin.py`、`tests/test_code_ranking.py` 与 `tests/test_service.py`。
4. 运行代码检查与测试：

```bash
.venv\Scripts\python.exe -m ruff check .
.venv\Scripts\python.exe -m pytest -q
uv lock --check
# 修改适配器或解析逻辑后执行实网检查
.venv\Scripts\python.exe -m src.main --dry-run
```

### 4. 用真实宿主检查发布包

修改命令路由、平台组件或重试逻辑后，可以在独立的 AstrBot 环境运行 `tests/astrbot_smoke.py`。脚本直接加载受信任的发行 ZIP，创建临时数据目录和仅绑定本机的 OneBot HTTP 测试端点。它使用真实的插件管理器、命令过滤器、消息序列化和平台适配器，图片使用包内 Logo。它检查群聊合并转发、私聊、个人记录隔离、明确拒收、重新读取投递队列和网络超时。无需连接 QQ 或模型服务。测试只验证本地协议交互，真实群交付仍受平台配置和风控影响。

同时核对普通成员和管理员的诊断权限、两群回执隔离、分服订阅和同一操作者的清空确认。脚本还会在模拟接口收到第一群的合并消息、尚未返回回执时停止插件，再重新加载订阅文件，确认只给第二群续发。以下命令从已提交的代码生成安装包。宿主和依赖放在独立环境，项目本身无需安装 AstrBot。

手动上传时保留 `astrbot_plugin_game_radar.zip` 这个文件名。AstrBot 3.5.20 会按上传文件名决定模块目录，文件名中带点的版本号可能导致导入失败。联调脚本为宿主准备同名临时副本，实际调用 `install_plugin_from_file`，不消耗传入的原件。宿主安装统计在测试中禁用。

保留 `git archive` 写入的顶层目录项。3.5.20 将 ZIP 的第一项视作待移动的目录，手工打包若省略目录项会导致解压失败。

```bash
git archive --format=zip --prefix=astrbot_plugin_game_radar/ --output=../astrbot_plugin_game_radar.zip HEAD
uv run --no-project --isolated --python 3.12 --with astrbot==4.30.5 --with python-dotenv python -I -B tests/astrbot_smoke.py ../astrbot_plugin_game_radar.zip
uv run --no-project --isolated --python 3.11 --with astrbot==3.5.20 --with python-dotenv python -I -B tests/astrbot_smoke.py ../astrbot_plugin_game_radar.zip
```

检查升级时，可用 `git archive --format=zip --prefix=astrbot_plugin_game_radar/ --output=../previous.zip v0.3.5` 生成旧版，再在上面任一联调命令末尾追加 `--upgrade-from ../previous.zip`。脚本会用旧版建立分服订阅，在支持会话设置的版本上额外建立日服订阅和免打扰，再由宿主覆盖安装并验证订阅文件未变。新旧包都只能使用自己核实过的可信代码。

跨版本用例从推送关闭的默认配置升级，在 3.x 会显式重载插件。同版本覆盖测试可将上一条命令的参数改为 `--upgrade-from ../astrbot_plugin_game_radar.zip`，两次传入相同路径。脚本会先启动旧实例的推送任务，再用默认关闭推送的配置覆盖安装，要求在显式重载前任务已停止。3.5.20 可能继续使用没有接管逻辑的旧模块。实际升级请完整重启宿主，再发 `/radar 今日` 和 `/radar doctor` 检查，不要只看版本号。

### 5. 发布和复核

[项目发布规范](AGENTS.md#5-版本与线上验收)说明了版本文件、附注标签和更新说明的要求。发布时请在[更新记录](docs/CHANGELOG.md)写明用户可见的行为变化、兼容性及配置影响。

从 Markdown 文件读取附注标签说明时，给 `git tag -a` 加上 `--cleanup=verbatim` 和 `-F`，避免 Git 把以 `#` 开头的标题当成注释删除。推送前比对版本提交正文和标签全文，发布后复核 Release 正文。

面向 `main` 的拉取请求和推送由 [CI](.github/workflows/ci.yml) 在 Python 3.11、3.12 上校验依赖锁并运行检查与测试。数据更新由独立的 [Update Radar](.github/workflows/update.yml) 工作流负责。手动验收时请核对运行对应的源码提交和日志，检查两份快照与看板，并在[交接文档](docs/HANDOFF.md)分别记录实际发布结果和外部限制。
