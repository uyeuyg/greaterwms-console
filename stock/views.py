from rest_framework import viewsets
from .models import StockListModel, StockBinModel
from . import serializers
from utils.page import MyPageNumberPagination
from rest_framework.filters import OrderingFilter
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.response import Response
from .filter import StockListFilter, StockBinFilter
from .serializers import FileListRenderSerializer, FileBinListRenderSerializer
from django.http import StreamingHttpResponse
from .files import FileListRenderCN, FileListRenderEN, FileBinListRenderCN, FileBinListRenderEN
from rest_framework.settings import api_settings
from django.db import transaction
from uuid import uuid4

from core.api import DomainAPIException, resolve_operator
from domain.errors import DomainError, PreconditionFailed
from stock.services.bin_move_service import move_bin_stock
from warehouse.models import ListModel as warehouse

class StockListViewSet(viewsets.ModelViewSet):
    """
        list:
            Response a data list（all）
    """
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = StockListFilter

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
                return StockListModel.objects.filter(openid=self.request.auth.openid)
            else:
                return StockListModel.objects.filter(openid=self.request.auth.openid, id=id)
        else:
            return StockListModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['list', 'retrieve']:
            return serializers.StockListGetSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

class StockBinViewSet(viewsets.ModelViewSet):
    """
        list:
            Response a data list（all）
    """
    pagination_class = MyPageNumberPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = StockBinFilter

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
                return StockBinModel.objects.filter(openid=self.request.auth.openid)
            else:
                return StockBinModel.objects.filter(openid=self.request.auth.openid, id=id)
        else:
            return StockBinModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['list', 'retrieve']:
            return serializers.StockBinGetSerializer
        elif self.action in ['create', 'update']:
            return serializers.StockBinPostSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    def create(self, request, pk):
        """单条移库（历史接口）。

        原实现是 update 中那套 3×3 属性分支的复制品，连"移完删除全库零行"都照抄了一遍。
        两个入口同一语义却两份代码，改一处必然漏一处；现在统一走 `move_bin_stock()`。
        """
        row = self.get_object()          # 查询集已按租户过滤，别人的行直接 404
        data = self.request.data
        for field in ("move_to_bin", "goods_code", "move_qty"):
            if not data.get(field):
                raise DomainAPIException(PreconditionFailed(f"缺少 {field}"))

        warehouse_obj = warehouse.objects.filter(openid=self.request.auth.openid).first()
        if warehouse_obj is None:
            raise DomainAPIException(PreconditionFailed("仓库主数据不存在，无法记账"))

        request_id = request.META.get("HTTP_X_REQUEST_ID") or data.get("request_id") or ""
        key = f"move1:{request_id}" if request_id else f"move1:auto:{uuid4().hex}"

        try:
            with transaction.atomic():
                result = move_bin_stock(
                    tenant_id=str(self.request.auth.openid),
                    warehouse_id=warehouse_obj.id,
                    goods_code=str(data["goods_code"]),
                    from_bin=str(row.bin_name),
                    to_bin=str(data["move_to_bin"]),
                    qty=int(data["move_qty"]),
                    operator_id=resolve_operator(request),
                    idempotency_key=key,
                )
        except DomainError as exc:
            raise DomainAPIException(exc) from exc

        return Response(result, status=200, headers=self.get_success_headers(result))

    def update(self, request, *args, **kwargs):
        """批量库内移库。

        原实现是「原属性 × 目标属性」两套 3×3 分支（res>0 与 res==0 各写一遍，
        行为其实相同），无事务、无幂等，且移完会删除全库三项归零的库位行。
        现统一走 `move_bin_stock()`。

        幂等：优先取请求头 `X-Request-Id` 或每行的 `request_id`；都没有时退化为随机键
        （不做去重，与旧行为一致）。前端要真幂等，就带一个稳定的 request_id。
        """
        data = self.request.data
        if not isinstance(data, list) or not data:
            raise DomainAPIException(PreconditionFailed("移库请求必须是明细数组"))

        warehouse_obj = warehouse.objects.filter(openid=self.request.auth.openid).first()
        if warehouse_obj is None:
            raise DomainAPIException(PreconditionFailed("仓库主数据不存在，无法记账"))

        batch_id = request.META.get("HTTP_X_REQUEST_ID") or ""
        operator_id = resolve_operator(request)
        results = []

        try:
            with transaction.atomic():
                for idx, line in enumerate(data):
                    for field in ("bin_name", "move_to_bin", "goods_code", "move_qty"):
                        if not line.get(field):
                            raise PreconditionFailed(f"第 {idx + 1} 行缺少 {field}")

                    qty = int(line["move_qty"])
                    key = (
                        f"move:{batch_id}:{idx}" if batch_id
                        else f"move:auto:{uuid4().hex}"
                    )
                    results.append(move_bin_stock(
                        tenant_id=str(self.request.auth.openid),
                        warehouse_id=warehouse_obj.id,
                        goods_code=str(line["goods_code"]),
                        from_bin=str(line["bin_name"]),
                        to_bin=str(line["move_to_bin"]),
                        qty=qty,
                        operator_id=operator_id,
                        idempotency_key=key,
                    ))
        except DomainError as exc:
            raise DomainAPIException(exc) from exc

        headers = self.get_success_headers(results)
        return Response(results, status=200, headers=headers)


class FileListDownloadView(viewsets.ModelViewSet):
    renderer_classes = (FileListRenderCN, ) + tuple(api_settings.DEFAULT_RENDERER_CLASSES)
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = StockListFilter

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
                return StockListModel.objects.filter(openid=self.request.auth.openid)
            else:
                return StockListModel.objects.filter(openid=self.request.auth.openid, id=id)
        else:
            return StockListModel.objects.none()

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
        response['Content-Disposition'] = "attachment; filename='stocklist_{}.csv'".format(str(dt.strftime('%Y%m%d%H%M%S%f')))
        return response

class FileBinListDownloadView(viewsets.ModelViewSet):
    renderer_classes = (FileBinListRenderCN, ) + tuple(api_settings.DEFAULT_RENDERER_CLASSES)
    filter_backends = [DjangoFilterBackend, OrderingFilter, ]
    ordering_fields = ['id', "create_time", "update_time", ]
    filter_class = StockBinFilter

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
                return StockBinModel.objects.filter(openid=self.request.auth.openid)
            else:
                return StockBinModel.objects.filter(openid=self.request.auth.openid, id=id)
        else:
            return StockBinModel.objects.none()

    def get_serializer_class(self):
        if self.action in ['list']:
            return serializers.FileBinListRenderSerializer
        else:
            return self.http_method_not_allowed(request=self.request)

    def get_lang(self, data):
        lang = self.request.META.get('HTTP_LANGUAGE')
        if lang:
            if lang == 'zh-hans':
                return FileBinListRenderCN().render(data)
            else:
                return FileBinListRenderEN().render(data)
        else:
            return FileBinListRenderEN().render(data)

    def list(self, request, *args, **kwargs):
        from datetime import datetime
        dt = datetime.now()
        data = (
            FileBinListRenderSerializer(instance).data
            for instance in self.filter_queryset(self.get_queryset())
        )
        renderer = self.get_lang(data)
        response = StreamingHttpResponse(
            renderer,
            content_type="text/csv"
        )
        response['Content-Disposition'] = "attachment; filename='stockbinlist_{}.csv'".format(str(dt.strftime('%Y%m%d%H%M%S%f')))
        return response
