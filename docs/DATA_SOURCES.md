# 公开数据源调研结论 (`DATA_SOURCES.md`)

以下接口均于 2026-11-28 在无登录态、无 Cookie、无绕过操作下实测通过（`HTTP 200` + 标准 JSON）。

---

## 1. 鸣潮 (`wuthering_waves`)

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 官网新闻 CDN 列表 | `GET https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/ArticleMenu.json` | ✅ `200 OK` | 返回全量文章列表（实测 199 篇）；注意接口并非按 `createTime` 严格倒序，适配器需自行排序。 |
| 官网新闻 CDN 详情 | `GET https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/article/{articleId}.json` | ✅ `200 OK` | 返回 `articleContent`（HTML），包含完整版本更新维护时间与补偿说明（如 3.8 版本维护预告）。 |
| 库街区官号公告列表（主源） | `POST https://api.kurobbs.com/forum/companyEvent/findEventList`（`gameId=3`，`type=1`） | ✅ `200 OK` | 免登录返回官方活动与公告列表；失败或为空时自动降级回旧版 `POST /forum/list`（`forumId=9/2` 并筛选官方 `userId`）。 |
| 库街区帖子详情 | `POST https://api.kurobbs.com/forum/getPostDetail`（`postId`、`isOnlyPublisher=0`、`showOrderType=2`） | ✅ `200 OK` | 正文在 `data.postDetail.postContent`（分段列表，`contentType == 1` 为文本）。 |
| 国际服官网 CDN（维护主源） | `GET https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/{zh-tw,en}/ArticleMenu.json` + `/article/{aid}.json` | ✅ `200 OK` | 已修正路径为 `G152`（原 `G153` 404）；优先解析繁体中文 `zh-tw` 维护公告（含 `UTC+8` 时间与星声补偿），失败回退英文 `en`。 |
| Prydwen 国际服兑换码（国际服主源） | `GET https://www.prydwen.gg/wuthering-waves/codes` | ✅ `200 OK` | 权威聚合主源（下架无过期时间码自动退役）；当国服官方与游侠网暂未产出近期前瞻码时，仅将明确标注 `前瞻直播` 的通用码同步至 `cn`（绝不盲目复制常驻外服码如 `WUTHERINGGIFT`）。 |
| 游侠网国服纯文本备源 | `GET https://so.ali213.net/s/c?keyword=鸣潮+兑换码` + `m.ali213.net` | ✅ `200 OK` | 与异环共用进程内全局限速锁（最小间隔 1.2s，429 自动冷却降级）与子句级分服隔离，仅在国服官方未产出有效码时启用（鸣潮不启用 VLM 长图识图；非前瞻普通攻略必须具备明确国服正证据，绝不误收无标记的 `WUTHERINGGIFT`）。 |
| B 站官号动态 | `api.bilibili.com/x/polymer/web-dynamic/v1/feed/space` | 默认关闭 | B 站存在风控与签名校验，仅保留 `ENABLE_BILIBILI` 配置开关，默认不请求。 |

> 说明：库街区 `user/role/minePost`、`forum/company/list` 等个人/内部接口实测返回 `code: 220`（访问令牌不能为空），本项目严禁硬编码私有凭证，因此未予使用。

---

