"""状态机内核：纯 Python，无框架依赖，可在无数据库的情况下完整测试。

设计要点：
1. 迁移只认 (当前状态, 事件) 二元组，表外组合一律 IllegalTransition。
2. 迁移表在构造时做结构校验（事件是否都被用到、状态是否可达），
   拼错的表在 import 阶段就炸，而不是上线后才发现某条路径走不通。
3. 机器不碰数据库、不碰时间、不碰操作人——它只判断"允许去哪里"。
   seq、操作人、时间戳由应用层在事务内补齐（见 domain/audit.py 的 TransitionFact）。
"""

from types import MappingProxyType
from typing import Iterable, Mapping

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
from .errors import IllegalTransition


class TransitionTable:
    """一张单据类型的状态迁移表，带结构自检。"""

    __slots__ = ("doc_type", "states", "events", "transitions", "initial")

    def __init__(
        self,
        doc_type: DocType,
        initial: object,
        states: Iterable[object],
        events: Iterable[str],
        transitions: Mapping,
    ) -> None:
        self.doc_type = doc_type
        self.initial = initial
        self.states = frozenset(states)
        self.events = frozenset(events)
        self.transitions = MappingProxyType(dict(transitions))
        self._validate()

    def _validate(self) -> None:
        if self.initial not in self.states:
            raise ValueError(f"{self.doc_type}: 初始状态不在状态集合内")
        if not self.transitions:
            raise ValueError(f"{self.doc_type}: 迁移表为空")
        for (state, event), target in self.transitions.items():
            if state not in self.states:
                raise ValueError(f"{self.doc_type}: 迁移源状态未知 {state!r}")
            if event not in self.events:
                raise ValueError(f"{self.doc_type}: 迁移事件未声明 {event!r}")
            if target not in self.states:
                raise ValueError(f"{self.doc_type}: 迁移目标状态未知 {target!r}")
            if target is state:
                raise ValueError(f"{self.doc_type}: 自环迁移无意义 {state!r}/{event!r}")
        unused = self.events - {e for (_, e) in self.transitions}
        if unused:
            raise ValueError(f"{self.doc_type}: 事件从未被使用 {sorted(unused)}")
        reachable = {t for t in self.transitions.values()}
        orphan = self.states - reachable - {self.initial}
        if orphan:
            # 状态既可能是枚举（有 .key），也可能是普通字符串；统一取可读名字，
            # 否则这条守卫会以 AttributeError 崩掉，而不是给出可读的校验错误。
            names = sorted(str(getattr(s, "key", s)) for s in orphan)
            raise ValueError(f"{self.doc_type}: 状态无法到达 {names}")

    def can(self, state, event: str) -> bool:
        return (state, event) in self.transitions

    def target(self, state, event: str):
        try:
            return self.transitions[(state, event)]
        except KeyError:
            raise IllegalTransition(
                f"{getattr(self.doc_type, 'value', self.doc_type)}: "
                f"状态 {getattr(state, 'key', state)!r} 不接受事件 {event!r}; "
                f"可用事件={list(self.allowed_events(state))}"
            ) from None

    def allowed_events(self, state) -> tuple:
        # 用相等而非同一性：枚举是单例，字符串不是；用 is 会让字符串场景漏匹配
        return tuple(sorted(e for (s, e) in self.transitions if s == state))

    def is_terminal(self, state) -> bool:
        return not self.allowed_events(state)

    def apply(self, state, event: str):
        return self.target(state, event)


class DocumentMachine:
    """面向业务的薄封装：跨状态码映射与初始态。"""

    __slots__ = ("table",)

    def __init__(self, table: TransitionTable) -> None:
        self.table = table

    @property
    def initial(self):
        return self.table.initial

    def apply(self, state, event: str):
        return self.table.apply(state, event)

    def can(self, state, event: str) -> bool:
        return self.table.can(state, event)

    def is_terminal(self, state) -> bool:
        return self.table.is_terminal(state)

    def state_from_code(self, code: int):
        for s in self.table.states:
            if s.legacy_code == code:
                return s
        raise ValueError(f"{self.table.doc_type.value}: 未知状态码 {code!r}")

    @staticmethod
    def code_of(state) -> int:
        return state.legacy_code


ASN_MACHINE = DocumentMachine(
    TransitionTable(DocType.ASN, ASN_INITIAL, AsnState, ASN_EVENTS, ASN_TRANSITIONS)
)
DN_MACHINE = DocumentMachine(
    TransitionTable(DocType.DN, DN_INITIAL, DnState, DN_EVENTS, DN_TRANSITIONS)
)

MACHINES = MappingProxyType({DocType.ASN: ASN_MACHINE, DocType.DN: DN_MACHINE})
