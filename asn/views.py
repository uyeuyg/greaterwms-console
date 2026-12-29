from rest_framework import viewsets
from .models import AsnListModel, AsnDetailModel
from . import serializers
from .page import MyPageNumberPaginationASNList
from utils.page import MyPageNumberPagination
from utils.datasolve import sumOfList, transportation_calculate
from utils.fbmsg import FBMsg
from utils.md5 import Md5
from rest_framework.filters import OrderingFilter
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.response import Response
from .filter import AsnListFilter, AsnDetailFilter
from rest_framework.exceptions import APIException
from supplier.models import ListModel as supplier
from warehouse.models import ListModel as warehouse
from goods.models import ListModel as goods
from payment.models import TransportationFeeListModel as transportation
from stock.models import StockListModel as stocklist
from stock.models import StockBinModel as stockbin
from binset.models import ListModel as binset
from scanner.models import ListModel as scanner
from cyclecount.models import QTYRecorder as qtychangerecorder
from cyclecount.models import CyclecountModeDayModel as cyclecount
from django.db.models import Q
from django.db.models import Sum
from .serializers import FileListRenderSerializer, FileDetailRenderSerializer
from .services.sorting import apply_sorting
from .services.putaway import putaway_lines
from .services.inbound_ledger import (
    record_arrive,
    record_cancel,
    record_order,
    record_sort_start,
)
from django.http import StreamingHttpResponse
from django.utils import timezone
from .files import FileListRenderCN, FileListRenderEN, FileDetailRenderCN, FileDetailRenderEN
from rest_framework.settings import api_settings
from dateutil.relativedelta import relativedelta
from staff.models import ListModel as staff
from django.db import transaction
from core.api import DomainAPIException, payload_for_audit, resolve_operator, staff_name_of
from core.services import apply_transition
from core.services.doc_number import next_doc_code
from stock.services.counters import adjust_counters
from domain.errors import DomainError, PermissionDenied, PreconditionFailed

class AsnListViewSet(viewsets.ModelViewSet):
    """
        retrieve:
            Response a data list（get）
        list:
            Response a data list（all）
        create:
            Create a data line（post）

        delete:
            Delete a data line（delete)

    """
    pagination_class = MyPageNumberPaginationASNList
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = AsnListFilter

    def get_project(self):
        try:
            id = self.kwargs.get('pk')
            return id
        except:
            return None

    def get_queryset(self):
        id = self.get_project()
        if self.request.user:
            empty_qs = AsnListModel.objects.filter(Q(openid=self.request.auth.openid, asn_status=1, is_delete=False) & Q(supplier=''))
            cur_date = timezone.now()
            date_check = relativedelta(day=1)
            if len(empty_qs) > 0:
                for i in range(len(empty_qs)):
                    if empty_qs[i].create_time <= cur_date - date_check:
                        empty_qs[i].delete()
            if id is None:
                return AsnListModel.objects.filter(Q(openid=self.request.auth.openid, is_delete=False) & ~Q(supplier=''))
            else:
                return AsnListModel.objects.filter(Q(openid=self.request.auth.openid, id=id, is_delete=False) & ~Q(supplier=''))
        else:
            return AsnListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['list', 'retrieve', 'destroy']:
            return serializers.ASNListGetSerializer
        elif self.action in ['create']:
            return serializers.ASNListPostSerializer
        elif self.action in ['update']:
            return serializers.ASNListUpdateSerializer
        elif self.action in ['partial_update']:
            return serializers.ASNListPartialUpdateSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    def notice_lang(self):
        return FBMsg(self.request.META.get('HTTP_LANGUAGE'))

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        data = self.request.data
        data['openid'] = self.request.auth.openid
        custom_asn = self.request.GET.get('custom_asn', '')
        if custom_asn:
            data['asn_code'] = custom_asn
        else:
            # 统一走分配器：有锁、不重号、从存量最大号往后接。
            # 原来的"读末号 +1"在并发下会撞号，而明细按单号字符串关联，撞号即串单。
            data['asn_code'] = next_doc_code(self.request.auth.openid, "ASN")
        data['bar_code'] = Md5.md5(data['asn_code'])
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        scanner.objects.create(openid=self.request.auth.openid, mode="ASN", code=data['asn_code'], bar_code=data['bar_code'])
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=200, headers=headers)

    @transaction.atomic
    def destroy(self, request, pk):
        qs = self.get_object()
        if qs.openid != self.request.auth.openid:
            raise APIException({"detail": "Cannot delete data which not yours"})
        else:
            if qs.asn_status == 1:
                qs.is_delete = True
                asn_detail_list = AsnDetailModel.objects.filter(openid=self.request.auth.openid, asn_code=qs.asn_code,
                                              asn_status=1, is_delete=False)
                for i in range(len(asn_detail_list)):
                    # 走统一入口：缺行能建、变负报错，不再因 None 抛 500
                    adjust_counters(
                        tenant_id=str(self.request.auth.openid),
                        goods_code=str(asn_detail_list[i].goods_code),
                        goods_qty=-int(asn_detail_list[i].goods_qty),
                        asn_stock=-int(asn_detail_list[i].goods_qty),
                    )
                    # 账本双写：取消即在途退回外部
                    record_cancel(
                        tenant_id=str(self.request.auth.openid),
                        goods_code=str(asn_detail_list[i].goods_code),
                        qty=int(asn_detail_list[i].goods_qty),
                        doc_no=str(asn_detail_list[i].asn_code),
                        line_no=int(asn_detail_list[i].id),
                        operator_id=resolve_operator(request),
                    )
                asn_detail_list.update(is_delete=True)
                qs.save()
                serializer = self.get_serializer(qs, many=False)
                headers = self.get_success_headers(serializer.data)
                return Response(serializer.data, status=200, headers=headers)
            else:
                raise APIException({"detail": "This ASN Status Is Not '1'"})

