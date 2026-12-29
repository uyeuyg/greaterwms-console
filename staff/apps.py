from django.apps import AppConfig
from django.db.models.signals import post_migrate

class StaffConfig(AppConfig):
    name = 'staff'
    def ready(self):
        post_migrate.connect(do_init_data, sender=self)

def do_init_data(sender, **kwargs):
    init_category()

def init_category():
    """
        :return:None
    """
    try:
        from .models import TypeListModel as ls
        if ls.objects.filter(openid__iexact='init_data').exists():
            if ls.objects.filter(openid__iexact='init_data').count() != 7:
                ls.objects.filter(openid__iexact='init_data').delete()
                init_data = [
                    ls(id=1, openid='init_data', staff_type='Manager', creater='GreaterWMS'),
                    ls(id=2, openid='init_data', staff_type='Supplier', creater='GreaterWMS'),
                    ls(id=3, openid='init_data', staff_type='Customer', creater='GreaterWMS'),
                    ls(id=4, openid='init_data', staff_type='Supervisor', creater='GreaterWMS'),
                    ls(id=5, openid='init_data', staff_type='Inbound', creater='GreaterWMS'),
                    ls(id=6, openid='init_data', staff_type='Outbound', creater='GreaterWMS'),
                    ls(id=7, openid='init_data', staff_type='StockControl', creater='GreaterWMS')
                ]
                ls.objects.bulk_create(init_data, batch_size=100)
                _sync_pg_id_sequence(ls)
        else:
            init_data = [
                ls(id=1, openid='init_data', staff_type='Manager', creater='GreaterWMS'),
                ls(id=2, openid='init_data', staff_type='Supplier', creater='GreaterWMS'),
                ls(id=3, openid='init_data', staff_type='Customer', creater='GreaterWMS'),
                ls(id=4, openid='init_data', staff_type='Supervisor', creater='GreaterWMS'),
                ls(id=5, openid='init_data', staff_type='Inbound', creater='GreaterWMS'),
                ls(id=6, openid='init_data', staff_type='Outbound', creater='GreaterWMS'),
                ls(id=7, openid='init_data', staff_type='StockControl', creater='GreaterWMS')
            ]
            ls.objects.bulk_create(init_data, batch_size=100)
            _sync_pg_id_sequence(ls)
    except:
        pass


def _sync_pg_id_sequence(model):
    """PG 下用显式 id 批量插入（init_data）后序列不会前进 -> 后续普通插入撞主键。
    这里把序列推到 max(id)。SQLite 等其它库不需要处理。"""
    from django.db import connection
    if connection.vendor != "postgresql":
        return
    table = model._meta.db_table
    with connection.cursor() as cur:
        cur.execute(
            "SELECT setval(pg_get_serial_sequence(%s, 'id'), "
            "COALESCE((SELECT MAX(id) FROM " + table + "), 1), true)",
            [table],
        )
