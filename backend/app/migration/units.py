"""有机质含量文本解析与单位换算（纯函数，无 IO，便于审计与测试）。

业务约定（来自迁移场景规约）：

* 旧库中有机质含量以文本保存，单位可能是 ``%``（质量分数）或 ``g/kg`` 等。
* 只有**原文中明确写出**（或旧库结构化单位列明确给出）的单位才允许换算；
  裸数字、单位缺失、区间/口径不清的文本一律进入复核，**绝不默认成某个单位**。
* 换算到标准单位 ``g/kg``：``1% = 10 g/kg``（1.6% -> 16 g/kg）。
* 已经是 ``g/kg`` 的值（例如迁移产出的 16 g/kg）必须原样识别，
  恢复迁移时不得把它再当成百分比（否则会错误放大成 160 g/kg）。
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

# 归一化后的标准单位代码 -> 换算到 g/kg 的系数
UNIT_FACTOR_TO_GKG: dict[str, float] = {
    "%": 10.0,          # 质量分数 1% = 1 g/100g = 10 g/kg
    "g/kg": 1.0,
    "mg/kg": 0.001,     # 1 g/kg = 1000 mg/kg
    "g/100g": 10.0,     # 1 g/100g 与 1% 等价
}

# 文本中可能出现的单位写法（匹配前先做归一化），键为标准单位代码。
_UNIT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("mg/kg", re.compile(r"mg\s*/\s*kg|毫克\s*/\s*千克|毫克每千克", re.I)),
    ("g/kg", re.compile(r"g\s*/\s*kg|g·kg[⁻\-]1|克\s*/\s*千克|克每千克|克\s*/\s*公斤|克每公斤", re.I)),
    ("g/100g", re.compile(r"g\s*/\s*100\s*g|克\s*/\s*100\s*克|克每百克|克\s*每\s*百克", re.I)),
    ("%", re.compile(r"[%％]|百分比|percent|pct", re.I)),
]

_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_RANGE_SEP_RE = re.compile(r"\s*(?:-|–|—|~|～|至|到)\s*")
# 原文自带“口径/单位说不清”的标记：即使表面带单位，也必须交复核，不能自动换算入账。
_CALIBER_UNCLEAR_RE = re.compile(
    r"口径\s*(?:不清|不明|不一致|不符|待核|待确认|未定|存疑)"
    r"|基别\s*(?:不明|不清)"
    r"|单位\s*(?:不明|不清|存疑|待核|待确认)"
)

# 全角数字/小数点/百分号 -> 半角
_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９．％　", "0123456789.% ")


@dataclass(frozen=True)
class ParsedMeasurement:
    """一条文本有机质值的解析结果。"""

    raw: str
    status: str                # "converted" | "review"
    value: float | None        # 按原单位解析出的数值（复核时也尽量保留裸数字）
    unit: str | None           # 标准单位代码；无法确定时为 None
    canonical_gkg: float | None  # 换算到 g/kg 的标准值；无法确定单位时为 None
    reason: str | None = None  # 进入复核的原因代码
    unit_source: str | None = None  # "raw_text" | "unit_hint"

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw": self.raw,
            "status": self.status,
            "value": self.value,
            "unit": self.unit,
            "canonical_gkg": self.canonical_gkg,
            "reason": self.reason,
            "unit_source": self.unit_source,
        }


def normalize_text(text: str) -> str:
    """归一化旧文本：全角转半角、统一空白。"""
    if text is None:
        return ""
    out = str(text).translate(_FULLWIDTH_DIGITS)
    out = re.sub(r"\s+", " ", out).strip()
    return out


def normalize_unit_hint(hint: str | None) -> str | None:
    """把旧库单位列里的写法归一化为标准单位代码；无法识别返回 None。"""
    if not hint:
        return None
    norm = normalize_text(hint).lower().replace(" ", "")
    mapping = {
        "%": "%", "percent": "%", "pct": "%", "百分比": "%",
        "g/kg": "g/kg", "g每kg": "g/kg", "克/千克": "g/kg", "克每千克": "g/kg",
        "克/公斤": "g/kg", "克每公斤": "g/kg",
        "mg/kg": "mg/kg", "毫克/千克": "mg/kg", "毫克每千克": "mg/kg",
        "g/100g": "g/100g", "克/100克": "g/100g", "克每百克": "g/100g",
    }
    return mapping.get(norm)


def convert_to_gkg(value: float, unit: str) -> float:
    """把确定单位的数值换算为 g/kg；未知单位抛 KeyError（调用方应先判定）。"""
    factor = UNIT_FACTOR_TO_GKG[unit]
    return round(float(value) * factor, 6)


def parse_organic_text(raw: str, unit_hint: str | None = None) -> ParsedMeasurement:
    """解析一条有机质含量原文。

    判定顺序刻意保守：

    1. 归一化；
    2. 多个数字且带区间连接符 -> ``review/range_or_caliber_unclear``；
    3. 原文中匹配到明确单位 -> 换算（单位以原文为准）；
    4. 原文无单位但旧库单位列给出**可识别**单位 -> 采用单位列并标注来源；
    5. 有数字但无任何单位 -> ``review/missing_unit``（保留裸数值，不默认 %）；
    6. 没有数字 -> ``review/unparseable_text``（保留原文）。
    """
    original = "" if raw is None else str(raw)
    text = normalize_text(original)

    if not text:
        return ParsedMeasurement(
            raw=original, status="review", value=None, unit=None,
            canonical_gkg=None, reason="empty_text",
        )

    numbers = _NUMBER_RE.findall(text)

    # 区间/多值口径不清：例如 "1.0-1.4%"、"1.2~1.8"。单位即使明确，
    # 单一数值也无法确定，交复核而不是取均值或取第一个。
    if len(numbers) >= 2 and _RANGE_SEP_RE.search(text):
        first = float(numbers[0])
        return ParsedMeasurement(
            raw=original, status="review", value=first, unit=None,
            canonical_gkg=None, reason="range_or_caliber_unclear",
        )

    # 口径/单位自述不清（如“湿基，口径不一致”）：单位与口径的组合不可信，
    # 保留原文交复核，不做自动换算。
    if _CALIBER_UNCLEAR_RE.search(text):
        return ParsedMeasurement(
            raw=original, status="review",
            value=float(numbers[0]) if numbers else None, unit=None,
            canonical_gkg=None, reason="caliber_unclear",
        )

    unit_code: str | None = None
    unit_source: str | None = None
    for code, pattern in _UNIT_PATTERNS:
        if pattern.search(text):
            unit_code = code
            unit_source = "raw_text"
            break

    if unit_code is None:
        hinted = normalize_unit_hint(unit_hint)
        if hinted is not None:
            unit_code = hinted
            unit_source = "unit_hint"

    if numbers:
        value = float(numbers[0])
        if unit_code is not None:
            return ParsedMeasurement(
                raw=original, status="converted", value=value, unit=unit_code,
                canonical_gkg=convert_to_gkg(value, unit_code),
                unit_source=unit_source,
            )
        return ParsedMeasurement(
            raw=original, status="review", value=value, unit=None,
            canonical_gkg=None, reason="missing_unit",
        )

    # 有单位字样但没有数字（例如 "约百分之二" 这类中文数词暂不解析）
    if unit_code is not None:
        return ParsedMeasurement(
            raw=original, status="review", value=None, unit=unit_code,
            canonical_gkg=None, reason="numeric_value_missing",
            unit_source=unit_source,
        )

    return ParsedMeasurement(
        raw=original, status="review", value=None, unit=None,
        canonical_gkg=None, reason="unparseable_text",
    )


def format_conversion_brief(parsed: ParsedMeasurement) -> str:
    """生成人可读的换算说明，写入单位核对回执。"""
    if parsed.status != "converted" or parsed.unit is None or parsed.canonical_gkg is None:
        return "单位或口径不明确，未换算，已转复核"
    if parsed.unit == "g/kg":
        return f"{parsed.value:g} g/kg（新版单位，无需换算）"
    factor = UNIT_FACTOR_TO_GKG[parsed.unit]
    return (
        f"{parsed.value:g} {parsed.unit} × {factor:g} = "
        f"{parsed.canonical_gkg:g} g/kg（{parsed.unit} 与 g/kg 换算）"
    )
