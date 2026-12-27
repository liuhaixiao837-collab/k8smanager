"""容器网络插件增加 Cilium。

kubeasz 3.7 系列自带 ``roles/cilium`` 与 ``ezdown -X cilium``，编译器也已认识
``__cilium__`` 版本占位符；此前只差模型层的 choices 没放开，导致部署向导里
选不到 Cilium。本迁移只改字段选项，不动任何历史数据（老任务仍取原值）。
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    """放开 cni_plugin 的取值：calico / flannel / cilium。"""

    dependencies = [
        ('k8s_deployment', '0013_k8sdeployment_auto_clean_stale'),
    ]

    operations = [
        migrations.AlterField(
            model_name='k8sdeployment',
            name='cni_plugin',
            field=models.CharField(
                choices=[
                    ('calico', 'Calico'),
                    ('flannel', 'Flannel'),
                    ('cilium', 'Cilium'),
                ],
                default='calico',
                max_length=32,
                verbose_name='容器网络插件',
            ),
        ),
    ]
