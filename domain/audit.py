"""状态迁移的事实记录（值对象）与载荷指纹。

不负责落库：落库由应用层在**业务同一事务**内完成，
这样"状态变了但没有审计"在物理上不可能发生。
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional, Union


def hash_payload(payload: Union[dict, list, str, bytes, None]) -> str:
    """对请求体做稳定指纹：键排序、紧凑分隔符、UTF-8。

    用途是事后核对"这条迁移对应哪次请求"，不是加密。
    """
    if payload is None:
        raw = b""
    elif isinstance(payload, bytes):
        raw = payload
    elif isinstance(payload, str):
        raw = payload.encode("utf-8")
    else:
        raw = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
        ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class TransitionFact:
    """一次状态迁移的不可变事实。

    与 core_state_transition 表一一对应；seq 由应用层在单据维度递增并依赖
    唯一约束兜底（并发下同一单据不可能出现两条相同 seq）。
    """

    tenant_id: str
    doc_type: str
    doc_no: str
    seq: int
    from_state: str
    to_state: str
    event: str
    operator_id: str
    payload_hash: str
    occurred_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        if not self.tenant_id:
            raise ValueError("tenant_id 不能为空")
        if self.doc_type not in ("asn", "dn", "count", "move"):
            raise ValueError(f"未知单据类型 {self.doc_type!r}")
        if not self.doc_no:
            raise ValueError("doc_no 不能为空")
        if self.seq < 1:
            raise ValueError("seq 从 1 开始")
        if self.from_state == self.to_state:
            raise ValueError("迁移前后状态相同，不应记录")
        if not self.event:
            raise ValueError("event 不能为空")
        if not self.operator_id:
            raise ValueError("operator_id 不能为空（审计必须可追责）")
        if len(self.payload_hash) != 64:
            raise ValueError("payload_hash 应为 sha256 的 64 位十六进制")

    def as_row(self) -> dict[str, Any]:
        row = {
            "tenant_id": self.tenant_id,
            "doc_type": self.doc_type,
            "doc_no": self.doc_no,
            "seq": self.seq,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "event": self.event,
            "operator_id": self.operator_id,
            "payload_hash": self.payload_hash,
        }
        if self.occurred_at is not None:
            row["occurred_at"] = self.occurred_at
        return row
