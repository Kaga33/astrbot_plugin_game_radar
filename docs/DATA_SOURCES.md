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
