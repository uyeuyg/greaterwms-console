"""接线守卫：入库视图/服务里必须真的调用账本写入。

为什么需要：账本写入是"在旧流程旁边加一行"，最容易被后续重构悄悄删掉——
删了以后**业务仍然能跑**（旧计数照旧），只是账本又空了一路，
要等到对账报差异或上架失败才会发现。行为测试只覆盖到服务函数本身，
所以这里对**调用点**再做一层源码级断言。

这类守卫不能替代行为测试，只保证"接线还在"。变异方法：删掉视图里的调用，本文件必须红。
"""

import inspect

from django.test import SimpleTestCase

from asn.services import sorting as sorting_service
from asn import views as asn_views


def _source(fn) -> str:
    return inspect.getsource(fn)


class InboundLedgerWiringTest(SimpleTestCase):
    def test_order_books_ledger(self):
        src = _source(asn_views.AsnDetailViewSet.create)
        self.assertIn("record_order(", src,
                      "建单必须写账本（外部 -> 在途）；删了它账本会一路空到上架失败")

    def test_arrive_books_ledger(self):
        src = _source(asn_views.AsnPreLoadViewSet.create)
        self.assertIn("record_arrive(", src, "到货必须写账本（在途 -> 待卸）")

    def test_sort_start_books_ledger(self):
        src = _source(asn_views.AsnPreSortViewSet.create)
        self.assertIn("record_sort_start(", src, "开始分拣必须写账本（待卸 -> 待分拣）")

    def test_sort_settle_books_ledger(self):
        src = _source(sorting_service.apply_sorting)
        self.assertIn("record_sort_settle(", src,
                      "分拣结算必须写账本（含短收退回、溢余入库）")

    def test_cancel_return_is_covered(self):
        """取消/删除入库单必须把在途货退回外部（两处入口）。"""
        src = _source(asn_views)
        # 只看调用次数：两处取消流程各一份
        self.assertGreaterEqual(src.count("record_cancel("), 2,
                                "两处取消/删除流程都应回吐在途账本")
