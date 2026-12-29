"""生成一份**可重复的**演示数据集，用来演练对账与上架策略。

为什么需要它：真实库不是随时可用的，但没有数据就验证不了"四层对账到底能不能发现问题"。
这个命令造的数据刻意包含**一处已知漂移**（欠货计数比明细多 2），
跑 `reconcile_inventory` 应当只报这一条——报多了说明造数本身错了，报少了说明对账漏了。

安全约束：
- 所有数据挂在 `--tenant` 指定的租户下（默认 `demo`），不碰其他租户；
- `--reset` 只删该租户的数据；
- 重复执行不报错（幂等靠 get_or_create）。
"""

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from asn.models import AsnDetailModel, AsnListModel
from asn.services.putaway import STAGE_SORTED_BIN, putaway_lines
from core.services.document_service import apply_transition
from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel
from dn.services.picking import create_picking_tasks
from dn.services.release import build_plans, release_document
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

__all__ = []

DEFAULT_TENANT = "demo"


class Command(BaseCommand):
    help = "生成演示数据（含一处已知欠货漂移），用于演练对账"

    def add_arguments(self, parser):
        parser.add_argument("--tenant", default=DEFAULT_TENANT)
        parser.add_argument("--reset", action="store_true", help="先清空该租户的演示数据")

    def handle(self, *args, **options):
        tenant = options["tenant"]
        with transaction.atomic():
            if options["reset"]:
                self._reset(tenant)
            result = self._seed(tenant)

        self.stdout.write(self.style.SUCCESS("演示数据已生成"))
        for k, v in result.items():
            self.stdout.write(f"  {k}: {v}")
        self.stdout.write("")
        self.stdout.write("下一步：python manage.py reconcile_inventory --tenant " + tenant)
        self.stdout.write("预期：只报 1 条 backorder 差异（G2 计数 5、明细应为 3）")

    # ---------------- 清理 ----------------
    def _reset(self, tenant: str) -> None:
        from inventory.models import ReconcileRun, StockAllocation, StockLock, StockMove

        # 拣货任务表不在 DN 外键链上，必须单独清，否则第二次 seed 会被幂等守卫拦住
        from dn.models import PickingListModel

        PickingListModel.objects.filter(openid=tenant).delete()
        DnDetailModel.objects.filter(openid=tenant).delete()
        DnListModel.objects.filter(openid=tenant).delete()
        AsnDetailModel.objects.filter(openid=tenant).delete()
        AsnListModel.objects.filter(openid=tenant).delete()
        StockMove.objects.filter(tenant_id=tenant).delete()
        StockAllocation.objects.filter(tenant_id=tenant).delete()
        StockLock.objects.filter(tenant_id=tenant).delete()
        ReconcileRun.objects.filter(tenant_id=tenant).delete()
        StockBalance.objects.filter(tenant_id=tenant).delete()
        StockBinModel.objects.filter(openid=tenant).delete()
        StockListModel.objects.filter(openid=tenant).delete()
        BinModel.objects.filter(openid=tenant).delete()
        GoodsModel.objects.filter(openid=tenant).delete()
        WarehouseModel.objects.filter(openid=tenant).delete()

    # ---------------- 造数 ----------------
    def _seed(self, tenant: str) -> dict:
        warehouse, _ = WarehouseModel.objects.get_or_create(
            openid=tenant, warehouse_name="演示仓",
            defaults=dict(warehouse_city="上海", warehouse_address="演示地址",
                          warehouse_contact="", warehouse_manager="", creater="seed"),
        )

        def bin_of(name, prop="Normal", **extra):
            obj, _ = BinModel.objects.get_or_create(
                openid=tenant, bin_name=name,
                defaults=dict(bin_size="M", bin_property=prop, creater="seed",
                              bar_code="", **extra),
            )
            return obj

        bin_a1 = bin_of("A-01", zone_id=1, capacity=100, distance_rank=1)
        bin_b1 = bin_of("B-01", zone_id=2, capacity=100, distance_rank=5)
        bin_of("H-01", prop="Holding", zone_id=1, distance_rank=0)
        bin_of("I-01", prop="Inspection", zone_id=1, distance_rank=0)
        bin_of(STAGE_SORTED_BIN, is_staging=True, distance_rank=0, capacity=1000)
        bin_of("__PICKED__", is_staging=True, distance_rank=0, capacity=1000)

        g1, _ = GoodsModel.objects.get_or_create(
            openid=tenant, goods_code="G1",
            defaults=dict(goods_desc="演示螺丝", creater="seed", bar_code="",
                          goods_weight=50, unit_volume=0.001, goods_price=1.5),
        )
        g2, _ = GoodsModel.objects.get_or_create(
            openid=tenant, goods_code="G2",
            defaults=dict(goods_desc="演示螺母", creater="seed", bar_code="",
                          goods_weight=40, unit_volume=0.001, goods_price=0.8),
        )

        # 期初：20 件在分拣暂存区
        # batch_id 用哨兵 0 而不是 None：账本键统一以 0 表示"无批次"，
        # 否则唯一约束对无批次行失效，且这里写入的行会被按 0 查询的业务代码漏掉。
        from inventory.services.transfers import NO_BATCH

        stage = BinModel.objects.get(openid=tenant, bin_name=STAGE_SORTED_BIN)
        StockBalance.objects.get_or_create(
            tenant_id=tenant, warehouse_id=warehouse.id, bin_id=stage.id, sku_id=g1.id,
            batch_id=NO_BATCH, quality_state="GOOD", business_state="FREE",
            defaults={"qty": 20},
        )
        StockListModel.objects.get_or_create(
            openid=tenant, goods_code="G1",
            defaults=dict(goods_desc="演示螺丝", goods_qty=20, sorted_stock=20),
        )
        StockListModel.objects.get_or_create(
            openid=tenant, goods_code="G2",
            defaults=dict(goods_desc="演示螺母"),
        )

        # 入库：从草稿走完整状态机到"入库完成"，再上架 20 件到 A-01。
        # 不直接写 asn_status=4：那样单据状态没有审计，演示库自己就在演示"绕过追责链"
        # （trace_audit 会把这种单据报成"改过状态但没有任何审计记录"）。
        asn_doc, _ = AsnListModel.objects.get_or_create(
            openid=tenant, asn_code="ASN-DEMO",
            defaults=dict(asn_status=1, creater="seed", supplier="演示供应商", bar_code=""),
        )
        detail, _ = AsnDetailModel.objects.get_or_create(
            openid=tenant, asn_code="ASN-DEMO", goods_code="G1",
            defaults=dict(asn_status=1, goods_desc="演示螺丝", goods_qty=20,
                          goods_actual_qty=20, sorted_qty=0, supplier="演示供应商",
                          creater="seed"),
        )
        if not StockBinModel.objects.filter(openid=tenant, bin_name="A-01", goods_code="G1").exists():
            for event in ("confirm", "arrive", "sort"):
                apply_transition(
                    doc_model=AsnListModel, pk=asn_doc.pk, doc_no=asn_doc.asn_code,
                    event=event, operator_id="seed", state_field="asn_status",
                    doc_type="asn",
                )
            # 上架服务要求明细处于"已分拣(4)"，与单头对齐
            AsnDetailModel.objects.filter(
                openid=tenant, asn_code="ASN-DEMO"
            ).update(asn_status=4)

            putaway_lines(
                tenant_id=tenant, warehouse_id=warehouse.id, doc=asn_doc,
                lines=[{"goods_code": "G1", "qty": 20}],
                bin_obj=bin_a1, operator_id="seed", staff_name="演示员工",
            )
            apply_transition(
                doc_model=AsnListModel, pk=asn_doc.pk, doc_no=asn_doc.asn_code,
                event="putaway", operator_id="seed", state_field="asn_status",
                doc_type="asn",
            )

        # 出库：下达 8 件并生成拣货任务（预占 + 预拣，不确认拣货）
        dn_doc, _ = DnListModel.objects.get_or_create(
            openid=tenant, dn_code="DN-DEMO",
            defaults=dict(dn_status=1, creater="seed", customer="演示客户", bar_code=""),
        )
        dn_detail, _ = DnDetailModel.objects.get_or_create(
            openid=tenant, dn_code="DN-DEMO", goods_code="G1",
            defaults=dict(dn_status=1, goods_desc="演示螺丝", goods_qty=8,
                          customer="演示客户", creater="seed"),
        )
        if dn_detail.dn_status == 1:
            stock = StockListModel.objects.get(openid=tenant, goods_code="G1")
            if not stock.dn_stock:
                stock.dn_stock = 8
                stock.save(update_fields=["dn_stock"])
            release_document(
                tenant_id=tenant, warehouse_id=warehouse.id, doc=dn_doc, details=[dn_detail],
            )
            apply_transition(
                doc_model=DnListModel, pk=dn_doc.pk, doc_no=dn_doc.dn_code,
                event="release", operator_id="seed", state_field="dn_status",
                doc_type="dn",
            )
            plans = build_plans(tenant_id=tenant, warehouse_id=warehouse.id, details=[dn_detail])
            create_picking_tasks(
                tenant_id=tenant, doc=dn_doc, plans=plans, staff_name="演示员工",
            )
            # 服务层只推进明细，单头必须自己走状态机（否则状态变了却没有审计，
            # trace_audit 会报“改过状态但没有任何审计记录”，孤儿预占检查也会报）
            apply_transition(
                doc_model=DnListModel, pk=dn_doc.pk, doc_no=dn_doc.dn_code,
                event="start_pick", operator_id="seed", state_field="dn_status",
                doc_type="dn",
            )

        # 刻意的漂移：欠货明细 3 件，但计数写成 5（多 2）
        # 停在预订单(1)：它只用于演示"欠货计数 5 vs 明细 3"的漂移，
        # 伪造成"已下达(2)"反而需要编一条不存在的审计。
        bo_doc, _ = DnListModel.objects.get_or_create(
            openid=tenant, dn_code="DN-DEMO-BO",
            defaults=dict(dn_status=1, creater="seed", customer="演示客户",
                          bar_code="", back_order_label=True),
        )
        DnDetailModel.objects.get_or_create(
            openid=tenant, dn_code="DN-DEMO-BO", goods_code="G2",
            defaults=dict(dn_status=2, goods_desc="演示螺母", goods_qty=3,
                          customer="演示客户", creater="seed", back_order_label=True),
        )
        StockListModel.objects.filter(openid=tenant, goods_code="G2").update(back_order_stock=5)

        return {
            "租户": tenant,
            "库位": BinModel.objects.filter(openid=tenant).count(),
            "商品": GoodsModel.objects.filter(openid=tenant).count(),
            "账本余额行": StockBalance.objects.filter(tenant_id=tenant).count(),
            "A-01 在库": StockBalance.objects.filter(
                tenant_id=tenant, bin_id=bin_a1.id, sku_id=g1.id
            ).values_list("qty", flat=True).first() or 0,
            "B-01 在库": StockBalance.objects.filter(
                tenant_id=tenant, bin_id=bin_b1.id, sku_id=g2.id
            ).values_list("qty", flat=True).first() or 0,
            "演示时间": timezone.now().strftime("%Y-%m-%d %H:%M"),
        }
