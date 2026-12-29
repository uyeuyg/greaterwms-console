"""`manage.py seed_sim_company`：造一个"模拟企业仓"租户，用于没有真实业务数据时的实战演练。

它不是随手编的演示数据，而是**全部经真实接口走流程**造出来的状态：
- 主数据：1 仓 9 库位、5 个岗位员工、12 个 SKU、3 供应商、3 客户、字典；
- 入库：3 张已上架、1 张已到货待分拣、2 张在途（状态 1）；
- 出库：1 张已签收（POD 关单）、1 张已发运、1 张已拣待发、1 张分配后拣货中、
  1 张已下达待分配、1 张预订单草稿、1 张已取消；
- 回收站：1 张可恢复的空草稿、1 张有明细只能复制为新草稿的单；
- 留痕：2 条 AI 操作（移库、盘点调亏），可在控制台"日志"看到；
- 账：每一步走 HTTP 接口，所以计数/账本/派生天然一致（可用 reconcile_inventory 复核）。

可重复执行：租户已存在则直接跳过（不覆盖、不破坏）。
"""

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

TENANT_DEFAULT = "sim_co"

GOODS = [
    # code, desc, class, brand, color, shape, specs, origin, unit, supplier, price, cost, weight, volume
    ("M6-20-BZ", "外六角螺栓 M6×20 镀锌", "紧固件", "标准件", "银灰", "六角", "M6×20", "中国", "个", "S1", 0.80, 0.45, 0.008, 0.00002),
    ("M8-30-BZ", "外六角螺栓 M8×30 镀锌", "紧固件", "标准件", "银灰", "六角", "M8×30", "中国", "个", "S1", 1.20, 0.70, 0.016, 0.00003),
    ("M8-NUT", "六角螺母 M8 镀锌", "紧固件", "标准件", "银灰", "六角", "M8", "中国", "个", "S1", 0.35, 0.18, 0.005, 0.00001),
    ("W8-PLAIN", "平垫圈 8mm 镀锌", "紧固件", "标准件", "银灰", "圆", "8mm", "中国", "个", "S1", 0.12, 0.05, 0.002, 0.000005),
    ("BR-6204", "深沟球轴承 6204-2RS", "轴承", "HRB", "黑", "圆", "20×47×14", "中国", "套", "S2", 28.00, 19.00, 0.12, 0.00010),
    ("BR-6305", "深沟球轴承 6305-2Z", "轴承", "HRB", "黑", "圆", "25×62×17", "中国", "套", "S2", 42.00, 30.00, 0.23, 0.00018),
    ("MT-Y07-4", "三相异步电机 YE3 0.75kW 4极", "电机", "卧龙", "蓝", "圆柱", "0.75kW/4极", "中国", "台", "S3", 680.00, 540.00, 16.00, 0.03000),
    ("BL-B950", "三角带 B-950", "传动件", "三力士", "黑", "梯形", "B950", "中国", "条", "S3", 18.00, 11.00, 0.15, 0.00040),
    ("LU-46", "抗磨液压油 L-HM46 18L", "润滑油", "长城", "琥珀", "桶", "18L", "中国", "桶", "S3", 260.00, 210.00, 16.50, 0.02000),
    ("FL-XX-01", "液压油滤芯 100μm", "滤芯", "黎明", "白", "圆柱", "100μm", "中国", "只", "S3", 85.00, 60.00, 0.60, 0.00100),
    ("RL-24V", "中间继电器 24VDC 8脚", "电气", "正泰", "白", "方形", "24V/8脚", "中国", "只", "S3", 12.00, 7.50, 0.05, 0.00010),
    ("CB-3X25", "橡套电缆 3×2.5mm²", "电线电缆", "远东", "黑", "圆", "3×2.5", "中国", "米", "S3", 6.50, 5.00, 0.11, 0.00020),
]

SUPPLIERS = [
    ("S1", "华东紧固件有限公司", "上海", "上海市嘉定区马陆镇宝安公路 2188 号", "陈刚", "13800000001", 1),
    ("S2", "苏州精密轴承有限公司", "苏州", "江苏省苏州市工业园区星湖街 328 号", "周敏", "13800000002", 1),
    ("S3", "杭州机电配件商行", "杭州", "浙江省杭州市余杭区良渚街道物流路 66 号", "吴磊", "13800000003", 2),
]

CUSTOMERS = [
    ("C1", "宁波恒力装配有限公司", "宁波", "浙江省宁波市北仑区大碶街道工业路 18 号", "郑洁", "13900000001", 1),
    ("C2", "上海申远设备维修中心", "上海", "上海市闵行区莘庄工业区申南路 505 号", "孙涛", "13900000002", 1),
    ("C3", "昆山智造自动化有限公司", "昆山", "江苏省昆山市开发区前进东路 88 号", "陆燕", "13900000003", 2),
]

