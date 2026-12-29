"""一键体检：把上线前要跑的三条命令合成一条，输出一页纸结论。

为什么值得单独做一个命令：
- 三条命令要按顺序跑、结果要人对着看，非技术同事容易漏掉或误读；
- 汇总后的结论只有两种：**可以迁移** / **先修数据**，避免"看了半天不知道所以然"；
- 只读，不改任何数据。

与 `preflight` 的关系：preflight 是"能不能开工"的闸（有 FAIL 即非零退出），
本命令是"给我一份体检报告"（总是正常退出，只打印结论），二者用途不同。
"""

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, F, Sum

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel
from dn.services.backorder import backorder_diffs
from goods.models import ListModel as GoodsModel
from inventory.models import (
    BLOCKING_ALLOCATION_STATES,
    StockAllocation,
    StockBalance,
)
from inventory.services.projection import (
    reconcile,
    reconcile_allocation,
    reconcile_commitments,
    reconcile_derived,
    reconcile_stockbin,
)
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

__all__ = []


class Command(BaseCommand):
    help = "一键体检（只读）：预检项 + 六层对账 + 欠货偏差，给出一页结论"

    def add_arguments(self, parser):
        parser.add_argument("--tenant", default=None, help="只体检某租户；默认全部")

    def handle(self, *args, **options):
        tenants = (
            [options["tenant"]] if options["tenant"]
            else list(StockBalance.objects.values_list("tenant_id", flat=True).distinct())
        )
        if not tenants:
            self.stdout.write("没有账本数据：尚未做期初结转？")
            self.stdout.write("下一步：python manage.py seed_opening_balance --tenant <租户>")
            return

        blocks = []
        ok_all = True
        for tenant in tenants:
            block = self._check_tenant(tenant)
            blocks.append(block)
            ok_all = ok_all and block["ok"]

        self.stdout.write("")
        self.stdout.write("=" * 52)
        if ok_all:
            self.stdout.write(self.style.SUCCESS("结论：可以进入影子期"))
            self.stdout.write("=" * 52)
            return

        self.stdout.write(self.style.WARNING("结论：先修数据，暂不要开始影子期"))
        self.stdout.write("=" * 52)
        # 退出码必须反映结论：否则脚本/CI 永远看到"成功"，告警不会响。
        flat = [p for block in blocks for p in block["problems"]]
        raise CommandError("体检发现需处理项：" + "；".join(flat))

    # ------------------------------------------------------------------
    def _stranded_refs(self, tenant: str) -> dict:
        """作业侧引用的商品/库位是否还存在。

        为什么单独查：主数据改名会让字符串引用悬空（账本用 ID 不受影响），
        于是预占仍占着可用量、单据状态停在“拣货中”，既拣不动也取消不掉。
        改名入口已加前置拦截，这里兜历史数据。
        """
        from dn.models import PickingListModel

        goods_codes = {
            str(c) for c in GoodsModel.objects.filter(
                openid=tenant, is_delete=False
            ).values_list("goods_code", flat=True)
        }
        bin_names = {
            str(n) for n in BinModel.objects.filter(
                openid=tenant, is_delete=False
            ).values_list("bin_name", flat=True)
        }

        open_tasks = list(
            PickingListModel.objects.filter(
                openid=tenant, picking_status=0,
            ).values_list("dn_code", "goods_code", "bin_name")
        )
        bad_tasks = [
            t for t in open_tasks
            if str(t[1]) not in goods_codes or str(t[2]) not in bin_names
        ]

        inflight = list(
            DnDetailModel.objects.filter(
                openid=tenant, is_delete=False, dn_status__in=[2, 3, 4],
            ).values_list("dn_code", "goods_code")
        )
        bad_details = [d for d in inflight if str(d[1]) not in goods_codes]

        total = len(bad_tasks) + len(bad_details)
        sample = [
            f"任务 {t[0]}/{t[1]}@{t[2]}" for t in bad_tasks[:2]
        ] + [
            f"明细 {d[0]}/{d[1]}" for d in bad_details[:2]
        ]
        return {"count": total, "detail": "、".join(sample) if sample else "-"}

    def _short_shipped(self, tenant: str) -> dict:
        """已发运但实发少于需求的明细（只读提示，不算数据错误）。

        为什么值得列：短发之后单据看起来"已发运完成"，
        缺口只留在 `goods_qty - picked_qty` 里，没有任何报表指向它。
        客户过两周来问"少的那批呢"，现场得靠翻明细才知道。
        """
        rows = list(
            DnDetailModel.objects.filter(
                openid=tenant, is_delete=False, dn_status=5,
                goods_qty__gt=F("picked_qty"),
            ).values_list("dn_code", "goods_code", "goods_qty", "picked_qty")[:200]
        )
        return {
            "count": len(rows),
            "sample": [
                f"{code}/{goods} 需求{qty}实发{got}"
                for code, goods, qty, got in rows[:3]
            ],
        }

    def _orphaned_allocations(self, tenant: str) -> dict:
        """孤儿预占：仍占用可用量，但对应单据已不在“等拣货”状态或已不存在。

        为什么单独查：预占占掉可用量，而**账本完全正常**，
        对账的“预占 <= 可用量”不变量也不会报警。若单据被绕过流程删掉
        （ORM 直删、导入脚本、人工 SQL），这部分可用量就永久消失了，
        现场表现是“明明有货却怎么都下不了单”。

        允许并存的单据状态只有 2/3/4（已下达/拣货中/已拣）：
        在这之前还没有承诺，在这之后承诺已释放或已转为已发运。
        """
        from dn.models import DnListModel

        blocking = StockAllocation.objects.filter(
            tenant_id=tenant, state__in=BLOCKING_ALLOCATION_STATES
        )
        if not blocking.exists():
            return {"count": 0, "sample": []}

        pending = {
            str(code)
            for code in DnListModel.objects.filter(
                openid=tenant, is_delete=False, dn_status__in=[2, 3, 4]
            ).values_list("dn_code", flat=True)
        }

        rows = list(blocking.values("doc_type", "doc_no", "line_no", "qty"))
        orphans = [r for r in rows if str(r["doc_no"]) not in pending]
        return {
            "count": len(orphans),
            "sample": [
                f"{r['doc_type']}:{r['doc_no']}#{r['line_no']}x{r['qty']}"
                for r in orphans[:3]
            ],
        }

    def _deleted_bins_with_stock(self, tenant: str) -> dict:
        """已软删除但仍有货的库位（历史数据兜底，只统计不改）。"""
        from django.db.models import Q, Sum

        from binset.models import ListModel as Bin
        from inventory.models import StockBalance
        from stock.models import StockBinModel

        deleted = Bin.objects.filter(openid=tenant, is_delete=True)
        names = set(deleted.values_list("bin_name", flat=True))
        if not names:
            return {"count": 0, "sample": []}

        with_stock = []
        for name in sorted(names):
            qty = (
                StockBalance.objects.filter(tenant_id=tenant, bin_id__in=[
                    b.id for b in deleted if b.bin_name == name
                ]).aggregate(t=Sum("qty"))["t"] or 0
            )
            rows = StockBinModel.objects.filter(
                openid=tenant, bin_name=name
            ).filter(Q(goods_qty__gt=0) | Q(pick_qty__gt=0) | Q(picked_qty__gt=0)).count()
            if qty or rows:
                with_stock.append(name)
        return {"count": len(with_stock), "sample": with_stock[:3]}

    def _legacy_structure(self, tenant: str) -> dict:
        """旧结构健康度：只统计，不判定，不改数据。"""
        from django.db.models import Count, Q

        from binset.models import ListModel as Bin

        rows = StockBinModel.objects.filter(openid=tenant)

        multi_row_groups = (
            rows.values("bin_name", "goods_code")
            .annotate(n=Count("id"))
            .filter(n__gt=1)
            .count()
        )
        zero_rows = rows.filter(goods_qty=0, pick_qty=0, picked_qty=0).count()

        # 仍有数量的库位集合 / 已被标记为空的库位集合
        with_stock = set(
            rows.filter(
                Q(goods_qty__gt=0) | Q(pick_qty__gt=0) | Q(picked_qty__gt=0)
            ).values_list("bin_name", flat=True)
        )
        # 暂存位（__PICKED__ / __STAGE_SORTED__）不算"库位"：它们由流程维护、
        # 常年非空，建位时即写死 empty_label=False 且从不翻转。
        # 把它们算进"无货未标记空"会让体检每天都带一条永远消不掉的提示，
        # 而一条天天出现的提示等于训练大家忽略体检。
        marked_empty = set(
            Bin.objects.filter(openid=tenant, empty_label=True, is_delete=False,
                               is_staging=False)
            .values_list("bin_name", flat=True)
        )

        empty_but_has_stock = sorted(marked_empty & with_stock)
        nonempty_but_blank = sorted(
            set(
                Bin.objects.filter(openid=tenant, is_delete=False, is_staging=False)
                .values_list("bin_name", flat=True)
            )
            - with_stock
            - marked_empty
        )

        negative = rows.filter(
            Q(goods_qty__lt=0) | Q(pick_qty__lt=0) | Q(picked_qty__lt=0)
        ).count()

        return {
            "多行库位组数": multi_row_groups,
            "零行数": zero_rows,
            "标记为空但仍有货": len(empty_but_has_stock),
            "无货但未标记为空": len(nonempty_but_blank),
            "负数量行": negative,
            "样例": (empty_but_has_stock[:3] + nonempty_but_blank[:3]),
        }

    def _check_tenant(self, tenant: str) -> dict:
        self.stdout.write(f"== 租户 {tenant} ==")

        problems: list[str] = []

        warehouses = WarehouseModel.objects.filter(openid=tenant).count()
        if warehouses == 0:
            problems.append("缺仓库主数据")
        elif warehouses > 1:
            problems.append(f"检测到 {warehouses} 个仓库（当前按单仓实现）")

        total_bins = BinModel.objects.filter(openid=tenant, is_delete=False).count()
        if total_bins == 0:
            problems.append("没有任何库位")

        negative = StockBalance.objects.filter(tenant_id=tenant, qty__lt=0).count()
        if negative:
            problems.append(f"{negative} 条余额为负")

        layers = {
            "单头计数": len(reconcile(tenant, StockListModel)),
            "库位明细": len(reconcile_stockbin(tenant, StockBinModel)),
            "预占": len(reconcile_allocation(tenant)),
            "欠货": len(backorder_diffs(tenant, StockListModel)),
            "派生": len(reconcile_derived(tenant, StockListModel)),
            "承诺": len(reconcile_commitments(tenant, StockListModel)),
        }
        for name, count in layers.items():
            if count:
                problems.append(f"{name}层 {count} 条差异")

        # 欠货偏差：即使对账已报，也把"计数 vs 事实"的绝对量给出来，便于估工作量
        expected = {
            row["goods_code"]: int(row["total"] or 0)
            for row in (
                DnDetailModel.objects.filter(
                    openid=tenant, back_order_label=True, is_delete=False
                ).values("goods_code").annotate(total=Sum("goods_qty"))
            )
        }
        drift = sum(
            abs(d.actual - d.expected) for d in backorder_diffs(tenant, StockListModel)
        )

        self.stdout.write(f"  仓库 {warehouses} 个 / 库位 {total_bins} 个 / "
                          f"未完成欠货 {len(expected)} 个商品，偏差合计 {drift}")
        self.stdout.write("  六层：" + "  ".join(f"{k}={v}" for k, v in layers.items()))

        # 预占表只增不减（终态行保留作为历史）。热路径已用部分索引隔离，
        # 但“表在长”这件事要看得见，否则某天备份变大、清理变慢都不知道从哪来。
        state_rows = {
            row["state"]: int(row["total"] or 0)
            for row in StockAllocation.objects.filter(tenant_id=tenant)
            .values("state")
            .annotate(total=Count("id"))
        }
        live_rows = sum(
            state_rows.get(s, 0) for s in ("open", "allocated", "picked")
        )
        done_rows = sum(state_rows.values()) - live_rows
        self.stdout.write(
            f"  预占行：活跃 {live_rows} 行 / 终态 {done_rows} 行"
            f"（终态仅占空间，热路径走部分索引 idx_alloc_active）"
        )

        legacy = self._legacy_structure(tenant)
        self.stdout.write(
            "  旧结构：多行库位 {多行库位组数} 组 / 零行 {零行数} 行 / "
            "标记空但有货 {标记为空但仍有货} / 无货未标记空 {无货但未标记为空} / "
            "负数量 {负数量行} 行".format(**legacy)
        )
        if legacy["样例"]:
            self.stdout.write("    样例库位：" + ", ".join(legacy["样例"]))
        if legacy["负数量行"]:
            problems.append(f"{legacy['负数量行']} 行库位数量为负")

        orphan = self._orphaned_allocations(tenant)
        if orphan["count"]:
            self.stdout.write(
                f"    孤儿预占：{orphan['count']} 行（单据已不在'等待拣货'状态，"
                f"却仍占着可用量；样例：{', '.join(orphan['sample'])}）"
            )
            problems.append(
                f"{orphan['count']} 行预占挂在已终结/已删除的单据上（可用量被永久占掉）"
            )

        stranded = self._stranded_refs(tenant)
        if stranded["count"]:
            self.stdout.write(
                f"    悬空引用：{stranded['count']} 处（{stranded['detail']}）"
            )
            problems.append(
                f"{stranded['count']} 处作业任务/在途明细指向不存在的商品或库位"
                "（单据会永远拣不动，且占着可用量）"
            )

        short = self._short_shipped(tenant)
        if short["count"]:
            self.stdout.write(
                f"  [提示] 已发运但短发：{short['count']} 行（样例：{short['sample']}）"
                "——按 H2 不建欠货单，这里只做可见性"
            )

        deleted_stock = self._deleted_bins_with_stock(tenant)
        if deleted_stock["count"]:
            self.stdout.write(
                f"    已删除但仍有货的库位：{deleted_stock['count']} 个"
                f"（样例：{', '.join(deleted_stock['sample'])}）"
            )
            problems.append(
                f"{deleted_stock['count']} 个已删除库位仍有货（界面看不到，账本仍算）"
            )

        if problems:
            for p in problems:
                self.stdout.write(f"  [需处理] {p}")
        else:
            self.stdout.write("  [通过] 预检项与六层对账均无问题")

        return {"ok": not problems, "problems": problems}