## 2. 绝区零 (`zzz`)

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 游戏内公告内容（维护主力） | `GET https://announcement-api.mihoyo.com/common/nap_cn/announcement/api/getAnnContent?game=nap&game_biz=nap_cn&lang=zh-cn&bundle_id=nap_cn&platform=pc&region=prod_gf_cn&level=60&uid=100000000` | ✅ `200 OK` | 返回 `data.list`（含 HTML 格式的 `title` 与 `content`），包含版本更新时间、预计维护小时数与停服补偿。 |
| 米游社官方资讯列表 | `GET https://bbs-api.miyoushe.com/painter/wapi/getNewsList?gids=8&page_size=20&type=1\|2\|3`（需带 `Referer: https://www.miyoushe.com/`） | ✅ `200 OK` | 注意旧路径 `/post/wapi/getNewsList` 返回 404，正确路径为 `/painter/wapi/getNewsList`。 |
| 米游社官号帖子列表 | `GET https://bbs-api.miyoushe.com/post/wapi/userPost?uid=152039148&size=20` | ✅ `200 OK` | UID `152039148` 为国服官方号，包含前瞻特别节目预告、情报总览（含兑换码失效日期）等帖子。 |
| 米游社帖子详情 | `GET https://bbs-api.miyoushe.com/post/wapi/getPostFull?post_id={pid}` | ✅ `200 OK` | 必须携带 `Referer: https://www.miyoushe.com/`，否则返回 `403 Forbidden`。 |
| 米游社前瞻直播接口 | `GET https://api-takumi.mihoyo.com/event/miyolive/index` + `https://api-takumi-static.mihoyo.com/event/miyolive/refreshCode`（头带 `x-rpc-act_id`） | 待直播触发 | 当官方帖子中出现 `act_id=` 时自动联动请求，可获取结构化兑换码与奖励描述，并与米游社帖子做 4 层有效期合并。 |
| HoYoLAB 国际服资讯 | `GET https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList?gids=8&page_size=20&type=1\|2\|3` + `getPostFull` | ✅ `200 OK` | 需带 `x-rpc-language: zh-cn`；正文位于 `structured_content`（Quill Delta JSON 列表）。 |
| Prydwen 国际服兑换码（补充权威源） | `GET https://www.prydwen.gg/zenless/codes` | ✅ `200 OK` | 补充国际服日常/版本福利码与过期归档态（下架自动退役）；同码严格以 HoYoLAB 官方记录优先。 |

---

## 3. 原神 (`genshin`)

复用 `BaseHoyoverseAdapter`，以下接口均于 2026-12-01 实测公开免登录可用：

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 游戏内公告内容（维护主力） | `GET https://hk4e-ann-api.mihoyo.com/common/hk4e_cn/announcement/api/getAnnContent?game=hk4e&game_biz=hk4e_cn&lang=zh-cn&bundle_id=hk4e_cn&platform=pc&region=cn_gf01&level=60&uid=100000000` | ✅ `200 OK` | 返回 `data.list`，解析「版本更新说明」时间、时长与原石补偿。 |
| 米游社官方资讯列表 | `GET https://bbs-api.miyoushe.com/painter/wapi/getNewsList?gids=2&page_size=20&type=1\|2\|3` | ✅ `200 OK` | `type=1` 用于维护公告直链升级与前瞻兜底；`type=2,3` 补充活动/前瞻帖。 |
| 米游社官号帖子列表 | `GET https://bbs-api.miyoushe.com/post/wapi/userPost?uid=75276539&size=20` | ✅ `200 OK` | 原神官方账号动态。 |
| 米游社帖子详情 | `GET https://bbs-api.miyoushe.com/post/wapi/getPostFull?post_id={pid}` | ✅ `200 OK` | 需携带常规浏览器 `User-Agent`（缺省 UA 可能返回 `retcode=1034`）与 `Referer: https://www.miyoushe.com/`。 |
| 米游社前瞻直播接口 | `GET https://api-takumi.mihoyo.com/event/miyolive/index` + `refreshCode`（头带 `x-rpc-act_id`） | 待直播触发 | 自动提取结构化兑换码与奖励，结合同批米游社帖子补全有效期。 |
| HoYoLAB 国际服资讯 | `GET https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList?gids=2&page_size=20&type=1\|2\|3` + `getPostFull` | ✅ `200 OK` | Header 传 `x-rpc-language: zh-cn`；`miyolive` 同步支持中文前瞻兑换码（如 7.3 版本中文口令）。 |
| Prydwen 国际服兑换码（补充权威源） | `GET https://www.prydwen.gg/genshin-impact/codes` | ✅ `200 OK` | 补充国际服日常/版本福利码与过期归档态（下架自动退役）；同码严格以 HoYoLAB 官方记录优先。 |

---

## 4. 崩坏：星穹铁道 (`hsr`)