class AsnDetailViewSet(viewsets.ModelViewSet):
    """
        retrieve:
            Response a data list（get）

        list:
            Response a data list（all）

        create:
            Create a data line（post）

        update:
            Update a data（put：update）
    """
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = AsnDetailFilter

    def get_project(self):
        try:
            id = self.kwargs.get('pk')
            return id
        except:
            return None

    def get_queryset(self):
        id = self.get_project()
        if self.request.user:
            if id is None:
                return AsnDetailModel.objects.filter(openid=self.request.auth.openid, is_delete=False)
            else:
                return AsnDetailModel.objects.filter(openid=self.request.auth.openid, id=id, is_delete=False)
        else:
            return AsnDetailModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['list', 'retrieve']:
            return serializers.ASNDetailGetSerializer
        elif self.action in ['create']:
            return serializers.ASNDetailPostSerializer
        elif self.action in ['update']:
            return serializers.ASNDetailUpdateSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        data = self.request.data
        if AsnListModel.objects.filter(openid=self.request.auth.openid, asn_code=str(data['asn_code']), is_delete=False).exists():
            # 明细只在草稿(1)可加：单据已确认/到货/分拣后再加行，
            # 这行永远不会被收，却已经计入了在途与总持有量。
            asn_doc = AsnListModel.objects.filter(
                openid=self.request.auth.openid, asn_code=str(data['asn_code']),
                is_delete=False,
            ).first()
            if asn_doc is not None and int(asn_doc.asn_status) != 1:
                raise APIException({
                    "detail": f"单据状态为 {asn_doc.asn_status}，只有草稿可以加明细；"
                              "如需追加到货，请新建入库单",
                })
            if supplier.objects.filter(openid=self.request.auth.openid, supplier_name=str(data['supplier']), is_delete=False).exists():
                staff_name = staff.objects.filter(openid=self.request.auth.openid, id=self.request.META.get('HTTP_OPERATOR')).first().staff_name
                for i in range(len(data['goods_code'])):
                    check_data = {
                        'openid': self.request.auth.openid,
                        'asn_code': str(data['asn_code']),
                        'supplier': str(data['supplier']),
                        'goods_code': str(data['goods_code'][i]),
                        'goods_qty': int(data['goods_qty'][i]),
                        'creater': str(staff_name)
                    }
                    serializer = self.get_serializer(data=check_data)
                    serializer.is_valid(raise_exception=True)
                post_data_list = []
                weight_list = []
                volume_list = []
                cost_list = []
                for j in range(len(data['goods_code'])):
                    goods_detail = goods.objects.filter(openid=self.request.auth.openid,
                                                        goods_code=str(data['goods_code'][j]),
                                                        is_delete=False).first()
                    goods_weight = round(goods_detail.goods_weight * int(data['goods_qty'][j]) / 1000, 4)
                    goods_volume = round(goods_detail.unit_volume * int(data['goods_qty'][j]), 4)
                    goods_cost = round(goods_detail.goods_cost * int(data['goods_qty'][j]), 2)
                    # 统一入口：缺行会创建、结果为负报错（详见 02-stock-ledger 过渡期清单）
                    adjust_counters(
                        tenant_id=str(self.request.auth.openid),
                        goods_code=str(data['goods_code'][j]),
                        goods_desc=goods_detail.goods_desc,
                        goods_qty=int(data['goods_qty'][j]),
                        asn_stock=int(data['goods_qty'][j]),
                    )
                    # 账本双写：建单即在途（旧流程只动计数桶，账本会留空）
                    record_order(
                        tenant_id=str(self.request.auth.openid),
                        goods_code=str(data['goods_code'][j]),
                        qty=int(data['goods_qty'][j]),
                        doc_no=str(data['asn_code']),
                        line_no=j + 1,
                        operator_id=resolve_operator(request),
                    )
                    post_data = AsnDetailModel(openid=self.request.auth.openid,
                                               asn_code=str(data['asn_code']),
                                               supplier=str(data['supplier']),
                                               goods_code=str(data['goods_code'][j]),
                                               goods_desc=str(goods_detail.goods_desc),
                                               goods_qty=int(data['goods_qty'][j]),
                                               goods_weight=goods_weight,
                                               goods_volume=goods_volume,
                                               goods_cost=goods_cost,
                                               creater=str(staff_name))
                    post_data_list.append(post_data)
                    weight_list.append(goods_weight)
                    volume_list.append(goods_volume)
                    cost_list.append(goods_cost)
                total_weight = sumOfList(weight_list, len(weight_list))
                total_volume = sumOfList(volume_list, len(volume_list))
                total_cost = sumOfList(cost_list, len(cost_list))
                supplier_city = supplier.objects.filter(openid=self.request.auth.openid,
                                                        supplier_name=str(data['supplier']),
                                                        is_delete=False).first().supplier_city
                warehouse_city = warehouse.objects.filter(openid=self.request.auth.openid).first().warehouse_city
                transportation_fee = transportation.objects.filter(
                    Q(openid=self.request.auth.openid, send_city__icontains=supplier_city, receiver_city__icontains=warehouse_city,
                      is_delete=False) | Q(openid='init_data', send_city__icontains=supplier_city, receiver_city__icontains=warehouse_city,
                                           is_delete=False))
                transportation_res = {
                    "detail": []
                }
                if len(transportation_fee) >= 1:
                    transportation_list = []
                    for k in range(len(transportation_fee)):
                        transportation_cost = transportation_calculate(total_weight,
                                                                       total_volume,
                                                                       transportation_fee[k].weight_fee,
                                                                       transportation_fee[k].volume_fee,
                                                                       transportation_fee[k].min_payment)
                        transportation_detail = {
                            "transportation_supplier": transportation_fee[k].transportation_supplier,
                            "transportation_cost": transportation_cost
                        }
                        transportation_list.append(transportation_detail)
                    transportation_res['detail'] = transportation_list
                AsnDetailModel.objects.bulk_create(post_data_list, batch_size=100)
                check_data = AsnDetailModel.objects.filter(openid=self.request.auth.openid, asn_code=data['asn_code'], is_delete=False)
                for k in range(len(check_data)):
                    res_check_data = check_data.filter(goods_code=check_data[k].goods_code)
                    if res_check_data.count() > 1:
                        combine_qty = []
                        conbine_weight = []
                        conbine_volume = []
                        conbine_cost = []
                        for z in range(len(res_check_data)):
                            combine_qty.append(res_check_data[z].goods_qty)
                            conbine_weight.append(res_check_data[z].goods_weight)
                            conbine_volume.append(res_check_data[z].goods_volume)
                            conbine_cost.append(res_check_data[z].goods_cost)
                            res_check_data[z].delete()
                        AsnDetailModel.objects.create(openid=self.request.auth.openid,
                                                      asn_code=str(data['asn_code']),
                                                      supplier=str(data['supplier']),
                                                      goods_code=str(check_data[k].goods_code),
                                                      goods_desc=str(check_data[k].goods_desc),
                                                      goods_qty=sumOfList(combine_qty, len(combine_qty)),
                                                      goods_weight=sumOfList(conbine_weight, len(conbine_weight)),
                                                      goods_volume=sumOfList(conbine_volume, len(conbine_volume)),
                                                      goods_cost=sumOfList(conbine_cost, len(conbine_cost)),
                                                      creater=str(staff_name))
                AsnListModel.objects.filter(openid=self.request.auth.openid, asn_code=str(data['asn_code'])).update(
                    supplier=str(data['supplier']), total_weight=total_weight, total_volume=total_volume,
                    total_cost=total_cost, transportation_fee=transportation_res)
                return Response({"detail": "success"}, status=200)
            else:
                raise APIException({"detail": "Supplier does not exists"})
        else:
            raise APIException({"detail": "ASN Code does not exists"})

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        data = self.request.data
        if AsnListModel.objects.filter(openid=self.request.auth.openid, asn_code=str(data['asn_code']),
                                       asn_status=1, is_delete=False).exists():
            if supplier.objects.filter(openid=self.request.auth.openid, supplier_name=str(data['supplier']),
                                       is_delete=False).exists():
                staff_name = staff.objects.filter(openid=self.request.auth.openid,
                                                  id=self.request.META.get('HTTP_OPERATOR')).first().staff_name
                for i in range(len(data['goods_code'])):
                    check_data = {
                        'openid': self.request.auth.openid,
                        'asn_code': str(data['asn_code']),
                        'supplier': str(data['supplier']),
                        'goods_code': str(data['goods_code'][i]),
                        'goods_qty': int(data['goods_qty'][i]),
                        'creater': str(staff_name)
                    }
                    serializer = self.get_serializer(data=check_data)
                    serializer.is_valid(raise_exception=True)
                asn_detail_list = AsnDetailModel.objects.filter(openid=self.request.auth.openid,
                                                                asn_code=str(data['asn_code']), is_delete=False)
                for v in range(len(asn_detail_list)):
                    # 旧实现在这里把负数截断为 0；改为统一入口后，数据不一致会直接报错，
                    # 而不是被抹平成一个看起来正常的 0。
                    adjust_counters(
                        tenant_id=str(self.request.auth.openid),
                        goods_code=str(asn_detail_list[v].goods_code),
                        goods_qty=-int(asn_detail_list[v].goods_qty),
                        asn_stock=-int(asn_detail_list[v].goods_qty),
                    )
                    # 账本双写：取消即在途退回外部
                    record_cancel(
                        tenant_id=str(self.request.auth.openid),
                        goods_code=str(asn_detail_list[v].goods_code),
                        qty=int(asn_detail_list[v].goods_qty),
                        doc_no=str(asn_detail_list[v].asn_code),
                        line_no=int(asn_detail_list[v].id),
                        operator_id=resolve_operator(request),
                    )
                    asn_detail_list[v].is_delete = True
                    asn_detail_list[v].save()
                post_data_list = []
                weight_list = []
                volume_list = []
                for j in range(len(data['goods_code'])):
                    goods_detail = goods.objects.filter(openid=self.request.auth.openid,
                                                        goods_code=str(data['goods_code'][j]),
                                                        is_delete=False).first()
                    goods_weight = round(goods_detail.goods_weight * int(data['goods_qty'][j]) / 1000, 4)
                    goods_volume = round(goods_detail.unit_volume * int(data['goods_qty'][j]), 4)
                    goods_cost = round(goods_detail.goods_cost * int(data['goods_qty'][j]), 2)
                    # 统一入口：缺行会创建、结果为负报错（详见 02-stock-ledger 过渡期清单）
                    adjust_counters(
                        tenant_id=str(self.request.auth.openid),
                        goods_code=str(data['goods_code'][j]),
                        goods_desc=goods_detail.goods_desc,
                        goods_qty=int(data['goods_qty'][j]),
                        asn_stock=int(data['goods_qty'][j]),
                    )
                    post_data = AsnDetailModel(openid=self.request.auth.openid,
                                               asn_code=str(data['asn_code']),
                                               supplier=str(data['supplier']),
                                               goods_code=str(data['goods_code'][j]),
                                               goods_desc=str(goods_detail.goods_desc),
                                               goods_qty=int(data['goods_qty'][j]),
                                               goods_weight=goods_weight,
                                               goods_volume=goods_volume,
                                               creater=str(staff_name))
                    post_data_list.append(post_data)
                    weight_list.append(goods_weight)
                    volume_list.append(goods_volume)
                total_weight = sumOfList(weight_list, len(weight_list))
                total_volume = sumOfList(volume_list, len(volume_list))
                supplier_city = supplier.objects.filter(openid=self.request.auth.openid,
                                                        supplier_name=str(data['supplier']),
                                                        is_delete=False).first().supplier_city
                warehouse_city = warehouse.objects.filter(openid=self.request.auth.openid).first().warehouse_city
                transportation_fee = transportation.objects.filter(
                    Q(openid=self.request.auth.openid, send_city__icontains=supplier_city,
                      receiver_city__icontains=warehouse_city,
                      is_delete=False) | Q(openid='init_data', send_city__icontains=supplier_city,
                                           receiver_city__icontains=warehouse_city,
                                           is_delete=False))
                transportation_res = {
                    "detail": []
                }
                if len(transportation_fee) >= 1:
                    transportation_list = []
                    for k in range(len(transportation_fee)):
                        transportation_cost = transportation_calculate(total_weight,
                                                                       total_volume,
                                                                       transportation_fee[k].weight_fee,
                                                                       transportation_fee[k].volume_fee,
                                                                       transportation_fee[k].min_payment)
                        transportation_detail = {
                            "transportation_supplier": transportation_fee[k].transportation_supplier,
                            "transportation_cost": transportation_cost
                        }
                        transportation_list.append(transportation_detail)
                    transportation_res['detail'] = transportation_list
                AsnDetailModel.objects.bulk_create(post_data_list, batch_size=100)
                check_data = AsnDetailModel.objects.filter(openid=self.request.auth.openid, asn_code=data['asn_code'], is_delete=False)
                for k in range(len(check_data)):
                    res_check_data = check_data.filter(goods_code=check_data[k].goods_code)
                    if res_check_data.count() > 1:
                        combine_qty = []
                        conbine_weight = []
                        conbine_volume = []
                        conbine_cost = []
                        for z in range(len(res_check_data)):
                            combine_qty.append(res_check_data[z].goods_qty)
                            conbine_weight.append(res_check_data[z].goods_weight)
                            conbine_volume.append(res_check_data[z].goods_volume)
                            conbine_cost.append(res_check_data[z].goods_cost)
                            res_check_data[z].delete()
                        AsnDetailModel.objects.create(openid=self.request.auth.openid,
                                                      asn_code=str(data['asn_code']),
                                                      supplier=str(data['supplier']),
                                                      goods_code=str(check_data[k].goods_code),
                                                      goods_desc=str(check_data[k].goods_desc),
                                                      goods_qty=sumOfList(combine_qty, len(combine_qty)),
                                                      goods_weight=sumOfList(conbine_weight, len(conbine_weight)),
                                                      goods_volume=sumOfList(conbine_volume, len(conbine_volume)),
                                                      goods_cost=sumOfList(conbine_cost, len(conbine_cost)),
                                                      creater=str(staff_name))
                AsnListModel.objects.filter(openid=self.request.auth.openid, asn_code=str(data['asn_code'])).update(
                    supplier=str(data['supplier']), total_weight=total_weight, total_volume=total_volume,
                    transportation_fee=transportation_res)
                return Response({"detail": "success"}, status=200)
            else:
                raise APIException({"detail": "Supplier does not exists"})
        else:
            raise APIException({"detail": "This ASN Status Is Not 1"})

