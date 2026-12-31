# 公开数据源调研结论 (`DATA_SOURCES.md`)

2026-12-25 更新解析与合并约定。以下是公开免登录入口，使用项目 HTTP 客户端，不要求私有凭证。表中的 200 只说明接口曾可达，过旧或字段缺失的响应不作有效清单。分游戏联调结果、剩余盲点见[交接](HANDOFF.md)。

### 插件快照与独立核查 · 2026-12-30

**直采清单缺口**　`cache_meta.json` 的可选字段 `code_gaps` 仅记录游戏标识与受影响的区服。某游戏兑换码全部抓取失败、国服清单 `cn/Gachage` 或国际服清单 `global/Prydwen` 读取失败时，查询和卡片按所选范围提示。单独用于核对的国际服 Gachage 失败不触发这项提示。再次直采成功或改读远程快照后重新计算。提示不写入公开文件，也不改变续期、退役、推送基线或回执。

12 月 29 日 07:41（北京时间）读取的 [星铁](https://gachage.win/zh/hsr/codes/)与[绝区零](https://gachage.win/zh/zzz/codes/)国服清单均标注最近核实于 11 月 29 日。从 12 月 29 日零点起不再满足不足 30 天的条件。[星铁 BWIKI](https://wiki.biligame.com/sr/兑换码) 标注最后编辑于 11 月 18 日。星铁国服先前收录的 5 条无截止时间记录在有缓存时仍按原期限保留，空缓存直采没有补入。未从国际服移用同名码，也未将页面重新生成时间当作核实日期。

- **版本识别**　`latest_v2.json` 与 `latest.json` 均继续写 `schema_version=1`。按文件名识别完整和兼容快照。插件比较同一发布方、同一格式的原始 `generated_at`，再根据当前时间合并。项目 Raw 和 jsDelivr 共享版本记录。时间超过本地 5 分钟、无可识别游戏、条目游戏字段不符或项目快照丢失已有游戏时继续试后续地址。单个游戏的有效空清单和独立来源的部分游戏覆盖均可接受。
- **双文件交叉核对**　只对本项目生效。完整版不能早于已接收的兼容版。兼容版早于完整版时，按发布时的过滤规则去掉中文码，忽略顶层 `generated_at` 后核对两者内容。完全一致才接受较早的兼容版。摘要在应用本机规则前计算。旧缓存缺少摘要时尝试从校验通过的完整缓存恢复，无法确认时继续试其他镜像。直接配置项目完整版地址也沿用该项目的版本记录，第三方地址独立比较。
- **发放期和重试**　`cache_meta.json` 的 `issue_windows` 保存本机首次识别的发放期。按游戏、细分区服、码值和是否为官方重发核对，只沿用时间重叠的同一期。码值参与计算摘要，不写入这个索引。个人标记、补发和临期提醒使用同一本机标识，快照中的首次发现时间和保留期不变。兼容版暂缺中文码或直采清单不完整时，对应未送达项从应重试时起最多等待一天。恢复完整证据后按当前有效性决定是否发送。
- **本地恢复**　`cache_meta.json` 记录来源标识摘要、校验值、覆盖范围、版本时钟、成功同步时间和局部异常。切换到不同发布源的配置或发现缓存与元数据不匹配时停止复用这份缓存。未带元数据的旧版缓存仍可读取。回退旧版时保留 `cache_full.json` 供同来源历史核查，缺项不自动恢复为可兑换。远程未提供上游检查时钟时，诊断会显示未知。
- **明日方舟国服闪断**　开启 `enable_push`、`enable_ak_watch`，允许直连且存在对应维护订阅时，每 15 分钟共享一次[官网公告列表](https://ak.hypergryph.com/api/news?category=ANNOUNCEMENT&page=1)检查。每轮最多读 3 条闪断详情。若详情暂时不可用，30 分钟后复查一次，仍失败再等 60 分钟。已结束或撤回的窗口及返回 401、403 的相同详情不再重查。收到 429 时保留有精确起止时间的预告，并停止本轮详情请求。列表无可核验条目、请求失败或限流时按 30、60、120、240 分钟退避。摘要必须给出精确起止时间且时长不超过一小时，预告不附推测的补偿。与云端相同的分服窗口沿用原推送去重记录。补查视图不写回公共文件。国际服仍依赖原有来源，不能保证提前覆盖。
- **明日方舟国际服短维护**　单独开启 `enable_ak_global_watch`。还需启用推送、允许直连且有订阅国际服维护的会话。每 15 分钟最多补查一次 [GachaFeed 公开转载](https://gachafeed.moe/api/feed?games=arknights)，同轮直连已有结果或失败时复用。仅处理生成不超过 30 分钟的清单、两天内的原帖和不超过一小时的明确窗口。限流或读取失败后依次退避 30、60、120、240 分钟。按原帖编号识别明确取消，保留本机首次识别时间。缓存只保存在插件数据目录，不写入公共快照。原帖标注时间无法证明第三方何时收录。
- **空清单和直连历史**　项目快照覆盖全部内置游戏却没有任何码或维护记录时，按无效候选处理。局部清单和自建源仍可全空。自动模式回退直连时，历史中可能含有自建源的记录，因此直连缓存绑定配置过的来源集合。更换发布源或改用仅远程模式都不会沿用旧直连缓存。
- **远程恢复**　仅在 `auto` 模式使用本项目数据，且已经成功读取过远程版本时生效。直连与同一时刻重算的缓存相比，若可见兑换码、期限或维护窗口发生变化，记下变化时刻。此后 6 小时内，如果远程返回的仍是直连前已见过的版本，会先试其他镜像，再暂用直连缓存。仍按本机时间判断过期，不延长最近成功同步时间。远程发布新版后立即采纳，包括上游移除的条目。直连复查没有变化时不重置这段时间。
- **首轮只有兼容版**　订阅文件可选字段 `legacy_baseline_at` 记录首次建立基线时的本地时间。之后某款游戏的中文码恢复时，首见或官方重发时间不晚于基线的不会触发新码推送。已建立完整基线的会话不改变原去重逻辑。最后一份订阅取消后，下一轮重新建立基线。
- **提醒时间**　闪断诊断区分公告标注、本机首次解析到同一窗口和实际计划开始时间。缺少本机记录时不推算提前量。投递结果只保留当前会话各类推送的最近一次宿主回执时间、尝试次数和结果，不保存消息正文或异常详情。该结果无法证明群成员已读，也不能用来断言官网实际首发时刻。
- **展示来源集中度**　管理员诊断仅统计国际服可见记录中指向 Prydwen 的展示链接比例。单条可同时有多份证据，比例不能用来推断独立验证数。不会将用户配置的网址、参数、异常正文或其他会话信息发到群里。
- **云端任务核对**　管理员主动发送 `/radar doctor 云端` 或在命令行单独运行 `python -m src.main --audit-upstream`，读取[公开运行记录](https://api.github.com/repos/Kaga33/astrbot_plugin_game_radar/actions/workflows/update.yml/runs?branch=main&per_page=8)。校验主分支、工作流路径、触发方式和时区。最新一轮与最近成功结束的时刻分开展示。记录只说明工作流状态，不能证明每个来源可达或镜像已同步。查询不读取 GitHub 凭据、不改变插件同步时间。后台默认不查询，仅在开启[云端延迟补查](#插件选取快照与判断云端延迟)并满足条件后核对。命令行退出码 0 表示读到可用记录，1 表示核对失败，2 表示参数冲突。
- **原神国际服交叉检查**　`python -m src.main --audit-genshin --snapshot 本地文件` 单独读取 [Pocket Tactics 清单](https://www.pockettactics.com/genshin-impact/codes)，要求匹配游戏页标题、近 30 天的非未来更新时间和可解析的在列区域。分别统计重合、缺项、规则拦截、历史和待核对候选。只有主动运行该命令才联网核对此页，不随插件轮询或公共发布执行。列表差异不提供上下架、续期、推送或试兑证据。
- **妮姬国际服截止时间**　[GameKee 分服福利](https://v3.gamekee.com/nikke/tools/welfare)和同站汇总帖算一个来源。与 [Prydwen](https://www.prydwen.gg/nikke/codes) 的同服在列条目对照时按实际时刻比较。两边都列出未来期限却不一致时，使用“期限待核实”标签，`expire_at=null`，不进入临期提醒。单源失联不视为达成一致。两边重新给出相同时刻或人工规则提供明确截止时间时清除该标签。明确失效或归档仍按原规则处理。

已有“期限待核实”的码后来被一方标过期而另一方仍给出未来期限时，会暂缓推荐。如果下次只连上仍在列的一方，继续暂缓。两方都重新列出未来期限后才能据此恢复展示，只有时间一致时才按这个期限提醒。人工确认的明确期限仍优先。校时只能解除期限分歧，不能推翻明确归档。已归档记录再次遇到同一期单源旧卡时，即使卡片时间与校正值相差一小时也保持归档。两源重新确认一致的期限时再核对收录。

冷启动或从旧版升级时，若一个来源已经过期，另一方仍展示未来期限，额外比对 GameKee 国际服福利行的 `date` 和 Prydwen 同码的 `addedAt`。两者日期一致、在列一方的期限与展示记录吻合时，按同一期冲突处理。暂缓的记录仅供查码核对，不进入推送。不同收录日或无法匹配时，沿用原有新发期限规则。Prydwen 页内数据只辅助核对，不能新增兑换码或充当独立来源。

12 月 27 日 22:50 的只读核对中，`DOROTHY2027GIFT` 的两处标注分别换算为北京时间 2026 年 12 月 27 日 23:59 和 2027 年 1 月 27 日 22:59。同组其他四条也相差一小时。该样本用于检验时间冲突处理，未作为官方日期录入。不对游戏账号做试兑。

12 月 28 日核对[妮姬官方社区的新年特别直播公告](https://game.naver.com/lounge/nikke/board/detail/8632673)后，确认国际服 `DOROTHY2027GIFT`、`MATIS2027GIFT`、`EDEN2027GIFT`、`COUNTERS2027GIFT` 和 `GODDESS2027GIFT` 均在韩国时间 2027 年 1 月 27 日 23:59 截止，即北京时间 22:59。随包规则用 `only_if_present` 逐条校正项目快照中已在列或仅因同一期期限分歧暂缓的记录。保留首次发现时间。缺项、归档、往期、已明确撤回的记录均不重新上架。国服和独立发布源不套用上述规则。

[原神官方活动公告](https://genshin.hoyoverse.com/m/en/news/detail/167340)给出的 `ARCHONSANSWERS` 上期截止时间为北京时间 2026 年 11 月 29 日零点。独立核查会列出有公开依据的往期截止时间，有新一期公告时以新证据为准。`GENSHINGIFT` 在 [Prydwen](https://www.prydwen.gg/genshin-impact/codes) 被归档，[Pocket Tactics](https://www.pockettactics.com/genshin-impact/codes) 提到间歇可用，暂无一致的当期有效证据，按 `hold_undated` 暂缓。查码未命中时可以查看对应游戏和区服的往期依据或争议提示。此回查不添加、续期或推送任何码，不公开本地兜底内容。

12 月 28 日 20:04 的只读核对中，[Prydwen 原神](https://www.prydwen.gg/genshin-impact/codes)仍列出 `AZHGG7H2ZQZS`、`CDOF4X83H7X2`，[星铁](https://www.prydwen.gg/star-rail/codes)仍列出 `7B4VU9SSYEVT`。[Gachage 原神](https://gachage.win/zh/genshin/codes/)和[星铁](https://gachage.win/zh/hsr/codes/)国际服分区已将相应记录标为过期。随包规则只暂缓这三条国际服无期限记录，覆盖仍列出它们的旧版项目快照。未推断实际失效时间。

### 国际服转载与请求限制 · 2026-12-28

多游戏同轮只读一次 [GachaFeed 公开接口](https://gachafeed.moe/api/feed?games=arknights,bluearchive,genshin,nikke,pgr)。仅读取本轮所选游戏，单游戏请求独立运行。页面汇集多个地区，不能整体用于下架或续期。核对近 24 小时内的生成时间和近 30 天的发布时间，要求游戏、账号、原帖编号与固定网址一致。兑换码还须有 `x-codes` 记录、在列、无失效反馈、首次收录与原帖相差不超过两天。无法据此证明任何特定账号的兑换资格。

- 原神国际服只补充有明确兑换码标签、未标注期限的普通赠礼。示例为 12 月 28 日[新年贺卡公告](https://x.com/GenshinImpact/status/2137390226691575860)中的 `HAPPYNEWYEAR`。优先用 HoYoLAB 和已有在列清单。过期标记、地区限定、单人码、时限不明的限时活动和直播预告均不用于该补充路径。按原帖和首次收录中较早的时间限制保留期。
- 妮姬国际服要求[官号原帖](https://x.com/NIKKE_en/status/2137142034402324489)的编号清单、兑换期限与逐码时间一致。未经确认的转载不能解除争议或改写归档。无可核实的直播码时，仍可回退至 Nikke.gg 新闻。
- 蔚蓝档案仅使用 Nexon 英文公告索引，最多补查两条官网列表缺少的优惠码公告。必须回读 Nexon 正文并核对社区、版面、帖子编号、标题和发布时间。不直接导入第三方码表。Nexon 受限后停止追加请求。
- 战双优先用 G167 与国际服官号，蔚蓝档案优先用 Nexon 英文论坛与转载索引。主路径不完整时才读取对应的 Pocket Tactics 备源，仍拒绝过旧页面。
- 明日方舟国际服可用 [ArknightsEN 原帖](https://x.com/ArknightsEN/status/2135933515120455701)交叉核对 Tumblr 转载。要求明确的维护措辞、日期、起止时间和 UTC−7 时区。按区服和开始时间去重，开服通知或活动时间不生成窗口。

原神、星铁和绝区零在同轮共用 HoYoLAB 请求队列。两次发起请求至少间隔半秒，出现 403 或 429 时，本轮不再访问同一站点，已成功读取的列表和其他独立来源继续参与解析。下一轮重新建立队列。

### 从来源到展示

- 同一游戏按区服和规范化后的码去重。公开清单的 `active` 不能证明个人账号能兑换。官方公告、明确区服与截止时间优先。过滤个人专用、已过期和往期码。蔚蓝档案日服公告沿用单独标签。
- 原神、星铁、绝区零均按米游社和 HoYoLAB 的分类取帖。`type=3` 每次取 50 项，其他分类 20 项。HoYoLAB 使用 `zh-cn`，读取的是国际服公告。复用本轮列表，国服游戏公告与米游社列表的版本号和规范化标题均一致时，可直接使用文章链接。详情接口返回 403 或 `retcode=1034` 时记录局部失败，本轮停止该适配器后续同接口请求。官方列表短摘要如果截断了兑换码，优先采用匹配的结构化全文。不同版本的前瞻不得互借期限。
- 米游社详情先取一篇，初次受限后其余帖子分别使用自己的列表正文。三款国服官网另有免登录 `getContentList`，每款每轮只取一次，兑换码与维护共用成功或失败结果。只读近 60 天、频道和语言匹配的正文，排除云游戏、外服和不停服通知。按同版本特别节目补充期限，禁止拿页面下架字段 `dtEndTime` 当作码的截止时间。
- 这三款游戏还读取 Gachage。国服只接受明确分区、最近核实在 30 天内、带截止时间或明确长期 / 全服通用的记录。跳过待核实和受限项。国际服分区只做交叉核验，不凭它新增国际服码。米游社与 HoYoLAB 的前瞻期限优先于社区推断。
- Prydwen 使用 `code-card` 类名、有效状态、手动过期、归档和 ISO 时刻。过旧的 Hayasa、Nikke.gg 或 PocketTactics 清单不参与续期和下架。TapTap 作为官号入口时，校验应用编号、作者类型 `Organization`、作者主页和原帖地址。
- `partial[...]` 表示某些来源失败、结构异常或太旧。有效空表、失败、未请求和仅作交叉核对必须区分。只有当轮有效清单能按来源前缀与区服退役缺失的无期限码。健康的另一服不能证明本服下架。明确归档可匹配其他来源的同服同码，本轮带新有效期的证据优先于旧归档。
- 无期限普通码从首次收录起计算 `CODE_TTL_DAYS`（默认 14 天）。只在原来源、同服、同码再次出现且整份清单解析成功时允许续期。“在架”条目的 `updated_at` 记录最近一次续期。只改奖励、渠道等注释时，快照的 `generated_at` 可变化，复核时钟保持原值。完整清单按来源前缀和区服确认范围，逐码证据按实际来源 URL 核对。跨来源去重保留官方链接时，本轮仍可核实原清单上的同码。
- 下架与归档分开处理。成功清单的缺项可由原清单重新确认。明确归档的无期限旧码保留“已归档”标记，备源继续列出时不能复活。新发且有明确未来期限的同服同码优先。来源冲突时，新码暂不加入，已有无期限记录保留原始来源并标注“来源冲突暂缓”。后两种不可见记录沿用 `expired` 状态，不伪造 `expire_at`。无期限记录已被暂缓时，单方仍在列、另一方失联或缺项均不足以恢复。原神、星铁、绝区零和异环在原清单与独立分区同轮核实同服同码仍在列时可解除自动暂缓。人工暂缓和明确归档仍然优先。没有新记录和人工规则时，旧标记按 `EXPIRED_RETENTION_DAYS`（默认 30 天）清理。
- 人工确认的常驻条目以“人工常驻”随快照传递。读取旧数据时，兼容同时有“常驻”标签和人工录入或人工补充来源说明的记录。单独的社区“常驻”标签不豁免有效期检查。明确期限始终优先。
- **核验同码重发**。仓库规则必须有来源、已过的明确截止时间，且没有指定状态或 `only_if_present`。同游戏、同服、同码的另一篇官方公告须发布于原截止时间之后，发帖时间不得晚于抓取时间，且能从该公告直接核对仍有效的新期限。仅有社区日期、关联帖、模型推断或活动及邮件时间都不足以替代旧期限。插件本地覆盖和明确封禁优先。
- 米哈游、库洛、异环与蔚蓝档案部分官方入口会在跨源去重前保留符合条件的原始记录，按发帖时间比较。同一批里能核实的官方新期限优先于无法区分期次的归档。已经归档后，仅重读原帖不能恢复。用已有的 `tags` 携带“官方重发”及北京时间，保持两份快照的严格字段结构，`first_seen_at` 仍记录本地首次收录时间。订阅按相同游戏、区服和码的有效期去重，重叠的发放窗口视为同一期。
- 兑换码区间取终点，未标年份的日期优先按原帖发布时间推断。米哈游和库洛的关联前瞻须能确认相同版本。游侠网国际服段落中的“全平台通用”不能据此推断国服也有效。PocketTactics 只解析活跃列表，Prydwen 的活跃卡和归档都先检查区服。
- 维护记录按区服和实际开始时刻归并，同版本可有多次维护。英文补丁说明优先取带维护标题的时间段。预下载、热更新、活动和补偿领取窗口不作为停服依据。延期未确认时保留空结束时间，原公告晚到可以补齐基础补偿，不能覆盖修订的时间。日服公告保留单独的最近记录。
- 蔚蓝档案日服维护先按日本时间补齐省略的结束年份，区分跨日与明确写反的日期，再换算为北京时间。妮姬国服维护优先采用带停服说明的时段，处理上午、下午、晚上和次日。插件与 CLI 导出维护卡时，每款游戏默认最多显示四条，优先兼顾各区服。

---

## 1. 鸣潮 (`wuthering_waves`)

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 官网新闻 CDN 列表 | `GET https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/ArticleMenu.json` | ✅ `200 OK` | 返回全量文章列表（实测 199 篇）；注意接口并非按 `createTime` 严格倒序，适配器需自行排序。 |
| 官网新闻 CDN 详情 | `GET https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/article/{articleId}.json` | ✅ `200 OK` | 返回 `articleContent`（HTML），包含完整版本更新维护时间与补偿说明（如 3.8 版本维护预告）。 |
| 库街区官号公告列表（主源） | `POST https://api.kurobbs.com/forum/companyEvent/findEventList`（`gameId=3`，`type=1`） | ✅ `200 OK` | 免登录返回官方活动与公告列表；失败或为空时自动降级回旧版 `POST /forum/list`（`forumId=9/2` 并筛选官方 `userId`）。 |
| 库街区帖子详情 | `POST https://api.kurobbs.com/forum/getPostDetail`（`postId`、`isOnlyPublisher=0`、`showOrderType=2`） | ✅ `200 OK` | 正文在 `data.postDetail.postContent`（分段列表，`contentType == 1` 为文本）。 |
| 国际服官网 CDN（维护主源） | `GET https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/{zh-tw,en}/ArticleMenu.json` + `/article/{aid}.json` | ✅ `200 OK` | 已修正路径为 `G152`（原 `G153` 404）；优先解析繁体中文 `zh-tw` 维护公告（含 `UTC+8` 时间与星声补偿），失败回退英文 `en`。 |
| Prydwen 国际服兑换码 | `GET https://www.prydwen.gg/wuthering-waves/codes` | 200 | 仅在国服缺少本期前瞻码时补入有明确期限、仍有效且无地区限制的前瞻通用码。识别直播分区的 `program` 和过期卡片。已匹配同一批国服码时，精确时刻可纠正只写日期的二手资料。 |
| 游侠网国服纯文本备源 | `GET https://so.ali213.net/s/c?keyword=鸣潮+兑换码` + `m.ali213.net` | ✅ `200 OK` | 与异环共用进程内全局限速锁（最小间隔 1.2s，429 自动冷却降级）与子句级分服隔离，仅在国服官方未产出有效码时启用（鸣潮不启用 VLM 长图识图；非前瞻普通攻略必须具备明确国服正证据，绝不误收无标记的 `WUTHERINGGIFT`）。 |
| B 站官号动态 | `api.bilibili.com/x/polymer/web-dynamic/v1/feed/space` | 默认关闭 | B 站存在风控与签名校验，仅保留 `ENABLE_BILIBILI` 配置开关，默认不请求。 |

> 说明：库街区 `user/role/minePost`、`forum/company/list` 等个人/内部接口实测返回 `code: 220`（访问令牌不能为空），本项目严禁硬编码私有凭证，因此未予使用。

---

## 星铁和绝区零国服前瞻补查

以下时间均为北京时间。2026 年 12 月 29 日从公开页面和接口取样，12 月 31 日在绝区零 3.5 兑换期内补测。历史响应按节目当日的时钟回放，未登录游戏或试兑。历史码不随插件分发。

12 月 29 日的回放核对了星铁 4.4 至 4.8 的 7 篇官帖和绝区零 1.4 至 3.4 的 18 篇情报总览。23 个版本均能读出兑换期限，截止前一秒与截止时的状态符合原文。只有星铁 4.6、4.8 的两篇速览在正文中各列出 3 条码。其余样本需要另找码值，单凭期限不会推送。

| 核对项目 | 实测结果 | 收录规则 |
| --- | --- | --- |
| 星铁[米游社 4.8 速览](https://www.miyoushe.com/sr/article/80183593)与[官方转载](https://www.taptap.cn/moment/880459128370106068) | 官号短摘要在第二条码内截断，结构化正文给出三条完整码。两处均为 12 月 14 日 00:00:00 截止 | 从完整的兑换码段落读取。整组的星琼总数不能当作每条码的奖励。[4.7 回顾](https://www.miyoushe.com/sr/article/79216492)只给出了期限 |
| 星铁[米游社前瞻讨论](https://www.miyoushe.com/sr/article/80179611) | 运营账号 `80823548` 连续多期链接到官方直播。4.8 和 4.7 活动实测分别返回 `-500007`、`-500012` | 只取同版本且 `game_biz=hkrpg` 的活动链接。忽略抽奖正文，活动已退场时不再读码 |
| 绝区零[情报总览](https://www.miyoushe.com/zzz/article/79679827)、[官网](https://zzz.mihoyo.com/news/167397)和[官号转载](https://www.taptap.cn/moment/872908705820052990) | 三处均为 3.4 版本、11 月 22 日 23:59:59 截止。抽查 1.4 至 3.4 的 18 份有版本号的总览，均可解析期限 | 总览主要提供期限。直播结束、活动报名截止、版本上线时间都不能当作兑换期限 |
| 绝区零[3.4 直播](https://webstatic.mihoyo.com/bbs/event/live/index.html?act_id=ea202611191659397698)与[BWIKI](https://wiki.biligame.com/zzz/兑换码) | 12 月 29 日仍可从直播接口读到一条已过期的码。官网期限与国服表精确到秒一致 | 官方直播有入口时优先核对该场。仅在找不到入口时，允许 4 天内修订的国服表按同版本前瞻、国服、菲林奖励、相同明确期限补入。排除备注和受限码 |
| 绝区零[3.5 官帖](https://www.miyoushe.com/zzz/article/80616500)、[官网总览](https://zzz.mihoyo.com/news/168563)与[直播活动](https://webstatic.mihoyo.com/bbs/event/live/index.html?act_id=ea202612281150098986) | 网页和安卓工具栏的“3.5前瞻”均指向同一活动，公开接口返回 1 条含 300 菲林的奖励。官帖和官网均写明 2027 年 1 月 1 日 23:59:59 截止 | 直播结束时刻只用于核对奖励公布时间。按钮于 1 月 2 日 00:00:00 下线，不能据此多展示一秒 |

**星铁的两份社区清单**　官帖已确认唯一版本和未来 4 天内的兑换期限，且没有官方明文和有效直播入口时，才考虑补查。官号搜索、前瞻讨论和工具栏须正常返回。已找到入口但活动退场、受限或未揭晓时，不读取清单。只访问公开 JSON，不运行上游程序。

1. 先读三月七助手的 `server=cn` 和 `expires_at`。只取精确匹配官方截止时间的三条码。清单不可用或尚未更新时停止。远期占位日期不代表常驻，不能延长已收录码的期限。
2. 再读 StarRailCopilot 的 `codes.CN` 和逐码期限。要求两边各有三条不同的码，大小写归一后集合相同。拒绝跨服重复、占位、受限或时间有歧义的记录。两处可能参考同一场直播，不能代替实兑。来源标为社区，不估算单条奖励。
3. 官号或直播一旦给出具体码，保留官方链接与逐码奖励。入口随后消失时，已有的同服同截止时间官方记录依然优先。星铁讨论帖中的纯文本链接、网页锚点及结构化正文链接均须有唯一的 `game_biz=hkrpg` 和合法活动编号。同帖不同位置的有效编号冲突时停止补录。
4. 回顾长图只读完整正文，不从图片或截断的搜索摘要取码。中文码须为兑换码标题下独立的 4 至 12 个汉字，带「」标注，或位于含星琼的兑换码标题与兑换期限之间的前三行。跳过操作提示、占位文字和受限奖励。即使长图正文已有部分明文，仍核对官号节目速览。两份社区清单没有奖励正文，不发起模型请求。
5. 官帖将同版国服前瞻的截止时间提前时，先缩短已有记录的期限，再比对当轮来源。第一份清单把同批活跃码全部改到其他时间，也按期限冲突处理。旧期其他码、空表或网络故障不能单独撤回当前批次。只有同服、同截止、符合前瞻码格式且奖励为 100 星琼的 Gachage 记录才按同批副本处理，其他活动仍独立收录。
6. 官方只确认部分码、社区清单更正或两表冲突时，被撤回的双表记录在历史中保留原来源和首次收录时间，标为 `status="expired"` 并停止推荐。此状态不推断实际失效时刻。单一旧来源无法将它补回，官方重新确认或同版同期限的双表恢复一致后仍按原发放期处理。快照字段、人工规则及整服下架范围保持不变。

**历史核对**　以官帖发布时间与两份清单的提交时间中最晚者为起点，模拟查不到直播入口。4.4、4.5、4.6、4.7 可匹配到各三条。[4.7 官帖](https://www.miyoushe.com/sr/article/79216492)的期限与[三月七助手](https://github.com/moesnow/March7thAssistant/blob/8af6c6ad56f9628908138a2c8f2b4d8d4a28b5d2/assets/config/redemption_codes.json)、[StarRailCopilot](https://github.com/LmeSzinc/StarRailCopilot/blob/f144d97641fc78cee5452c011e89709c8dedd1b6/dev_tools/exchange_code/codes.json)一致，三条中文码只进入完整快照。4.8 的[一份清单](https://github.com/LmeSzinc/StarRailCopilot/blob/db46e8a9c3588c7b9d9b15a94ba2ce606bb90440/dev_tools/exchange_code/codes.json)早于官方截止，另一份[修订过日期](https://github.com/moesnow/March7thAssistant/commit/04c290e57a0f4931cd80a62f647f959956597f78)。此时拒绝社区补录。提供完整官号速览后，4.6 和 4.8 均直接收录官号的三条码，无需请求这两份清单。

**逐码核对**　官网或直播只列出一部分时，合并同版本官号速览中的其余完整码。详情重复截断的摘要时，空白或仅含图片的结构化数据不能证明码值完整。到达官方截止时刻后，即使原帖从列表消失，也不允许同服同码的 Gachage 记录把已知截止时间推迟。

**直播入口**　汇总同一官帖在动态、搜索、详情和官网中的有效活动链接，保留图片上的链接。区分未找到入口、多个编号冲突和已找到活动但尚未公布奖励。绝区零只允许第一种情况补查 BWIKI。已找到活动或入口冲突时，对同截止时刻的国服 BWIKI 前瞻记录和 Gachage 的 300 菲林记录逐码核对，包括历史缓存。部分揭晓只确认对应码，原有官方证据、其他奖励和其他区服不受影响。

**取数顺序**

1. 继续读官网和米游社官号。两边列表可用且没有近期节目时不额外查找。带日期的预告只在开播后 4 天内触发补查，预告中的抽奖内容不作为兑换码。近 7 天的节目或回顾、原列表不可用时也可补查。
2. `GET https://bbs-api.miyoushe.com/post/wapi/searchPosts` 使用 `size=20`，星铁为 `gids=6` 和“版本前瞻节目速览”，绝区零为 `gids=8` 和“情报总览”。核对作者和帖子两个 UID、官方标记、游戏、时间、删除状态与结构化正文。详情受限即停止继续取详情。搜索遇到 403、429 或 `1034` 时，本轮该适配器停止后续米游社补查。需要期限时可读 TapTap 官号，核对应用 `224267` 或 `234493`、作者组织、原帖链接与日期。
3. 补查只接受一个版本、一致的明确兑换期限、距离截止不超过 4 天的记录。优先采用官号明文。再查同版本直播入口，星铁可从讨论帖取链接。工具栏使用 `POST https://bbs-api.miyoushe.com/misc/wapi/getUniversalNavigators`，参数为相应的 `game_id` 和 `types=[4]`。只认在线有效期内、指向官方直播的入口。先读网页端（`x-rpc-client_type=4`），正常返回但找不到入口时再读安卓端（`2`）。请求失败或受限时停止。除“直播兑换码”等明确标注外，接受名称完整匹配“版本号 + 前瞻”或“版本号 + 版本前瞻”的按钮。版本须与官帖一致，这类简写链接还须有唯一且匹配的 `game_biz`。3.4 回放用了模拟按钮，3.5 的按钮和奖励均实测可读。[公开的接口线索](https://github.com/abcdyxjf/astrbot_plugin_miyo_codes)。
4. 从链接提取活动编号，仅请求固定的 `miyolive/index` 与 `refreshCode`。这两次只读请求各自在传输故障或 HTTP 5xx 时最多重试一次。工具栏请求、403、429 和业务错误均不重试。补查入口校验游戏标识 `hkrpg` 或 `nap`、节目标题、版本、开播时间与批次。跳过未公布和未到揭晓时间的奖励。入口互相矛盾、活动不匹配或明确暂无可领取奖励时，不能用社区表替代。
5. 上述补查只补入有明确期限的国服码，不声明整服清单成功，不触发下架、续期或解除人工暂缓。若直播按钮先于兑换截止时间下线，同服同码且截止时间相同的 BWIKI 记录不会覆盖已有的官方来源和奖励。Gachage 引用了 BWIKI，重合条目只作对照。BWIKI 修订时间不能证明某条码仍可兑换。星铁 BWIKI 的[4.8 直播总结](https://wiki.biligame.com/sr/4.8版本「来自胶卷的旅客」前瞻直播总结)与官号截止时间不符，未采用。

`uv run python -m src.main --audit-hoyo-cn` 只读两个游戏的米游社、Gachage 和 BWIKI。它查看近 60 天的搜索结果，按国服面板核实日期判断是否满 30 天。有本地快照时按当前时间对照，也可用 `--snapshot` 指定。官帖给出唯一且未到的截止时间时，单列本地版本、区服和截止时间都匹配的可见码数量。官帖列有完整明文码时，再核对其中实际匹配的条数。官帖只有期限时，不推断应有几条码。返回 0 表示读取完成，清单过旧或没有可用码仍可能返回 0。部分来源读取失败时保留其余核对结果并返回 1。该命令不改写快照或发送消息。

---

## 2. 绝区零 (`zzz`)

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 游戏内公告内容（维护主力） | `GET https://announcement-api.mihoyo.com/common/nap_cn/announcement/api/getAnnContent?game=nap&game_biz=nap_cn&lang=zh-cn&bundle_id=nap_cn&platform=pc&region=prod_gf_cn&level=60&uid=100000000` | ✅ `200 OK` | 返回 `data.list`（含 HTML 格式的 `title` 与 `content`），包含版本更新时间、预计维护小时数与停服补偿。 |
| 国服官网新闻 | `GET https://api-takumi-static.mihoyo.com/content_v2_user/app/706fd13a87294881/getContentList?iChanId=273&iPageSize=100&iPage=1&sLangKey=zh-cn` | 200 | [3.4 维护](https://zzz.mihoyo.com/news/167568)及[前瞻](https://zzz.mihoyo.com/news/167397)可读，兑换截止为 11 月 22 日 23:59:59。 |
| 米游社官方资讯列表 | `GET https://bbs-api.miyoushe.com/painter/wapi/getNewsList?gids=8&page_size={page_size}&type={type}`（需带 `Referer: https://www.miyoushe.com/`） | ✅ `200 OK` | 注意旧路径 `/post/wapi/getNewsList` 返回 404，正确路径为 `/painter/wapi/getNewsList`。 |
| 米游社官号帖子列表 | `GET https://bbs-api.miyoushe.com/post/wapi/userPost?uid=152039148&size=20` | ✅ `200 OK` | UID `152039148` 为国服官方号，包含前瞻特别节目预告、情报总览（含兑换码失效日期）等帖子。 |
| 米游社帖子详情 | `GET https://bbs-api.miyoushe.com/post/wapi/getPostFull?post_id={pid}` | 200，`retcode=1034` | 本次业务受限，未取得详情。列表与官网新闻分别处理。 |
| 米游社前瞻直播接口 | `GET https://api-takumi.mihoyo.com/event/miyolive/index` + `https://api-takumi-static.mihoyo.com/event/miyolive/refreshCode`（头带 `x-rpc-act_id`） | 3.4、3.5 实测 200 | 可读取结构化兑换码和奖励。3.5 的奖励接口也曾短暂返回 503。旧活动仍可能返回已过期的码。 |
| HoYoLAB 国际服资讯 | `GET https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList?gids=8&page_size={page_size}&type={type}` + `getPostFull` | ✅ `200 OK` | 使用 `x-rpc-language: zh-cn`，从 `structured_content` 或正文提取国际服维护及兑换码。 |
| Prydwen 国际服兑换码（补充权威源） | `GET https://www.prydwen.gg/zenless/codes` | ✅ `200 OK` | 补充国际服日常/版本福利码与过期归档态（下架自动退役）；同码严格以 HoYoLAB 官方记录优先。 |
| Gachage 分服清单 | `GET https://gachage.win/zh/zzz/codes/` | 200 | 国服最近核实于 11 月 29 日，12 月 29 日停止续期。待核实的 `ZZZ888` 未采用。国际服另核对归档记录。 |

---

## 3. 原神 (`genshin`)

与绝区零、星铁复用 `BaseHoyoverseAdapter`。

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 游戏内公告内容（维护主力） | `GET https://hk4e-ann-api.mihoyo.com/common/hk4e_cn/announcement/api/getAnnContent?game=hk4e&game_biz=hk4e_cn&lang=zh-cn&bundle_id=hk4e_cn&platform=pc&region=cn_gf01&level=60&uid=100000000` | ✅ `200 OK` | 返回 `data.list`，解析「版本更新说明」时间、时长与原石补偿。 |
| 国服官网新闻 | `GET https://act-api-takumi-static.mihoyo.com/content_v2_user/app/16471662a82d418a/getContentList?iChanId=719&iPageSize=100&iPage=1&sLangKey=zh-cn&iAppId=43` | 200 | [7.3 维护](https://ys.mihoyo.com/main/news/detail/168367)及[节目兑换截止](https://ys.mihoyo.com/main/news/detail/167657)可读，截止为 12 月 7 日 12:00。 |
| 米游社官方资讯列表 | `GET https://bbs-api.miyoushe.com/painter/wapi/getNewsList?gids=2&page_size={page_size}&type={type}` | ✅ `200 OK` | `type=1` 用于维护公告直链升级与前瞻兜底；`type=2,3` 补充活动/前瞻帖。 |
| 米游社官号帖子列表 | `GET https://bbs-api.miyoushe.com/post/wapi/userPost?uid=75276539&size=20` | ✅ `200 OK` | 原神官方账号动态。 |
| 米游社帖子详情 | `GET https://bbs-api.miyoushe.com/post/wapi/getPostFull?post_id={pid}` | 200，`retcode=1034` | 本次业务受限。不得把 HTTP 成功计作取得正文。 |
| 米游社前瞻直播接口 | `GET https://api-takumi.mihoyo.com/event/miyolive/index` + `refreshCode`（头带 `x-rpc-act_id`） | 待直播触发 | 自动提取结构化兑换码与奖励，结合同批米游社帖子补全有效期。 |
| HoYoLAB 国际服资讯 | `GET https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList?gids=2&page_size={page_size}&type={type}` + `getPostFull` | ✅ `200 OK` | 使用 `x-rpc-language: zh-cn`。国际服维护独立读取公告全文，国服前瞻从米游社和 miyolive 提取。 |
| Prydwen 国际服兑换码（补充权威源） | `GET https://www.prydwen.gg/genshin-impact/codes` | ✅ `200 OK` | 补充国际服日常/版本福利码与过期归档态（下架自动退役）；同码严格以 HoYoLAB 官方记录优先。 |
| Gachage 分服清单 | `GET https://gachage.win/zh/genshin/codes/` | 200 | 未把待核实的 `yuanshen` 当常驻。 |

---

## 4. 崩坏：星穹铁道 (`hsr`)

与原神、绝区零复用 `BaseHoyoverseAdapter`。

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 游戏内公告内容（维护主力） | `GET https://hkrpg-ann-api.mihoyo.com/common/hkrpg_cn/announcement/api/getAnnContent?game=hkrpg&game_biz=hkrpg_cn&lang=zh-cn&bundle_id=hkrpg_cn&platform=pc&region=prod_gf_cn&level=60&uid=100000000` | ✅ `200 OK` | 返回 `data.list`，解析「版本更新说明」时间、时长与星琼补偿。 |
| 国服官网新闻 | `GET https://act-api-takumi-static.mihoyo.com/content_v2_user/app/1963de8dc19e461c/getContentList?iChanId=255&iPageSize=50&iPage=1&sLangKey=zh-cn` | 200 | [4.7 维护](https://sr.mihoyo.com/news/167300)正文可读。本次官网未提供可匹配的 4.8 兑换期限。 |
| 米游社官方资讯列表 | `GET https://bbs-api.miyoushe.com/painter/wapi/getNewsList?gids=6&page_size={page_size}&type={type}` | ✅ `200 OK` | 自动过滤 `《云•星穹铁道》` 云端更新说明；提取维护直链与前瞻帖。 |
| 米游社官号帖子列表 | `GET https://bbs-api.miyoushe.com/post/wapi/userPost?uid=288909600&size=20` | ✅ `200 OK` | 帕姆官方账号动态（网页直链前缀 `https://www.miyoushe.com/sr/article/{pid}`）。 |
| 米游社帖子详情 / 前瞻接口 | 同原神（`gids=6`） | 详情 `retcode=1034` | 官号前瞻速览可取结构化正文。4.8 直播活动已退场。 |
| HoYoLAB 国际服资讯 | `GET https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList?gids=6&page_size={page_size}&type={type}` + `getPostFull` | ✅ `200 OK` | 使用 `x-rpc-language: zh-cn`，识别国际服维护及带括号时区的兑换期限。 |
| Prydwen 国际服兑换码（补充权威源） | `GET https://www.prydwen.gg/star-rail/codes` | ✅ `200 OK` | 补充国际服日常/版本福利码与过期归档态（下架自动退役）；同码严格以 HoYoLAB 官方记录优先。 |
| 三月七助手分服清单 | [GET redemption_codes.json](https://raw.githubusercontent.com/moesnow/March7thAssistant/main/assets/config/redemption_codes.json) | 200 | 星铁前瞻第一份社区对照，忽略无关活动和远期日期 |
| StarRailCopilot 分服清单 | [GET codes.json](https://raw.githubusercontent.com/LmeSzinc/StarRailCopilot/master/dev_tools/exchange_code/codes.json) | 200 | 仅在第一份有完整国服候选时交叉核对，忽略国际服 |
| Gachage 分服清单 | `GET https://gachage.win/zh/hsr/codes/` | 200 | 国服最近核实于 11 月 29 日，12 月 29 日停止续期。同一字面码在两服分别核对。 |

---

## 5. 战双帕弥什 (`pgr`)

与鸣潮复用 `BaseKuroAdapter`。

排序时只对明确的基准角色、活动角色和狙击武器研发券按 250 单位折算一抽，再按常驻或限定券赋分。估值参考[研发攻略](https://www.taptap.cn/moment/610547550314824018)和[周年资源统计](https://www.taptap.cn/moment/738440883053006441)。[特殊活动池](https://www.taptap.cn/moment/724542433769033445)可能有不同规则。只有“研发券”字样或未核实的券种不估算抽数。

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 官网新闻目录 CDN（主源） | `GET https://media-cdn-zspms.kurogame.com/pnswebsite/website2.0/json/G144/ArticleMenu.json` | ✅ `200 OK` | 注意路径无 `/zh/`；按 `startTime`/`createTime` 倒序；维护公告标题通常为 `《...》版本更新公告`。 |
| 官网新闻详情 CDN | `GET https://media-cdn-zspms.kurogame.com/pnswebsite/website2.0/json/G144/article/{aid}.json` | ✅ `200 OK` | 对应网页直链 `https://pns.kurogames.com/news/{aid}`。 |
| 库街区官号公告列表（主源） | `POST https://api.kurobbs.com/forum/companyEvent/findEventList`（`gameId=2`，`type=1`） | ✅ `200 OK` | 优先使用免登录 `findEventList` 发现周年/版本公告；失败或为空时回退 `POST /forum/list`（`forumId=3/2/9`，过滤官方 UID `10001001`）。 |
| 库街区帖子详情 | `POST https://api.kurobbs.com/forum/getPostDetail` | ✅ `200 OK` | 对应网页直链 `https://www.kurobbs.com/pns/post/{pid}`。 |
| 国际服官网 G167 | `GET https://media-cdn-zspms.kurogame.net/pnswebsite/website2.0/json/G167/ArticleMenu.json` 与 `article/{id}.json` | 200 | 从官方英文正文读取维护、补偿、时区和活动码。[12 月 17 日公告](https://pgr.kurogame.net/news/5942)与国服是两个不同窗口。 |
| 国服官号 | `GET https://www.taptap.cn/app/130651/topic?type=official` 与 `/moment/{id}` | 200 | 只取近期运营方帖子中的公开码。排除回归邀请和其他地区限制。 |
| 国际服官号转载 | `GET https://gachafeed.moe/api/feed?games=pgr` | 200 | [聚合页](https://gachafeed.moe/pgr/codes/)混合多个地区。要求最近 24 小时的列表、有效的带时区期限、无失效报告、来源包含 `x-codes`，且收录时间前后两天内存在同码的 `PGR_GLOBAL` 帖子。核验原帖链接、编号、兑换码标签和限制。滚动窗口不能用来判定下架。 |
| PocketTactics 国际服故障备源 | `GET https://www.pockettactics.com/punishing-gray-raven/codes` | 200，过旧 | 2022-01-14 旧页不得作为当前清单。按小节及单条排除明确限定为其他区服的码。 |

---

## 6. 胜利女神：妮姬 (`nikke`)

福利表和汇总帖由同一社区维护，按同服同码去重。

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| GameKee 福利 | `GET https://v3.gamekee.com/api/homepage/nikke/display` | 200 | 只取 `config.benefits` 中 `serverName` 为国服或国际服且有可解析 `expiresAt` 的行。去除按服已到期记录。[福利页](https://v3.gamekee.com/nikke/tools/welfare)为社区来源。 |
| GameKee 汇总帖 | `GET https://v3.gamekee.com/api/games/nikke/posts/170958` | 200 | 对应[CDKEY 汇总帖](https://www.gamekee.com/nikke/170958.html)。校验编号、发布状态和表头。按段读取同格多码，仅认国服、国际服、外服通用及明确的到期字段，不向下继承。仅有日期时按北京时间当天 00:00 保守截止并标注。福利表同服同码优先，帖子不单独判定下架。 |
| Prydwen 国际服 | `GET https://www.prydwen.gg/nikke/codes` | 200 | 校验游戏标题和近 30 天更新日期。活跃区为空时须有明确空表提示和可解析的归档。只登记该源国际服范围。12 月 18 日更新的页面列出 0 条可见码、15 条归档。 |
| 国服运营公告 | `GET https://www.taptap.cn/app/737341/topic?type=group_label&group_label_id=2079252` | 200 | 区分一般活动和明确的停服时间，解析中文整点与补偿。[11 月 19 日公告](https://www.taptap.cn/moment/872258954669851982)属于临时停服。 |
| Hayasa CDK 清单 | `GET https://nikke.hayasa.link/cdk-list.json` | 200，过旧 | 仅接受明确列出的 `cn`、`global`。本次 `lastUpdate` 停在 11 月 17 日。超过 30 天跳过，未覆盖的区服不登记成功。 |
| Nikke.gg 兑换码汇总 | `GET https://nikke.gg/cd-keys-guide/` | 200，过旧 | 8 月 29 日后未核验。国际服回退只认结构正确且未过旧的表。新闻源独立处理。 |
| PocketTactics 末级回退 | `GET https://www.pockettactics.com/nikke/codes` | 200，过旧 | 本次标注更新于 10 月 5 日，已跳过。 |
| [妮姬英文官网](https://nikke-en.com/news.html) | `POST https://na-community.playerinfinite.com/api/gpts.information_feeds_svr.InformationFeedsSvr/GetContentByLabel` 和同路径 `GetContentInfoById` | 200 | 首选公开英文公告。只读游戏 16 的 NOTICE 栏目（309 / 892）首屏，最多 10 条。只对近 15 天的更新和维护通知查最多 2 篇详情。核对栏目、语言、ID、标题和发布时间，仅接受明确的 UTC+9 维护时间段。官网开服后会更新正文，参见[12 月 3 日公告](https://nikke-en.com/newsdetail.html?content_id=05749a84a00e1a4a93a8007a9e0f8ec09be6)。已开服、招募期和补偿领取期不生成维护窗口。 |
| NIKKE.gg 新闻与补丁公告 | `GET https://nikke.gg/news/` + 详情页 | 曾返回 200，12 月 28 日返回 403 | 同一轮受限时不反复请求。作为维护备源，并补充最新公告码（剔除已知 Expired 码），以及 `Expected maintenance duration` 上下文中的 `UTC+9` 维护窗口并换算为 `+08:00`。 |

---

## 7. 蔚蓝档案 (`blue_archive`)

国际服英文公告和日服公告分别处理，维护按地区和开始时间去重。

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 国服官网资讯 API | `GET https://bluearchive-cn.com/api/news/list?pageIndex=1&pageNum=15&type=` | ✅ `200 OK` | 返回内联 HTML 正文，覆盖国服停服维护与兑换码公告。 |
| 国际服 Nexon Forum 列表 | `GET https://forum.nexon.com/api/v1/board/{3217,3218,3219}/threads?alias=bluearchive-en` | 200 | 携带 `Referer: https://forum.nexon.com/bluearchive-en/main`。3218 首 50 项，3217、3219 各首 15 项。检查近 60 天，活动码与维护各取最多 6 篇详情。 |
| 国际服 Nexon 特别活动 | `GET https://forum.nexon.com/api/v1/board/3028/threads?alias=bluearchive-en` | 200 | 仅兑换码读取首 50 项、近 60 天。核对英文社区、版面、帖子编号和日期，须有明确兑换码表和期限。与其他版共用 6 篇详情上限。[万圣节活动](https://forum.nexon.com/bluearchive-en/board_view?board=3028&thread=3572530)的 `MAGICALPUMPKIN` 已于 11 月 9 日 22:59 到期。 |
| 国际服 Nexon Forum 详情 | `GET https://forum.nexon.com/api/v1/thread/{threadId}?alias=bluearchive-en` | 200 | 识别活动表格、UTC 期限、临时维护和删除线。[12 月 14 日修订](https://forum.nexon.com/bluearchive-en/board_view?board=3217&thread=3604399)以未划去的 13:20 为准。 |
| 日服官网公告索引与详情 | `GET https://prod-noticeindex.bluearchiveyostar.com/prod/index.json` + `prod-notice.bluearchiveyostar.com` | ✅ `200 OK` | JST（`+09:00`）换算为 `+08:00`；归入 `server="global"`，兑换码标注 `channel="日服"`、`tags=["日服"]`。 |
| 日服官网维护历史 | `GET https://api-web.bluearchive.jp/api/news/list?typeId=3&pageNum=16&pageIndex=1` | 200 | 仅解析“実施時間”段，避免把活动周期当维护窗口。与客户端索引按日服开始时间去重，补全冷启动缺少的[11 月 25 日记录](https://bluearchive.jp/news/newsJump/717)。 |
| PocketTactics 故障备源 | `GET https://www.pockettactics.com/blue-archive/codes` | 200，过旧 | 本次更新日期停在 5 月 3 日，跳过旧表。 |

---

## 8. 明日方舟 (`arknights`)

国际服官方公告优先，官号转载仅补充能核实的停服时段。

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 国服官网新闻 API | `GET https://ak.hypergryph.com/api/news?category={ANNOUNCEMENT\|ACTIVITY\|NEWS}&page=1` | ✅ `200 OK` | 获取公告、活动与制作组通讯列表（含 `cid` 与标题）。 |
| 国服官网公告详情 | `GET https://ak.hypergryph.com/news/{cid}` | ✅ `200 OK` | 从 Next.js RSC `self.__next_f.push` 提取纯净正文 HTML，解析维护时间、补偿与偶发活动码。 |
| 国服游戏内公告备份 | `GET https://ak-conf.hypergryph.com/config/prod/announce_meta/Android/announcement.meta.json` + `ak.hycdn.cn` HTML | ✅ `200 OK` | 当官网列表不可用时作为独立备源。 |
| 国际服官网资讯 API | `GET https://www.arknights.global/api/resource/news/list?index=1&size=10` | ✅ `200 OK` | 内联 HTML 正文，UTC-7 维护时间段自动换算为 `+08:00`。 |
| 国际服官号转载 | `GET https://arknights-global-news.tumblr.com/api/read/json?num=50`，第二页追加 `start=50` | 200 | 从固定包装中仅解析 JSON，不执行脚本。校验账号、页码、帖子编号、原帖 `ArknightsEN` 链接、发布时间和明确的 UTC−7 停服区间。仅查近 30 天，最多两页。按同服开始时刻去重。 |
| 国际服转载短列表 | `GET https://arknights-global-news.tumblr.com/rss` | 已验证回退 | 首页无法解析或请求失败时回退，403 时停止同站请求。第二页失败保留首页。 |

---

## 9. 明日方舟：终末地 (`endfield`)

官网列表和文章按区服分别重试，国服运营方帖子可单独提供证据。

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 国服官网新闻与详情 | `GET https://endfield.hypergryph.com/news` + `/news/{cid}` | 200，间歇 522 | 从 Next.js RSC `self.__next_f.push` 提取 `bulletins` 列表与正文 HTML。 |
| 国服官号备源 | `GET https://www.taptap.cn/app/232326/topic?type=official` 与 `/moment/{id}` | 200 | 官网列表与详情独立容错。官网间歇 522 或维护缺失时检查最多 4 页官号帖，核实 60 天内的[国服公告](https://www.taptap.cn/moment/874410736900638427)。 |
| 国际服官网新闻与详情 | `GET https://endfield.gryphline.com/en-us/news` + `/en-us/news/{cid}` | ✅ `200 OK` | 优先解析 `Asia Server`（UTC+8）维护时间段。 |
| Prydwen 国际服兑换码（主权威源） | `GET https://www.prydwen.gg/arknights-endfield/codes` | ✅ `200 OK` | 解析 `<article class="code-card">` 有效码与归档过期表，列表下架无过期时间码合并时自动退役。 |
| PocketTactics 国际服兑换码（故障备源） | `GET https://www.pockettactics.com/arknights-endfield/codes` | ✅ `200 OK` | 仅当 Prydwen 失败或无有效码时回退启用，自动跳过已过期与单账号限用码。 |

---

## 10. 异环 (`nte`)

国服与国际服分别验证时间，即使同码也不得互借期限。

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 国服官网资讯索引（主源） | `GET https://yh.wanmei.com/include/newsData20260112.js` | ✅ `200 OK` | 静态 JS 索引（需剔除 `var newsdataObj =` 前缀），包含 `pc.{news,gamebroad,gamenews,gameevent}`；HTML 列表页 `/news/{gamebroad,gamenews}/index.html` 作为索引失败时的自动回退，并过滤根路径与 `index.html` 等非详情页链接。 |
| 国服官网公告详情 | `GET https://yh.wanmei.com/news/{category}/{date}/{id}.html` | ✅ `200 OK` | 提取 `<div class="articleContent">` 正文，自动跳过「不停服更新公告」仅保留停服维护与兑换码公告；当近期（30 天内）前瞻/情报回顾帖仅以长图发布兑换码且显式配置 `LLM_VISION_MODEL` 时，本地拉取倒数 2–3 张正文长图调用视觉模型抽取国服码与单码中文奖励。 |
| 国服前瞻文字整理 | `GET https://sifangshangxia.cn/preview.html` | 200 | [四方上下 1.6](https://sifangshangxia.cn/preview.html#v16-s2)必须与[国服官方回顾](https://yh.wanmei.com/news/gamebroad/20261209/265463.html)版本和开服日期相符。保留官方已知的时刻、奖励和链接。过期内容只核对已有记录。混合大小写且要求原样输入的码不转成全大写推新。 |
| 游侠网国服纯文本攻略（国服备源） | `GET https://so.ali213.net/s/c?keyword=异环+兑换码` + `https://m.ali213.net/news/gl*/*.html` | ✅ `200 OK` | 仅在官方国服渠道未产出近期码（如未配置 `LLM_VISION_MODEL` 或长图解析无结果）时启用；检索近 45 天内攻略详情页并执行严格「国服分段隔离」（绝不将国际服/外服分段专属码误标为 `cn`）；同码可参考复用海外聚合源精细奖励，官方一手数据优先级高于游侠网。 |
| 国际服官网资讯索引（主源） | `GET https://nte.perfectworld.com/include/newsData20260112.js` | ✅ `200 OK` | 静态 JS 索引（含尾随逗号需清理后解析），读取 `cn`（简体中文官方通告）分支并与 `cn/article/news/{gamebroad,gamenews}/index.html` 列表页形成回退；按标题去重以合并 `gamebroad` 与 `gamenews` 重复条目。 |
| 国际服官网公告详情 | `GET https://nte.perfectworld.com/cn/article/news/{category}/{date}/{id}.html` | ✅ `200 OK` | 含明确 `(UTC+8)` 维护时间与 `环石*300` 补偿说明，统一解析为 `+08:00`。 |
| 延期与结束修订 | 两服各自官网原文 | 200 | 按同服原定开始时间或发布日唯一窗口匹配。[国服延期实例](https://yh.wanmei.com/news/gamebroad/20261217/265659.html)保留基础补偿和每小时追加规则，不用领取截止时间推算开服。 |
| Prydwen 国际服兑换码（主源） | `GET https://www.prydwen.gg/neverness-to-everness/codes` | ✅ `200 OK` | 解析 `<article class="code-card">` 有效码与结构化奖励/过期时间，并读取 `data-archive-code` 归档表作交叉剔除；作为权威聚合主源，下架的无过期时间码会在合并时自动退役（严格仅产出 `server="global"`）。 |
| NTEBuild 备源 | `GET https://www.ntebuild.com/codes` | 200 | 主源失败或空表时回退。主源条目全部无期限时只用归档表交叉核验，暂缓冲突码，不补入备源独有码，不登记整表下架范围。 |
| PocketTactics 兑换码汇总（末级备源） | `GET https://www.pockettactics.com/neverness-to-everness/codes` | ✅ `200 OK` | 仅在前两级聚合源均失败或无有效码时回退启用，自动过滤过期区块与单账号限用码（严格仅产出 `server="global"`）。 |

---

## 11. 双文件快照发布契约（`data` 分支）

两份快照沿用 `schema_version=1`，服务器标识为 `cn`、`global`，模型不接受额外字段。`listed_codes`、`expired_code_keys`、`hold_undated_keys`、抓取范围和失败原因只在本轮合并中使用。需要跨轮识别的状态沿用 `tags`，不改变快照字段。

- **`latest.json`（旧版兼容快照）**：经 `filter_legacy_compatible_data()` 过滤，仅包含满足旧版严格 ASCII 规则（`^[A-Z0-9]{4,32}$`）的兑换码，其余字段与维护记录完全一致，确保未升级的旧版插件零校验报错。
- **`latest_v2.json`（完整快照）**　包含全部合法兑换码，支持中文和中英数混合码。`data_url` 以 `/latest.json` 结尾时，插件优先尝试同目录的 `/latest_v2.json`。只读到兼容版时提示中文码暂时无法确认。

### 国际服备用来源 · 2026-12-31

HoYoLAB 被限制、列表或正文读取失败时，每款游戏额外请求一次对应的国际服游戏内公告。使用 `GET /common/{game}_global/announcement/api/getAnnContent`，`game_biz` 和 `bundle_id` 均为 `{game}_global`，其余参数为 `lang=zh-cn`、`platform=pc`、`level=60`、`uid=0` 及下表的 `game` 和 `region`。不需要用户账号。

| 游戏 | 主机 | game | region | 已核对的版本公告与日期 |
| --- | --- | --- | --- | --- |
| 原神 | `sg-hk4e-api.hoyoverse.com` | hk4e | os_asia | 7.3 · 22090 · 12 月 16 日 |
| 星铁 | `sg-hkrpg-api.hoyoverse.com` | hkrpg | prod_official_asia | 4.8 · 1498 · 12 月 23 日 |
| 绝区零 | `sg-announcement-api.hoyoverse.com` | nap | prod_gf_jp | 3.4 · 1373 · 12 月 2 日 |

三个样本的 `getAnnList` 时区字段均为 8，正文明确写有北京时间 06:00 开始、预计 5 小时和对应抽卡货币 300 的停服补偿。仅接受可识别的国际服版本公告、明确的 `t_gl` 或 UTC+8 时刻、单一时长和对应补偿。取消、热更、删除线、复合时长和延期文本不据此推算时间。已有同版本的国际服公告优先，原始预告不得覆盖同窗口已确认的延长或开服修订。此入口不提供兑换码或撤回证据。

蔚蓝档案国际服的 Nexon 英文站受限或网络失败，且 Pocket Tactics 也失败时，可用 [GachaFeed 公告和清单](https://gachafeed.moe/api/feed?games=bluearchive) 交叉核对 [BlueArchive.gg 英文 RSS](https://bluearchive.gg/feed/)。仅接收英文 3028 板块的单码公告，核对原帖编号、链接、发布时间、标题、活动窗口、码、青辉石数量和明确的 UTC 兑换期限。GachaFeed 生成时间须在一天内，官帖不超过 30 天，转载和清单首次收录均须在原帖发布后一天内。实测样本为 [Nexon 3609682](https://forum.nexon.com/bluearchive-en/board_view?board=3028&thread=3609682) 和[英文转载](https://bluearchive.gg/christmas-celebration-special-coupon-notice/)，300 青辉石，截止北京时间 2026-12-31 22:59。

这两处记录转述同一官帖。限服、删除线、存在举报或内容冲突时不新增。转载不能证明官方重发、修改已有期限、恢复已归档的码或作为整服退役依据。明确撤回只作用于来自同一转载、同服同码、链接标题和截止时间均相同的记录。缺项或读取失败不作撤回处理。维护公告仍用原有入口。

### 插件选取快照与判断云端延迟

- 仅当所有地址都属于本项目的公开 `data` 分支且不带查询参数或片段时，才比较发布时间。首份可用快照超过 90 分钟没有内容变更时，在额外 1.5 秒内核对其余分支地址。继续检查结构、游戏覆盖、时间回退、直采保护期和旧兼容版的内容。选最新的整份，同一时间优先完整版，再按配置顺序选择。落选文件不更新本地发布时钟，也不参与拼接。
- 仍超过 90 分钟、最新候选只有兼容版或全部不可用时，另用至多 6 秒核对备用路径。通过 [GitHub Contents](https://docs.github.com/en/rest/repos/contents#get-repository-content) 的 `?ref=data` 和 `Accept: application/vnd.github.raw+json` 读取文件。另一条路径通过[分支引用](https://api.github.com/repos/Kaga33/astrbot_plugin_game_radar/git/ref/heads/data)核对 `refs/heads/data`、提交类型和 40 位小写十六进制提交号，替换项目 jsDelivr 地址的 `@data`。每次最多 2.5 秒，不跟随跳转。先核对完整版，同一路径已通过完整校验时跳过其兼容版。显式只配完整版时不额外请求兼容版。
- 备用读取每 10 分钟最多一轮，GitHub API 的 403 和 429 与云端任务查询共享一小时退避。备用完整版仍在等待期且本轮只有内容相符、时间相同或更早的兼容版时，沿用完整缓存并按当前时间检查有效性，不刷新上次成功时钟。新版兼容快照仍可接管。
- 对上述公开地址，单个文件返回 403 时，在取得首份可用快照前仍按顺序尝试其他候选，包括同主机的兼容版。已有可用快照后，跳过该主机的额外比对。遇到 429 时，本轮不再向该主机发起请求。未请求的候选不计入统计。
- `/radar doctor 云端` 和 `--audit-upstream` 只读 [Update Radar 最近 8 条运行记录](https://api.github.com/repos/Kaga33/astrbot_plugin_game_radar/actions/workflows/update.yml/runs?branch=main&per_page=8)。定时间隔按定时事件创建时间计算，手动运行和其他工作流不参与。成功时间包括手动更新。成功只表示工作流完成，不能证明每个来源都已成功。
- `enable_delay_fallback` 默认关闭。仅限上述公开源的 `auto` 模式。远程快照已有 90 分钟未变，且距离上次任务成功至少 90 分钟，才补查。最近 8 条均无成功时，至少需要 90 分钟的运行记录。近 10 分钟有任务正在启动或执行、查询出错或受限时跳过。正常远程读取失败后的原有直连逻辑不变。
- 补查利用已有的刷新锁，在开始前记录本次时间。启用后每小时最多额外检查一次，使用全部游戏的直采流程，不启用模型。补查失败时保留已有数据。保护期内遇到直采前的旧版，继续按当前时间核对领取期限和维护状态，避免重复推送。历史记录仍按原有来源和时限退役。
- 自动模式以兼容版为历史直采时，`cache_meta.json` 的 `legacy_origin` 记录中文码可能不全。后续直采和重启保留此标记，读到完整快照后清除。首轮订阅沿用兼容版基线，缺失的中文码保留发放期，待补发任务仍最多等待一天。补查确认的有效码可以正常展示，明确过期的条目停止补发。上次完整快照仍只用于历史核对。

### 本机来源统计

- HoYoLAB、Nexon、Pocket Tactics、Tumblr、Nikke.gg、BlueArchive.gg 的公开直采遇 403 或 429 时暂停同站后续请求，连续两轮超时、网络错误或 5xx 也会退避。重试间隔为 30、60、120、240 分钟，受限时参考 `Retry-After`，最长 4 小时。成功后清零。未实际读取的清单不计作正常或失败，也不证明下架。
- 插件将退避时间写入数据目录的 `source_health.json`。独立运行时在完整快照旁保存 `.latest_v2.json.backoff.json`，只含固定站点名、时间、连续失败轮次和原因类别。`--dry-run` 不写入。Actions 用独立缓存跨轮恢复，缓存丢失时重新探测。此文件不进入公开快照或 `data` 分支。
- 插件数据目录的 `source_health.json` 单独保存检查时间、最近 20 次结果、连续失败次数、上次选用的镜像序号和补查时间。数据源配置按摘要隔离，不写入 URL、凭据、响应、码值或会话标识。文件损坏时重新计数，写入失败不阻止数据同步。公开快照和 GitHub 数据分支不保存本机统计。
- `/radar doctor 来源` 只读本机统计。各镜像以通过校验为成功，并显示内容时间。游戏直采按兑换码和维护分开，部分成功单列。缓存命中、未访问的候选和未触发的备源都不计数。
- `/radar doctor 来源 星铁` 等单游戏查询还显示清单明细。范围为 Gachage、Prydwen、Pocket Tactics、NTEBuild、Nikke.gg 和 Hayasa。仅使用适配器明确核实的清单范围或该清单的失败标记。同站同轮只记一次。单独核对冲突、读取新闻和展示来源链接均不算成功读取清单。

### 明日方舟国际服公告撤回

- 按国际服原帖链接和维护窗口核对明确取消。仅标注日期时按该服 UTC-7 的自然日核对。缺失、请求失败、假设语气和无法区分的多个窗口均不作撤回。以转载清单的生成时间比较新旧。本地倒计时和状态重算不会产生新公告证据。
- 命令行在完整快照同目录用 `.<完整快照文件名>.maintenance.json` 保存最近 30 天的原帖核对时间和已撤回记录。插件使用数据目录中的 `cache_meta.json`。直采确认撤回时，已启用的国际服短维护补查也会核对这条记录，保留后续真实修订。
- 更新工作流用 Actions 缓存传递这份记录，在成功处理数据且缓存内容改变后保存。仍只向 `data` 提交两份快照和看板。`--dry-run` 不写入缓存。缓存损坏时命令行保留原件，按已有快照核对。缓存丢失时，公开快照无法单独还原已删除公告的撤回时间。

### 看板和镜像复核

- 看板由完整快照生成。用 `is_valid_active_code()` 计算分服可见码数，同时比对维护起止和延期状态。被标记为往期的记录可能继续保存在 JSON 中。
- 将两份文件按 `filter_legacy_compatible_data()` 的规则对照。仅完整版的中文码变化时，兼容文件可能保留上次时间，按各自的内容与对应提交核对。
- GitHub Raw 和 jsDelivr 的每个文件都可能单独缓存。应核对插件实际使用的地址、时间和内容，HTTP 200 也可能返回上一版快照。发布验收遇到镜像滞后时，可对受影响的公开路径使用 [jsDelivr 缓存刷新工具](https://www.jsdelivr.com/tools/purge)，再用原地址复查。避免反复刷新或给 URL 加临时参数来代替验证。

## 12. 人工证据和冲突复核

[人工文件](../data/manual_override.json)中的精确截止时间随条目保留来源链接。国际服证据包括妮姬[四周年](https://game.naver.com/lounge/nikke/board/detail/8360948)和[后续活动](https://game.naver.com/lounge/nikke/board/detail/8474710)、蔚蓝档案[三月活动](https://forum.nexon.com/bluearchive-en/board_view?board=3218&thread=3394597)和[四月活动](https://forum.nexon.com/bluearchive-en/board_view?board=3218&thread=3403459)。国服原神以[官方前瞻](https://ys.mihoyo.com/main/news/detail/167657)为准，鸣潮按[官号内容转载](https://www.taptap.cn/moment/880884482826046911)和当期卡片核对午夜。异环按国服、国际服分别保留各自期限。

以下是 2026-12-20 的交叉检查。表中部分页面只作人工证据，未接入自动抓取。清理规则前应重新检查同服的新公告。

| 游戏 | 处理依据 |
| --- | --- |
| 战双 | [旧页](https://www.pockettactics.com/punishing-gray-raven/codes)明示 `AITECTEB` 和 `GR777` 限台服，仅屏蔽这两个国际服键。另 5 条参照 [Pocket Gamer](https://www.pocketgamer.com/punishing-gray-raven/codes/) 和 [Dexerto](https://www.dexerto.com/gaming/punishing-gray-raven-codes-2097266/) 暂缓。 |
| 战双国际服 | 12 月 20 日 [GachaFeed](https://gachafeed.moe/pgr/codes/) 标为活跃的 `KAICHOSAIKO` 有[日服官号转载](https://www.sotwe.com/punigray_staff)。当次 20 条国际服官号转载未提供对应证据，未推送。 |
| 妮姬 | 4 条参考 [GameKee 分服表](https://v3.gamekee.com/nikke/tools/welfare)及[活动归档](https://gamewith.jp/nikke/article/show/371014)暂缓。来源之间的实际截止时间可能不同。 |
| 妮姬国际服 | [社区帖子](https://www.gamekee.com/nikke/170958.html)与[官方公告](https://m.game.naver.com/lounge/nikke/board/detail/8397665)对 `NIKKE4THYONGSAN` 的期限不一致，采用官方 11 月 18 日 22:59。`4ANNIVVICTORY` 在汇总帖缺失区服及日期，不能靠相邻行补全。 |
| 蔚蓝档案 | `RUNEREADER`、`RABBITHOLE` 在 [Beebom 过期区](https://beebom.com/blue-archive-codes/)，尚无可核对的官方时刻。 |
| 米哈游三款 | 国际服主源与 Gachage 的[原神](https://gachage.win/zh/genshin/codes/)、[星铁](https://gachage.win/zh/hsr/codes/)、[绝区零](https://gachage.win/zh/zzz/codes/)过期分区冲突。另核对 [MMODude 原神](https://www.mmodude.com/codes/genshin-impact/)、[星铁](https://www.mmodude.com/codes/honkai-star-rail/)、[PocketTactics 星铁](https://www.pockettactics.com/honkai-star-rail/codes)与 [ZenlessCodes](https://zenlesscodes.com/)，分别暂缓 1、5、3 条。 |
| 异环 | [Prydwen](https://www.prydwen.gg/neverness-to-everness/codes) 与 [NTEBuild](https://www.ntebuild.com/codes) 对 `BLACKBIRDHERE` 和 `NTEGIFT` 的状态不一致。两者都列出 `COMEBACK`。另外两条缺少明确期限且被备源归档，暂缓展示。 |
| 终末地 | [GachaPocket](https://gachapocket.com/arknights-endfield-codes/) 和 [MMODude](https://www.mmodude.com/codes/arknights-endfield/) 标注 `ENDFIELD4PC` 限 PC。使用 `only_if_present` 补充渠道，来源删除后仍能正常下架。 |

争议清单 `hold_undated` 只对缺少截止时间的对应游戏、区服、码生效，未将争议改写成官方过期结论。接入新源时优先使用结构化证据。兜底记录不得遮蔽另一服的同名码。

战双国服 `HAPPY7BIRTHDAY` 和 `GRAYRAVEN1205` 已在[社区直播整理](https://www.taptap.cn/moment/879756148817792642)和[游戏阁](https://www.gamege.com/gonglue/202612/301920.html)交叉核对。人工记录的 12 月 16 日 23:59 来自游戏阁，仅作过期历史。未在[官方回顾](https://www.taptap.cn/moment/878386905316589698)正文找到两码，未将个人帖接为自动源。
