"""状态机结构自检测试：拼错的迁移表必须在构造时就炸。

为什么值得测这些"报错分支"：
迁移表是纯数据结构，写错一个键不会有任何提示——直到某天某条路径走不通。
构造期自检把这类错误提前到 import 阶段，所以它自己的正确性必须被验证。
"""

import unittest

from domain.machine import TransitionTable

S = ("draft", "done")


class TransitionTableValidationTest(unittest.TestCase):
    def _make(self, **over):
        kwargs = dict(
            doc_type="asn",
            initial="draft",
            states=S,
            events=("go",),
            transitions={("draft", "go"): "done"},
        )
        kwargs.update(over)
        return TransitionTable(**kwargs)

    def test_valid_table(self):
        table = self._make()
        self.assertEqual(table.apply("draft", "go"), "done")
        self.assertTrue(table.can("draft", "go"))
        self.assertFalse(table.can("done", "go"))
        self.assertTrue(table.is_terminal("done"))

    def test_initial_not_in_states(self):
        with self.assertRaises(ValueError) as ctx:
            self._make(initial="ghost")
        self.assertIn("初始状态不在状态集合内", str(ctx.exception))

    def test_empty_transitions(self):
        with self.assertRaises(ValueError) as ctx:
            self._make(transitions={})
        self.assertIn("迁移表为空", str(ctx.exception))

    def test_unknown_source_state(self):
        with self.assertRaises(ValueError) as ctx:
            self._make(transitions={("ghost", "go"): "done"})
        self.assertIn("迁移源状态未知", str(ctx.exception))

    def test_undeclared_event(self):
        with self.assertRaises(ValueError) as ctx:
            self._make(transitions={("draft", "fly"): "done"})
        # 先命中"事件未声明"
        self.assertIn("迁移事件未声明", str(ctx.exception))

    def test_unknown_target_state(self):
        with self.assertRaises(ValueError) as ctx:
            self._make(transitions={("draft", "go"): "ghost"})
        self.assertIn("迁移目标状态未知", str(ctx.exception))

    def test_self_loop_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self._make(transitions={("draft", "go"): "draft"})
        self.assertIn("自环迁移无意义", str(ctx.exception))

    def test_unused_event_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self._make(events=("go", "back"), transitions={("draft", "go"): "done"})
        self.assertIn("事件从未被使用", str(ctx.exception))

    def test_unreachable_state_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self._make(states=("draft", "done", "lost"),
                       transitions={("draft", "go"): "done"})
        self.assertIn("状态无法到达", str(ctx.exception))

    def test_illegal_transition_raises(self):
        table = self._make()
        from domain.errors import IllegalTransition

        with self.assertRaises(IllegalTransition):
            table.apply("done", "go")


if __name__ == "__main__":
    unittest.main()
