"""领域层：不依赖 Django/DRF，可脱离数据库单测。

依赖方向（单向）：views -> services -> domain -> infrastructure。
本包内**禁止** import django（由 tests/test_domain_purity.py 强制检查）。
"""

from .audit import TransitionFact, hash_payload
from .documents import (
    ASN_EVENTS,
    ASN_INITIAL,
    ASN_TRANSITIONS,
    DN_EVENTS,
    DN_INITIAL,
    DN_TRANSITIONS,
    AsnState,
    DnState,
    DocType,
)
from .errors import DomainError, IllegalTransition, PermissionDenied, PreconditionFailed
from .machine import ASN_MACHINE, DN_MACHINE, MACHINES, DocumentMachine, TransitionTable

__all__ = [
    "ASN_EVENTS",
    "ASN_INITIAL",
    "ASN_MACHINE",
    "ASN_TRANSITIONS",
    "DN_EVENTS",
    "DN_INITIAL",
    "DN_MACHINE",
    "DN_TRANSITIONS",
    "MACHINES",
    "AsnState",
    "DnState",
    "DocType",
    "DocumentMachine",
    "DomainError",
    "IllegalTransition",
    "PermissionDenied",
    "PreconditionFailed",
    "TransitionFact",
    "TransitionTable",
    "hash_payload",
]