class AsnViewPrintViewSet(viewsets.ModelViewSet):
    """
        retrieve:
            Response a data list（get）
    """
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = AsnListFilter

    def get_project(self):
        try:
            id = self.kwargs.get('pk')
            return id
        except:
            return None

    def get_queryset(self):
        id = self.get_project()
        if self.request.user:
            if id is None:
                return AsnListModel.objects.filter(openid=self.request.auth.openid, is_delete=False)
            else:
                return AsnListModel.objects.filter(openid=self.request.auth.openid, id=id, is_delete=False)
        else:
            return AsnListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['retrieve']:
            return serializers.ASNDetailGetSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    def retrieve(self, request, pk):
        qs = self.get_object()
        if qs.openid != self.request.auth.openid:
            raise APIException({"detail": "Cannot update data which not yours"})
        else:
            context = {}
            asn_detail_list = AsnDetailModel.objects.filter(openid=self.request.auth.openid,
                                                            asn_code=qs.asn_code,
                                                            is_delete=False)
            asn_detail = serializers.ASNDetailGetSerializer(asn_detail_list, many=True)
            supplier_detail = supplier.objects.filter(openid=self.request.auth.openid,
                                                            supplier_name=qs.supplier).first()
            warehouse_detail = warehouse.objects.filter(openid=self.request.auth.openid,).first()
            context['asn_detail'] = asn_detail.data
            context['supplier_detail'] = {
                "supplier_name": supplier_detail.supplier_name,
                "supplier_city": supplier_detail.supplier_city,
                "supplier_address": supplier_detail.supplier_address,
                "supplier_contact": supplier_detail.supplier_contact
            }
            context['warehouse_detail'] = {
                "warehouse_name": warehouse_detail.warehouse_name,
                "warehouse_city": warehouse_detail.warehouse_city,
                "warehouse_address": warehouse_detail.warehouse_address,
                "warehouse_contact": warehouse_detail.warehouse_contact
            }
        return Response(context, status=200)