复用 `BaseHoyoverseAdapter`，以下接口均于 2026-12-01 实测公开免登录可用：

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 游戏内公告内容（维护主力） | `GET https://hkrpg-ann-api.mihoyo.com/common/hkrpg_cn/announcement/api/getAnnContent?game=hkrpg&game_biz=hkrpg_cn&lang=zh-cn&bundle_id=hkrpg_cn&platform=pc&region=prod_gf_cn&level=60&uid=100000000` | ✅ `200 OK` | 返回 `data.list`，解析「版本更新说明」时间、时长与星琼补偿。 |
| 米游社官方资讯列表 | `GET https://bbs-api.miyoushe.com/painter/wapi/getNewsList?gids=6&page_size=20&type=1\|2\|3` | ✅ `200 OK` | 自动过滤 `《云•星穹铁道》` 云端更新说明；提取维护直链与前瞻帖。 |
| 米游社官号帖子列表 | `GET https://bbs-api.miyoushe.com/post/wapi/userPost?uid=288909600&size=20` | ✅ `200 OK` | 帕姆官方账号动态（网页直链前缀 `https://www.miyoushe.com/sr/article/{pid}`）。 |
| 米游社帖子详情 / 前瞻接口 | 同原神（`gids=6`） | ✅ `200 OK` | — |
| HoYoLAB 国际服资讯 | `GET https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList?gids=6&page_size=20&type=1\|2\|3` + `getPostFull` | ✅ `200 OK` | Header 传 `x-rpc-language: zh-cn`；已支持 `2026年12月14日00:00:00（UTC+8）失效` 括号时区过期时间与跨帖过期日期防串扰。 |
| Prydwen 国际服兑换码（补充权威源） | `GET https://www.prydwen.gg/star-rail/codes` | ✅ `200 OK` | 补充国际服日常/版本福利码与过期归档态（下架自动退役）；同码严格以 HoYoLAB 官方记录优先。 |

---

## 5. 战双帕弥什 (`pgr`)

复用 `BaseKuroAdapter`，以下接口均于 2026-12-01 实测公开免登录可用：

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 官网新闻目录 CDN（主源） | `GET https://media-cdn-zspms.kurogame.com/pnswebsite/website2.0/json/G144/ArticleMenu.json` | ✅ `200 OK` | 注意路径无 `/zh/`；按 `startTime`/`createTime` 倒序；维护公告标题通常为 `《...》版本更新公告`。 |
| 官网新闻详情 CDN | `GET https://media-cdn-zspms.kurogame.com/pnswebsite/website2.0/json/G144/article/{aid}.json` | ✅ `200 OK` | 对应网页直链 `https://pns.kurogames.com/news/{aid}`。 |
| 库街区官号公告列表（主源） | `POST https://api.kurobbs.com/forum/companyEvent/findEventList`（`gameId=2`，`type=1`） | ✅ `200 OK` | 优先使用免登录 `findEventList` 发现周年/版本公告；失败或为空时回退 `POST /forum/list`（`forumId=3/2/9`，过滤官方 UID `10001001`）。 |
| 库街区帖子详情 | `POST https://api.kurobbs.com/forum/getPostDetail` | ✅ `200 OK` | 对应网页直链 `https://www.kurobbs.com/pns/post/{pid}`。 |
| PocketTactics 国际服兑换码（国际服权威源） | `GET https://www.pockettactics.com/punishing-gray-raven/codes` | ✅ `200 OK` | 补齐战双国际服活跃码（支持 `<p><strong>Active codes:</strong></p>` 及小写码），列表下架自动退役。 |

---

## 6. 胜利女神：妮姬 (`nikke`)

以下接口于 2026-12-15 实测公开免登录可用：

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| NIKKE CDK Tools 公开 JSON（主源，双服） | `GET https://nikke.hayasa.link/cdk-list.json`（网页：`https://nikke.hayasa.link/#/announcement`） | ✅ `200 OK` | 免登录结构化静态 JSON，同时覆盖国服（`servers: ["cn"]`，支持中文国服兑换码）与国际服（仅采信明确 `cn`/`global`，跳过独立 `tw` 或未知区服），含中文奖励、活动分组、`可用`/`已过期` 状态与创建日期（超 180 天自动标 `往期`）；按「来源 + 区服」记录成功范围，主源超时失败绝不误退役昨日国服码。 |
| NIKKE.gg 兑换码汇总（次级回退） | `GET https://nikke.gg/cd-keys-guide/` | ✅ `200 OK` | 仅当主源失败或无近期有效国际服码时启用；读取 Expired 列表作交叉剔除。 |
| PocketTactics 兑换码汇总（末级回退） | `GET https://www.pockettactics.com/nikke/codes` | ✅ `200 OK` | 仅在主源与 `nikke.gg` 均失败或无近期有效国际服码时回退启用，过滤过期区块与单账号限用码。 |
| NIKKE.gg 新闻与补丁公告 | `GET https://nikke.gg/news/` + 详情页 | ✅ `200 OK` | 补充最新公告码（剔除已知 Expired 码），以及 `Expected maintenance duration` 上下文中的 `UTC+9` 维护窗口并换算为 `+08:00`。 |

