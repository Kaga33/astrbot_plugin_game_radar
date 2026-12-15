from __future__ import annotations

from datetime import datetime

from src.config import CN_TZ
from src.extractors import (
    extract_code_expire_at,
    extract_codes,
    extract_compensation,
    extract_duration_hours,
    extract_expire_at,
    extract_time_range,
    extract_version,
    html_to_text,
    is_maintenance_title,
    parse_cn_datetime,
)


def test_html_to_text_normalizes_whitespace_and_fullwidth() -> None:
    raw = (
        "<div><p>亲爱的绳匠：</p>"
        "<p>【更新开始时间】<br/>２０２６／１０／２１　０６：００</p></div>"
    )
    txt = html_to_text(raw)
    assert "亲爱的绳匠:" in txt
    assert "2026/10/21 06:00" in txt


def test_parse_cn_datetime_variants() -> None:
    ref = datetime(2026, 11, 28, 12, 0, tzinfo=CN_TZ)

    dt1 = parse_cn_datetime("2026年12月4日（周五）06:00", ref)
    assert dt1 == datetime(2026, 12, 4, 6, 0, tzinfo=CN_TZ)

    dt2 = parse_cn_datetime("2026/10/21 06:00", ref)
    assert dt2 == datetime(2026, 10, 21, 6, 0, tzinfo=CN_TZ)

    dt3 = parse_cn_datetime("12月1日 下午7:30", ref)
    assert dt3 == datetime(2026, 12, 1, 19, 30, tzinfo=CN_TZ)


def test_parse_cn_datetime_year_rollover() -> None:
    ref = datetime(2026, 12, 30, 18, 0, tzinfo=CN_TZ)
    dt = parse_cn_datetime("1月2日 06:00", ref)
    assert dt == datetime(2027, 1, 2, 6, 0, tzinfo=CN_TZ)


def test_extract_time_range_same_day_and_overnight() -> None:
    ref = datetime(2026, 11, 28, 10, 0, tzinfo=CN_TZ)

    s1, e1 = extract_time_range("维护时间：2026年12月4日 06:00 ~ 11:00", ref)
    assert s1 == datetime(2026, 12, 4, 6, 0, tzinfo=CN_TZ)
    assert e1 == datetime(2026, 12, 4, 11, 0, tzinfo=CN_TZ)

    s2, e2 = extract_time_range("停服时间：12月5日 23:00 - 03:00", ref)
    assert s2 == datetime(2026, 12, 5, 23, 0, tzinfo=CN_TZ)
    assert e2 == datetime(2026, 12, 6, 3, 0, tzinfo=CN_TZ)

    s3, e3 = extract_time_range("【更新开始时间】2026/10/21 06:00（UTC+8）\n预计5个小时完成。", ref)
    assert s3 == datetime(2026, 10, 21, 6, 0, tzinfo=CN_TZ)
    assert e3 is None
    assert extract_duration_hours("预计5个小时完成。") == 5.0


def test_extract_version_and_compensation() -> None:
    text = "《鸣潮》3.4版本更新维护预告\n维护补偿：星声×300、结晶溶剂×2\n【说明】请合理安排时间。"
    assert extract_version(text) == "3.4"
    comp = extract_compensation(text)
    assert "星声×300" in comp
    assert is_maintenance_title("《鸣潮》3.4版本更新维护预告")


def test_extract_codes_filtering_and_dedup() -> None:
    text = """
    本次前瞻特别节目兑换码如下：
    ZZZ34LIVE：菲林×300
    MINGCHAO666 - 星声×100
    ZZZ34LIVE：重复出现应去重
    官网地址 HTTPS://EXAMPLE.COM/20260101 忽略
    纯数字 12345678 与 UID 和 VERSION 忽略
    小写代码 lowercasecode 不应识别
    """
    codes = extract_codes(text)
    assert codes == [
        ("ZZZ34LIVE", "菲林×300"),
        ("MINGCHAO666", "星声×100"),
    ]