class AsnPreLoadViewSet(viewsets.ModelViewSet):
    """
        retrieve:
            Response a data list（get）
    """
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = AsnListFilter

    def get_project(self):
        try:
            id = self.kwargs.get('pk')
            return id
        except:
            return None

    def get_queryset(self):
        id = self.get_project()
        if self.request.user:
            if id is None:
                return AsnListModel.objects.filter(openid=self.request.auth.openid, is_delete=False)
            else:
                return AsnListModel.objects.filter(openid=self.request.auth.openid, id=id, is_delete=False)
        else:
            return AsnListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['create']:
            return serializers.ASNListPartialUpdateSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    def create(self, request, pk):
        qs = self.get_object()
        if qs.openid != self.request.auth.openid:
            raise DomainAPIException(PermissionDenied("Cannot operate data which is not yours"))
        try:
            with transaction.atomic():
                def _require_details():
                    if not AsnDetailModel.objects.filter(
                        openid=self.request.auth.openid,
                        asn_code=qs.asn_code,
                        asn_status=1,
                        is_delete=False,
                    ).exists():
                        raise PreconditionFailed("Please Enter The ASN Detail")

                # 状态迁移交给领域层判定与审计；重复确认会在这里抛 409，而不是靠 if 分支兜。
                # 明细校验作为 precondition 传入：先判状态、再判业务前置，避免把 409 掩盖成 422。
                apply_transition(
                    doc_model=AsnListModel,
                    pk=qs.pk,
                    doc_no=qs.asn_code,
                    event="confirm",
                    operator_id=resolve_operator(request),
                    state_field="asn_status",
                    payload=payload_for_audit(request),
                    doc_type="asn",
                    precondition=_require_details,
                )

                detail_qs = AsnDetailModel.objects.filter(
                    openid=self.request.auth.openid,
                    asn_code=qs.asn_code,
                    asn_status=1,
                    is_delete=False,
                )

                for detail in list(detail_qs):
                    stock = stocklist.objects.select_for_update().filter(
                        openid=self.request.auth.openid,
                        goods_code=str(detail.goods_code),
                    ).first()
                    if stock is None:
                        raise PreconditionFailed(
                            f"库存记录不存在: {detail.goods_code}"
                        )
                    moved = int(detail.goods_qty)
                    if int(stock.asn_stock) - moved < 0:
                        # 旧实现把负数截断为 0，等于把账错抹平；这里改为拒绝
                        raise PreconditionFailed(
                            f"ASN 可用量不足: {detail.goods_code} "
                            f"当前 {stock.asn_stock}, 需要 {moved}"
                        )
                    # 走统一入口：白名单字段、变负报错（前置校验只为给出更友好的提示）
                    adjust_counters(
                        tenant_id=str(self.request.auth.openid),
                        goods_code=str(detail.goods_code),
                        asn_stock=-moved, pre_load_stock=moved,
                    )
                    # 账本双写：在途 -> 待卸
                    record_arrive(
                        tenant_id=str(self.request.auth.openid),
                        goods_code=str(detail.goods_code),
                        qty=moved,
                        doc_no=str(detail.asn_code),
                        line_no=int(detail.id),
                        operator_id=resolve_operator(request),
                    )

                detail_qs.update(asn_status=2)
        except DomainError as exc:
            raise DomainAPIException(exc) from exc

        qs.refresh_from_db()
        serializer = self.get_serializer(qs, many=False)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=200, headers=headers)

