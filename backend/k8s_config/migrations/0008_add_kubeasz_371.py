"""部署基线新增 kubeasz 3.7.1（Kubernetes v1.36.6）。

上游 OSS 只有到 3.7.0 的制品，内网自备了 3.7.1 的源码与镜像（私有仓库
``registry.example.com/ks``），因此这里把版本行补进部署基线，支持的操作系统
沿用 3.7.0 那一行（两者均基于 kubeasz 3.7 系列的系统离线包）。

迁移可回滚：``remove_kubeasz_371`` 只删本迁移新增的那一行版本，不动历史部署记录
（``K8sDeployment`` 里记录的是版本字符串，不受影响）。
"""

from django.db import migrations

VERSION_ROW = {
    'kubernetes_version': '1.36.6',
    'kubeasz_version': '3.7.1',
    'sort_order': 5,
    'remark': 'kubeasz 3.7.1（Kubernetes v1.36.6）；离线镜像由私有仓库提供',
}


def add_kubeasz_371(apps, schema_editor):
    """新增 1.36.6 / 3.7.1 映射，并把 3.7.0 的支持系统复制过来。

    参数：`apps` 表示迁移期应用注册表；`schema_editor` 表示数据库模式编辑器。
    返回：无返回值。
    副作用：写入一行版本映射及其操作系统多对多关系（幂等）。
    """
    K8sVersionMapping = apps.get_model('k8s_config', 'K8sVersionMapping')
    base = K8sVersionMapping.objects.filter(kubeasz_version='3.7.0').first()
    row, created = K8sVersionMapping.objects.get_or_create(
        kubernetes_version=VERSION_ROW['kubernetes_version'],
        defaults={
            'kubeasz_version': VERSION_ROW['kubeasz_version'],
            'is_active': True,
            'sort_order': VERSION_ROW['sort_order'],
            'remark': VERSION_ROW['remark'],
        },
    )
    if not created:
        changed = False
        for field, expected in (
            ('kubeasz_version', VERSION_ROW['kubeasz_version']),
            ('sort_order', VERSION_ROW['sort_order']),
            ('remark', VERSION_ROW['remark']),
        ):
            if getattr(row, field) != expected:
                setattr(row, field, expected)
                changed = True
        if changed:
            row.save(update_fields=['kubeasz_version', 'sort_order', 'remark'])
    if base is not None and not row.supported_systems.exists():
        row.supported_systems.set(base.supported_systems.all())


def remove_kubeasz_371(apps, schema_editor):
    """回滚：删除本迁移新增的版本行。

    参数：`apps` 表示迁移期应用注册表；`schema_editor` 表示数据库模式编辑器。
    返回：无返回值。
    副作用：删除一行版本映射。
    """
    K8sVersionMapping = apps.get_model('k8s_config', 'K8sVersionMapping')
    K8sVersionMapping.objects.filter(
        kubernetes_version=VERSION_ROW['kubernetes_version'],
        kubeasz_version=VERSION_ROW['kubeasz_version'],
    ).delete()


class Migration(migrations.Migration):
    """部署基线：新增 kubeasz 3.7.1。"""

    dependencies = [
        ('k8s_config', '0007_add_centos_7'),
    ]

    operations = [
        migrations.RunPython(add_kubeasz_371, remove_kubeasz_371),
    ]
