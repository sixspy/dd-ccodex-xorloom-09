"""齿号资格闸 — 齿号词典面 / 解析放行面 / 册内齿行面共享的唯一边界来源。

班次 LOOM-OOB-9（编号 xorloom-09）主链路为甲路径「齿号越界禁解析」：
越界齿号连解析资格都没有，解析在该齿处停住，越界齿不进入解析结果、
不进入切削迹预览，也不可能被晋升入正式切削册。

三面必须同源一致：
  * 词典面 ``tooth_dictionary.TOOTH_LABELS`` 的键域 == 本闸区间；
  * 解析放行面 ``comb.parser`` 在接纳每条 TOTH 记录前调用本闸；
  * 册内齿行面 ``spindle.formal_book`` 晋升前用同一谓词复核迹摘要。
"""

from __future__ import annotations

from xorloom.comb.constants import MAX_TOOTH_INDEX

#: 合法齿号下界（词典从 1 建档；0 不是齿位）。
TOOTH_NUMBER_MIN: int = 1
#: 合法齿号上界，直接取自帧常量 MAX_TOOTH_INDEX（词典最后一个键 512）。
TOOTH_NUMBER_MAX: int = int(MAX_TOOTH_INDEX)

TOOTH_OOB_REASON = "tooth_oob"


class ToothOutOfRangeError(ValueError):
    """齿号落在词典区间 [TOOTH_NUMBER_MIN, TOOTH_NUMBER_MAX] 之外。"""

    def __init__(self, tooth_no: object) -> None:
        self.tooth_no = tooth_no
        self.lower = TOOTH_NUMBER_MIN
        self.upper = TOOTH_NUMBER_MAX
        super().__init__(
            f"齿号 {tooth_no!r} 越出词典上界区间 [{self.lower}, {self.upper}]，"
            "越界齿号禁止解析"
        )


def tooth_number_range() -> tuple[int, int]:
    """返回同源齿号区间 ``(下界, 上界)``。"""
    return TOOTH_NUMBER_MIN, TOOTH_NUMBER_MAX


def is_registered_tooth_no(tooth_no: object) -> bool:
    """齿号是否为词典在册齿（严格 int，排除 bool 与非整数）。"""
    return (
        isinstance(tooth_no, int)
        and not isinstance(tooth_no, bool)
        and TOOTH_NUMBER_MIN <= tooth_no <= TOOTH_NUMBER_MAX
    )


def tooth_oob_kind(tooth_no: object) -> str | None:
    """合法返回 ``None``；越界返回稳定的原因子类码。

    子类码仍以 ``tooth_oob`` 为对外主原因（进 scrap_reasons / 废块匣 / 原因目录），
    细分 ``tooth_oob_above_upper`` / ``tooth_oob_below_lower`` /
    ``tooth_oob_invalid_type`` 仅用于结构化拒绝记录与排障。
    """
    if is_registered_tooth_no(tooth_no):
        return None
    if not isinstance(tooth_no, int) or isinstance(tooth_no, bool):
        return "tooth_oob_invalid_type"
    if tooth_no < TOOTH_NUMBER_MIN:
        return "tooth_oob_below_lower"
    return "tooth_oob_above_upper"


def require_registered_tooth_no(tooth_no: object) -> None:
    """断言齿号在册；越界即抛 :class:`ToothOutOfRangeError`。"""
    if tooth_oob_kind(tooth_no) is not None:
        raise ToothOutOfRangeError(tooth_no)
