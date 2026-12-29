from dateutil.relativedelta import relativedelta
from rest_framework import viewsets
from .models import DnListModel, DnDetailModel, PickingListModel
from . import serializers
from .page import MyPageNumberPaginationDNList
from utils.page import MyPageNumberPagination
from utils.datasolve import sumOfList, transportation_calculate
from rest_framework.filters import OrderingFilter
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.response import Response
from .filter import DnListFilter, DnDetailFilter, DnPickingListFilter
from rest_framework.exceptions import APIException
from customer.models import ListModel as customer
from warehouse.models import ListModel as warehouse
from binset.models import ListModel as binset
from goods.models import ListModel as goods
from payment.models import TransportationFeeListModel as transportation
from stock.models import StockListModel as stocklist
from stock.models import StockBinModel as stockbin
from driver.models import ListModel as driverlist
from django.db import transaction

from core.api import DomainAPIException, payload_for_audit, resolve_operator, staff_name_of
from core.services import apply_transition
from core.services.doc_number import next_doc_code
from stock.services.counters import adjust_counters
from domain.errors import DomainError, PermissionDenied, PreconditionFailed
from .services.release import release_document
from .services.release import build_plans
from .services.picking import create_picking_tasks
from .services.picking_done import confirm_picking
from .services.dispatch import dispatch_document
from .services.receipt import confirm_receipt
from .services.cancel import cancel_document
from .services.backorder import recompute_backorder
from driver.models import DispatchListModel as driverdispatch
from scanner.models import ListModel as scanner
from cyclecount.models import QTYRecorder as qtychangerecorder
from cyclecount.models import CyclecountModeDayModel as cyclecount
from django.db.models import Q
from django.db.models import Sum
from utils.md5 import Md5
import re
from .serializers import FileListRenderSerializer, FileDetailRenderSerializer
from django.http import StreamingHttpResponse
from django.utils import timezone
from .files import FileListRenderCN, FileListRenderEN, FileDetailRenderCN, FileDetailRenderEN
from rest_framework.settings import api_settings
from staff.models import ListModel as staff

class DnListViewSet(viewsets.ModelViewSet):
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
    pagination_class = MyPageNumberPaginationDNList
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = DnListFilter

    def get_project(self):
        try:
            id = self.kwargs.get('pk')
            return id
        except:
            return None

    def get_queryset(self):
        id = self.get_project()
        if self.request.user:
            empty_qs = DnListModel.objects.filter(
                Q(openid=self.request.auth.openid, dn_status=1, is_delete=False) & Q(customer=''))
            cur_date = timezone.now()
            date_check = relativedelta(day=1)
            if len(empty_qs) > 0:
                for i in range(len(empty_qs)):
                    if empty_qs[i].create_time <= cur_date - date_check:
                        empty_qs[i].delete()
            if id is None:
                return DnListModel.objects.filter(
                    Q(openid=self.request.auth.openid, is_delete=False) & ~Q(customer=''))
            else:
                return DnListModel.objects.filter(
                    Q(openid=self.request.auth.openid, id=id, is_delete=False) & ~Q(customer=''))
        else:
            return DnListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['list', 'retrieve', 'destroy']:
            return serializers.DNListGetSerializer
        elif self.action in ['create']:
            return serializers.DNListPostSerializer
        elif self.action in ['update']:
            return serializers.DNListUpdateSerializer
        elif self.action in ['partial_update']:
            return serializers.DNListPartialUpdateSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        data = self.request.data
        data['openid'] = self.request.auth.openid
        custom_dn = self.request.GET.get('custom_dn', '')
        if custom_dn:
            data['dn_code'] = custom_dn
        else:
            # 统一走分配器：有锁、不重号、从存量最大号往后接。
            # 原来的"读末号 +1"在并发下会撞号，而明细按单号字符串关联，撞号即串单。
            data['dn_code'] = next_doc_code(self.request.auth.openid, "DN")
        data['bar_code'] = Md5.md5(str(data['dn_code']))
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        scanner.objects.create(openid=self.request.auth.openid, mode="DN", code=data['dn_code'],
                               bar_code=data['bar_code'])
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=200, headers=headers)

    @transaction.atomic
    def destroy(self, request, pk):
        qs = self.get_object()
        if qs.openid != self.request.auth.openid:
            raise APIException({"detail": "Cannot delete data which not yours"})
        else:
            if qs.dn_status == 1:
                qs.is_delete = True
                dn_detail_list = DnDetailModel.objects.filter(openid=self.request.auth.openid, dn_code=qs.dn_code,
                                              dn_status=1, is_delete=False)
                for i in range(len(dn_detail_list)):
                    adjust_counters(
                        tenant_id=str(self.request.auth.openid),
                        goods_code=str(dn_detail_list[i].goods_code),
                        dn_stock=-int(dn_detail_list[i].goods_qty),
                    )
                dn_detail_list.update(is_delete=True)
                qs.save()
                return Response({"detail": "success"}, status=200)
            else:
                raise APIException({"detail": "This order has Confirmed or Deliveried"})