---

## 7. 蔚蓝档案 (`blue_archive`)

以下接口于 2026-12-01 实测公开免登录可用：

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 国服官网资讯 API | `GET https://bluearchive-cn.com/api/news/list?pageIndex=1&pageNum=15&type=` | ✅ `200 OK` | 返回内联 HTML 正文，覆盖国服停服维护与兑换码公告。 |
| 国际服 Nexon Forum 列表 | `GET https://forum.nexon.com/api/v1/board/{3217,3218,3219}/threads?alias=bluearchive-en` | ✅ `200 OK` | 需携带 `Referer: https://forum.nexon.com/bluearchive-en/main`；覆盖公告、活动与维护帖。 |
| 国际服 Nexon Forum 详情 | `GET https://forum.nexon.com/api/v1/thread/{threadId}?alias=bluearchive-en` | ✅ `200 OK` | 解析 UTC 维护时间段并自动换算为 `+08:00`。 |
| 日服官网公告索引与详情 | `GET https://prod-noticeindex.bluearchiveyostar.com/prod/index.json` + `prod-notice.bluearchiveyostar.com` | ✅ `200 OK` | JST（`+09:00`）换算为 `+08:00`；归入 `server="global"`，兑换码标注 `channel="日服"`、`tags=["日服"]`。 |
| PocketTactics 国际服兑换码（权威补充源） | `GET https://www.pockettactics.com/blue-archive/codes` | ✅ `200 OK` | 补齐蔚蓝档案国际服活跃码，下架自动退役；与官方公告同码以官方记录优先。 |

---

## 8. 明日方舟 (`arknights`)

以下接口于 2026-12-01 实测公开免登录可用：

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 国服官网新闻 API | `GET https://ak.hypergryph.com/api/news?category={ANNOUNCEMENT\|ACTIVITY\|NEWS}&page=1` | ✅ `200 OK` | 获取公告、活动与制作组通讯列表（含 `cid` 与标题）。 |
| 国服官网公告详情 | `GET https://ak.hypergryph.com/news/{cid}` | ✅ `200 OK` | 从 Next.js RSC `self.__next_f.push` 提取纯净正文 HTML，解析维护时间、补偿与偶发活动码。 |
| 国服游戏内公告备份 | `GET https://ak-conf.hypergryph.com/config/prod/announce_meta/Android/announcement.meta.json` + `ak.hycdn.cn` HTML | ✅ `200 OK` | 当官网列表不可用时作为独立备源。 |
| 国际服官网资讯 API | `GET https://www.arknights.global/api/resource/news/list?index=1&size=10` | ✅ `200 OK` | 内联 HTML 正文，UTC-7 维护时间段自动换算为 `+08:00`。 |

---

## 9. 明日方舟：终末地 (`endfield`)

以下接口于 2026-12-01 实测公开免登录可用：

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 国服官网新闻与详情 | `GET https://endfield.hypergryph.com/news` + `/news/{cid}` | ✅ `200 OK` | 从 Next.js RSC `self.__next_f.push` 提取 `bulletins` 列表与正文 HTML。 |
| 国际服官网新闻与详情 | `GET https://endfield.gryphline.com/en-us/news` + `/en-us/news/{cid}` | ✅ `200 OK` | 优先解析 `Asia Server`（UTC+8）维护时间段。 |
| Prydwen 国际服兑换码（主权威源） | `GET https://www.prydwen.gg/arknights-endfield/codes` | ✅ `200 OK` | 解析 `<article class="code-card">` 有效码与归档过期表，列表下架无过期时间码合并时自动退役。 |
| PocketTactics 国际服兑换码（故障备源） | `GET https://www.pockettactics.com/arknights-endfield/codes` | ✅ `200 OK` | 仅当 Prydwen 失败或无有效码时回退启用，自动跳过已过期与单账号限用码。 |

---

## 10. 异环 (`nte`)