class AsnPreSortViewSet(viewsets.ModelViewSet):
    """
        retrieve:
            Response a data list（get）
    """
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = AsnListFilter

    def get_project(self):
        try:
            id = self.kwargs.get('pk')
            return id
        except:
            return None

    def get_queryset(self):
        id = self.get_project()
        if self.request.user:
            if id is None:
                return AsnListModel.objects.filter(openid=self.request.auth.openid, is_delete=False)
            else:
                return AsnListModel.objects.filter(openid=self.request.auth.openid, id=id, is_delete=False)
        else:
            return AsnListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['create']:
            return serializers.ASNListUpdateSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    def create(self, request, pk):
        qs = self.get_object()
        if qs.openid != self.request.auth.openid:
            raise DomainAPIException(PermissionDenied("Cannot operate data which is not yours"))
        try:
            with transaction.atomic():
                def _require_details():
                    if not AsnDetailModel.objects.filter(
                        openid=self.request.auth.openid,
                        asn_code=qs.asn_code,
                        asn_status=2,
                        is_delete=False,
                    ).exists():
                        raise PreconditionFailed("ASN 无待分拣明细")

                # 状态 2 -> 3：货物已到、进入分拣准备。事件名用业务事实 arrive，
                # 路径 presort 是历史命名，不改 URL。
                apply_transition(
                    doc_model=AsnListModel,
                    pk=qs.pk,
                    doc_no=qs.asn_code,
                    event="arrive",
                    operator_id=resolve_operator(request),
                    state_field="asn_status",
                    payload=payload_for_audit(request),
                    doc_type="asn",
                    precondition=_require_details,
                )

                detail_qs = AsnDetailModel.objects.filter(
                    openid=self.request.auth.openid,
                    asn_code=qs.asn_code,
                    asn_status=2,
                    is_delete=False,
                )

                for detail in list(detail_qs):
                    stock = stocklist.objects.select_for_update().filter(
                        openid=self.request.auth.openid,
                        goods_code=str(detail.goods_code),
                    ).first()
                    if stock is None:
                        raise PreconditionFailed(f"库存记录不存在: {detail.goods_code}")
                    moved = int(detail.goods_qty)
                    if int(stock.pre_load_stock) - moved < 0:
                        raise PreconditionFailed(
                            f"待装库存不足: {detail.goods_code} "
                            f"当前 {stock.pre_load_stock}, 需要 {moved}"
                        )
                    adjust_counters(
                        tenant_id=str(self.request.auth.openid),
                        goods_code=str(detail.goods_code),
                        pre_load_stock=-moved, pre_sort_stock=moved,
                    )
                    # 账本双写：待卸 -> 待分拣
                    record_sort_start(
                        tenant_id=str(self.request.auth.openid),
                        goods_code=str(detail.goods_code),
                        qty=moved,
                        doc_no=str(detail.asn_code),
                        line_no=int(detail.id),
                        operator_id=resolve_operator(request),
                    )

                detail_qs.update(asn_status=3)
        except DomainError as exc:
            raise DomainAPIException(exc) from exc

        qs.refresh_from_db()
        serializer = self.get_serializer(qs, many=False)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=200, headers=headers)

