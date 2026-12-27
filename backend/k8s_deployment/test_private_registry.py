"""私有镜像仓库的单元测试：目标解析、前缀拼装、kubeasz 改写、离线归档识别。

全部在本机完成：不连仓库、不跑 docker、不改动真实 kubeasz 目录（改写只发生在临时目录里）。
"""

import os
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from k8s_deployment.services import private_registry


# 一份最小 kubeasz 片段：覆盖「特殊改名」与「原样平移」两类占位符，以及 config.yml 的开关。
EZDOWN = """#!/usr/bin/env bash
KUBEASZ_VER=3.7.1
calicoVer=v3.32.4
pauseVer=3.10.2
IMAGES=(
    "calico/cni:$calicoVer"
    "coredns/coredns:1.14.7"
)
"""

CALICO_TMPL = """image: easzlab.io.local:5000/easzlab/cni:{{ calico_ver }}
image: easzlab.io.local:5000/easzlab/node:{{ calico_ver }}
image: easzlab.io.local:5000/easzlab/node-problem-detector:v1.0
image: easzlab.io.local:5000/cilium/cilium:v1.17.4
"""

CONFIG_YML = """ENABLE_MIRROR_REGISTRY: true
INSECURE_REG:
  - "http://easzlab.io.local:5000"
  - "https://reg.yourcompany.com"
SANDBOX_IMAGE: "easzlab.io.local:5000/easzlab/pause:__pause__"
"""


class RegistryTargetTests(SimpleTestCase):
    """目标解析与前缀拼装。"""

    def test_external_target_from_overrides(self):
        """命令行/代码传入的参数优先于环境变量。"""
        target = private_registry.codecare_target(
            mode='external', host='https://registry.example.com/', project='/ks/',
        )
        self.assertTrue(target.is_external)
        self.assertEqual(target.host, 'registry.example.com')
        self.assertEqual(target.project, 'ks')
        self.assertEqual(target.pull_prefix, 'registry.example.com/ks')
        self.assertEqual(target.push_prefix, target.pull_prefix)

    def test_local_target_keeps_upstream_names(self):
        """local 模式保持上游约定：节点拉 easzlab.io.local:5000，平台推 127.0.0.1:5000。"""
        target = private_registry.codecare_target(mode='local', host='')
        self.assertFalse(target.is_external)
        self.assertEqual(target.pull_prefix, 'easzlab.io.local:5000')
        self.assertEqual(target.push_prefix, '127.0.0.1:5000')
        self.assertEqual(
            target.repo('easzlab', 'calico/cni:v3.32.4'),
            'easzlab.io.local:5000/easzlab/cni:v3.32.4',
        )

    def test_external_requires_host(self):
        """开了 external 却没有地址时要当场报错，而不是推出一个空前缀。"""
        with self.assertRaises(private_registry.PrivateRegistryError) as ctx:
            private_registry.codecare_target(mode='external', host='')
        self.assertEqual(ctx.exception.code, 'registry_host_missing')

    def test_describe_hides_password(self):
        """配置摘要不回显口令，只暴露 has_password。"""
        target = private_registry.codecare_target(
            mode='external', host='reg.example.com', project='ks',
            username='robot', password='secret',
        )
        payload = target.describe()
        self.assertTrue(payload['has_password'])
        self.assertNotIn('secret', str(payload))


class RewriteTests(SimpleTestCase):
    """kubeasz 源码改写。"""

    def _tree(self):
        """造一棵最小 kubeasz 树。"""
        tmp = tempfile.mkdtemp()
        root = Path(tmp)
        (root / 'ezdown').write_text(EZDOWN, encoding='utf-8')
        (root / 'roles' / 'calico' / 'templates').mkdir(parents=True)
        (root / 'roles' / 'calico' / 'templates' / 'calico.yaml.j2').write_text(
            CALICO_TMPL, encoding='utf-8')
        (root / 'example').mkdir()
        (root / 'example' / 'config.yml').write_text(CONFIG_YML, encoding='utf-8')
        (root / 'roles' / 'containerd' / 'tasks').mkdir(parents=True)
        (root / 'roles' / 'containerd' / 'tasks' / 'main.yml').write_text(
            'p: "{{ CONTAINERD_CONFIG_DIR }}/certs.d/easzlab.io.local:5000"\n', encoding='utf-8')
        return root

    def test_special_renames_follow_repository_layout(self):
        """easzlab/cni|node 改到 calico/*，node-problem-detector 不被误伤。"""
        root = self._tree()
        target = private_registry.codecare_target(
            mode='external', host='registry.example.com', project='ks')
        private_registry.rewrite_kubeasz_tree(root, target, force=True)
        text = (root / 'roles' / 'calico' / 'templates' / 'calico.yaml.j2').read_text(encoding='utf-8')
        self.assertIn('registry.example.com/ks/calico/cni:{{ calico_ver }}', text)
        self.assertIn('registry.example.com/ks/calico/node:{{ calico_ver }}', text)
        self.assertIn('registry.example.com/ks/easzlab/node-problem-detector:v1.0', text)
        self.assertIn('registry.example.com/ks/cilium/cilium:v1.17.4', text)
        self.assertNotIn('easzlab.io.local:5000/', text)

    def test_config_switches_and_bare_host(self):
        """配置里的 INSECURE_REG 用纯主机名，SANDBOX_IMAGE 用带项目的前缀。"""
        root = self._tree()
        target = private_registry.codecare_target(
            mode='external', host='registry.example.com', project='ks')
        private_registry.rewrite_kubeasz_tree(root, target, force=True)
        text = (root / 'example' / 'config.yml').read_text(encoding='utf-8')
        self.assertIn('ENABLE_MIRROR_REGISTRY: false', text)
        self.assertIn('"https://registry.example.com"', text)
        self.assertIn('SANDBOX_IMAGE: "registry.example.com/ks/easzlab/pause:__pause__"', text)
        self.assertNotIn('reg.yourcompany.com', text)

    def test_certs_dir_is_host_only(self):
        """containerd 的 certs.d 目录必须是纯主机名，不能带项目路径。"""
        root = self._tree()
        target = private_registry.codecare_target(
            mode='external', host='registry.example.com', project='ks')
        private_registry.rewrite_kubeasz_tree(root, target, force=True)
        text = (root / 'roles' / 'containerd' / 'tasks' / 'main.yml').read_text(encoding='utf-8')
        self.assertIn('certs.d/registry.example.com"', text)
        self.assertNotIn('certs.d/registry.example.com/ks', text)

    def test_rewrite_is_idempotent(self):
        """重复改写不叠加：第二次直接命中标记。"""
        root = self._tree()
        target = private_registry.codecare_target(
            mode='external', host='registry.example.com', project='ks')
        first = private_registry.rewrite_kubeasz_tree(root, target, force=True)
        second = private_registry.rewrite_kubeasz_tree(root, target)
        self.assertGreater(len(first['changed']), 0)
        self.assertTrue(second['skipped'])
        self.assertEqual(second['changed'], [])

    def test_local_mode_does_not_touch_tree(self):
        """local 模式不改写（保持上游原样）。"""
        root = self._tree()
        target = private_registry.codecare_target(mode='local', host='')
        result = private_registry.rewrite_kubeasz_tree(root, target)
        self.assertTrue(result['skipped'])
        # 整棵树逐字节保持原样：占位符、开关、certs.d 都不动
        self.assertEqual((root / 'ezdown').read_text(encoding='utf-8'), EZDOWN)
        self.assertEqual((root / 'example' / 'config.yml').read_text(encoding='utf-8'), CONFIG_YML)
        self.assertIn(
            'easzlab.io.local:5000',
            (root / 'roles' / 'calico' / 'templates' / 'calico.yaml.j2').read_text(encoding='utf-8'),
        )


