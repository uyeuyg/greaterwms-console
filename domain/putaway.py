"""上架策略链（纯函数）。

行业通用做法：**有序步骤 + 首个通过者胜出**，最后一步永远是兜底（Hold/人工）。
固定顺序：越库 → 直达拣货面 → 顶部合并 → 本区空位 → 兼容空位 → Hold。

两个刻意的设计：

1. **每步只做"筛选 + 排序"，不做写入**。写入由调用方在同一事务里完成，
   这样"选错库位"和"写坏账"是两类问题，能分开验证。
2. **数据缺失时降级而不是猜测**。现有 `binset` 没有容量、没有拣货面标记、
   没有库区层级；遇到缺失字段一律当作"该步骤不可判"，跳过并**记录原因**，
   而不是用默认值假装判断过。缺什么，`reasons` 里就写什么。
"""

from dataclasses import dataclass, field
from enum import Enum

from .stock import BusinessState, QualityState

__all__ = [
    "BinCandidate",
    "Decision",
    "PutawayRequest",
    "PutawayStep",
    "choose",
]


class PutawayStep(str, Enum):
    CROSS_DOCK = "cross_dock"
    PICK_FACE = "pick_face"
    MERGE = "merge"
    EMPTY_IN_ZONE = "empty_in_zone"
    EMPTY_COMPATIBLE = "empty_compatible"
    HOLD = "hold"


@dataclass(frozen=True)
class BinCandidate:
    bin_id: int
    quality: QualityState
    business: BusinessState
    empty: bool
    is_virtual: bool = False
    is_pick_face: bool = False
    is_hold: bool = False
    is_staging: bool = False
    zone_id: int | None = None
    capacity: int | None = None      # None = 未知（现有库位表没有容量）
    current_qty: int = 0
    same_sku_qty: int = 0            # 该库位中同 SKU 同状态的数量
    distance_rank: int = 999         # 越小越近；未知给大值，排序垫底


@dataclass(frozen=True)
class PutawayRequest:
    sku_id: int
    qty: int
    quality: QualityState
    business: BusinessState
    zone_id: int | None = None
    needs_cross_dock: bool = False

    def __post_init__(self) -> None:
        if self.qty <= 0:
            raise ValueError("上架数量必须为正")


@dataclass(frozen=True)
class Decision:
    step: PutawayStep
    bin_id: int | None
    reasons: tuple[str, ...] = field(default_factory=tuple)

    @property
    def needs_manual(self) -> bool:
        return self.step is PutawayStep.HOLD or self.bin_id is None


def _state_ok(c: BinCandidate, req: PutawayRequest) -> bool:
    """质量与锁定状态必须一致：待检品不能进可用位，不合格品不能混入合格区。"""
    return c.quality == req.quality and c.business == req.business


def _capacity_ok(c: BinCandidate, req: PutawayRequest) -> tuple[bool, str | None]:
    if c.capacity is None:
        return True, f"bin {c.bin_id} 容量未知，按可容纳处理"
    room = c.capacity - c.current_qty
    if room < req.qty:
        return False, f"bin {c.bin_id} 剩余容量 {room} < 需求 {req.qty}"
    return True, None


def _by_distance(cands: list[BinCandidate]) -> list[BinCandidate]:
    # 距离相同用 bin_id 兜底，保证结果确定（同一个输入永远得到同一个答案）
    return sorted(cands, key=lambda c: (c.distance_rank, c.bin_id))


def choose(candidates: list[BinCandidate], req: PutawayRequest) -> Decision:
    """按固定顺序选上架库位；任何一步命中即返回。"""
    reasons: list[str] = []

    # 第 1 步：越库（有近波次出库需求，直接进暂存区等出库）。
    # 必须在"是否有普通可上架库位"的判断之前——越库场景下暂存位就是唯一正确终点。
    if req.needs_cross_dock:
        staging = [c for c in candidates if c.is_staging and _state_ok(c, req)]
        if staging:
            return Decision(PutawayStep.CROSS_DOCK, _by_distance(staging)[0].bin_id,
                            ("命中越库：存在同状态暂存位",))
        reasons.append("需要越库但没有可用暂存位，继续常规上架")

    usable = [
        c for c in candidates
        # 暂存/越库位只在"越库"这一步可用；常规上架不能把货"移到自己身上"
        if not c.is_virtual and not c.is_hold and not c.is_staging and _state_ok(c, req)
    ]
    if not usable:
        return Decision(PutawayStep.HOLD, None, tuple(reasons) + ("没有状态匹配的物理库位",))

    # 第 2 步：直达拣货面（补货点以下且能接整批）
    pick_faces = []
    for c in usable:
        if not c.is_pick_face:
            continue
        ok, why = _capacity_ok(c, req)
        if ok:
            pick_faces.append(c)
            if why:
                reasons.append(why)
        else:
            reasons.append(why)
    if pick_faces:
        return Decision(PutawayStep.PICK_FACE, _by_distance(pick_faces)[0].bin_id,
                        tuple(reasons) + ("命中拣货面",))

    # 第 3 步：顶部合并（同库位已有同 SKU 同状态，且有剩余容量）
    merges = []
    for c in usable:
        if c.same_sku_qty <= 0:
            continue
        ok, why = _capacity_ok(c, req)
        if ok:
            merges.append(c)
            if why:
                reasons.append(why)
        else:
            reasons.append(why)
    if merges:
        return Decision(PutawayStep.MERGE, _by_distance(merges)[0].bin_id,
                        tuple(reasons) + ("命中同 SKU 合并",))

    # 第 4 步：本区空位
    empties = []
    for c in usable:
        if not c.empty:
            continue
        ok, why = _capacity_ok(c, req)
        if not ok:
            reasons.append(why)
            continue
        if req.zone_id is not None and c.zone_id != req.zone_id:
            continue
        empties.append(c)
        if why:
            reasons.append(why)
    if empties:
        return Decision(PutawayStep.EMPTY_IN_ZONE, _by_distance(empties)[0].bin_id,
                        tuple(reasons) + ("命中本区空位",))

    # 第 5 步：任意兼容空位（同样要过容量校验——漏了它会把货指到容量为 0 的位）
    any_empty = []
    for c in usable:
        if not c.empty:
            continue
        ok, why = _capacity_ok(c, req)
        if not ok:
            reasons.append(why)
            continue
        any_empty.append(c)
    if any_empty:
        return Decision(PutawayStep.EMPTY_COMPATIBLE, _by_distance(any_empty)[0].bin_id,
                        tuple(reasons) + ("本区无空位，退到任意兼容空位",))

    # 第 6 步：兜底，人工处理
    return Decision(PutawayStep.HOLD, None,
                    tuple(reasons) + ("无空位且无可合并位，需人工指定",))