class AsnSortedViewSet(viewsets.ModelViewSet):
    """
        create:
            Finish Sorted

        update:
            All Sorted
    """
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = AsnListFilter

    def get_project(self):
        try:
            id = self.kwargs.get('pk')
            return id
        except:
            return None

    def get_queryset(self):
        id = self.get_project()
        if self.request.user:
            if id is None:
                return AsnListModel.objects.filter(openid=self.request.auth.openid, is_delete=False)
            else:
                return AsnListModel.objects.filter(openid=self.request.auth.openid, id=id, is_delete=False)
        else:
            return AsnListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['create', 'update']:
            return serializers.ASNSortedPostSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    def create(self, request, pk):
        qs = self.get_object()
        if qs.openid != self.request.auth.openid:
            raise DomainAPIException(PermissionDenied("Cannot operate data which is not yours"))
        return self._finish_sorted(request, qs)

    def update(self, request, *args, **kwargs):
        # 历史行为：按 URL 的 pk 与 body 的 asn_code 双重定位；两者必须指向同一张单。
        # create 只用 pk 并额外按 supplier/asn_status=3 过滤明细，两边不对称（诊断 D14）。
        data = self.request.data
        asn_code = str(data.get('asn_code') or '')
        qs = self.get_queryset().filter(asn_code=asn_code).first()
        if qs is None:
            raise DomainAPIException(PreconditionFailed(f"ASN 不存在: {asn_code}"))
        return self._finish_sorted(request, qs)

    def _finish_sorted(self, request, qs):
        data = request.data
        lines = data.get('goodsData') or []
        supplier = data.get('supplier')
        try:
            with transaction.atomic():
                def _require_lines():
                    if not lines:
                        raise PreconditionFailed("无分拣明细")

                # 状态 3 -> 4：分拣完成。先判状态，再判前置，顺序与其它动作一致。
                apply_transition(
                    doc_model=AsnListModel,
                    pk=qs.pk,
                    doc_no=qs.asn_code,
                    event="sort",
                    operator_id=resolve_operator(request),
                    state_field="asn_status",
                    payload=payload_for_audit(request),
                    doc_type="asn",
                    precondition=_require_lines,
                )
                qs.refresh_from_db()

                apply_sorting(
                    tenant_id=str(qs.openid),
                    doc=qs,
                    lines=lines,
                    supplier=supplier,
                )
                qs.save(update_fields=["total_cost", "update_time"])

                pending = AsnDetailModel.objects.filter(
                    openid=qs.openid,
                    asn_code=qs.asn_code,
                    asn_status=4,
                    is_delete=False,
                )
                if not pending.exists():
                    # 全部明细已关闭（都是实收为 0）或没有待上架行 -> 直接结束
                    apply_transition(
                        doc_model=AsnListModel,
                        pk=qs.pk,
                        doc_no=qs.asn_code,
                        event="putaway",
                        operator_id=resolve_operator(request),
                        state_field="asn_status",
                        payload=payload_for_audit(request),
                        doc_type="asn",
                    )
        except DomainError as exc:
            raise DomainAPIException(exc) from exc
        return Response({"detail": "success"}, status=200)


