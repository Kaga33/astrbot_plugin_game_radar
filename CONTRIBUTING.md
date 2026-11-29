# 贡献指南：新增游戏适配器

`game-pulse-radar` 采用插件化适配器模式（`BaseGameAdapter`）。新增一款游戏**不需要修改主调度逻辑**，只需在 `src/adapters/` 下新增一个 `.py` 文件。

## 步骤

### 1. 创建适配器文件

在 `src/adapters/` 目录下新建 `<game_id>.py`（例如 `genshin.py`），继承 `BaseGameAdapter` 并定义类属性 `game_id` 与 `display_name`：

```python
from .base import BaseGameAdapter
from ..models import MaintenanceInfo, RedeemCode


class GenshinAdapter(BaseGameAdapter):
    game_id = "genshin"
    display_name = "原神"

    async def fetch_codes(self) -> list[RedeemCode]:
        # 请求公开接口后，可复用 self.build_codes_from_text(...)
        return []

    async def fetch_maintenance(self) -> list[MaintenanceInfo]:
        # 请求公开接口后，可复用 self.build_maintenance_from_text(...)
        return []
```

`src/adapters/__init__.py` 会自动扫描 `src/adapters/` 下的所有模块并注册非抽象子类。

### 2. 数据源与安全规范

- **只使用公开、免登录的官方/社区 JSON 接口**，禁止硬编码任何私有 Cookie、Token 或绕过验证码/风控逻辑。
- **多个来源各自捕获异常**：单个数据源失败时记录 `logger.warning(...)` 并继续尝试其他来源，不要让单个接口阻断整款游戏；**但若该游戏的全部数据源均失败，请抛出异常**，以便上层识别失败并触发 `stale` / `bundled` 兜底回退。
- **时间统一东八区 (`+08:00`)**：建议使用相对导入（如 `from ..config import CN_TZ` 与 `from ..extractors import ...`），严禁在 `src/` 内使用 `from src.xxx`。
- **优先使用父类辅助方法**：
  - `self.build_codes_from_text(...)` 内置 4 层兑换码有效期确认链（接口结构化字段 → 主帖正则 → 同期关联帖正则 → 可选 LLM）。
  - `self.build_maintenance_from_text(...)` 内置正则 + 可选 LLM 补全 + 预计时长/默认 5 小时推算。

### 3. 添加单元测试

1. 在 `tests/fixtures/` 中添加裁剪后的真实接口返回样例（不要包含敏感或个人数据）。
2. 在 `tests/test_adapters.py` 中使用 `respx` 模拟 HTTP 请求并验证 `fetch_codes()`、`fetch_maintenance()` 以及部分来源失败时的容错行为。
3. 运行代码检查与测试：

```bash
uv run ruff check .
uv run pytest -q
```
