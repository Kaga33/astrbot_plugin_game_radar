# 公开数据源调研结论 (`DATA_SOURCES.md`)

以下接口均于 2026-11-28 在无登录态、无 Cookie、无绕过操作下实测通过（`HTTP 200` + 标准 JSON）。

---

## 1. 鸣潮 (`wuthering_waves`)

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 官网新闻 CDN 列表 | `GET https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/ArticleMenu.json` | ✅ `200 OK` | 返回全量文章列表（实测 199 篇）；注意接口并非按 `createTime` 严格倒序，适配器需自行排序。 |
| 官网新闻 CDN 详情 | `GET https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/article/{articleId}.json` | ✅ `200 OK` | 返回 `articleContent`（HTML），包含完整版本更新维护时间与补偿说明（如 3.8 版本维护预告）。 |
| 库街区官方帖子列表 | `POST https://api.kurobbs.com/forum/list`（`gameId=3`，`forumId=9/2`，请求头需带 `source: h5`、`devCode`、`version`、`Referer`） | ✅ `200 OK` | 需筛选官方发帖人 `userId`（`10012001`、`10013002`、`10381395`、`10381279`）；不带 `devCode` 时接口返回 `code: 102`。 |
| 库街区帖子详情 | `POST https://api.kurobbs.com/forum/getPostDetail`（`postId`、`isOnlyPublisher=0`、`showOrderType=2`） | ✅ `200 OK` | 正文在 `data.postDetail.postContent`（分段列表，`contentType == 1` 为文本）。 |
| 国际服官网 CDN | `GET https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G153/en/ArticleMenu.json` | ❌ `404` | OSS 返回 `NoSuchKey`，因此鸣潮国际服当前主要依赖 `data/manual_override.json` 人工兜底。 |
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
| HoYoLAB 国际服资讯 | `GET https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList?gids=2&page_size=20&type=1\|2\|3` + `getPostFull` | ✅ `200 OK` | Header 传 `x-rpc-language: zh-cn`。 |

---

## 4. 崩坏：星穹铁道 (`hsr`)

复用 `BaseHoyoverseAdapter`，以下接口均于 2026-12-01 实测公开免登录可用：

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 游戏内公告内容（维护主力） | `GET https://hkrpg-ann-api.mihoyo.com/common/hkrpg_cn/announcement/api/getAnnContent?game=hkrpg&game_biz=hkrpg_cn&lang=zh-cn&bundle_id=hkrpg_cn&platform=pc&region=prod_gf_cn&level=60&uid=100000000` | ✅ `200 OK` | 返回 `data.list`，解析「版本更新说明」时间、时长与星琼补偿。 |
| 米游社官方资讯列表 | `GET https://bbs-api.miyoushe.com/painter/wapi/getNewsList?gids=6&page_size=20&type=1\|2\|3` | ✅ `200 OK` | 自动过滤 `《云•星穹铁道》` 云端更新说明；提取维护直链与前瞻帖。 |
| 米游社官号帖子列表 | `GET https://bbs-api.miyoushe.com/post/wapi/userPost?uid=288909600&size=20` | ✅ `200 OK` | 帕姆官方账号动态（网页直链前缀 `https://www.miyoushe.com/sr/article/{pid}`）。 |
| 米游社帖子详情 / 前瞻接口 | 同原神（`gids=6`） | ✅ `200 OK` | — |
| HoYoLAB 国际服资讯 | `GET https://bbs-api-os.hoyolab.com/community/post/wapi/getNewsList?gids=6&page_size=20&type=1\|2\|3` + `getPostFull` | ✅ `200 OK` | Header 传 `x-rpc-language: zh-cn`。 |

---

## 5. 战双帕弥什 (`pgr`)

复用 `BaseKuroAdapter`，以下接口均于 2026-12-01 实测公开免登录可用：

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 官网新闻目录 CDN（主源） | `GET https://media-cdn-zspms.kurogame.com/pnswebsite/website2.0/json/G144/ArticleMenu.json` | ✅ `200 OK` | 注意路径无 `/zh/`；按 `startTime`/`createTime` 倒序；维护公告标题通常为 `《...》版本更新公告`。 |
| 官网新闻详情 CDN | `GET https://media-cdn-zspms.kurogame.com/pnswebsite/website2.0/json/G144/article/{aid}.json` | ✅ `200 OK` | 对应网页直链 `https://pns.kurogames.com/news/{aid}`。 |
| 库街区官方帖子列表（备源） | `POST https://api.kurobbs.com/forum/list`（`gameId=2`，`forumId=3/2/9`） | ✅ `200 OK` | 过滤官方 UID `10001001`（`战双帕弥什`）。 |
| 库街区帖子详情 | `POST https://api.kurobbs.com/forum/getPostDetail` | ✅ `200 OK` | 对应网页直链 `https://www.kurobbs.com/pns/post/{pid}`。 |

---

## 6. 胜利女神：妮姬 (`nikke`)

以下接口于 2026-12-01 实测公开免登录可用：

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| NIKKE.gg 兑换码汇总（主源） | `GET https://nikke.gg/cd-keys-guide/` | ✅ `200 OK` | 解析 Active HTML 表格，过滤 Expired/Max usage/限单账号码并读取 Expired 列表做交叉剔除；标注 `channel` 与 `常驻`/`往期` 标签；作为权威聚合金源，列表下架的无过期时间码会在合并时自动退役。 |
| PocketTactics 兑换码汇总（备源） | `GET https://www.pockettactics.com/nikke/codes` | ✅ `200 OK` | 仅在 `nikke.gg` 失败或无有效码时作为故障回退，避免陈年聚合码混入，并过滤过期区块与已知失效码。 |
| NIKKE.gg 新闻与补丁公告 | `GET https://nikke.gg/news/` + 详情页 | ✅ `200 OK` | 提取含 CD-Key/Livestream 的公告码（剔除已知 Expired 码），以及 `Expected maintenance duration` 上下文中的 `UTC+9` 维护窗口并换算为 `+08:00`。 |

---

## 7. 蔚蓝档案 (`blue_archive`)

以下接口于 2026-12-01 实测公开免登录可用：

| 数据源 | 请求方式与 URL | 实测状态 | 说明 |
| --- | --- | --- | --- |
| 国服官网资讯 API | `GET https://bluearchive-cn.com/api/news/list?pageIndex=1&pageNum=15&type=` | ✅ `200 OK` | 返回内联 HTML 正文，覆盖国服停服维护与兑换码公告。 |
| 国际服 Nexon Forum 列表 | `GET https://forum.nexon.com/api/v1/board/{3217,3218,3219}/threads?alias=bluearchive-en` | ✅ `200 OK` | 需携带 `Referer: https://forum.nexon.com/bluearchive-en/main`；覆盖公告、活动与维护帖。 |
| 国际服 Nexon Forum 详情 | `GET https://forum.nexon.com/api/v1/thread/{threadId}?alias=bluearchive-en` | ✅ `200 OK` | 解析 UTC 维护时间段并自动换算为 `+08:00`。 |
| 日服官网公告索引与详情 | `GET https://prod-noticeindex.bluearchiveyostar.com/prod/index.json` + `prod-notice.bluearchiveyostar.com` | ✅ `200 OK` | JST（`+09:00`）换算为 `+08:00`；归入 `server="global"`，兑换码标注 `channel="日服"`、`tags=["日服"]`。 |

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
| 国际服兑换码社区聚合 | `GET https://www.pockettactics.com/arknights-endfield/codes` | ✅ `200 OK` | 仅提取有效兑换码，自动跳过已过期与单账号限用码。 |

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