class MoveToBinViewSet(viewsets.ModelViewSet):
    """
        create:
            Create a data line（post）
    """
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = AsnDetailFilter

    def get_project(self):
        try:
            id = self.kwargs.get('pk')
            return id
        except:
            return None

    def get_queryset(self):
        id = self.get_project()
        if self.request.user:
            if id is None:
                return AsnDetailModel.objects.filter(openid=self.request.auth.openid, is_delete=False)
            else:
                return AsnDetailModel.objects.filter(openid=self.request.auth.openid, id=id, is_delete=False)
        else:
            return AsnDetailModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['retrieve']:
            return serializers.ASNDetailGetSerializer
        elif self.action in ['create', 'update']:
            return serializers.MoveToBinSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    def create(self, request, pk):
        """单行上架：pk 指向明细。"""
        detail = self.get_object()
        if detail.openid != self.request.auth.openid:
            raise DomainAPIException(PermissionDenied("Cannot operate data which is not yours"))
        return self._putaway(
            request,
            asn_code=detail.asn_code,
            lines=[{"goods_code": detail.goods_code, "qty": request.data.get("qty")}],
        )

    def update(self, request, *args, **kwargs):
        """批量上架：body 带 asn_code 与 res_data（多条明细）。"""
        data = self.request.data
        return self._putaway(
            request,
            asn_code=str(data.get("asn_code") or ""),
            lines=data.get("res_data") or [],
        )

    def _putaway(self, request, *, asn_code: str, lines):
        data = request.data
        if not asn_code:
            raise DomainAPIException(PreconditionFailed("缺少 asn_code"))
        if not lines:
            raise DomainAPIException(PreconditionFailed("没有待上架的明细行"))

        bin_name = str(data.get("bin_name") or "")
        doc = AsnListModel.objects.filter(
            openid=self.request.auth.openid, asn_code=asn_code, is_delete=False
        ).first()
        if doc is None:
            raise DomainAPIException(PreconditionFailed(f"ASN 不存在: {asn_code}"))

        # 账本需要仓库维度；旧模型没有，取该租户的第一个仓库
        warehouse_obj = warehouse.objects.filter(openid=self.request.auth.openid).first()
        if warehouse_obj is None:
            raise DomainAPIException(PreconditionFailed("仓库主数据不存在，无法记账"))

        operator_id = resolve_operator(request)
        staff_name = staff_name_of(request)

        # 未指定库位 -> 走策略链；指定库位 -> 全部按指定执行（旧路径不变）
        # 注意：自动模式必须"逐行决策、逐行执行"。若先算完全部决策再执行，
        # 每一行看到的都是"所有库位都空"，会把不同 SKU 挤进同一个库位。
        assignment: list[dict] = []
        try:
            fixed_bin = None
            if bin_name:
                fixed_bin = binset.objects.filter(
                    openid=self.request.auth.openid, bin_name=bin_name, is_delete=False
                ).first()
                if fixed_bin is None:
                    raise PreconditionFailed(f"库位不存在: {bin_name}")

            request_id = (
                self.request.META.get("HTTP_X_REQUEST_ID")
                or self.request.data.get("request_id")
                or ""
            )
            with transaction.atomic():
                for line in lines:
                    target_bin = fixed_bin or self._decide_bin(line, warehouse_obj.id)
                    putaway_lines(
                        tenant_id=str(self.request.auth.openid),
                        warehouse_id=warehouse_obj.id,
                        doc=doc,
                        lines=[line],
                        bin_obj=target_bin,
                        operator_id=operator_id,
                        staff_name=staff_name,
                        request_id=request_id,
                    )
                    assignment.append(
                        {"goods_code": str(line.get("goods_code") or ""),
                         "bin_name": target_bin.bin_name}
                    )

                # 所有明细都已上架 -> 单头 4→5；仍有待上架则保持 4
                pending = AsnDetailModel.objects.filter(
                    openid=doc.openid, asn_code=doc.asn_code, asn_status=4, is_delete=False
                ).exists()
                if not pending and doc.asn_status == 4:
                    apply_transition(
                        doc_model=AsnListModel,
                        pk=doc.pk,
                        doc_no=doc.asn_code,
                        event="putaway",
                        operator_id=operator_id,
                        state_field="asn_status",
                        payload=payload_for_audit(request),
                        doc_type="asn",
                    )
        except DomainError as exc:
            raise DomainAPIException(exc) from exc

        return Response({"detail": "success", "assignment": assignment}, status=200)

    def _decide_bin(self, line, warehouse_id: int):
        """为单行推荐库位；无可用库位直接拒绝（不做"部分上架"）。"""
        from goods.models import ListModel as goods_model
        from inventory.services.putaway import suggest_putaway

        code = str(line.get("goods_code") or "")
        goods_obj = goods_model.objects.filter(
            openid=self.request.auth.openid, goods_code=code, is_delete=False
        ).first()
        if goods_obj is None:
            raise PreconditionFailed(f"商品主数据不存在: {code}")
        try:
            qty = int(line.get("qty"))
        except (TypeError, ValueError):
            raise PreconditionFailed(f"上架数量必须是整数: {line!r}") from None

        decision = suggest_putaway(
            tenant_id=str(self.request.auth.openid),
            warehouse_id=warehouse_id,
            sku_id=goods_obj.id,
            qty=qty,
        )
        if decision.needs_manual or decision.bin_id is None:
            reasons = " | ".join(decision.reasons) or "无匹配库位"
            raise PreconditionFailed(
                f"未找到可用库位：{code}（{decision.step.value}）；{reasons}"
            )
        bin_obj = binset.objects.filter(
            openid=self.request.auth.openid, id=decision.bin_id, is_delete=False
        ).first()
        if bin_obj is None:
            raise PreconditionFailed(f"推荐库位已失效: {decision.bin_id}")
        return bin_obj


