"""节点网口改为可选（默认留空 = 按节点 IP 自动识别）。

kubeasz 的 inventory 与 config.yml 里并不写网口名（compiler 零引用），
这个字段只被部署预检用来核对「配置的网卡在节点上存在且 UP」。bond + VLAN
这类设备在 iproute2 里显示成 ``bond0.1113@bond0``，写死 eth0 的默认值
会把合法拓扑误判为失败，因此放宽为可空。
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    """放宽 network_interface：默认空、允许空值。"""

    dependencies = [
        ('k8s_deployment', '0014_alter_k8sdeployment_cni_plugin'),
    ]

    operations = [
        migrations.AlterField(
            model_name='k8sdeployment',
            name='network_interface',
            field=models.CharField(
                blank=True,
                default='',
                max_length=80,
                verbose_name='节点网口',
            ),
        ),
    ]