def test_extract_expire_at_patterns_and_none() -> None:
    ref = datetime(2026, 11, 28, 20, 0, tzinfo=CN_TZ)

    e1 = extract_expire_at("兑换码有效期至2026年12月5日 23:59", ref)
    assert e1 == datetime(2026, 12, 5, 23, 59, tzinfo=CN_TZ)

    e2 = extract_expire_at("请在12月2日23:59前兑换，逾期将失效。", ref)
    assert e2 == datetime(2026, 12, 2, 23, 59, tzinfo=CN_TZ)

    e3 = extract_expire_at("截止日期：2026-12-03", ref)
    assert e3 == datetime(2026, 12, 3, 23, 59, 59, tzinfo=CN_TZ)

    e4 = extract_expire_at("本直播福利码仅限前瞻期间领取。", ref)
    assert e4 is None


def test_parse_24_hour_datetime_and_range() -> None:
    ref = datetime(2026, 11, 28, 12, 0, tzinfo=CN_TZ)
    dt = parse_cn_datetime("2026年12月5日 24:00", ref)
    assert dt == datetime(2026, 12, 6, 0, 0, tzinfo=CN_TZ)

    s, e = extract_time_range("维护时间：12月5日 20:00 - 24:00", ref)
    assert s == datetime(2026, 12, 5, 20, 0, tzinfo=CN_TZ)
    assert e == datetime(2026, 12, 6, 0, 0, tzinfo=CN_TZ)


def test_extract_compensation_truncates_noise() -> None:
    text = (
        "【补偿说明】\n"
        "补偿内容：菲林*300\n"
        "补偿对象：2026/10/21 06:00前绳网等级≥4级的绳匠。\n"
        "※领取时间截至3.3版本结束前，请绳匠注意。"
    )
    assert extract_compensation(text) == "菲林*300"


def test_extract_codes_avoids_false_positives_and_keeps_alpha_codes() -> None:
    text = """
    活动兑换方式说明：前往 WEGAME 或 TAPTAP 以及 PLAYSTATION 端查看。
    QR code: SCANMEPLS
    本次礼包码如下：
    WUTHERINGGIFT：星声×100
    ZENLESSGIFT：菲林×60

    【其他活动】
    YOUTUBE 和 DISCORD 社区转发活动开启。
    """
    assert extract_codes(text) == [
        ("WUTHERINGGIFT", "星声×100"),
        ("ZENLESSGIFT", "菲林×60"),
    ]


def test_extract_code_expire_at_per_code_and_context_filter() -> None:
    ref = datetime(2026, 11, 20, 20, 0, tzinfo=CN_TZ)
    multi_batch = (
        "第一批兑换码：\n"
        "BATCH1CODE：星声×100\n"
        "有效期至11月22日 23:59\n"
        "【第二批活动】\n"
        "第二批兑换码：\n"
        "BATCH2CODE：星声×200\n"
        "有效期至12月5日 23:59\n"
    )
    assert extract_code_expire_at(multi_batch, ref, code="BATCH1CODE") == datetime(
        2026, 11, 22, 23, 59, tzinfo=CN_TZ
    )
    assert extract_code_expire_at(multi_batch, ref, code="BATCH2CODE") == datetime(
        2026, 12, 5, 23, 59, tzinfo=CN_TZ
    )

    unrelated_post = "二创征集活动开启，投稿报名截止时间：12月15日 23:59。"
    assert (
        extract_code_expire_at(
            unrelated_post, ref, code=None, require_code_context=True
        )
        is None
    )


def test_extract_codes_mixed_case_with_strong_anchors() -> None:
    text = """
    一、兑换码
    1、兑换码1：CRAZYPUKALAND
    2、兑换码2：RVRomance（环石×100、甲硬币×6000）
    3、兑换码3：FINALE1217
    礼包码4: lNVALlDNUMBER
    CDK1: NteGift2026 - 环石×50
    口令码1：MyCode99
    Code 2: AbCdEf12
    兑换码：CRAZYPUKALAND、RVRomance、FINALE1217
    """
    codes = extract_codes(text)
    assert codes == [
        ("CRAZYPUKALAND", None),
        ("RVROMANCE", "环石×100、甲硬币×6000"),
        ("FINALE1217", None),
        ("LNVALLDNUMBER", None),
        ("NTEGIFT2026", "环石×50"),
        ("MYCODE99", None),
        ("ABCDEF12", None),
    ]