class OfflineTests(SimpleTestCase):
    """离线归档识别与引用改写。"""

    def test_iter_offline_tarballs(self):
        """只认 tar/tar.gz/tgz 后缀。"""
        tmp = tempfile.mkdtemp()
        for name in ('a.tar', 'b.tar.gz', 'c.tgz', 'ignore.txt'):
            (Path(tmp) / name).write_text('x', encoding='utf-8')
        names = [path.name for path in private_registry.iter_offline_tarballs(tmp)]
        self.assertEqual(names, ['a.tar', 'b.tar.gz', 'c.tgz'])

    def test_offline_reference_mapping(self):
        """上游引用改写到私有前缀，并保持 kubeasz 的命名映射。"""
        prefix = 'registry.example.com/ks'
        cases = {
            'calico/cni:v3.32.4': f'{prefix}/calico/cni:v3.32.4',
            'docker.io/calico/node:v3.32.4': f'{prefix}/calico/node:v3.32.4',
            'easzlab/cni:v3.32.4': f'{prefix}/calico/cni:v3.32.4',
            'easzlab/pause:3.10.2': f'{prefix}/easzlab/pause:3.10.2',
            'quay.io/prometheus/node-exporter:v1.9.1': f'{prefix}/prometheus/node-exporter:v1.9.1',
        }
        for source, expected in cases.items():
            self.assertEqual(private_registry.rewrite_offline_reference(source, prefix), expected)

    def test_offline_reference_does_not_double_project(self):
        """归档本身来自私有仓库（已含项目路径）时不能再叠一层 ks/ks。"""
        prefix = 'registry.example.com/ks'
        self.assertEqual(
            private_registry.rewrite_offline_reference(
                'registry.example.com/ks/easzlab/pause:3.10.2', prefix, 'ks'),
            f'{prefix}/easzlab/pause:3.10.2',
        )

    def test_offline_plan_reports_sizes(self):
        """预演结果带归档大小，便于前端展示。"""
        tmp = tempfile.mkdtemp()
        (Path(tmp) / 'x.tar').write_text('12345', encoding='utf-8')
        plan = private_registry.offline_plan(tmp, 'reg/ks')
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]['size'], 5)

    def test_archive_repo_tags_reads_manifest(self):
        """从 docker save 归档里读出 RepoTags，作为推送目标名的来源。"""
        import json
        import tarfile

        tmp = tempfile.mkdtemp()
        archive = Path(tmp) / 'img.tar'
        payload = json.dumps([{'Config': 'x.json', 'RepoTags': ['calico/cni:v3.32.4'],
                               'Layers': []}]).encode('utf-8')
        with tarfile.open(archive, 'w') as tar:
            info = tarfile.TarInfo('manifest.json')
            info.size = len(payload)
            import io
            tar.addfile(info, io.BytesIO(payload))
        self.assertEqual(private_registry.archive_repo_tags(archive), ['calico/cni:v3.32.4'])

    def test_archive_repo_tags_without_manifest(self):
        """不是 docker save 归档时返回空列表而不是抛异常。"""
        import tarfile

        tmp = tempfile.mkdtemp()
        archive = Path(tmp) / 'plain.tar'
        with tarfile.open(archive, 'w') as tar:
            data = b'hello'
            info = tarfile.TarInfo('readme.txt')
            info.size = len(data)
            import io
            tar.addfile(info, io.BytesIO(data))
        self.assertEqual(private_registry.archive_repo_tags(archive), [])
