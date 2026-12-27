"""私有镜像仓库运维命令：查看配置 / 改写 kubeasz 源码 / 导入离线镜像。

用于「离线镜像 + 私有仓库」这条链路的日常维护与排障：

    python manage.py kubeasz_registry show
    python manage.py kubeasz_registry rewrite --root /etc/kubeasz
    python manage.py kubeasz_registry plan    --root /etc/kubeasz
    python manage.py kubeasz_registry import-offline --dir /data/offline-images

参数来源优先级：命令行参数 > 环境变量（``K8S_DEPLOY_REGISTRY_*``）> 默认值，
因此同一份镜像不需要改 compose 就能切换仓库。
"""

import os
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from k8s_deployment.services import private_registry


class Command(BaseCommand):
    """私有镜像仓库相关子命令入口。"""

    help = '私有镜像仓库：查看配置 / 改写 kubeasz 镜像地址 / 导入离线镜像'

    def add_arguments(self, parser):
        """注册子命令与公共参数。

        参数：`parser` 表示 argparse 解析器。
        返回：无返回值。
        副作用：只修改解析器。
        """
        parser.add_argument(
            'action',
            choices=('show', 'rewrite', 'plan', 'import-offline'),
            help='show=查看生效配置；rewrite=改写 kubeasz 源码；plan=预演改写；import-offline=导入离线镜像',
        )
        parser.add_argument('--root', default=settings.K8S_DEPLOY_KUBEASZ_ROOT,
                            help='kubeasz 源码目录（默认取 settings.K8S_DEPLOY_KUBEASZ_ROOT）')
        parser.add_argument('--dir', dest='offline_dir', default='',
                            help='离线镜像目录（默认取 settings.K8S_DEPLOY_OFFLINE_IMAGES_DIR）')
        parser.add_argument('--registry', dest='host', default='', help='仓库地址，如 registry.example.com')
        parser.add_argument('--project', default='', help='项目前缀，如 ks')
        parser.add_argument('--force', action='store_true', help='忽略标记强制改写')
        parser.add_argument('--dry-run', action='store_true', help='只统计，不落盘')

    def handle(self, *args, **options):
        """按子命令分发。

        参数：`options` 表示命令行解析结果。
        返回：无返回值（结果打印到 stdout）。
        副作用：``rewrite`` 会改写磁盘文件；``import-offline`` 会推送镜像。
        """
        target = private_registry.codecare_target(
            host=options.get('host') or None,
            project=options.get('project') or None,
            offline_dir=options.get('offline_dir') or None,
        )
        action = options['action']

        if action == 'show':
            self._show(target)
        elif action == 'plan':
            self._plan(target, options)
        elif action == 'rewrite':
            self._rewrite(target, options)
        else:
            self._import_offline(target)

    # ---- 子命令实现 ----------------------------------------------------
    def _show(self, target):
        """打印生效的仓库配置与离线目录概况。"""
        payload = target.describe()
        self.stdout.write('镜像仓库配置：')
        for key, value in payload.items():
            self.stdout.write(f'  {key:14s} = {value}')
        archives = private_registry.iter_offline_tarballs(target.offline_dir)
        self.stdout.write(f'离线镜像归档：{len(archives)} 个'
                          + (f'（{target.offline_dir}）' if target.offline_dir else '（未配置目录）'))
        if not target.is_external:
            self.stdout.write(self.style.WARNING(
                '当前是 local 模式：平台会临时起 registry:2，节点从 easzlab.io.local:5000 拉取。'
            ))

    def _plan(self, target, options):
        """预演改写：统计残留占位符数量。"""
        root = Path(options['root'])
        ezdown = root / 'ezdown'
        if not ezdown.exists():
            raise CommandError(f'目录不像 kubeasz 源码（缺 ezdown）：{root}')
        hits = 0
        files = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in {'.git', 'clusters'}]
            for filename in filenames:
                if not (filename.endswith(private_registry._TEXT_SUFFIXES)
                        or filename in private_registry._TEXT_NAMES):
                    continue
                path = Path(dirpath) / filename
                try:
                    text = path.read_text(encoding='utf-8')
                except (UnicodeDecodeError, OSError):
                    continue
                count = text.count(private_registry._PLACEHOLDER)
                if count:
                    hits += count
                    files += 1
        self.stdout.write(f'待改写占位符 {hits} 处，分布在 {files} 个文件；目标前缀 {target.pull_prefix}')
        if hits == 0:
            self.stdout.write('源码已全部指向私有仓库（或没有占位符）。')

    def _rewrite(self, target, options):
        """执行改写。"""
        if not target.is_external:
            raise CommandError('rewrite 需要外部私有仓库模式：请设置 K8S_DEPLOY_REGISTRY_HOST 或用 --registry。')
        result = private_registry.rewrite_kubeasz_tree(
            options['root'], target, force=bool(options.get('force')),
        )
        if result['skipped']:
            self.stdout.write(f'已改写为 {result["prefix"]}（标记命中，未重复改写；--force 可强制）。')
            return
        self.stdout.write(self.style.SUCCESS(
            f'已改写 {len(result["changed"])} 个文件 → {result["prefix"]}'
        ))
        if options.get('dry_run'):
            self.stdout.write('（--dry-run 仅统计，实际未落盘）')

    def _import_offline(self, target):
        """导入离线镜像并推送到私有仓库。"""
        if not target.is_external:
            raise CommandError('import-offline 需要外部私有仓库模式。')
        result = private_registry.import_offline_archives(
            target, log=lambda message: self.stdout.write(message),
        )
        self.stdout.write(self.style.SUCCESS(
            f'导入完成：{result["archives"]} 个归档，推送 {len(result["pushed"])} 个镜像。'
        ))
