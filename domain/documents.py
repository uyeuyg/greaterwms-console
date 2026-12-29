"""单据状态与事件的定义（规格来源，唯一真相）。

约定：
- 状态既带业务键（"draft"），也带旧系统整数码（1）。整数码只用于对外兼容，
  领域内部只用枚举成员比较。
- 事件是业务语言（confirm / arrive / sort / putaway），不是 HTTP 动词。
- 迁移表是 (当前状态, 事件) -> 目标状态 的全集；表外组合一律非法。
"""

from enum import Enum
from types import MappingProxyType


class DocType(str, Enum):
    ASN = "asn"
    DN = "dn"


class _CodedState(Enum):
    """带旧系统整数码的状态基类。子类用 (key, legacy_code) 作为值。"""

    @property
    def key(self) -> str:
        return self.value[0]

    @property
    def legacy_code(self) -> int:
        return self.value[1]


class AsnState(_CodedState):
    DRAFT = ("draft", 1)          # 1 新建，明细待确认
    CONFIRMED = ("confirmed", 2)  # 2 已确认，待到货
    ARRIVED = ("arrived", 3)      # 3 已到货，待分拣
    SORTED = ("sorted", 4)        # 4 已分拣，待上架
    CLOSED = ("closed", 5)        # 5 入库完成
    CANCELLED = ("cancelled", 9)  # 9 已取消（新增，旧系统无此语义）


class DnState(_CodedState):
    PRE_ORDER = ("pre_order", 1)        # 1 预订单
    ALLOCATED = ("allocated", 2)        # 2 已下达/已分配
    PICKING = ("picking", 3)            # 3 拣货中
    PICKED = ("picked", 4)              # 4 已拣
    SHIPPED = ("shipped", 5)            # 5 已发运
    CLOSED = ("closed", 6)              # 6 关闭
    CANCELLED = ("cancelled", 9)        # 9 已取消


ASN_EVENTS = frozenset({"confirm", "arrive", "sort", "putaway", "cancel"})
DN_EVENTS = frozenset({"release", "start_pick", "confirm_pick", "ship", "close", "cancel"})

# 取消只允许发生在货物尚未实际移动之前：
# ASN 到货后（arrived/sorted）货物已在场，须走退货/差异流程，不允许"取消"抹掉事实。
# DN 拣货开始后（picking 及以后）已有库内移动，同理。
ASN_TRANSITIONS = MappingProxyType({
    (AsnState.DRAFT, "confirm"): AsnState.CONFIRMED,
    (AsnState.CONFIRMED, "arrive"): AsnState.ARRIVED,
    (AsnState.ARRIVED, "sort"): AsnState.SORTED,
    (AsnState.SORTED, "putaway"): AsnState.CLOSED,
    (AsnState.DRAFT, "cancel"): AsnState.CANCELLED,
    (AsnState.CONFIRMED, "cancel"): AsnState.CANCELLED,
})

DN_TRANSITIONS = MappingProxyType({
    (DnState.PRE_ORDER, "release"): DnState.ALLOCATED,
    (DnState.ALLOCATED, "start_pick"): DnState.PICKING,
    (DnState.PICKING, "confirm_pick"): DnState.PICKED,
    (DnState.PICKED, "ship"): DnState.SHIPPED,
    (DnState.SHIPPED, "close"): DnState.CLOSED,
    (DnState.PRE_ORDER, "cancel"): DnState.CANCELLED,
    (DnState.ALLOCATED, "cancel"): DnState.CANCELLED,
    # 已开始拣货仍可取消：已拣货物退回原库位（可逆），比"只能发出去"更符合现场。
    # 已发运（SHIPPED）不可取消——货已离开仓库，只能走退货单。
    (DnState.PICKING, "cancel"): DnState.CANCELLED,
    (DnState.PICKED, "cancel"): DnState.CANCELLED,
})

# 初始状态：建单即此态
ASN_INITIAL = AsnState.DRAFT
DN_INITIAL = DnState.PRE_ORDER
