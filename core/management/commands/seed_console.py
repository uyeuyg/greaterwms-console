"""`manage.py seed_console`：一键建一个带演示数据的租户，方便第一次打开控制台。

注意：`inventory` 已有 `seed_demo`（对账演练数据，含故意漂移），不能重名。

只做"让页面有东西看"的最小集：租户 demo、员工、仓库、字典、两个商品、两个库位、
G1 在库 5 件（账本/计数/库位明细一致）、AI 操作员 rules-v1（完全权限）。
可重复执行（幂等）。
"""

from django.core.management.base import BaseCommand
from django.utils import timezone


class Command(BaseCommand):
    help = "建一个演示租户（demo）并写入最小演示数据，用于第一次打开控制台"

    def handle(self, *args, **options):
        from asn.models import AsnListModel
        from binproperty.models import ListModel as BinProperty
        from binset.models import ListModel as Bin
        from binsize.models import ListModel as BinSize
        from core.ai.operator import AiOperator
        from core.ai.policy import register_agent
        from core.ai.inproc import InProcessHttp
        from customer.models import ListModel as Customer
        from goods.models import ListModel as Goods
        from goodsunit.models import ListModel as GoodsUnit
        from inventory.models import StockBalance
        from staff.models import ListModel as Staff
        from stock.models import StockBinModel, StockListModel
        from supplier.models import ListModel as Supplier
        from userprofile.models import Users
        from warehouse.models import ListModel as Warehouse

        T = "console"
        if not Users.objects.filter(openid=T).exists():
            Users.objects.create(openid=T, name="控制台演示", appid="wx-console", t_code="t", ip="1")
        staff = Staff.objects.filter(openid=T).first() or Staff.objects.create(
            staff_name="张三", staff_type="普通", openid=T)
        wh = Warehouse.objects.filter(openid=T).first()
        if wh is None:
            wh = Warehouse.objects.create(
                warehouse_name="一号仓", warehouse_city="上海", warehouse_address="演示路 1 号",
                warehouse_contact="13800000000", warehouse_manager="张三", creater="t", openid=T)
        if not GoodsUnit.objects.filter(openid=T).exists():
            GoodsUnit.objects.create(goods_unit="件", openid=T, creater="t")
        for app, field, val in (("goodsclass", "goods_class", "五金"),
                                ("goodsbrand", "goods_brand", "通用"),
                                ("goodscolor", "goods_color", "灰"),
                                ("goodsshape", "goods_shape", "圆"),
                                ("goodsspecs", "goods_specs", "M"),
                                ("goodsorigin", "goods_origin", "国产")):
            mod = __import__(f"{app}.models", fromlist=["ListModel"])
            if not mod.ListModel.objects.filter(openid=T).exists():
                mod.ListModel.objects.create(openid=T, creater="t", **{field: val})
        if not Supplier.objects.filter(openid=T).exists():
            Supplier.objects.create(supplier_name="S1", supplier_city="上海",
                                    supplier_address="演示路", supplier_contact="1",
                                    supplier_manager="张三", supplier_level=1,
                                    creater="t", openid=T)
        if not Customer.objects.filter(openid=T).exists():
            Customer.objects.create(customer_name="C1", customer_city="上海",
                                    customer_address="演示路", customer_contact="1",
                                    customer_manager="张三", customer_level=1,
                                    creater="t", openid=T)
        goods_map = {}
        for code, desc, price in (("G1", "螺丝", 10), ("G2", "垫片", 5)):
            g = Goods.objects.filter(openid=T, goods_code=code).first()
            if g is None:
                g = Goods.objects.create(
                    goods_code=code, goods_desc=desc, openid=T, creater="t", bar_code="",
                    goods_weight=1, unit_volume=1, goods_price=price, goods_cost=price - 2,
                    goods_supplier="S1", goods_unit="件", goods_class="五金",
                    goods_brand="通用", goods_color="灰", goods_shape="圆",
                    goods_specs="M", goods_origin="国产")
            goods_map[code] = g
        if not BinSize.objects.filter(openid=T).exists():
            BinSize.objects.create(bin_size="M", openid=T, creater="t")
        if not BinProperty.objects.filter(openid=T).exists():
            BinProperty.objects.create(bin_property="Normal", openid=T, creater="t")
        bins = {}
        for bn in ("A-01", "B-01"):
            b = Bin.objects.filter(openid=T, bin_name=bn).first()
            if b is None:
                b = Bin.objects.create(bin_name=bn, bin_size="M", bin_property="Normal",
                                       creater="t", openid=T, bar_code="", empty_label=True)
            bins[bn] = b
        g1 = StockListModel.objects.filter(openid=T, goods_code="G1").first()
        if g1 is None:
            StockListModel.objects.create(goods_code="G1", goods_desc="螺丝", openid=T,
                                          goods_qty=5, onhand_stock=5, can_order_stock=5)
        if not StockListModel.objects.filter(openid=T, goods_code="G2").exists():
            StockListModel.objects.create(goods_code="G2", goods_desc="垫片", openid=T)
        if not StockBalance.objects.filter(tenant_id=T, bin_id=bins["A-01"].id,
                                           sku_id=goods_map["G1"].id).exists():
            StockBalance.objects.create(tenant_id=T, warehouse_id=wh.id,
                                        bin_id=bins["A-01"].id, sku_id=goods_map["G1"].id,
                                        batch_id=None, quality_state="GOOD",
                                        business_state="FREE", qty=5)
        if not StockBinModel.objects.filter(openid=T, bin_name="A-01", goods_code="G1").exists():
            StockBinModel.objects.create(openid=T, bin_name="A-01", goods_code="G1",
                                         goods_desc="螺丝", goods_qty=5, bin_size="M",
                                         bin_property="Normal", t_code="t",
                                         create_time=timezone.now())
        register_agent(tenant_id=T, agent_id="rules-v1", name="规则型 AI", full_access=True,
                       created_by=str(staff.id))

        # 一张草稿入库单（走接口建，带明细）
        if not AsnListModel.objects.filter(openid=T, asn_code="ASN-CONSOLE-1").exists():
            ai = AiOperator(client=InProcessHttp(T, str(staff.id)), tenant_id=T,
                            agent_id="rules-v1", staff_id=staff.id)
            ai.create_asn({"asn_code": "ASN-CONSOLE-1", "supplier": "S1", "asn_status": 1,
                           "bar_code": "x", "creater": "演示"}, custom_code="ASN-CONSOLE-1")
            ai.add_lines({"asn_code": "ASN-CONSOLE-1", "supplier": "S1",
                          "goods_code": ["G1"], "goods_qty": [3]})
        self.stdout.write(self.style.SUCCESS(
            "演示租户 console 已就绪。打开控制台：/ai/console/?token=console"))