以下接口于 2026-12-07 / 2026-12-15 实测公开免登录可用：

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 国服官网资讯索引（主源） | `GET https://yh.wanmei.com/include/newsData20260112.js` | ✅ `200 OK` | 静态 JS 索引（需剔除 `var newsdataObj =` 前缀），包含 `pc.{news,gamebroad,gamenews,gameevent}`；HTML 列表页 `/news/{gamebroad,gamenews}/index.html` 作为索引失败时的自动回退，并过滤根路径与 `index.html` 等非详情页链接。 |
| 国服官网公告详情 | `GET https://yh.wanmei.com/news/{category}/{date}/{id}.html` | ✅ `200 OK` | 提取 `<div class="articleContent">` 正文，自动跳过「不停服更新公告」仅保留停服维护与兑换码公告；当近期（30 天内）前瞻/情报回顾帖仅以长图发布兑换码且显式配置 `LLM_VISION_MODEL` 时，本地拉取倒数 2–3 张正文长图调用视觉模型抽取国服码与单码中文奖励。 |
| 游侠网国服纯文本攻略（国服备源） | `GET https://so.ali213.net/s/c?keyword=异环+兑换码` + `https://m.ali213.net/news/gl*/*.html` | ✅ `200 OK` | 仅在官方国服渠道未产出近期码（如未配置 `LLM_VISION_MODEL` 或长图解析无结果）时启用；检索近 45 天内攻略详情页并执行严格「国服分段隔离」（绝不将国际服/外服分段专属码误标为 `cn`）；同码可参考复用海外聚合源精细奖励，官方一手数据优先级高于游侠网。 |
| 国际服官网资讯索引（主源） | `GET https://nte.perfectworld.com/include/newsData20260112.js` | ✅ `200 OK` | 静态 JS 索引（含尾随逗号需清理后解析），读取 `cn`（简体中文官方通告）分支并与 `cn/article/news/{gamebroad,gamenews}/index.html` 列表页形成回退；按标题去重以合并 `gamebroad` 与 `gamenews` 重复条目。 |
| 国际服官网公告详情 | `GET https://nte.perfectworld.com/cn/article/news/{category}/{date}/{id}.html` | ✅ `200 OK` | 含明确 `(UTC+8)` 维护时间与 `环石*300` 补偿说明，统一解析为 `+08:00`。 |
| Prydwen 国际服兑换码（主源） | `GET https://www.prydwen.gg/neverness-to-everness/codes` | ✅ `200 OK` | 解析 `<article class="code-card">` 有效码与结构化奖励/过期时间，并读取 `data-archive-code` 归档表作交叉剔除；作为权威聚合主源，下架的无过期时间码会在合并时自动退役（严格仅产出 `server="global"`）。 |
| NTEBuild 兑换码汇总（备源） | `GET https://www.ntebuild.com/codes` | ✅ `200 OK` | 当 Prydwen 失败（或 HTTP 403 短路）及无有效码时作为回退，解析表格并过滤 `live-code-dead` 已过期码（严格仅产出 `server="global"`）。 |
| PocketTactics 兑换码汇总（末级备源） | `GET https://www.pockettactics.com/neverness-to-everness/codes` | ✅ `200 OK` | 仅在前两级聚合源均失败或无有效码时回退启用，自动过滤过期区块与单账号限用码（严格仅产出 `server="global"`）。 |

---

## 11. 双文件快照发布契约（`data` 分支）

为在支持原神 / NIKKE 等**中文兑换码**的同时确保旧版 AstrBot 插件及第三方下游 100% 零破坏兼容，数据分支同步发布两份同结构（`schema_version: 1`、`ServerRegion = "cn" | "global"`、`extra="forbid"`）快照：

- **`latest.json`（旧版兼容快照）**：经 `filter_legacy_compatible_data()` 过滤，仅包含满足旧版严格 ASCII 规则（`^[A-Z0-9]{4,32}$`）的兑换码，其余字段与维护记录完全一致，确保未升级的旧版插件零校验报错。
- **`latest_v2.json`（完整快照）**：包含全部合法兑换码（含纯中文及中英数混合码）。新版 `RadarService` 在配置的 `data_url` 以 `/latest.json` 结尾时，会自动优先尝试同目录的 `/latest_v2.json`（跨镜像），遇到 404/不可用时无缝静默回退至 `/latest.json`。
