"""盘盈亏调账命令：把库位账面数量改成实盘数量（显式、留痕）。

用法：

    manage.py adjust_inventory --tenant demo --bin A-01 --goods G1 \\
        --actual 8 --reason 盘亏（破损未登记） --operator 张三 [--dry-run]

只做一件事：把某个真实库位的账面数量调整到实盘数量。
不做"批量按盘点单自动调账"——那是 D6 明确禁止的（盘点本身可能错）。
"""

from django.core.management.base import BaseCommand, CommandError

from domain.errors import PreconditionFailed
from inventory.services.adjustment import adjust_to_actual


class Command(BaseCommand):
    help = "盘盈亏调账：把库位账面数量改为实盘数量（需原因与操作人）"

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True, help="租户（openid）")
        parser.add_argument("--bin", required=True, help="库位名，如 A-01")
        parser.add_argument("--goods", required=True, help="商品编码")
        parser.add_argument("--actual", required=True, type=int, help="实盘数量")
        parser.add_argument("--reason", required=True, help="调账原因（写进流水与记录）")
        parser.add_argument("--operator", required=True, help="操作人")
        parser.add_argument("--warehouse", type=int, default=None, help="仓库 id（单仓可省）")
        parser.add_argument("--dry-run", action="store_true", help="只算差额，不落库")

    def handle(self, *args, **options):
        tenant = options["tenant"]

        if options["dry_run"]:
            # 只读预览：差额靠账本现算，不写任何东西
            from binset.models import ListModel as BinModel
            from domain.buckets import field_of_state, state_of_bin_property
            from goods.models import ListModel as GoodsModel
            from inventory.models import StockBalance

            bin_obj = BinModel.objects.filter(openid=tenant,
                                              bin_name=options["bin"]).first()
            goods = GoodsModel.objects.filter(openid=tenant,
                                              goods_code=options["goods"]).first()
            if bin_obj is None or goods is None:
                raise CommandError("库位或商品不存在")
            quality, business = state_of_bin_property(bin_obj.bin_property)
            row = StockBalance.objects.filter(
                tenant_id=tenant, bin_id=bin_obj.id, sku_id=goods.id,
                quality_state=getattr(quality, "value", quality),
                business_state=getattr(business, "value", business),
            ).first()
            before = int(row.qty) if row else 0
            self.stdout.write(
                f"账面 {before} -> 实盘 {options['actual']}（差额 "
                f"{options['actual'] - before:+d}，桶 "
                f"{field_of_state(quality, business)}）；dry-run 未落库"
            )
            return

        try:
            result = adjust_to_actual(
                tenant_id=tenant,
                bin_name=options["bin"],
                goods_code=options["goods"],
                actual_qty=options["actual"],
                reason=options["reason"],
                operator_id=options["operator"],
                warehouse_id=options["warehouse"],
            )
        except PreconditionFailed as exc:
            raise CommandError(f"调账被拒绝：{exc}") from exc

        if result["replayed"]:
            self.stdout.write(
                f"无需调整：账面已是 {result['before']}（幂等，未写流水）"
            )
            return

        self.stdout.write(
            f"ADJUSTED {options['bin']}/{options['goods']} "
            f"{result['before']} -> {result['after']}（差额 {result['diff']:+d}，"
            f"桶 {result['bucket']}）；原因：{options['reason']}；操作人：{options['operator']}"
        )
