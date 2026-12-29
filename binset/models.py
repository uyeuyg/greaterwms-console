from django.db import models

class ListModel(models.Model):
    bin_name = models.CharField(max_length=255, verbose_name="Bin Name")
    bin_size = models.CharField(max_length=255, verbose_name="Bin Size")
    bin_property = models.CharField(max_length=11, verbose_name="Bin Property")
    empty_label = models.BooleanField(default=True, verbose_name="Empty Label")
    # --- 上架策略所需的主数据（2026-12-12 追加；均可空/有安全默认，存量数据无需改） ---
    zone_id = models.BigIntegerField(null=True, blank=True, db_index=True,
                                     verbose_name="Zone Id",
                                     help_text="库区；为空表示未分区，上架时不做本区优先")
    capacity = models.BigIntegerField(null=True, blank=True,
                                      verbose_name="Capacity",
                                      help_text="容量（基本单位）；为空表示未知，不据此拒绝上架")
    is_pick_face = models.BooleanField(default=False, verbose_name="Is Pick Face",
                                       help_text="是否为拣货面（补货直达位）")
    is_staging = models.BooleanField(default=False, verbose_name="Is Staging",
                                     help_text="是否为越库/暂存位")
    distance_rank = models.IntegerField(default=0, verbose_name="Distance Rank",
                                        help_text="越小越近；未知填 0，同值按 bin_name 兜底排序")
    creater = models.CharField(max_length=255, verbose_name="Who Created")
    bar_code = models.CharField(max_length=255, verbose_name="Bar Code")
    openid = models.CharField(max_length=255, verbose_name="Openid")
    is_delete = models.BooleanField(default=False, verbose_name='Delete Label')
    create_time = models.DateTimeField(auto_now_add=True, verbose_name="Create Time")
    update_time = models.DateTimeField(auto_now=True, blank=True, null=True, verbose_name="Update Time")

    class Meta:
        db_table = 'binset'
        verbose_name = 'Bin Set'
        verbose_name_plural = "Bin Set"
        ordering = ['bin_name']
