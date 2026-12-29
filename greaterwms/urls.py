from inventory import adjust_api
from core import console
from django.contrib import admin
from django.conf import settings
from django.urls import path, include, re_path
from django.views.generic.base import TemplateView
from django.contrib.staticfiles.views import serve
from django.views.static import serve as static_serve
from drf_spectacular.views import SpectacularAPIView, SpectacularRedocView, SpectacularSwaggerView
from . import views


def return_static(request, path, insecure=True, **kwargs):
  return serve(request, path, insecure, **kwargs)


urlpatterns = [
    path('admin/', admin.site.urls),
    path('', TemplateView.as_view(template_name='dist/spa/index.html')),
    path('myip/', views.myip, name='myip'),
    path('asn/', include('asn.urls')),
    path('dn/', include('dn.urls')),
    path('staff/', include('staff.urls')),
    path('binset/', include('binset.urls')),
    path('binsize/', include('binsize.urls')),
    path('binproperty/', include('binproperty.urls')),
    path('capital/', include('capital.urls')),
    path('driver/', include('driver.urls')),
    path('stock/', include('stock.urls')),
    path('company/', include('company.urls')),
    path('cyclecount/', include('cyclecount.urls')),
    path('dashboard/', include('dashboard.urls')),
    path('supplier/', include('supplier.urls')),
    path('customer/', include('customer.urls')),
    path('warehouse/', include('warehouse.urls')),
    path('goods/', include('goods.urls')),
    path('goodsunit/', include('goodsunit.urls')),
    path('goodsclass/', include('goodsclass.urls')),
    path('goodscolor/', include('goodscolor.urls')),
    path('goodsbrand/', include('goodsbrand.urls')),
    path('goodsshape/', include('goodsshape.urls')),
    path('goodsspecs/', include('goodsspecs.urls')),
    path('goodsorigin/', include('goodsorigin.urls')),
    path('scanner/', include('scanner.urls')),
    path('payment/', include('payment.urls')),
    path('login/', include('userlogin.urls')),
    path('register/', include('userregister.urls')),
    path('uploadfile/', include('uploadfile.urls')),
    path('api-auth/', include('rest_framework.urls', namespace='rest_framework')),
    re_path(r'^favicon\.ico$', views.favicon, name='favicon'),
    re_path('^css/.*$', views.css, name='css'),
    re_path('^js/.*$', views.js, name='js'),
    re_path('^statics/.*$', views.statics, name='statics'),
    re_path('^fonts/.*$', views.fonts, name='fonts'),
    re_path(r'^robots.txt', views.robots, name='robots'),
    re_path(r'^media/(?P<path>.*)$', static_serve, {'document_root': settings.MEDIA_ROOT}),
    re_path(r'^static/(?P<path>.*)$', return_static, name='static')
]

urlpatterns += [
    # 盘点调账受控入口（v2 风格；复用 adjust_to_actual 服务）
    path("inventory/adjust/", adjust_api.adjust_stock, name="inventory-adjust"),
]

urlpatterns += [
    # AI 控制台：独立页面 + 只读接口（不涉及 Quasar 前端）
    path('ai/console/', console.console_page, name='ai-console'),
    path('ai/console/i18n.js', console.console_i18n_js, name='ai-console-i18n'),
    path('ai/api/agents/', console.api_agents, name='ai-agents'),
    path('ai/api/approvals/', console.api_approvals, name='ai-approvals'),
    path('ai/api/logs/', console.api_logs, name='ai-logs'),
    path('ai/api/overview/', console.api_overview, name='ai-overview'),
    path('ai/api/docs/', console.api_docs, name='ai-docs'),
    path('ai/api/stock/', console.api_stock, name='ai-stock'),
    path('ai/api/recycle/', console.api_recycle, name='ai-recycle'),
    path('ai/api/recycle/restore/', console.api_restore, name='ai-recycle-restore'),
    path('ai/api/recycle/copy/', console.api_recycle_copy, name='ai-recycle-copy'),
    path('ai/api/backup/', console.api_backup, name='ai-backup'),
    path('ai/api/chat/', console.api_chat, name='ai-chat'),
    path('ai/api/agents/<str:agent_id>/toggle/', console.api_toggle_agent,
         name='ai-agent-toggle'),
    path('ai/api/ai-config/', console.api_ai_config, name='ai-config'),
]

urlpatterns += [
    path('api/', SpectacularAPIView.as_view(), name='schema'),
    # Optional UI:
    path('api/debug/', SpectacularSwaggerView.as_view(url_name='schema'), name='swagger-ui'),
    path('api/docs/', SpectacularRedocView.as_view(url_name='schema'), name='docs'),
]
