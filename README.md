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

当妮姬国际服同一码在 GameKee 和 Prydwen 都可见，但换算为北京时间后截止时间不一致，抓取端会标注“期限待核实”，将 `expire_at` 留空。用户仍能查码，暂时没有倒计时和临期提醒。只有一边可读时会保留冲突提示。远程模式只读取发布方提供的快照，不能自行发现旧快照里缺少的冲突标记。

项目快照有[官方公告](https://game.naver.com/lounge/nikke/board/detail/8632673)可核对时，插件按游戏、区服和完整码串校正期限。妮姬国际服 5 条新年码的截止时间为北京时间 2027 年 1 月 27 日 22:59。查码未命中仍可核对部分往期期限和争议记录，例如 `/radar 查码 ARCHONSANSWERS 原神 国际服`。查询不会把历史记录加回清单。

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

**使用本地安装包**　在插件管理中上传 `astrbot_plugin_game_radar.zip`。AstrBot 3.5.20 会根据上传文件名创建插件目录，请保留此文件名。手动解压时，确认入口为 `data/plugins/astrbot_plugin_game_radar/main.py`。

**从旧版本升级**　先备份插件配置和上述数据目录。已有订阅和推送基线会继续使用。**AstrBot 3.x 覆盖安装后建议完整重启宿主进程**。本版重复安装时会先停止同一宿主、同一数据目录里仍在运行的上一个实例的推送任务。实测 3.5.20 从旧版升级时仍可能沿用旧模块，单独重载插件也可能留下旧推送任务。4.30.5 已验证可直接覆盖更新。用 `/radar 今日` 和管理员指令 `/radar doctor` 确认新版本正常运行后再启用推送。

AstrBot 3.x 现在优先按机器人实例 ID 隔离个人进度，旧版只按平台名保存的已领标记不会自动分给多个机器人。回退旧版时请同时恢复升级前的备份，避免丢失日服范围、免打扰设置和补发记录。

### 2. 聊天指令与大模型工具

**先试 `/radar 今日`。** 有订阅时只看当前会话关心的游戏和区服，没有订阅时看全部游戏。摘要优先列出维护中、未来 24 小时的维护、24 小时内到期的码，以及过去 24 小时收录的新码和已核实的官方重发。每页最多 6 项，同一码同时属于新码和临期时只列一次。超过一页时，照着末尾的指令翻页即可保留查询范围。每次按当前数据重新排序。内容较少时预告未来 7 天明确到期的码。

| 指令 | 权限 | 说明 |
| --- | --- | --- |
| `/radar 今日 [游戏] [区服]` | 所有人 | 支持 `today`、`text` 和卡片主题。可以加 `仅维护` 或 `仅兑换码`。翻页示例为 `/radar 今日 全部 星铁 国际服 第2页 text` |
| `/radar 临期 7天 [游戏] [区服]` | 所有人 | 也可用 `expiry`。默认 7 天，可选 1 至 30 天。按截止时间排序，同一时刻按奖励排序。只统计明确期限，14 天保留期不算兑换期限 |
| `/radar 临期 7天 未领` | 本人 | 只看你尚未标记的临期码。也可用 `/radar 未领 临期 7天` 或 `/radar expiry 7d unclaimed`。支持游戏、区服、分页和 `text` |
| `/radar 查码 ENDFIELD4PC` | 所有人 | 也可用 `lookup`。查看适用区服、平台、奖励、期限和来源。码后可加游戏和区服，未收录或已归档会分别说明 |
| `/radar 已领 兑换码 [游戏] [区服]` | 本人 | 也可用 `claim`。仅标记个人领取进度，有多个匹配时请指定游戏和区服。用 `/radar 撤销 兑换码` 或 `undo` 撤销 |
| `/radar 已领列表 [游戏] [区服]` | 本人 | 也可用 `claimed`。按最近标记顺序查看当前快照能匹配的记录。私聊可简写为 `/radar 已领`，群聊省略兑换码只提示用法 |
| `/radar 未领 [游戏] [区服]` | 本人 | 也可用 `unclaimed`。查看你还没标记的码。可用 `/radar 已领 清空 确认` 删除本平台实例上的全部个人记录 |
| `/radar 维护历史 [游戏] [区服]` | 所有人 | 也可用 `history`。按时间倒序查看快照保留的历史维护、补偿和公告。延期未确认时仍标明开服时间未知 |
| `/兑换码 [游戏] [国服\|国际服] [dark\|light\|text]` | 所有人 | 按游戏分组，组内按奖励价值排序。OneBot 群聊发送摘要与合并转发，私聊和其他平台发送总览卡片和每行一码的文字。附加 `text` 可只看文字 |
| `/维护 [游戏] [国服\|国际服] [dark\|light\|text]` | 所有人 | 查看停服时间、倒计时与补偿。没有近期维护记录时返回简短提示 |
| `/radar [游戏] [区服]` | 所有人 | 快捷查看游戏维护状态卡片与有效兑换码总览（等价于 `/radar status [游戏] [区服]`） |
| `/radar status [游戏] [区服]` | 所有人 | 查看维护状态卡片 + 有效兑换码总览 |
| `/radar codes [游戏] [区服]` | 所有人 | 同 `/兑换码`，也可用 `/radar 兑换码` |
| `/radar maint [游戏] [区服]` | 所有人 | 同 `/维护`，也可用 `/radar 维护` |
| `/radar games [dark\|light\|text]` | 所有人 | 查看支持的游戏、简称与实时状态卡片（带 `text` 输出纯文本） |
| `/radar sub [游戏[区服] ...]` | 按群设置 | 批量订阅，如 `/radar sub 鸣潮 原神全服 明日方舟国际服`。留空订阅默认列表 |
| `/radar unsub [游戏[区服] ...]` | 按群设置 | 指定游戏或区服直接退订。群聊留空或单独填“双服”“全区服”会先列出待清空项，同一人须在 60 秒内发 `/radar unsub 确认`。订阅变动后需重新确认。私聊留空仍直接清空 |
| `/radar 推送设置` | 查看不限，修改按群设置 | 也可用 `settings`。调整本会话的通知类型、免打扰、日报和临期提醒 |
| `/radar doctor` | 管理员 | 也可用 `诊断`。检查版本、同步时间、来源异常、最近识别的方舟闪断、本会话分类型回执及最早补发时间 |
| `/radar doctor 来源 [游戏]` | 管理员 | 查看本机近 20 次实际检查的成功率、连续失败次数及时间。用 `/radar doctor 来源 星铁` 查看该游戏的直采清单 |
| `/radar doctor 云端` | 管理员 | 查看 GitHub 数据更新任务的状态、最近成功时间和定时触发间隔，也可用 `/radar 诊断 云端` |
| `/radar subs [dark\|light\|text]` | 所有人 | 查看当前会话订阅看板卡片（展示分服实时状态与有效码数，带 `text` 输出纯文本） |
| `/radar refresh` | 管理员 | 强制立即刷新雷达数据 |
| `/radar help [dark\|light\|text]` | 所有人 | 渲染深色/浅色帮助卡片，高亮本会话已订阅游戏并显示实时状态（带 `text` 输出纯文本） |

- **查询范围**　今日、临期、已领列表和未领跟随订阅，指定未订阅游戏可直接查。指定已订阅游戏时保留该游戏的分服限制。需要跨出订阅范围时用 `/radar 今日 全部 国际服` 或 `/radar 临期 7天 未领 全部`。
- **区服**　`/维护 蔚蓝档案 日服` 和 `/radar sub 蔚蓝档案日服` 仅匹配有明确日服标识的条目。旧国际服订阅仍覆盖日服。要改成仅日服，先退订该游戏国际服，再订阅日服。暂不支持的精确订阅会提示原因。
- **分页与复制**　`/兑换码 第2页` 每页 10 条，`/维护 第2页` 每页 6 条，不加页码保留原查询方式。临期、未领和维护历史默认从第一页开始。私聊卡片附带的纯码文本、临期和未领的纯码文本，同页同游戏同码只列一行。卡片、明细和群合并转发保留分服奖励与限制。加 `text` 只显示明细。
- **清单待核实**　插件直采时，如果国服 Gachage、国际服 Prydwen 清单无法核实，或某款游戏的兑换码来源全部失败，查询会标出受影响的区服。已有缓存按原保留期展示，未确认的在架码显示“待复核”。没有缓存时不会用另一服的码补齐。只匹配到另一服的同名码时，标记已领请写明区服。管理员可用 `/radar doctor` 查看来源。公开 JSON 不含本机直采诊断。
- **星铁和绝区零国服前瞻**　直采会按码核对米游社官号全文、官网公告和官方直播。同一期兑换码以官方明确写出的截止时间为准，社区清单不能延长。绝区零找不到直播入口时会核对 BWIKI 国服表，只有版本、区服、奖励和截止时间都符合条件才采用。入口互相矛盾或活动未揭晓的码不从社区表补入。前瞻补查不会延长常驻码的保留期。
- **星铁国服补查**　官帖只给出期限、正常查询也找不到直播入口时，才核对三月七助手和 StarRailCopilot 的国服清单。两处须列出相同的三条码，截止时间与官帖精确到秒一致。官方只公布部分兑换码时不会用社区码补齐。官帖提前截止时，缓存里的同一期兑换码同步缩短期限。清单更正后，撤回的旧码停止展示，单个社区来源无法恢复该码。
- **个人记录**　无需登录游戏，个人标记只用于自己的清单。普通临期查询和群推送仍保留所有匹配项。同平台实例跨会话共用，按游戏、区服和发放期隔离。自动模式在直采与远程之间切换时，同一期的标记、待发任务和临期提醒沿用本机记录。每人最多保留 500 条。群内的查询和结果会被群友看到，建议私聊操作。领取情况以游戏内为准。
- **回看标记**　`/radar 已领列表 全部` 每页显示 10 条，包含快照中仍能匹配的过期记录。标记文件不存兑换码原文。旧记录从快照移除、发放期更替或暂时缺少中文码时，相应标记不会列出。官方重发的码可在新一期重新标记。

试试 `/radar 兑换码 绝区零 国际服 text`、`/radar 维护 鸣潮 国服 light` 或 `/radar 崩坏：星穹铁道/global`。开启 AstrBot 工具调用后，也可以问“妮姬国际服最近有什么兑换码？”。内置的 `query_game_radar` 接受 `game`、`topic` 和 `server` 参数。在 OneBot 群聊中，超过 5 条有效码时会先尝试合并转发，再返回摘要。

卡片左上角的值班兔会随内容换动作。看维护卡时，闹钟表示即将维护，安全帽表示正在维护，放大镜表示维护延期、开服时间还没确认。时间统一按北京时间显示。多个区服同屏时，请以各服的状态和时间为准。

今日雷达只按当前页选动作。只显示兑换码时，闹钟表示有临期码，捧星表示有新码。没有新动态时，值班兔会打盹。

奖励排序按已识别的道具和数量估算。无法估价的奖励仍会显示。手工填写奖励时，建议用顿号隔开道具，例如 `高级招募券×10、珠宝×600`。数字中的英文逗号会按千位分隔符处理。

### 3. WebUI 插件配置说明

先订阅游戏，再由管理员打开 `enable_push`。默认推送新码与维护变化，免打扰、日报和临期提醒初始关闭。每个会话可独立选择，所有时间均为北京时间。

| 想要的效果 | 发送指令 |
| --- | --- |
| 只接收维护或新码 | `/radar 推送设置 仅维护` 或 `/radar 推送设置 仅新码` |
| 夜间静默，早上重新检查暂存事件 | `/radar 推送设置 免打扰 23:00-07:00` |
| 有变化时发日报 | `/radar 推送设置 日报 09:00`，若只看日报再发 `/radar 推送设置 仅日报` |
| 提前一天提醒明确截止的码 | `/radar 推送设置 临期 1天`，可选 1 到 30 天，在“全部”和“仅新码”模式下生效 |
| 单项停用 | 将时间或天数改为 `关闭`。仅日报模式需先切换模式再关闭日报 |
| 暂停或复原 | `/radar 推送设置 暂停` 保留订阅。`/radar 推送设置 全部` 恢复两类通知并保留时段等偏好。`/radar 推送设置 恢复默认` 会重置偏好 |

OneBot 群聊每批最多发送 50 条纯码，总览卡片只在首批发送。发送中进入免打扰时段，保留未发部分，静默结束后重新核对订阅、期限和修订。平台明确拒收且降级投递也失败时，仅对该会话的剩余条目再试两次，分别至少间隔 1 分钟、5 分钟。超时等结果未知的批次会停止降级和自动重发。

**中途重载**　宿主正常调用插件停止方法时，插件会暂存尚未交给平台的批次。下次检查时重新核对有效期、订阅和推送设置。已确认和正在等待平台回执的批次都不会重发。举例来说，107 条码分三批，第二批发送中重载，恢复后这个群只续发最后 7 条。强制结束进程、断电或数据目录不可写时，可能来不及保存进度。

**查询等待**　聊天指令、卡片和 AI 工具共用正在进行的同步。等待数据最多 6 秒，超时后会先展示缓存，并按当前时间检查到期和维护状态。没有缓存时会提示稍后再查，帮助卡等仅将游戏状态标为未知。后台完成后不会再给群里追加回复。管理员可以用 `/radar doctor` 查看进度。推送会等到本轮同步结束再处理。

**超时与改期**　同一张卡片的两次渲染尝试合计最多等待 30 秒，超时后改用文字。插件调用宿主发送接口时每次最多等待 30 秒。超时后将当前批次记为结果未知，继续处理其他群，尚未开始的后续纯码批次留到下轮。如果单独发送的群摘要超时，下一轮会跳过摘要，直接发送仍然有效的兑换码。群发期间修改日报时间后按新时间执行，退订部分区服后仍会提醒保留区服的临期码。

管理员用 `/radar doctor` 查看本会话最近的新码、维护、日报和临期推送结果。宿主返回成功只说明发送调用成功，无法确认群友是否收到。最早补发时间仍受免打扰、网络和轮询进度影响。若数据目录不可写，修改订阅时会提示失败，已经发出的消息不会因为记录失败而自动重发，重启可能丢失尚未写入的回执和补发任务。

如果原有 `subscriptions.json` 无法读取或版本不兼容，插件会保留文件、暂停推送及订阅更改。用 `/radar doctor` 检查状态。管理员应先备份原文件，排查权限、格式和插件版本，必要时从备份恢复后重载。仅去重列表损坏时，插件仍会保留有效的订阅并重新建立基线。

**排查数据是否停更**　管理员可以按以下顺序检查。

1. 用 `/radar doctor` 看上次选用的远程来源、同步时间和内容变更时间。内容不变时，快照会保留原时间。
2. 用 `/radar doctor 来源` 看哪些镜像或游戏持续失败。部分成功单列，缓存命中不计数。使用过直采时，可用 `/radar doctor 来源 星铁` 区分国服 Gachage 与国际服 Prydwen。远程快照不含各站检查结果。这两步不联网。
3. 使用项目默认数据源时，用 `/radar doctor 云端` 核对 [Update Radar](https://github.com/Kaga33/astrbot_plugin_game_radar/actions/workflows/update.yml) 最近 8 条公开运行记录。手动任务计入最近成功时间，定时间隔单独计算。检查无需令牌，结果在本机共用 10 分钟，遇到 403 或 429 后等待 1 小时。

**云端延迟时补查**　如果定时抓取经常相隔数小时，可在默认数据源的 `auto` 模式打开 `enable_delay_fallback`。正常刷新时，远程内容已有 90 分钟未更新且公开任务记录也表明云端至少 90 分钟没有成功，插件才额外直采全部游戏。每小时最多补查一轮，不调用大模型。额外直采会增加网络请求，默认关闭。不创建独立定时器，也不改变 GitHub 的触发时间。查询受限、无法核实延迟或刚有任务在排队或运行时，继续使用已验证的数据。

推送途中退订部分游戏或区服后，尚未发出的内容只保留仍在订阅的条目。已经交给平台的消息无法撤回。最后一个会话退订后，轮询会暂停抓取。再次有订阅时，首次成功检查只记录已有内容，避免集中推送停订期间的旧消息。

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `fetch_mode` | `auto` | `auto` 优先读取远程完整快照，再试兼容快照，失败后直连。选 `direct` 直连公开官方与社区来源，选 `remote` 只用远程 JSON |
| `data_url` | 仓库 raw 地址 | 可用逗号分隔多个快照地址。单个 GitHub Raw 地址可自动推导 jsDelivr 镜像，带查询参数或片段的地址不会自动生成镜像 |
| `cache_ttl_minutes` | `15` | 本地缓存有效期（分钟），`0` 表示每次查询实时刷新 |
| `enable_delay_fallback` | `false` | 默认公开源的 `auto` 模式确认云端延迟时，每小时最多额外直采一轮。自建源、混合源和带查询参数的地址不启用 |
| `enable_push` | `false` | 是否启用后台定时轮询并向 `/radar sub` 会话主动推送新码/新维护（首次检查仅建立基线；维护推卡片，新兑换码推「总览卡片 + 逐条纯码」） |
| `push_interval_minutes` | `30` | 常规数据刷新间隔，最低 5 分钟。开启推送且有订阅时，每分钟左右用本地缓存检查已知维护时间、免打扰、补发和定时提醒 |
| `group_admin_only` | `false` | 开启后仅 AstrBot 管理员可更改群订阅和推送设置。私聊不受影响 |
| `enable_ak_watch` | `false` | 允许补查明日方舟国服官网闪断。还需开启推送、有国服维护订阅且模式为 `auto` 或 `direct`。约每 15 分钟共用一次列表请求，限流会退避 |
| `enable_ak_global_watch` | `false` | 补查方舟国际服官号的短维护。开启推送、有国际服维护订阅且允许直连时，每 15 分钟最多补查一次 GachaFeed。仅提醒时长不超过 1 小时的明确维护窗口。转载可能延迟 |
| `default_games` | `["wuthering_waves", "zzz"]` | `/radar sub` 不指定游戏时默认订阅列表 |
| `card_theme` | `dark` | 各类卡片视觉主题（`dark` 深色护眼 / `light` 浅色 / `auto` 东八区昼夜自动切换） |
| `enable_llm_fallback` | `false` | 直连抓取时是否使用 OpenAI 兼容模型补全非标准公告（关闭时严格使用纯正则模式） |
| `llm_api_key` | `""` | 可选：大模型 API Key（仅 `enable_llm_fallback` 为 `true` 时生效） |
| `llm_base_url` | `https://api.openai.com/v1` | 可选：OpenAI 兼容接口 Base URL |
| `llm_model` | `gpt-4o-mini` | 可选：文本模型名称 |
| `llm_vision_model` | `""` | 可选：多模态视觉模型名称（留空则不触发官网长图识别，绝不复用纯文本 `llm_model` 发图） |

---

**数据与备份**　升级前可备份 AstrBot 插件数据目录。保留原有 `subscriptions.json`，新增可选的会话偏好和投递状态。个人标记保存在 `claims.json`，只保存身份与发放期的摘要和时间，不保存账号口令。数据目录仍含订阅会话标识，请勿公开。另有 `cache.json`、`cache_meta.json`、`cache_full.json` 及可选的 `ak_watch.json`、`ak_global_watch.json`。`source_health.json` 在本机记录各来源的统计与补查时间，不保存配置地址、兑换码或会话信息。回退旧版前先备份数据，旧版无法识别新增偏好和细分订阅。

**默认数据源的恢复保护**　自动模式下，曾成功读取远程快照，随后通过直连发现了新变化，插件会暂时保留直连结果。6 小时内再次遇到直连前的旧版本会先试其他镜像，远程一有新版就切回。有效期照常计算。需要以远程为准时可改用 `remote`。

**选择镜像**　项目默认源优先读取完整版。首份可用快照超过 90 分钟没有内容变更时，插件用最多 1.5 秒比较其余分支地址。若最新结果仍超过 90 分钟、只有兼容版或全部读取失败，再用最多 6 秒尝试 GitHub API 和按 `data` 提交读取的 jsDelivr 文件。每 10 分钟最多额外核对一轮。自建源、混合配置、带参数或片段的地址沿用原有读取顺序。

插件按发布时间选择游戏覆盖不减少的最新整份快照，同一时间优先完整版。兼容版更新时会标注中文码暂时无法确认。其他镜像超时时仍可用已校验的结果。分支地址返回 403 且还没有可用快照时，会继续尝试同站兼容版。429 会暂停本轮对该站的请求。GitHub API 返回 403 或 429 时，备用读取与云端任务查询共用一小时等待期。上游没有发布或所有可达副本都落后时，仍可能暂时缺码。

**海外来源受限时**　原神、星铁、绝区零可从国际服游戏内公告补查版本维护。蔚蓝档案国际服可用两份公开记录交叉核对英文单码活动。部分站点拒绝访问、限流或连续超时时会暂缓请求，其他来源正常检查。用 `/radar doctor 来源` 查看本机的恢复时间。备源不能覆盖所有公告和区服，兑换结果以游戏内为准。

**快照与时效**　插件跳过无有效游戏、异常时间和同来源同格式的旧快照。使用本项目数据时还会交叉核对两种快照。只有中文码变化时，较早发布的兼容版仍可使用。兼容版缺中文码时会给出提示。首次只读到兼容版时，恢复完整版后会跳过此前已收录的中文码，仍提醒新增和官方重发。查码可以核对上次完整快照。内容变更时间和本地同步时间分开显示。

从兼容版直采补查后，插件会展示已核实的中文码，并提示清单可能不全。若补查没找到某条待补发的中文码，插件会从原定重试时间起最多等一天。恢复后只补发仍有效的同一期兑换码。

**维护提醒**　每分钟使用本地缓存核对已知窗口和投递时间，全量刷新仍按配置间隔执行。明日方舟国际服原帖明确取消维护后，插件会撤下对应预告。原定开始时间到来时不会再次提醒。公告发布较晚、抓取受限或机器人离线仍可能导致漏报。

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
# 多页时可追加 --today-page 2 指定导出页码
uv run python -m src.main --export-today-html today.html --snapshot data/latest_v2.json --card-time now
uv run python -m src.main --export-codes-html replay.html --snapshot data/latest_v2.json --card-time snapshot
uv run python -m src.main --export-games-html games_preview.png --render-image

# 核对项目公开的 GitHub 更新任务，不触发任务或读写本地快照
uv run python -m src.main --audit-upstream

# 单独核对原神国际服来源。只读取一个公开页面和本地快照，不修改收录或发消息
uv run python -m src.main --audit-genshin --snapshot data/latest_v2.json

# 查看星铁、绝区零国服最近一次前瞻的期限和两份社区清单的日期
uv run python -m src.main --audit-hoyo-cn
# 在兑换期内，用快照核对本地同版本、同截止时间的国服码数量
uv run python -m src.main --audit-hoyo-cn --snapshot data/latest_v2.json
```

离线卡片默认按当前时间重算有效期和维护状态。`--card-time snapshot` 按原文件时间复现，适合历史核查。未提供 `--snapshot` 时优先使用本地完整版。今日卡片需要可读快照。来源核对命令单独联网，输出仅供人工复核，不将清单差异作为下架、续期或新增依据。

省略 `--full-out` 时，完整快照放在 `--out` 同目录的 `latest_v2.json`。请为两份快照和看板指定不同路径。所有选定游戏的兑换码与维护来源全部失败时返回退出码 1 并保留原文件。输出路径冲突或游戏 ID 无效时返回 2。缺少一部分来源会在日志中显示 `partial`。

核对明日方舟国际服公告时，命令行会在完整快照旁保存一份本地缓存，默认文件名为 `.latest_v2.json.maintenance.json`。保留该文件可以识别比撤回记录更早的转载。它不随公开快照发布，`--dry-run` 不写入此文件。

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