def test_extract_codes_mixed_case_strict_negative_guards() -> None:
    text = """
    本次前瞻直播活动说明：
    RVRomance 没有强锚点时不应匹配混合大小写
    HelloWorld 普通混合大小写干扰词不应匹配
    Please visit GameCenter or AppStore for the official livestream.
    QR code: SCANMEPLS
    Error code: TimeoutError
    Status code: BadGateway
    兑换码：Welcome to Neverness to Everness!
    兑换码：available soon
    兑换码：12345678
    Code: Please check GitHub and JavaScript docs.
    兑换码：https://yh.wanmei.com/RVRomance/index.html
    兑换码：<div class="PromoBanner" data-code="AbCdEf12">暂未公布</div>
    兑换码：dataCode="AbCdEf12"
    """
    assert extract_codes(text) == []


def test_extract_codes_slash_delimited_list_vs_real_urls() -> None:
    slash_list = "兑换码：CRAZYPUKALAND/RVRomance/FINALE1217"
    assert extract_codes(slash_list) == [
        ("CRAZYPUKALAND", None),
        ("RVROMANCE", None),
        ("FINALE1217", None),
    ]

    slash_list_with_reward = "兑换码：CRAZYPUKALAND/RVRomance/FINALE1217（环石×300）"
    assert extract_codes(slash_list_with_reward) == [
        ("CRAZYPUKALAND", None),
        ("RVROMANCE", None),
        ("FINALE1217", "环石×300"),
    ]

    real_urls = """
    兑换码：https://yh.wanmei.com/CRAZYPUKALAND/RVRomance/FINALE1217
    兑换码：http://example.com/CRAZYPUKALAND/RVRomance
    兑换码：www.example.com/CRAZYPUKALAND/RVRomance
    兑换码：yh.wanmei.com/CRAZYPUKALAND/FINALE1217
    兑换码：/news/CRAZYPUKALAND/RVRomance
    兑换码：CRAZYPUKALAND/index.html
    """
    assert extract_codes(real_urls) == []


def test_extract_codes_bare_code_anchor_rejects_pascalcase_errors_keeps_rvromance() -> None:
    assert extract_codes("兑换码：RVRomance") == [("RVROMANCE", None)]
    assert extract_codes("Code: RVRomance") == [("RVROMANCE", None)]
    assert extract_codes("Code: AbCdEf12") == [("ABCDEF12", None)]
    assert extract_codes("Code: BadGateway") == []
    assert extract_codes("Code: NotFound") == []
    assert extract_codes("Code: Forbidden") == []
    assert extract_codes("Code: CustomError") == []
    assert extract_codes("Error Code: BadGateway") == []
    assert extract_codes("Status Code: NotFound") == []


def test_extract_expire_at_with_parenthetical_timezone_and_trad_maint() -> None:
    ref = datetime(2026, 12, 12, 20, 0, tzinfo=CN_TZ)
    hsr_text = "本次前瞻兑换码将于2026年12月14日00:00:00（UTC+8）失效，请开拓者及时兑换。"
    assert extract_expire_at(hsr_text, ref) == datetime(2026, 12, 14, 0, 0, 0, tzinfo=CN_TZ)

    jst_text = "有效期至2026年12月14日 00:00 (UTC+9)"
    assert extract_expire_at(jst_text, ref) == datetime(2026, 12, 13, 23, 0, 0, tzinfo=CN_TZ)

    trad_title = "《鳴潮》3.8版本更新維護預告"
    trad_body = (
        "【維護時間&補償說明】\n"
        "✦更新維護時間:2026年11月12日04:00 ~ 2026年11月12日11:00(UTC+8)\n"
        "✦更新維護補償:星聲*300、結晶溶劑*2\n"
        "✦補償領取條件:2026年11月12日04:00(UTC+8)前創建角色\n"
    )
    assert is_maintenance_title(trad_title)
    s, e = extract_time_range(trad_body, datetime(2026, 11, 7, 16, 0, tzinfo=CN_TZ))
    assert s == datetime(2026, 11, 12, 4, 0, tzinfo=CN_TZ)
    assert e == datetime(2026, 11, 12, 11, 0, tzinfo=CN_TZ)
    assert extract_compensation(trad_body) == "星聲*300、結晶溶劑*2"
