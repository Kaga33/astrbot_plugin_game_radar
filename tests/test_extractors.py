from __future__ import annotations

from datetime import datetime

from src.config import CN_TZ
from src.extractors import (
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