class DnDetailViewSet(viewsets.ModelViewSet):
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
    filter_class = DnDetailFilter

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
                return DnDetailModel.objects.filter(openid=self.request.auth.openid, is_delete=False)
            else:
                return DnDetailModel.objects.filter(openid=self.request.auth.openid, id=id, is_delete=False)
        else:
            return DnDetailModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['list', 'retrieve', 'destroy']:
            return serializers.DNDetailGetSerializer
        elif self.action in ['create']:
            return serializers.DNDetailPostSerializer
        elif self.action in ['update']:
            return serializers.DNDetailUpdateSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        data = self.request.data
        if DnListModel.objects.filter(openid=self.request.auth.openid, dn_code=str(data['dn_code']), is_delete=False).exists():
            # 明细只在预订单(1)可加：单头一旦下达，加行就等于给一张已在执行的单
            # 凭空添需求——它不会进入拣货，却会一直算在"预订单占用"里。
            dn_doc = DnListModel.objects.filter(
                openid=self.request.auth.openid, dn_code=str(data['dn_code']),
                is_delete=False,
            ).first()
            if dn_doc is not None and int(dn_doc.dn_status) != 1:
                raise APIException({
                    "detail": f"单据状态为 {dn_doc.dn_status}，只有预订单可以加明细；"
                              "如需追加需求，请新建单据或先取消本单",
                })
            if customer.objects.filter(openid=self.request.auth.openid, customer_name=str(data['customer']), is_delete=False).exists():
                staff_name = staff.objects.filter(openid=self.request.auth.openid,
                                                  id=self.request.META.get('HTTP_OPERATOR')).first().staff_name
                for i in range(len(data['goods_code'])):
                    if goods.objects.filter(openid=self.request.auth.openid,
                                            goods_code=str(data['goods_code'][i]),
                                            is_delete=False).exists():
                        check_data = {
                            'openid': self.request.auth.openid,
                            'dn_code': str(data['dn_code']),
                            'customer': str(data['customer']),
                            'goods_code': str(data['goods_code'][i]),
                            'goods_qty': int(data['goods_qty'][i]),
                            'creater': str(staff_name)
                        }
                        serializer = self.get_serializer(data=check_data)
                        serializer.is_valid(raise_exception=True)
                    else:
                        raise APIException({"detail": str(data['goods_code'][i]) + " does not exists"})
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
                    goods_cost = round(goods_detail.goods_price * int(data['goods_qty'][j]), 2)
                    # 统一入口：缺行会创建、结果为负报错
                    adjust_counters(
                        tenant_id=str(self.request.auth.openid),
                        goods_code=str(data['goods_code'][j]),
                        goods_desc=goods_detail.goods_desc,
                        dn_stock=int(data['goods_qty'][j]),
                    )
                    post_data = DnDetailModel(openid=self.request.auth.openid,
                                              dn_code=str(data['dn_code']),
                                              customer=str(data['customer']),
                                              goods_code=str(data['goods_code'][j]),
                                              goods_desc=str(goods_detail.goods_desc),
                                              goods_qty=int(data['goods_qty'][j]),
                                              goods_weight=goods_weight,
                                              goods_volume=goods_volume,
                                              goods_cost=goods_cost,
                                              creater=str(staff_name))
                    weight_list.append(goods_weight)
                    volume_list.append(goods_volume)
                    cost_list.append(goods_cost)
                    post_data_list.append(post_data)
                total_weight = sumOfList(weight_list, len(weight_list))
                total_volume = sumOfList(volume_list, len(volume_list))
                total_cost = sumOfList(cost_list, len(cost_list))
                customer_city = customer.objects.filter(openid=self.request.auth.openid,
                                                        customer_name=str(data['customer']),
                                                        is_delete=False).first().customer_city
                warehouse_city = warehouse.objects.filter(openid=self.request.auth.openid).first().warehouse_city
                transportation_fee = transportation.objects.filter(
                    Q(openid=self.request.auth.openid, send_city__icontains=warehouse_city, receiver_city__icontains=customer_city,
                      is_delete=False) | Q(openid='init_data', send_city__icontains=warehouse_city, receiver_city__icontains=customer_city,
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
                DnDetailModel.objects.bulk_create(post_data_list, batch_size=100)
                check_data = DnDetailModel.objects.filter(openid=self.request.auth.openid, dn_code=data['dn_code'], is_delete=False)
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
                        DnDetailModel.objects.create(openid=self.request.auth.openid,
                                                     dn_code=str(data['dn_code']),
                                                     customer=str(data['customer']),
                                                     goods_code=str(check_data[k].goods_code),
                                                     goods_desc=str(check_data[k].goods_desc),
                                                     goods_qty=sumOfList(combine_qty, len(combine_qty)),
                                                     goods_weight=sumOfList(conbine_weight, len(conbine_weight)),
                                                     goods_volume=sumOfList(conbine_volume, len(conbine_volume)),
                                                     goods_cost=sumOfList(conbine_cost, len(conbine_cost)),
                                                     creater=str(staff_name))
                DnListModel.objects.filter(openid=self.request.auth.openid, dn_code=str(data['dn_code'])).update(
                    customer=str(data['customer']), total_weight=total_weight, total_volume=total_volume,
                    total_cost=total_cost, transportation_fee=transportation_res)
                return Response({"detail": "success"}, status=200)
            else:
                raise APIException({"detail": "customer does not exists"})
        else:
            raise APIException({"detail": "DN Code does not exists"})

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        data = self.request.data
        if DnListModel.objects.filter(openid=self.request.auth.openid, dn_code=str(data['dn_code']),
                                       dn_status=1, is_delete=False).exists():
            if customer.objects.filter(openid=self.request.auth.openid, customer_name=str(data['customer']),
                                       is_delete=False).exists():
                staff_name = staff.objects.filter(openid=self.request.auth.openid,
                                                  id=self.request.META.get('HTTP_OPERATOR')).first().staff_name
                for i in range(len(data['goods_code'])):
                    check_data = {
                        'openid': self.request.auth.openid,
                        'dn_code': str(data['dn_code']),
                        'customer': str(data['customer']),
                        'goods_code': str(data['goods_code'][i]),
                        'goods_qty': int(data['goods_qty'][i]),
                        'creater': str(staff_name)
                    }
                    serializer = self.get_serializer(data=check_data)
                    serializer.is_valid(raise_exception=True)
                dn_detail_list = DnDetailModel.objects.filter(openid=self.request.auth.openid,
                                              dn_code=str(data['dn_code']), is_delete=False)
                for v in range(len(dn_detail_list)):
                    # 旧实现把负数截断为 0；改为统一入口后不一致会直接报错
                    adjust_counters(
                        tenant_id=str(self.request.auth.openid),
                        goods_code=str(dn_detail_list[v].goods_code),
                        dn_stock=-int(dn_detail_list[v].goods_qty),
                    )
                    dn_detail_list[v].is_delete = True
                    dn_detail_list[v].save()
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
                    goods_cost = round(goods_detail.goods_price * int(data['goods_qty'][j]), 2)
                    # 统一入口：缺行会创建、结果为负报错
                    adjust_counters(
                        tenant_id=str(self.request.auth.openid),
                        goods_code=str(data['goods_code'][j]),
                        goods_desc=goods_detail.goods_desc,
                        dn_stock=int(data['goods_qty'][j]),
                    )
                    post_data = DnDetailModel(openid=self.request.auth.openid,
                                              dn_code=str(data['dn_code']),
                                              customer=str(data['customer']),
                                              goods_code=str(data['goods_code'][j]),
                                              goods_desc=str(goods_detail.goods_desc),
                                              goods_qty=int(data['goods_qty'][j]),
                                              goods_weight=goods_weight,
                                              goods_volume=goods_volume,
                                              goods_cost=goods_cost,
                                              creater=str(staff_name))
                    weight_list.append(goods_weight)
                    volume_list.append(goods_volume)
                    cost_list.append(goods_cost)
                    post_data_list.append(post_data)
                total_weight = sumOfList(weight_list, len(weight_list))
                total_volume = sumOfList(volume_list, len(volume_list))
                total_cost = sumOfList(cost_list, len(cost_list))
                customer_city = customer.objects.filter(openid=self.request.auth.openid,
                                                        customer_name=str(data['customer']),
                                                        is_delete=False).first().customer_city
                warehouse_city = warehouse.objects.filter(openid=self.request.auth.openid).first().warehouse_city
                transportation_fee = transportation.objects.filter(
                    Q(openid=self.request.auth.openid, send_city__icontains=warehouse_city,
                      receiver_city__icontains=customer_city,
                      is_delete=False) | Q(openid='init_data', send_city__icontains=warehouse_city,
                                           receiver_city__icontains=customer_city,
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
                DnDetailModel.objects.bulk_create(post_data_list, batch_size=100)
                check_data = DnDetailModel.objects.filter(openid=self.request.auth.openid, dn_code=data['dn_code'], is_delete=False)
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
                        DnDetailModel.objects.create(openid=self.request.auth.openid,
                                                     dn_code=str(data['dn_code']),
                                                     customer=str(data['customer']),
                                                     goods_code=str(check_data[k].goods_code),
                                                     goods_desc=str(check_data[k].goods_desc),
                                                     goods_qty=sumOfList(combine_qty, len(combine_qty)),
                                                     goods_weight=sumOfList(conbine_weight, len(conbine_weight)),
                                                     goods_volume=sumOfList(conbine_volume, len(conbine_volume)),
                                                     goods_cost=sumOfList(conbine_cost, len(conbine_cost)),
                                                     creater=str(staff_name))
                DnListModel.objects.filter(openid=self.request.auth.openid, dn_code=str(data['dn_code'])).update(
                    customer=str(data['customer']), total_weight=total_weight, total_volume=total_volume,
                    total_cost=total_cost, transportation_fee=transportation_res)
                return Response({"detail": "success"}, status=200)
            else:
                raise APIException({"detail": "Customer does not exists"})
        else:
            raise APIException({"detail": "DN Code has been Confirmed or does not exists"})

    @transaction.atomic
    def destroy(self, request, pk):
        qs = self.get_object()
        if qs.openid != self.request.auth.openid:
            raise APIException({"detail": "Cannot delete data which not yours"})
        else:
            if qs.dn_status == 2 and qs.back_order_label:
                qs.is_delete = True
                qs.save()
                # 欠货量改为"从明细重算"：软删后该行不再计入，sum 自然减少。
                # ordered 仍是增量承诺计数，按本行数量回吐。
                adjust_counters(
                    tenant_id=str(self.request.auth.openid),
                    goods_code=str(qs.goods_code),
                    ordered_stock=-int(qs.goods_qty),
                )
                recompute_backorder(str(self.request.auth.openid), str(qs.goods_code))
                dn_detail_check = DnDetailModel.objects.filter(openid=self.request.auth.openid, dn_code=qs.dn_code, is_delete=False).count()
                if dn_detail_check == 0:
                    dn_list = DnListModel.objects.filter(openid=self.request.auth.openid, dn_code=qs.dn_code, is_delete=False)
                    if dn_list.exists():
                        dn_list.update(is_delete=True)
                return Response({"detail": "success"}, status=200)
            else:
                raise APIException({"detail": "This order has Confirmed or Deliveried"})


class DnViewPrintViewSet(viewsets.ModelViewSet):
    """
        retrieve:
            Response a data list（get）
    """
    serializer_class = serializers.DNListGetSerializer
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = DnListFilter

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
                return DnListModel.objects.filter(openid=self.request.auth.openid, is_delete=False)
            else:
                return DnListModel.objects.filter(openid=self.request.auth.openid, id=id, is_delete=False)
        else:
            return DnListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['retrieve']:
            return serializers.DNDetailGetSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    def retrieve(self, request, pk):
        qs = self.get_object()
        if qs.openid != self.request.auth.openid:
            raise APIException({"detail": "Cannot update data which not yours"})
        else:
            context = {}
            dn_detail_list = DnDetailModel.objects.filter(openid=self.request.auth.openid,
                                                          dn_code=qs.dn_code,
                                                          is_delete=False)
            dn_detail = serializers.DNDetailGetSerializer(dn_detail_list, many=True)
            customer_detail = customer.objects.filter(openid=self.request.auth.openid,
                                                            customer_name=qs.customer).first()
            warehouse_detail = warehouse.objects.filter(openid=self.request.auth.openid).first()
            context['dn_detail'] = dn_detail.data
            context['customer_detail'] = {
                "customer_name": customer_detail.customer_name,
                "customer_city": customer_detail.customer_city,
                "customer_address": customer_detail.customer_address,
                "customer_contact": customer_detail.customer_contact
            }
            context['warehouse_detail'] = {
                "warehouse_name": warehouse_detail.warehouse_name,
                "warehouse_city": warehouse_detail.warehouse_city,
                "warehouse_address": warehouse_detail.warehouse_address,
                "warehouse_contact": warehouse_detail.warehouse_contact
            }
        return Response(context, status=200)


class DnNewOrderViewSet(viewsets.ModelViewSet):
    """
        retrieve:
            Response a data list（get）
    """
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = DnListFilter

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
                return DnListModel.objects.filter(openid=self.request.auth.openid, is_delete=False)
            else:
                return DnListModel.objects.filter(openid=self.request.auth.openid, id=id, is_delete=False)
        else:
            return DnListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['create']:
            return serializers.DNListPartialUpdateSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    def create(self, request, pk):
        qs = self.get_object()
        if qs.openid != self.request.auth.openid:
            raise DomainAPIException(PermissionDenied("Cannot operate data which is not yours"))

        details = list(
            DnDetailModel.objects.filter(
                openid=self.request.auth.openid, dn_code=qs.dn_code,
                dn_status=1, is_delete=False,
            )
        )
        warehouse_obj = warehouse.objects.filter(openid=self.request.auth.openid).first()

        try:
            with transaction.atomic():
                def _require_details():
                    if not details:
                        raise PreconditionFailed("Please Enter The DN Detail")

                # 状态 1 -> 2：下达（承诺，不动物理库存）
                apply_transition(
                    doc_model=DnListModel,
                    pk=qs.pk,
                    doc_no=qs.dn_code,
                    event="release",
                    operator_id=resolve_operator(request),
                    state_field="dn_status",
                    payload=payload_for_audit(request),
                    doc_type="dn",
                    precondition=_require_details,
                )
                if warehouse_obj is None:
                    raise PreconditionFailed("仓库主数据不存在，无法记账")

                release_document(
                    tenant_id=str(self.request.auth.openid),
                    warehouse_id=warehouse_obj.id,
                    doc=qs,
                    details=details,
                    operator_id=resolve_operator(request),
                )
                DnDetailModel.objects.filter(
                    openid=self.request.auth.openid, dn_code=qs.dn_code,
                    dn_status=1, is_delete=False,
                ).update(dn_status=2)
        except DomainError as exc:
            raise DomainAPIException(exc) from exc

        qs.refresh_from_db()
        serializer = self.get_serializer(qs, many=False)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=200, headers=headers)

class DnOrderReleaseViewSet(viewsets.ModelViewSet):
    """
        retrieve:
            Response a data list（get）
    """
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = DnListFilter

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
                return DnListModel.objects.filter(openid=self.request.auth.openid, dn_status=2, is_delete=False).order_by('create_time')
            else:
                return DnListModel.objects.filter(openid=self.request.auth.openid, dn_status=2, id=id, is_delete=False)
        else:
            return DnListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['create', 'update']:
            return serializers.DNListUpdateSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    # ------------------------------------------------------------------
    # 2→3 分配：生成拣货任务（旧实现 440 行、3×3 分支、边算边改、隐式拆单）
    #
    # 行为变化（有意，见 docs/architecture/03-dn-outbound.md §8）：
    # 1. 不再用实拣量覆盖 goods_qty（原始需求保留）；
    # 2. 缺货不再现场建欠货单、也不再 is_delete 原明细——缺货量随响应返回；
    # 3. 仅处理同时满足「单头 status=2」且「存在 status=2 明细」的单据；
    #    旧实现对没有待分配明细的单据也会走一遍副作用，属于缺陷。
    # ------------------------------------------------------------------
    def create(self, request, *args, **kwargs):
        """批量分配：处理全部待分配单据（保留旧入口语义）。"""
        processed = []
        for doc in list(self.get_queryset()):
            details = self._pending_details(doc)
            if not details:
                continue
            processed.append(self._allocate_one(request, doc, details))
        return Response({"detail": "success", "documents": processed}, status=200)

    def update(self, request, pk):
        """单张分配。"""
        doc = self.get_object()
        details = self._pending_details(doc)
        if not details:
            raise DomainAPIException(PreconditionFailed(f"该单没有待分配明细: {doc.dn_code}"))
        return Response({"detail": "success",
                         "documents": [self._allocate_one(request, doc, details)]},
                        status=200)

    def _pending_details(self, doc):
        return list(
            DnDetailModel.objects.filter(
                openid=doc.openid, dn_code=doc.dn_code, dn_status=2, is_delete=False,
            )
        )

    def _allocate_one(self, request, doc, details):
        warehouse_obj = warehouse.objects.filter(openid=request.auth.openid).first()
        staff_name = staff_name_of(request)

        try:
            with transaction.atomic():
                apply_transition(
                    doc_model=DnListModel,
                    pk=doc.pk,
                    doc_no=doc.dn_code,
                    event="start_pick",
                    operator_id=resolve_operator(request),
                    state_field="dn_status",
                    payload=payload_for_audit(request),
                    doc_type="dn",
                )
                if warehouse_obj is None:
                    raise PreconditionFailed("仓库主数据不存在，无法记账")

                plans = build_plans(
                    tenant_id=str(request.auth.openid),
                    warehouse_id=warehouse_obj.id,
                    details=details,
                )
                summary = create_picking_tasks(
                    tenant_id=str(request.auth.openid),
                    doc=doc,
                    plans=plans,
                    staff_name=staff_name,
                )
                DnDetailModel.objects.filter(
                    openid=doc.openid, dn_code=doc.dn_code, dn_status=2, is_delete=False,
                ).update(dn_status=3)
        except DomainError as exc:
            raise DomainAPIException(exc) from exc

        doc.refresh_from_db()
        return {"dn_code": doc.dn_code, "dn_status": doc.dn_status, "lines": summary}


class DnPickingListViewSet(viewsets.ModelViewSet):
    """
        retrieve:
            Picklist for pk
    """
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = DnListFilter

    def get_project(self):
        try:
            id = self.kwargs.get('pk')
            return id
        except:
            return None

    def get_queryset(self):
        id = self.get_project()
        if self.request.user:
            return DnListModel.objects.filter(openid=self.request.auth.openid, id=id)
        else:
            return DnListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['retrieve']:
            return serializers.DNListGetSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    def retrieve(self, request, pk):
        qs = self.get_object()
        if qs.dn_status < 3:
            raise APIException({"detail": "No Picking List Been Created"})
        else:
            picking_qs = PickingListModel.objects.filter(openid=self.request.auth.openid, dn_code=qs.dn_code)
            serializer = serializers.DNPickingListGetSerializer(picking_qs, many=True)
            return Response(serializer.data, status=200)

class DnPickingListFilterViewSet(viewsets.ModelViewSet):
    """
        list:
            Picklist for Filter
    """
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = DnPickingListFilter

    def get_queryset(self):
        if self.request.user:
            return PickingListModel.objects.filter(openid=self.request.auth.openid)
        else:
            return PickingListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['list']:
            return serializers.DNPickingCheckGetSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

class DnPickedViewSet(viewsets.ModelViewSet):
    """
        create:
            Finish Picked
    """
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = DnListFilter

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
                return DnListModel.objects.filter(openid=self.request.auth.openid, is_delete=False)
            else:
                return DnListModel.objects.filter(openid=self.request.auth.openid, id=id, is_delete=False)
        else:
            return DnListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['create', 'update']:
            return serializers.DNListUpdateSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    def create(self, request, pk):
        """确认拣货（3→4）：按库位上报实拣量。"""
        doc = self.get_object()
        return self._confirm(request, doc, request.data.get("goodsData") or [])

    def update(self, request, *args, **kwargs):
        """兼容旧入口：与 create 同一套逻辑（原来是两份实现，字段名还不同）。"""
        data = self.request.data
        dn_code = str(data.get("dn_code") or "")
        doc = self.get_queryset().filter(dn_code=dn_code).first() if dn_code else None
        if doc is None:
            raise DomainAPIException(PreconditionFailed(f"DN 不存在: {dn_code}"))

        lines = []
        for line in data.get("goodsData") or []:
            item = dict(line)
            # 旧 update 入口用 picked_qty，create 用 pick_qty；统一成 pick_qty
            if "pick_qty" not in item and "picked_qty" in item:
                item["pick_qty"] = item["picked_qty"]
            lines.append(item)
        return self._confirm(request, doc, lines)

    def _confirm(self, request, doc, lines):
        if not lines:
            raise DomainAPIException(PreconditionFailed("没有待确认的拣货行"))

        warehouse_obj = warehouse.objects.filter(openid=request.auth.openid).first()
        if warehouse_obj is None:
            raise DomainAPIException(PreconditionFailed("仓库主数据不存在，无法记账"))

        try:
            with transaction.atomic():
                result = confirm_picking(
                    tenant_id=str(request.auth.openid),
                    warehouse_id=warehouse_obj.id,
                    doc=doc,
                    lines=lines,
                    staff_name=staff_name_of(request),
                    operator_id=resolve_operator(request),
                )
                # 全部拣货任务完成才推进单头 3→4；仍有任务时保持 3（避免半单进入发运）
                pending = PickingListModel.objects.filter(
                    openid=request.auth.openid, dn_code=doc.dn_code, picking_status=0,
                ).exists()
                if not pending:
                    apply_transition(
                        doc_model=DnListModel,
                        pk=doc.pk,
                        doc_no=doc.dn_code,
                        event="confirm_pick",
                        operator_id=resolve_operator(request),
                        state_field="dn_status",
                        payload=payload_for_audit(request),
                        doc_type="dn",
                    )
        except DomainError as exc:
            raise DomainAPIException(exc) from exc

        return Response({"detail": "success", "result": result}, status=200)

class DnDispatchViewSet(viewsets.ModelViewSet):
    """
        create:
            Confirm Dispatch
    """
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = DnListFilter

    def get_project(self):
        try:
            id = self.kwargs.get('pk')
            return id
        except:
            return None

    def get_queryset(self):
        id = self.get_project()
        if self.request.user:
            return DnListModel.objects.filter(openid=self.request.auth.openid, id=id, is_delete=False)
        else:
            return DnListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['create']:
            return serializers.DNListUpdateSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    def create(self, request, pk):
        qs = self.get_object()
        data = self.request.data
        driver_name = str(data.get("driver") or "")

        # 司机校验放在最前：旧实现先改 dn_status=5 再校验，司机不存在时状态已推进（N12）
        driver = driverlist.objects.filter(
            openid=self.request.auth.openid, driver_name=driver_name, is_delete=False
        ).first()
        if driver is None:
            raise DomainAPIException(PreconditionFailed("Driver Does Not Exists"))

        warehouse_obj = warehouse.objects.filter(openid=self.request.auth.openid).first()
        try:
            with transaction.atomic():
                apply_transition(
                    doc_model=DnListModel,
                    pk=qs.pk,
                    doc_no=qs.dn_code,
                    event="ship",
                    operator_id=resolve_operator(request),
                    state_field="dn_status",
                    payload=payload_for_audit(request),
                    doc_type="dn",
                )
                if warehouse_obj is None:
                    raise PreconditionFailed("仓库主数据不存在，无法记账")

                dispatch_document(
                    tenant_id=str(self.request.auth.openid),
                    warehouse_id=warehouse_obj.id,
                    doc=qs,
                    operator_id=resolve_operator(request),
                )
                driverdispatch.objects.create(
                    openid=self.request.auth.openid,
                    driver_name=driver.driver_name,
                    dn_code=qs.dn_code,
                    contact=driver.contact,
                    creater=staff_name_of(request),
                )
        except DomainError as exc:
            raise DomainAPIException(exc) from exc

        return Response({"detail": "success"}, status=200)

class DnPODViewSet(viewsets.ModelViewSet):
    """
        create:
            Confirm Dispatch
    """
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = DnListFilter

    def get_project(self):
        try:
            id = self.kwargs.get('pk')
            return id
        except:
            return None

    def get_queryset(self):
        id = self.get_project()
        if self.request.user:
            return DnListModel.objects.filter(openid=self.request.auth.openid, id=id, is_delete=False)
        else:
            return DnListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['create']:
            return serializers.DNListUpdateSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    def create(self, request, pk):
        """签收（5→6）：写实收/多收/少收/破损，不动库存。"""
        qs = self.get_object()
        data = self.request.data
        lines = data.get("goodsData") or []

        try:
            with transaction.atomic():
                apply_transition(
                    doc_model=DnListModel,
                    pk=qs.pk,
                    doc_no=qs.dn_code,
                    event="close",
                    operator_id=resolve_operator(request),
                    state_field="dn_status",
                    payload=payload_for_audit(request),
                    doc_type="dn",
                )
                result = confirm_receipt(
                    tenant_id=str(self.request.auth.openid), doc=qs, lines=lines,
                )
        except DomainError as exc:
            raise DomainAPIException(exc) from exc

        return Response({"detail": "success", "result": result}, status=200)

class DnCancelViewSet(viewsets.ModelViewSet):
    """
        create:
            取消单据（1/2/3/4 -> 9）

        已拣货物退回原库位；已发运（5）不可取消。
    """
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = DnListFilter

    def get_project(self):
        try:
            return self.kwargs.get('pk')
        except Exception:
            return None

    def get_queryset(self):
        id = self.get_project()
        if self.request.user:
            return DnListModel.objects.filter(
                openid=self.request.auth.openid, id=id, is_delete=False
            )
        return DnListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['create']:
            return serializers.DNListUpdateSerializer
        return self.http_method_not_allowed(request=self.request)

    def create(self, request, pk):
        qs = self.get_object()
        warehouse_obj = warehouse.objects.filter(openid=self.request.auth.openid).first()
        try:
            with transaction.atomic():
                apply_transition(
                    doc_model=DnListModel,
                    pk=qs.pk,
                    doc_no=qs.dn_code,
                    event="cancel",
                    operator_id=resolve_operator(request),
                    state_field="dn_status",
                    payload=payload_for_audit(request),
                    doc_type="dn",
                )
                if warehouse_obj is None:
                    raise PreconditionFailed("仓库主数据不存在，无法记账")
                result = cancel_document(
                    tenant_id=str(self.request.auth.openid),
                    warehouse_id=warehouse_obj.id,
                    doc=qs,
                    operator_id=resolve_operator(request),
                    reason=str(request.data.get("reason") or "user_cancel"),
                )
        except DomainError as exc:
            raise DomainAPIException(exc) from exc

        return Response({"detail": "success", "result": result}, status=200)



class FileListDownloadView(viewsets.ModelViewSet):
    renderer_classes = (FileListRenderCN, ) + tuple(api_settings.DEFAULT_RENDERER_CLASSES)
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = DnListFilter

    def get_project(self):
        try:
            id = self.kwargs.get('pk')
            return id
        except:
            return None

    def get_queryset(self):
        id = self.get_project()
        if self.request.user:
            empty_qs = DnListModel.objects.filter(
                Q(openid=self.request.auth.openid, dn_status=1, is_delete=False) & Q(customer=''))
            cur_date = timezone.now()
            date_check = relativedelta(day=1)
            if len(empty_qs) > 0:
                for i in range(len(empty_qs)):
                    if empty_qs[i].create_time <= cur_date - date_check:
                        empty_qs[i].delete()
            if id is None:
                return DnListModel.objects.filter(
                    Q(openid=self.request.auth.openid, is_delete=False) & ~Q(customer=''))
            else:
                return DnListModel.objects.filter(
                    Q(openid=self.request.auth.openid, id=id, is_delete=False) & ~Q(customer=''))
        else:
            return DnListModel.objects.none()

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
        response['Content-Disposition'] = "attachment; filename='dnlist_{}.csv'".format(str(dt.strftime('%Y%m%d%H%M%S%f')))
        return response

class FileDetailDownloadView(viewsets.ModelViewSet):
    renderer_classes = (FileDetailRenderCN, ) + tuple(api_settings.DEFAULT_RENDERER_CLASSES)
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = DnDetailFilter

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
                return DnDetailModel.objects.filter(openid=self.request.auth.openid, is_delete=False)
            else:
                return DnDetailModel.objects.filter(openid=self.request.auth.openid, id=id, is_delete=False)
        else:
            return DnDetailModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['list']:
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
        response['Content-Disposition'] = "attachment; filename='dndetail_{}.csv'".format(str(dt.strftime('%Y%m%d%H%M%S%f')))
        return response