STAFFS = [
    ("张伟", "Manager"),
    ("李娜", "Inbound"),
    ("王强", "Outbound"),
    ("刘洋", "Outbound"),
    ("赵敏", "StockControl"),
]

BINS = [
    ("A-01", "M", "Normal"), ("A-02", "M", "Normal"), ("A-03", "M", "Normal"), ("A-04", "M", "Normal"),
    ("B-01", "M", "Normal"), ("B-02", "M", "Normal"), ("B-03", "M", "Normal"),
    ("C-01", "L", "Normal"), ("C-02", "L", "Normal"),
]


class Command(BaseCommand):
    help = "建一个『模拟企业仓』租户（真实流程造出各状态单据，可重复执行）"

    def add_arguments(self, parser):
        parser.add_argument("--tenant", default=TENANT_DEFAULT,
                            help=f"租户 id（默认 {TENANT_DEFAULT}）")

    def handle(self, *args, **options):
        from asn.models import AsnListModel
        from binproperty.models import ListModel as BinProperty
        from binset.models import ListModel as Bin
        from binsize.models import ListModel as BinSize
        from core.ai import chat as ai_chat
        from core.ai.inproc import InProcessHttp
        from core.ai.policy import register_agent
        from customer.models import ListModel as Customer
        from driver.models import ListModel as Driver
        from goods.models import ListModel as Goods
        from goodsunit.models import ListModel as GoodsUnit
        from staff.models import ListModel as Staff
        from stock.models import StockListModel
        from supplier.models import ListModel as Supplier
        from userprofile.models import Users
        from warehouse.models import ListModel as Warehouse

        T = options["tenant"].strip()
        if Users.objects.filter(openid=T).exists():
            self.stdout.write(self.style.WARNING(
                f"租户 {T} 已存在，跳过（不覆盖）。要重建请换 --tenant 名或用全新数据库。"))
            return

        # ---------- 1) 租户 / 员工 / 仓库 / 字典 ----------
        Users.objects.create(openid=T, name="华东精密机电有限公司（模拟）", appid="wx-sim",
                             t_code="t", ip="1")
        staff_ids = {}
        for name, stype in STAFFS:
            staff_ids[name] = Staff.objects.create(staff_name=name, staff_type=stype, openid=T).id
        mgr = staff_ids["张伟"]

        wh = Warehouse.objects.create(
            warehouse_name="上海松江一号仓", warehouse_city="上海",
            warehouse_address="上海市松江区新桥镇新飞路 1500 号", warehouse_contact="021-60000001",
            warehouse_manager="张伟", creater="系统", openid=T)

        GoodsUnit.objects.create(goods_unit="个", openid=T, creater="t")
        for app, field, vals in (
            ("goodsclass", "goods_class", ["紧固件", "轴承", "电机", "传动件", "润滑油", "滤芯", "电气", "电线电缆"]),
            ("goodsbrand", "goods_brand", ["标准件", "HRB", "卧龙", "三力士", "长城", "黎明", "正泰", "远东"]),
            ("goodscolor", "goods_color", ["银灰", "黑", "蓝", "琥珀", "白"]),
            ("goodsshape", "goods_shape", ["六角", "圆", "圆柱", "梯形", "桶", "方形"]),
            ("goodsspecs", "goods_specs", ["M6×20", "M8×30", "M8", "8mm", "20×47×14", "25×62×17",
                                           "0.75kW/4极", "B950", "18L", "100μm", "24V/8脚", "3×2.5"]),
            ("goodsorigin", "goods_origin", ["中国"]),
            ("binsize", "bin_size", ["M", "L"]),
            ("binproperty", "bin_property", ["Normal"]),
        ):
            mod = __import__(f"{app}.models", fromlist=["ListModel"])
            for val in vals:
                mod.ListModel.objects.create(openid=T, creater="t", **{field: val})

        for code, name, city, addr, contact, phone, level in SUPPLIERS:
            Supplier.objects.create(supplier_name=name, supplier_city=city, supplier_address=addr,
                                    supplier_contact=phone, supplier_manager=contact,
                                    supplier_level=level, creater="系统", openid=T)
        for code, name, city, addr, contact, phone, level in CUSTOMERS:
            Customer.objects.create(customer_name=name, customer_city=city, customer_address=addr,
                                    customer_contact=phone, customer_manager=contact,
                                    customer_level=level, creater="系统", openid=T)
        sup_name = {c: n for c, n, *_ in SUPPLIERS}
        cus_name = {c: n for c, n, *_ in CUSTOMERS}

        for (code, desc, klass, brand, color, shape, specs, origin, unit,
             sup, price, cost, weight, volume) in GOODS:
            Goods.objects.create(
                goods_code=code, goods_desc=desc, openid=T, creater="系统", bar_code="",
                goods_weight=weight, unit_volume=volume, goods_price=price, goods_cost=cost,
                goods_supplier=sup_name[sup], goods_unit=unit, goods_class=klass,
                goods_brand=brand, goods_color=color, goods_shape=shape,
                goods_specs=specs, goods_origin=origin)

        for bn, bs, bp in BINS:
            Bin.objects.create(bin_name=bn, bin_size=bs, bin_property=bp, creater="系统",
                               openid=T, bar_code="", empty_label=True)

        # 发运需要「司机」在主数据里存在（发运接口会校验）
        Driver.objects.create(driver_name="王强", license_plate="沪A·D5821",
                              contact="13600000001", creater="系统", openid=T)

        register_agent(tenant_id=T, agent_id="rules-v1", name="规则型 AI", full_access=True,
                       created_by=str(mgr))

        # ---------- 2) 走真实接口造业务状态 ----------
        http = InProcessHttp(T, str(mgr))

        def call(method, path, payload=None):
            st, body = http.request(method, path, payload)
            bad = st >= 400 or (isinstance(body, dict) and int(body.get("status_code") or 0) >= 400)
            if bad:
                raise CommandError(f"{method} {path} 失败：HTTP {st} {str(body)[:180]}")
            return body

        def asn_pk(code):
            rows = call("GET", f"/asn/list/?asn_code={code}&page=1&max_page=10").get("results") or []
            if not rows:
                raise CommandError(f"找不到入库单 {code}")
            return rows[0]["id"]

        def dn_pk(code):
            rows = call("GET", f"/dn/list/?dn_code={code}&page=1&max_page=10").get("results") or []
            if not rows:
                raise CommandError(f"找不到出库单 {code}")
            return rows[0]["id"]

        def asn_new(code, sup_code, lines):
            call("POST", f"/asn/list/?custom_asn={code}",
                 {"asn_code": code, "supplier": sup_name[sup_code], "bar_code": "", "creater": "系统"})
            call("POST", "/asn/detail/",
                 {"asn_code": code, "supplier": sup_name[sup_code],
                  "goods_code": [g for g, _ in lines], "goods_qty": [q for _, q in lines]})
            return asn_pk(code)

        def asn_receive(code):
            call("POST", f"/asn/preload/{asn_pk(code)}/", {})

        def asn_sorting(code):
            call("POST", f"/asn/presort/{asn_pk(code)}/", {})

        def asn_settle(code, sup_code, lines):
            call("PUT", "/asn/sorted/",
                 {"asn_code": code, "supplier": sup_name[sup_code],
                  "goodsData": [{"goods_code": g, "goods_actual_qty": q} for g, q in lines]})

        def asn_putaway(code, bin_name, lines):
            call("PUT", "/asn/movetobin/",
                 {"asn_code": code, "bin_name": bin_name,
                  "res_data": [{"goods_code": g, "qty": q} for g, q in lines]})

        def inbound_full(code, sup_code, bin_name, lines):
            asn_new(code, sup_code, lines)
            asn_receive(code)
            asn_sorting(code)
            asn_settle(code, sup_code, lines)
            asn_putaway(code, bin_name, lines)

        def dn_new(code, cus_code, lines):
            call("POST", f"/dn/list/?custom_dn={code}",
                 {"dn_code": code, "customer": cus_name[cus_code], "bar_code": "", "creater": "系统"})
            call("POST", "/dn/detail/",
                 {"dn_code": code, "customer": cus_name[cus_code],
                  "goods_code": [g for g, _ in lines], "goods_qty": [q for _, q in lines]})
            return dn_pk(code)

        def dn_release(code):
            call("POST", f"/dn/neworder/{dn_pk(code)}/", {})

        def dn_allocate(code):
            call("PUT", f"/dn/orderrelease/{dn_pk(code)}/", {})

        def dn_pick(code):
            pk = dn_pk(code)
            tasks = call("GET", f"/dn/pickinglist/{pk}/") or []
            gd = [{"goods_code": x["goods_code"], "bin_name": x["bin_name"],
                   "t_code": x["t_code"], "pick_qty": int(x.get("pick_qty") or 0)}
                  for x in tasks if isinstance(x, dict)]
            call("POST", f"/dn/picked/{pk}/", {"dn_code": code, "goodsData": gd})

        def dn_dispatch(code, driver):
            call("POST", f"/dn/dispatch/{dn_pk(code)}/", {"driver": driver})

        def dn_pod(code, lines):
            call("POST", f"/dn/pod/{dn_pk(code)}/",
                 {"goodsData": [{"goods_code": g, "delivery_actual_qty": q,
                                 "delivery_damage_qty": 0} for g, q in lines]})

        # --- 入库：3 张上架完成、1 张待分拣、2 张在途 ---
        inbound_full("ASN-2026-101", "S1", "A-01",
                     [("M6-20-BZ", 120), ("M8-30-BZ", 90), ("M8-NUT", 150), ("W8-PLAIN", 200)])
        inbound_full("ASN-2026-102", "S2", "B-01", [("BR-6204", 60), ("BR-6305", 40)])
        inbound_full("ASN-2026-103", "S3", "C-01", [("MT-Y07-4", 6), ("RL-24V", 40)])
        inbound_full("ASN-2026-104", "S3", "B-02", [("BL-B950", 25), ("FL-XX-01", 30), ("CB-3X25", 100)])
        inbound_full("ASN-2026-105", "S3", "C-02", [("LU-46", 8)])
        asn_new("ASN-2026-106", "S1", [("M6-20-BZ", 80), ("W8-PLAIN", 100)])
        asn_receive("ASN-2026-106")                          # 已到货，待分拣
        asn_new("ASN-2026-107", "S2", [("BR-6204", 24)])     # 在途
        asn_new("ASN-2026-108", "S3", [("MT-Y07-4", 2)])     # 在途

        # --- 出库：覆盖 6 种状态 + 1 张取消 ---
        dn_new("DN-2026-201", "C1", [("M6-20-BZ", 30), ("M8-NUT", 40)])
        dn_release("DN-2026-201"); dn_allocate("DN-2026-201"); dn_pick("DN-2026-201")
        dn_dispatch("DN-2026-201", "王强"); dn_pod("DN-2026-201", [("M6-20-BZ", 30), ("M8-NUT", 40)])

        dn_new("DN-2026-202", "C2", [("BR-6204", 10)])
        dn_release("DN-2026-202"); dn_allocate("DN-2026-202"); dn_pick("DN-2026-202")
        dn_dispatch("DN-2026-202", "王强")                    # 已发运，未签收

        dn_new("DN-2026-203", "C3", [("RL-24V", 12)])
        dn_release("DN-2026-203"); dn_allocate("DN-2026-203"); dn_pick("DN-2026-203")   # 已拣待发

        dn_new("DN-2026-204", "C1", [("BL-B950", 5)])
        dn_release("DN-2026-204"); dn_allocate("DN-2026-204")  # 拣货中

        dn_new("DN-2026-205", "C2", [("W8-PLAIN", 20)])
        dn_release("DN-2026-205")                              # 已下达，待分配

        dn_new("DN-2026-206", "C3", [("M8-30-BZ", 15)])        # 预订单草稿

        dn_new("DN-2026-207", "C1", [("LU-46", 1)])
        call("POST", f"/dn/cancel/{dn_pk('DN-2026-207')}/", {"reason": "客户计划变更，取消"})

        # --- AI 操作留痕：移库 + 盘点调亏（走同一套对话执行层）---
        r1 = ai_chat.execute(T, "rules-v1", str(mgr), "stock.move",
                             {"goods_code": "M6-20-BZ", "from_bin": "A-01", "to_bin": "A-02", "qty": 10},
                             client=http)
        r2 = ai_chat.execute(T, "rules-v1", str(mgr), "stock.adjust",
                             {"goods_code": "W8-PLAIN", "bin": "A-01", "actual_qty": 195,
                              "reason": "拣货破损 5 件，盘亏"}, client=http)
        if not (r1.get("ok") and r2.get("ok")):
            raise CommandError(f"AI 留痕演示失败：{r1.get('reply')} | {r2.get('reply')}")

        # --- 回收站：空草稿（可恢复） + 有明细（只能复制）---
        for code, with_line in (("ASN-2026-DEL1", False), ("ASN-2026-DEL2", True)):
            call("POST", f"/asn/list/?custom_asn={code}",
                 {"asn_code": code, "supplier": sup_name["S1"], "bar_code": "", "creater": "系统"})
            if with_line:
                call("POST", "/asn/detail/",
                     {"asn_code": code, "supplier": sup_name["S1"],
                      "goods_code": ["M8-NUT"], "goods_qty": [50]})
            call("DELETE", f"/asn/list/{asn_pk(code)}/")

        # ---------- 3) 收尾汇报 ----------
        n_docs = AsnListModel.objects.filter(openid=T, is_delete=False).count()
        self.stdout.write(self.style.SUCCESS(
            f"模拟企业仓已就绪：租户 {T}（华东精密机电有限公司·模拟）| 员工5 仓库1 库位9 商品12 "
            f"供应商3 客户3 入库单{n_docs}张 + 出库单7张（多种状态）+ 回收站2张 + AI留痕2条"))
        self.stdout.write(f"打开控制台：/ai/console/?token={T}")
        self.stdout.write(
            "复核账实：python manage.py reconcile_inventory --tenant " + T)