class FileListDownloadView(viewsets.ModelViewSet):
    renderer_classes = (FileListRenderCN, ) + tuple(api_settings.DEFAULT_RENDERER_CLASSES)
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = AsnListFilter

    def get_project(self):
        try:
            id = self.kwargs.get('pk')
            return id
        except:
            return None

    def get_queryset(self):
        id = self.get_project()
        if self.request.user:
            empty_qs = AsnListModel.objects.filter(
                Q(openid=self.request.auth.openid, asn_status=1, is_delete=False) & Q(supplier=''))
            cur_date = timezone.now()
            date_check = relativedelta(day=1)
            if len(empty_qs) > 0:
                for i in range(len(empty_qs)):
                    if empty_qs[i].create_time <= cur_date - date_check:
                        empty_qs[i].delete()
            if id is None:
                return AsnListModel.objects.filter(
                    Q(openid=self.request.auth.openid, is_delete=False) & ~Q(supplier=''))
            else:
                return AsnListModel.objects.filter(
                    Q(openid=self.request.auth.openid, id=id, is_delete=False) & ~Q(supplier=''))
        else:
            return AsnListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['list']:
            return serializers.FileListRenderSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    def get_lang(self, data):
        lang = self.request.META.get('HTTP_LANGUAGE')
        if lang:
            if lang == 'zh-hans':
                return FileListRenderCN().render(data)
            else:
                return FileListRenderEN().render(data)
        else:
            return FileListRenderEN().render(data)

    def list(self, request, *args, **kwargs):
        from datetime import datetime
        dt = datetime.now()
        data = (
            FileListRenderSerializer(instance).data
            for instance in self.filter_queryset(self.get_queryset())
        )
        renderer = self.get_lang(data)
        response = StreamingHttpResponse(
            renderer,
            content_type="text/csv"
        )
        response['Content-Disposition'] = "attachment; filename='asnlist_{}.csv'".format(str(dt.strftime('%Y%m%d%H%M%S%f')))
        return response

class FileDetailDownloadView(viewsets.ModelViewSet):
    serializer_class = serializers.FileDetailRenderSerializer
    renderer_classes = (FileDetailRenderCN, ) + tuple(api_settings.DEFAULT_RENDERER_CLASSES)
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = AsnDetailFilter

    def get_project(self):
        try:
            id = self.kwargs.get('pk')
            return id
        except:
            return None

    def get_queryset(self):
        id = self.get_project()
        if self.request.user:
            if id is None:
                return AsnDetailModel.objects.filter(openid=self.request.auth.openid, is_delete=False)
            else:
                return AsnDetailModel.objects.filter(openid=self.request.auth.openid, id=id, is_delete=False)
        else:
            return AsnDetailModel.objects.none()

    def get_serializer_class(self):
        if self.action == 'list':
            return serializers.FileDetailRenderSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    def get_lang(self, data):
        lang = self.request.META.get('HTTP_LANGUAGE')
        if lang:
            if lang == 'zh-hans':
                return FileDetailRenderCN().render(data)
            else:
                return FileDetailRenderEN().render(data)
        else:
            return FileDetailRenderEN().render(data)

    def list(self, request, *args, **kwargs):
        from datetime import datetime
        dt = datetime.now()
        data = (
            FileDetailRenderSerializer(instance).data
            for instance in self.filter_queryset(self.get_queryset())
        )
        renderer = self.get_lang(data)
        response = StreamingHttpResponse(
            renderer,
            content_type="text/csv"
        )
        response['Content-Disposition'] = "attachment; filename='asndetail_{}.csv'".format(str(dt.strftime('%Y%m%d%H%M%S%f')))
        return response
