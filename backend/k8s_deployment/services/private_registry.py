"""私有镜像仓库支持（离线镜像 / kubeasz 镜像地址改写 / 推送）。

平台默认的镜像分发方式是在部署机上临时起一个 ``registry:2``，把 kubeasz 制品里的
镜像 tar 导进去，再让集群节点从 ``easzlab.io.local:5000`` 拉取（见 ``registry``）。
这种方式要求**部署机能跑 docker 且节点能回连部署机**；在已经统一了私有仓库的
环境里（例如 ``registry.example.com/ks``）既多余又不可用。

本模块提供「外部私有仓库」模式：

1. **可配置**：仓库地址与项目前缀来自环境变量（也可由调用方显式覆盖），
   例如 ``K8S_DEPLOY_REGISTRY_HOST=registry.example.com``、
   ``K8S_DEPLOY_REGISTRY_PROJECT=ks`` → 镜像前缀 ``registry.example.com/ks``；
2. **离线镜像文件**：``K8S_DEPLOY_OFFLINE_IMAGES_DIR`` 指向 ``docker save`` 产物目录时，
   直接 ``docker load`` → 重打 tag → 推送，不再从 OSS 拉 tar；
3. **kubeasz 改写**：把 kubeasz 源码里的 ``easzlab.io.local:5000`` 占位符改写成
   私有前缀，并同步 ``example/config.yml`` 的 ``INSECURE_REG`` / ``SANDBOX_IMAGE``，
   使 ``ezctl setup`` 生成的清单直接引用私有仓库。

改写映射（与私有仓库里 kubeasz 3.x 的既有命名保持一致）：

===============================  ==========================================
占位符                            私有仓库路径（前缀之后的部分）
===============================  ==========================================
``easzlab.io.local:5000/easzlab/cni``                 ``calico/cni``
``easzlab.io.local:5000/easzlab/node``                ``calico/node``
``easzlab.io.local:5000/easzlab/kube-controllers``    ``calico/kube-controllers``
``easzlab.io.local:5000/easzlab/coredns``             ``coredns/coredns``
``easzlab.io.local:5000/easzlab/k8s-dns-node-cache``  ``dns/k8s-dns-node-cache``
``easzlab.io.local:5000/easzlab/metrics-server``      ``metrics-server/metrics-server``
``easzlab.io.local:5000/easzlab/pause``               ``easzlab/pause``
其余 ``easzlab.io.local:5000/<path>``                  ``<path>``（原样平移）
===============================  ==========================================
"""

from __future__ import annotations

import json
import os
import re
import tarfile
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

# 与 kubeasz 占位符一一对应的改名规则；顺序敏感：长键在前，避免 easzlab/node 误伤
# easzlab/node-problem-detector 这类名字。
_PLACEHOLDER = 'easzlab.io.local:5000'
_SPECIAL_RENAMES = (
    ('/easzlab/kube-controllers:', '/calico/kube-controllers:'),
    ('/easzlab/k8s-dns-node-cache:', '/dns/k8s-dns-node-cache:'),
    ('/easzlab/metrics-server:', '/metrics-server/metrics-server:'),
    ('/easzlab/cni:', '/calico/cni:'),
    ('/easzlab/node:', '/calico/node:'),
    ('/easzlab/coredns:', '/coredns/coredns:'),
    ('/easzlab/pause:', '/easzlab/pause:'),
)
# 标记文件：记录改写过的前缀，重复改写幂等
MARKER_NAME = '.private-registry.json'
# 参与改写的文本文件后缀与特殊文件名（与上游 ezdown / ezctl 保持一致）
_TEXT_SUFFIXES = ('.yml', '.yaml', '.j2')
_TEXT_NAMES = ('ezdown', 'ezctl')
# docker save 归档的常见后缀
_ARCHIVE_SUFFIXES = ('.tar', '.tar.gz', '.tgz')

MODE_LOCAL = 'local'
MODE_EXTERNAL = 'external'


class PrivateRegistryError(Exception):
    """私有仓库配置或操作失败。

    参数：`code` 表示给接口层用的错误码；`message` 表示面向用户的中文说明。
    返回：异常实例。
    副作用：不改动任何仓库状态。
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _as_bool(value, default=False):
    """把环境变量里的布尔写法解析成 bool。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {'1', 'true', 'yes', 'on'}


def _clean_host(value: str) -> str:
    """把仓库地址规整成 ``host[:port]``。

    参数：`value` 表示用户输入，可能带 ``http(s)://``、结尾斜杠或项目路径。
    返回：返回不含协议与多余斜杠的地址。
    副作用：纯计算。
    """
    text = str(value or '').strip()
    text = re.sub(r'^[a-zA-Z]+://', '', text)
    return text.rstrip('/')


def _clean_project(value: str) -> str:
    """把项目（命名空间前缀）规整成不带首尾斜杠的形式。"""
    return str(value or '').strip().strip('/')


@dataclass
class RegistryTarget:
    """一次部署使用的镜像仓库目标。

    参数：`mode` 表示 ``local``（平台临时 registry）或 ``external``（既有私有仓库）；
        `host` 表示 ``host[:port]``；`project` 表示项目前缀（可空）；
        `insecure` 表示是否允许明文/自签；`username`/`password` 表示推送凭据；
        `offline_dir` 表示离线镜像文件目录（可选）。
    返回：数据类实例。
    副作用：不访问网络、不修改磁盘。
    """

    mode: str = MODE_LOCAL
    host: str = ''
    project: str = ''
    insecure: bool = True
    username: str = ''
    password: str = field(default='', repr=False)
    offline_dir: str = ''

    @property
    def is_external(self) -> bool:
        """是否使用外部私有仓库。"""
        return self.mode == MODE_EXTERNAL

    @property
    def pull_prefix(self) -> str:
        """集群侧拉取使用的镜像前缀（``host/project``）。"""
        if not self.is_external:
            return 'easzlab.io.local:5000'
        return f'{self.host}/{self.project}' if self.project else self.host

    @property
    def push_prefix(self) -> str:
        """推送时使用的镜像前缀。

        外部仓库的推送地址与拉取地址一致；本地模式下保持平台原行为
        （推给 ``127.0.0.1:5000``，节点侧仍按 ``easzlab.io.local:5000`` 拉）。
        """
        if self.is_external:
            return self.pull_prefix
        return '127.0.0.1:5000'

    def repo(self, namespace: str, image: str) -> str:
        """拼出 ``<pull_prefix>/<namespace>/<镜像名>:<标签>``。

        参数：`namespace` 表示仓库命名空间；`image` 表示源镜像引用。
        返回：返回完整镜像引用。
        副作用：纯计算。
        """
        name = image.split('/')[-1]
        return f'{self.pull_prefix}/{namespace}/{name}'

    def describe(self) -> dict:
        """返回可序列化的配置摘要（不含口令）。"""
        return {
            'mode': self.mode,
            'host': self.host,
            'project': self.project,
            'pull_prefix': self.pull_prefix,
            'push_prefix': self.push_prefix,
            'insecure': bool(self.insecure),
            'username': self.username,
            'has_password': bool(self.password),
            'offline_dir': self.offline_dir,
        }


def codecare_target(**overrides) -> RegistryTarget:
    """按「显式参数 > 环境变量 > 默认值」组装仓库目标。

    参数：`overrides` 支持 mode/host/project/insecure/username/password/offline_dir。
    返回：返回 ``RegistryTarget``。
    副作用：只读环境变量。
    """
    # 平台设置（UI 可改）优先于环境变量：运维在界面上改完即生效，不用改 compose。
    db_values = db_config()
    merged = {}
    for field_name in ('mode', 'host', 'project', 'insecure', 'username', 'password', 'offline_dir'):
        value = db_values.get(field_name)
        if value not in (None, '', []):
            merged[field_name] = value
    merged.update({k: v for k, v in overrides.items() if v not in (None, '')})

    mode = str(
        merged.get('mode')
        or os.getenv('K8S_DEPLOY_REGISTRY_MODE')
        or (MODE_EXTERNAL if os.getenv('K8S_DEPLOY_REGISTRY_HOST') else MODE_LOCAL)
    ).strip().lower()
    if mode not in (MODE_LOCAL, MODE_EXTERNAL):
        raise PrivateRegistryError(
            'registry_mode_invalid',
            f'镜像仓库模式只能是 {MODE_LOCAL} 或 {MODE_EXTERNAL}，收到 {mode!r}。',
        )
    host = _clean_host(merged.get('host') or os.getenv('K8S_DEPLOY_REGISTRY_HOST', ''))
    project = _clean_project(
        merged.get('project') or os.getenv('K8S_DEPLOY_REGISTRY_PROJECT', '')
    )
    insecure = _as_bool(
        merged.get('insecure', os.getenv('K8S_DEPLOY_REGISTRY_INSECURE')),
        default=True,
    )
    username = str(
        merged.get('username') or os.getenv('K8S_DEPLOY_REGISTRY_USERNAME', '')
    )
    password = str(
        merged.get('password') or os.getenv('K8S_DEPLOY_REGISTRY_PASSWORD', '')
    )
    offline_dir = str(
        merged.get('offline_dir') or os.getenv('K8S_DEPLOY_OFFLINE_IMAGES_DIR', '')
    )
    if mode == MODE_EXTERNAL and not host:
        raise PrivateRegistryError(
            'registry_host_missing',
            '已启用外部私有仓库模式，但 K8S_DEPLOY_REGISTRY_HOST 为空。',
        )
    return RegistryTarget(
        mode=mode, host=host, project=project, insecure=insecure,
        username=username, password=password, offline_dir=offline_dir,
    )


def db_config() -> dict:
    """读取平台设置里保存的私有仓库配置（UI「平台设置 → 私有镜像仓库」）。

    参数：无。
    返回：返回设置字典；未配置、表不可用或值不合法时返回空字典。
    副作用：只读数据库（EncryptedJSONField 会解密敏感字段）。
    """
    try:
        from ops.models import SystemSetting

        row = SystemSetting.objects.filter(key='k8s.registry').first()
        value = row.value if row is not None else None
        return dict(value) if isinstance(value, dict) else {}
    except Exception:
        # 迁移未执行 / 数据库不可用时退回环境变量，不能因为读设置失败就部署不了。
        return {}


def save_db_config(payload: dict, keep_mask: str = '********') -> dict:
    """把 UI 提交的仓库配置写入平台设置（幂等）。

    参数：`payload` 表示表单值；`keep_mask` 表示敏感字段的掩码，收到掩码时保留旧值。
    返回：返回保存后的设置字典。
    副作用：写入 ``SystemSetting(key='k8s.registry')``。
    """
    from ops.models import SystemSetting

    row, _ = SystemSetting.objects.get_or_create(key='k8s.registry')
    current = dict(row.value) if isinstance(row.value, dict) else {}
    incoming = dict(payload or {})
    if incoming.get('password') in (keep_mask, '', None):
        incoming.pop('password', None)
    merged = {**current, **incoming}
    merged.setdefault('mode', MODE_EXTERNAL if merged.get('host') else MODE_LOCAL)
    row.value = merged
    row.description = '私有镜像仓库配置（kubeasz 镜像地址改写与推送目标）'
    row.save(update_fields=['value', 'description'])
    return merged


def probe(target: RegistryTarget, timeout: int = 8) -> dict:
    """探测私有仓库是否可达（只做 HTTP 层判断，不改仓库）。

    参数：`target` 表示仓库目标；`timeout` 表示超时秒数。
    返回：返回 ``{'reachable': bool, 'status': int|None, 'scheme': str, 'message': str}``。
    副作用：发一次 HTTP 请求。
    """
    import requests
    import urllib3

    urllib3.disable_warnings()
    last_error = ''
    for scheme in ('https', 'http'):
        url = f'{scheme}://{target.host}/v2/'
        try:
            response = requests.get(url, timeout=timeout, verify=False)
            if response.status_code in (200, 401):
                return {
                    'reachable': True, 'status': response.status_code, 'scheme': scheme,
                    'message': f'{url} 可访问（HTTP {response.status_code}）',
                }
            last_error = f'{url} 返回 HTTP {response.status_code}'
        except Exception as exc:  # 网络错误统一归为不可达，并把原因带回前端
            last_error = f'{url} 不可访问：{str(exc)[:160]}'
    return {'reachable': False, 'status': None, 'scheme': '', 'message': last_error or '不可达'}


def _rewrite_text(text: str, prefix: str, host: str) -> str:
    """把一段文本里的 kubeasz 占位符改写成私有前缀。

    参数：`text` 表示原始文件内容；`prefix` 表示 ``host/project``；`host` 表示纯主机名。
    返回：返回改写后的内容。
    副作用：纯计算。
    """
    out = text
    for old, new in _SPECIAL_RENAMES:
        out = out.replace(_PLACEHOLDER + old, prefix + new)
    # 其余镜像路径平移到项目前缀下
    out = out.replace(_PLACEHOLDER + '/', prefix + '/')
    # 剩下的是「裸地址」（如 INSECURE_REG 的 URL），只能落到主机名，不能带项目路径
    out = out.replace(_PLACEHOLDER, host)
    # containerd 的 certs.d 目录按主机名组织，不能出现项目路径
    out = out.replace(f'certs.d/{prefix}', f'certs.d/{host}')
    return out


def _rewrite_config(text: str, prefix: str, host: str) -> str:
    """改写 ``example/config.yml`` 里的集群级开关。"""
    out = text.replace('ENABLE_MIRROR_REGISTRY: true', 'ENABLE_MIRROR_REGISTRY: false')
    out = re.sub(r'(?m)^(\s*-\s*)"https?://[^"]*"\s*$', r'\1"https://%s"' % host, out, count=0)
    out = out.replace(f'{prefix}/easzlab/pause:__pause__', f'{prefix}/easzlab/pause:__pause__')
    if 'SANDBOX_IMAGE:' in out and _PLACEHOLDER in out:
        out = out.replace(_PLACEHOLDER + '/easzlab/pause:', prefix + '/easzlab/pause:')
    return out


def rewrite_kubeasz_tree(root, target: RegistryTarget, force=False) -> dict:
    """把 kubeasz 源码树里的镜像地址改写为 ``target`` 的私有前缀。

    参数：`root` 表示 kubeasz 源码目录；`target` 表示仓库目标；`force` 表示已有标记也重写。
    返回：返回 ``{'changed': [...], 'prefix': ..., 'skipped': bool}``。
    副作用：原地改写文本文件，并写入 ``.private-registry.json`` 标记。
    """
    root = Path(root)
    if not (root / 'ezdown').exists():
        raise PrivateRegistryError('kubeasz_missing', f'目录不像 kubeasz 源码（缺 ezdown）：{root}')
    if not target.is_external:
        return {'changed': [], 'prefix': target.pull_prefix, 'skipped': True}
    prefix, host = target.pull_prefix, target.host
    marker = root / MARKER_NAME
    if marker.exists() and not force:
        try:
            payload = json.loads(marker.read_text(encoding='utf-8'))
        except ValueError:
            payload = {}
        if payload.get('prefix') == prefix:
            return {'changed': [], 'prefix': prefix, 'skipped': True}

    changed = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in {'.git', 'clusters'}]
        for filename in filenames:
            if not (filename.endswith(_TEXT_SUFFIXES) or filename in _TEXT_NAMES):
                continue
            path = Path(dirpath) / filename
            try:
                original = path.read_text(encoding='utf-8')
            except (UnicodeDecodeError, OSError):
                continue
            if filename == 'config.yml' and path.parent.name == 'example':
                updated = _rewrite_config(_rewrite_text(original, prefix, host), prefix, host)
            else:
                updated = _rewrite_text(original, prefix, host)
            if updated != original:
                path.write_text(updated, encoding='utf-8', newline='\n')
                changed.append(str(path.relative_to(root)))
    marker.write_text(
        json.dumps({'prefix': prefix, 'host': host, 'files': len(changed)}, ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    return {'changed': changed, 'prefix': prefix, 'skipped': False}


def iter_offline_tarballs(directory) -> list:
    """列出离线镜像目录里的 ``docker save`` 归档。

    参数：`directory` 表示目录路径。
    返回：返回按名字排序的 ``Path`` 列表。
    副作用：只读目录。
    """
    root = Path(directory)
    if not root.is_dir():
        return []
    return sorted(
        path for path in root.iterdir()
        if path.is_file() and path.name.endswith(_ARCHIVE_SUFFIXES)
    )


def rewrite_offline_reference(reference: str, prefix: str, project: str = '') -> str:
    """把 ``docker load`` 得到的上游镜像引用改写到私有前缀。

    参数：`reference` 表示如 ``calico/cni:v3.32.4`` 或 ``docker.io/calico/cni:v3.32.4``；
        `prefix` 表示私有前缀；`project` 表示项目前缀（如 ``ks``），用于识别
        「归档里已经带了项目路径」的情况，避免拼成 ``ks/ks/...``。
    返回：返回 ``<prefix>/<原命名空间>/<镜像>:<标签>``。
    副作用：纯计算。
    """
    ref = reference.strip()
    if not ref:
        raise PrivateRegistryError('offline_reference_empty', '离线镜像引用为空。')
    head, _, tail = ref.partition('/')
    if '.' in head or ':' in head:
        # 带 registry 主机名（docker.io / quay.io:443 …），去掉它
        ref = tail or ref
    # 归档可能是从私有仓库本身 pull 下来的（RepoTags 已含 <host>/<project>/…），
    # 这里把项目层再剥一次，保证最终只出现一个项目前缀。
    project = str(project or '').strip().strip('/')
    if project and (ref == project or ref.startswith(project + '/')):
        ref = ref[len(project):].lstrip('/')
    mapping = {
        'easzlab/cni': 'calico/cni',
        'easzlab/node': 'calico/node',
        'easzlab/kube-controllers': 'calico/kube-controllers',
        'easzlab/coredns': 'coredns/coredns',
        'easzlab/k8s-dns-node-cache': 'dns/k8s-dns-node-cache',
        'easzlab/metrics-server': 'metrics-server/metrics-server',
    }
    for old, new in mapping.items():
        if ref == old or ref.startswith(old + ':'):
            ref = new + ref[len(old):]
            break
    return f'{prefix}/{ref}'


def offline_plan(directory, prefix: str) -> list:
    """为离线归档目录生成导入计划（不执行）。

    参数：`directory` 表示目录；`prefix` 表示私有前缀。
    返回：返回 ``[{'archive': str, 'size': int}]``。
    副作用：只读目录。
    """
    return [
        {'archive': str(path), 'size': path.stat().st_size}
        for path in iter_offline_tarballs(directory)
    ]


def dockerfile_for_offline(prefix: str) -> str:
    """给出「离线 tar 与私有仓库」的推荐目录约定说明（供文档与命令输出复用）。"""
    return (
        f'把 docker save 产物放到离线目录（K8S_DEPLOY_OFFLINE_IMAGES_DIR），'
        f'平台会 docker load 后重打 tag 成 {prefix}/<命名空间>/<镜像>:<标签> 并推送。'
    )


# ---- 执行侧：登录 / 离线导入 / 推送 --------------------------------------

# 单条 docker 命令超时：镜像 load/push 在慢盘上可能跑上十几分钟。
COMMAND_TIMEOUT = 1800
# 优先使用的无守护进程工具：crane 直接读写仓库，不需要 docker daemon（容器化部署时尤其重要）。
CRANE_CANDIDATES = ('/usr/local/bin/crane', '/usr/bin/crane', 'crane')


def _crane_binary():
    """返回可用的 crane 可执行文件路径；没有则返回空串。"""
    configured = os.getenv('K8S_DEPLOY_CRANE_PATH', '').strip()
    candidates = ([configured] if configured else []) + list(CRANE_CANDIDATES)
    for candidate in candidates:
        if not candidate:
            continue
        found = shutil.which(candidate)
        if found:
            return found
    return ''


def _crane(argv, cwd='.'):
    """执行一条 crane 命令，返回 ``(rc, stdout, stderr)``。"""
    binary = _crane_binary()
    if not binary:
        raise PrivateRegistryError('crane_missing', '未找到 crane，可设置 K8S_DEPLOY_CRANE_PATH 指定。')
    proc = subprocess.run(
        [binary, *argv], cwd=str(cwd), capture_output=True, timeout=COMMAND_TIMEOUT,
    )
    return proc.returncode, proc.stdout.decode('utf-8', 'replace'), proc.stderr.decode('utf-8', 'replace')


def archive_repo_tags(path) -> list:
    """读取 ``docker save`` 归档里 ``manifest.json`` 的 ``RepoTags``。

    参数：`path` 表示归档路径（tar / tar.gz / tgz）。
    返回：返回镜像引用列表（可能为空）。
    副作用：只读归档。
    """
    mode = 'r:gz' if str(path).endswith(('.tar.gz', '.tgz')) else 'r:'
    try:
        with tarfile.open(path, mode) as archive:
            try:
                member = archive.getmember('manifest.json')
            except KeyError:
                return []
            payload = json.loads(archive.extractfile(member).read().decode('utf-8'))
    except (tarfile.TarError, OSError, ValueError):
        return []
    tags = []
    for item in payload if isinstance(payload, list) else []:
        for tag in (item.get('RepoTags') or []):
            if tag and tag not in tags:
                tags.append(str(tag))
    return tags


def _docker(argv, cwd='.', extra_env=None):
    """在本机执行一条 docker 命令并返回 ``(rc, stdout, stderr)``。

    参数：`argv` 表示命令与参数（不含 docker）；`cwd` 表示工作目录；
        `extra_env` 表示附加环境变量。
    返回：返回三元组。
    副作用：启动子进程；不写仓库以外的文件。
    """
    env = dict(os.environ)
    if extra_env:
        env.update({str(key): str(value) for key, value in extra_env.items()})
    proc = subprocess.run(
        ['docker', *argv],
        cwd=str(cwd),
        capture_output=True,
        timeout=COMMAND_TIMEOUT,
        env=env,
    )
    return proc.returncode, proc.stdout.decode('utf-8', 'replace'), proc.stderr.decode('utf-8', 'replace')


def registry_login(target: RegistryTarget, cwd='.') -> str:
    """登录私有仓库（有用户名才登录）。

    参数：`target` 表示仓库目标；`cwd` 表示工作目录。
    返回：返回使用的方式（``crane`` / ``docker`` / ``''`` 表示未登录）。
    副作用：写入凭据文件（``~/.docker/config.json``）。

    优先用 crane：容器化部署时镜像里没有 docker daemon，``docker login`` 会失败；
    口令只经 stdin 传递，不出现在命令行参数里（``ps`` 看不到）。
    """
    if not target.username:
        return ''
    binary = _crane_binary()
    if binary:
        proc = subprocess.run(
            [binary, 'auth', 'login', target.host,
             '--username', target.username, '--password-stdin'],
            cwd=str(cwd),
            input=target.password.encode('utf-8'),
            capture_output=True,
            timeout=120,
        )
        if proc.returncode != 0:
            message = (proc.stderr or proc.stdout).decode('utf-8', 'replace').strip()
            raise PrivateRegistryError(
                'registry_login_failed',
                f'登录私有仓库 {target.host} 失败：{message or "未知错误"}',
            )
        return 'crane'
    proc = subprocess.run(
        ['docker', 'login', target.host, '--username', target.username, '--password-stdin'],
        cwd=str(cwd),
        input=target.password.encode('utf-8'),
        capture_output=True,
        timeout=120,
    )
    if proc.returncode != 0:
        message = proc.stderr.decode('utf-8', 'replace').strip() or proc.stdout.decode('utf-8', 'replace').strip()
        raise PrivateRegistryError(
            'registry_login_failed',
            f'登录私有仓库 {target.host} 失败：{message or "未知错误"}',
        )
    return 'docker'


def _loaded_images(output: str) -> list:
    """从 ``docker load`` 的输出里解析出导入的镜像引用。"""
    refs = []
    for line in output.splitlines():
        line = line.strip()
        for prefix in ('Loaded image:', 'Loaded image ID:'):
            if line.startswith(prefix):
                ref = line[len(prefix):].strip()
                if ref and not ref.startswith('sha256:'):
                    refs.append(ref)
    return refs


def import_offline_archives(target: RegistryTarget, cwd='.', log=None) -> dict:
    """把离线目录里的 ``docker save`` 归档导入并推送到私有仓库。

    参数：`target` 表示仓库目标（``offline_dir`` 必须存在）；`cwd` 表示工作目录；
        `log` 表示可选日志函数 ``log(message)``。
    返回：返回 ``{'archives': int, 'pushed': [...]}``。
    副作用：在本机 docker 导入镜像并推送，会占用磁盘与网络。
    """
    if not target.is_external:
        raise PrivateRegistryError('registry_mode_local', '离线镜像导入只适用于外部私有仓库模式。')
    archives = iter_offline_tarballs(target.offline_dir)
    if not archives:
        raise PrivateRegistryError(
            'offline_dir_empty',
            f'离线镜像目录为空或不存在：{target.offline_dir or "(未配置 K8S_DEPLOY_OFFLINE_IMAGES_DIR)"}',
        )
    method = registry_login(target, cwd=cwd)
    use_crane = bool(_crane_binary())
    pushed = []
    for archive in archives:
        if log:
            megabytes = archive.stat().st_size / 1024 / 1024
            log(f'导入离线镜像 {archive.name}（{megabytes:.1f} MB）')
        if use_crane:
            # 不经过 docker daemon：crane 直接读归档并推仓库，容器里也能跑。
            tags = archive_repo_tags(archive)
            if not tags:
                raise PrivateRegistryError(
                    'offline_tags_missing',
                    f'{archive.name} 里没有 manifest.json 的 RepoTags，无法确定目标镜像名；'
                    '请用 docker save 重新导出（不要用 --no-trunc 之外的非标准工具）。',
                )
            for tag in tags:
                destination = rewrite_offline_reference(tag, target.pull_prefix, target.project)
                rc, out, err = _crane(['push', '--insecure', str(archive), destination], cwd=cwd)
                if rc != 0:
                    raise PrivateRegistryError(
                        'offline_push_failed',
                        f'推送 {destination} 失败：{(err or out).strip()[:400]}',
                    )
                pushed.append(destination)
                if log:
                    log(f'已推送 {destination}（crane）')
            continue
        rc, out, err = _docker(['load', '-i', str(archive)], cwd=cwd)
        if rc != 0:
            raise PrivateRegistryError(
                'offline_load_failed',
                f'导入 {archive.name} 失败：{(err or out).strip()[:400]}',
            )
        for ref in _loaded_images(out + '\n' + err):
            destination = rewrite_offline_reference(ref, target.pull_prefix, target.project)
            rc_t, out_t, err_t = _docker(['tag', ref, destination], cwd=cwd)
            if rc_t != 0:
                raise PrivateRegistryError(
                    'offline_tag_failed',
                    f'重打 tag {ref} -> {destination} 失败：{(err_t or out_t).strip()[:400]}',
                )
            rc_p, out_p, err_p = _docker(['push', destination], cwd=cwd)
            if rc_p != 0:
                raise PrivateRegistryError(
                    'offline_push_failed',
                    f'推送 {destination} 失败：{(err_p or out_p).strip()[:400]}',
                )
            pushed.append(destination)
            if log:
                log(f'已推送 {destination}')
    return {'archives': len(archives), 'pushed': pushed, 'method': method or 'anonymous'}


def publish_external(context, runner_instance, deployment, kubeasz_root, release, target=None) -> dict:
    """外部私有仓库模式下的镜像分发：登录 → 改写 kubeasz → 导入/推送。

    参数：`context` 表示任务上下文；`runner_instance` 表示执行器；`deployment` 表示部署实例；
        `kubeasz_root` 表示 kubeasz 源码根；`release` 表示 kubeasz 版本；
        `target` 表示仓库目标（缺省按环境变量解析）。
    返回：返回与 ``registry.publish_images`` 对齐的摘要字典，额外带 ``rewrite`` 字段。
    副作用：改写 kubeasz 源码树；在本机 docker 导入并推送镜像。

    与本地 registry 模式的区别：不起临时 registry、不改节点 ``/etc/hosts``、
    不依赖节点回连部署机 —— 前提是目标仓库对节点可达。
    """
    from . import artifacts, registry as registry_module

    target = target or codecare_target()
    root = Path(kubeasz_root)
    ezdown = root / 'ezdown'
    if not ezdown.exists():
        raise PrivateRegistryError('ezdown_missing', f'kubeasz 源码里缺少 ezdown：{ezdown}')

    namespaces = registry_module.registry_namespaces(ezdown.read_text(encoding='utf-8', errors='replace'))
    manifest = artifacts.release_manifest(release)
    from django.conf import settings as dj_settings
    preloaded = bool(getattr(dj_settings, 'K8S_DEPLOY_REGISTRY_PRELOADED', False))
    if preloaded:
        # 镜像已灌入私有仓库，不需要制品清单里的 tar 明细，也就不做计划裁剪。
        plan = []
    else:
        plan = registry_module.build_plan(
            deployment, manifest, namespaces,
            push_host=target.push_prefix,
            pull_prefix=target.pull_prefix,
        )
        if not plan:
            raise PrivateRegistryError(
                'no_images_to_publish',
                f'kubeasz {release} 的制品清单里没有本次部署可用的镜像，集群会因拉不到 pause 镜像无法启动。',
            )

    if preloaded:
        context.log('system', f'使用外部私有仓库：{target.pull_prefix}（镜像预置，跳过推送）')
    else:
        context.log('system', f'使用外部私有仓库：{target.pull_prefix}（共 {len(plan)} 个镜像）')
    login_method = registry_login(target, cwd=str(root))
    if login_method:
        context.log('system', f'已通过 {login_method} 登录 {target.host}')

    rewrite = rewrite_kubeasz_tree(root, target)
    if rewrite['skipped']:
        context.log('system', 'kubeasz 源码已是私有仓库地址，跳过改写')
    else:
        context.log('system', f'kubeasz 源码已改写 {len(rewrite["changed"])} 个文件 → {target.pull_prefix}')

    if preloaded:
        # 内网已把该版本镜像灌入私有仓库（见 docs/PRIVATE-REGISTRY.md），
        # 部署阶段只做地址改写，不再重复推送几百 MB。
        context.log('system', f'镜像已预置在 {target.pull_prefix}，本次跳过推送')
        return {
            'pushed': 0,
            'plan': plan,
            'distribution': {'mode': 'external', 'registry': target.pull_prefix, 'preloaded': True},
            'rewrite': rewrite,
        }

    pushed = 0
    if target.offline_dir:
        result = import_offline_archives(target, cwd=str(root), log=lambda m: context.log('system', m))
        pushed = len(result['pushed'])
    else:
        bucket = artifacts.oss_bucket()
        use_crane = bool(_crane_binary())
        for entry in plan:
            context.check_budget()
            context.heartbeat()
            if not entry['key']:
                raise PrivateRegistryError(
                    'image_object_missing',
                    f'制品清单里没有 {entry["image"]} 的 tar 对象，请重新同步该版本。',
                )
            fetched = artifacts.fetch_artifact(
                bucket, entry['key'], entry['sha256'],
                on_progress=artifacts.download_progress(context, f'镜像 {entry["image"]}'),
            )
            if use_crane:
                rc, out, err = _crane(['push', '--insecure', str(fetched['path']), entry['push_ref']],
                                       cwd=str(root))
                if rc != 0:
                    raise PrivateRegistryError(
                        'image_push_failed',
                        f'推送 {entry["push_ref"]} 失败：{(err or out).strip()[:400]}',
                    )
                context.log('system', f'已推送 {entry["push_ref"]}（crane）')
            else:
                registry_module._publish_one(context, runner_instance, entry, fetched['path'], str(root))
                context.log('system', f'已推送 {entry["push_ref"]}')
            pushed += 1

    context.log('system', f'镜像分发完成，共 {pushed} 个，节点将从 {target.pull_prefix} 拉取')
    return {
        'pushed': pushed,
        'plan': plan,
        'distribution': {'mode': 'external', 'registry': target.pull_prefix},
        'rewrite': rewrite,
    }


# ---- 全量改写：当前源码树 + 本地制品源里的每个版本源码包 ----------------

# 改写完成后源码里不应再出现的旧地址特征（kubeasz 默认的临时 registry 地址）。
LEGACY_HOST_PATTERNS = ('easzlab.io.local:5000',)


def _find_kubeasz_dir(base):
    """在解压目录里找到真正的 kubeasz 根（含 ezdown 的那一层）。

    参数：`base` 表示解压目标目录。
    返回：返回 Path；找不到返回 None。
    副作用：只读目录。
    """
    base = Path(base)
    if (base / 'ezdown').is_file():
        return base
    for child in sorted(base.iterdir()):
        if child.is_dir() and (child / 'ezdown').is_file():
            return child
    return None


def _scan_leftovers(root):
    """扫描源码树里残留的旧镜像地址。

    参数：`root` 表示 kubeasz 源码目录。
    返回：返回命中的相对路径列表（空列表表示校验通过）。
    副作用：只读文件。
    """
    hits = []
    root = Path(root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in {'.git', 'clusters'}]
        for filename in filenames:
            if not (filename.endswith(_TEXT_SUFFIXES) or filename in _TEXT_NAMES):
                continue
            path = Path(dirpath) / filename
            try:
                text = path.read_text(encoding='utf-8')
            except (UnicodeDecodeError, OSError):
                continue
            if any(pattern in text for pattern in LEGACY_HOST_PATTERNS):
                hits.append(str(path.relative_to(root)))
    return hits


def _repack_archive(archive, workdir):
    """把改写后的目录重新打包回同名压缩包。

    参数：`archive` 表示原压缩包路径；`workdir` 表示改写后的目录（保留原层级）。
    返回：无返回值。
    副作用：覆盖写入原压缩包。
    """
    archive = Path(archive)
    workdir = Path(workdir)
    if archive.name.endswith('.zip'):
        with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as zf:
            for path in sorted(workdir.rglob('*')):
                if path.is_file():
                    zf.write(path, str(path.relative_to(workdir)))
        return
    mode = 'w:gz' if archive.name.endswith(('.tar.gz', '.tgz')) else 'w'
    with tarfile.open(archive, mode) as tar:
        for path in sorted(workdir.rglob('*')):
            tar.add(str(path), arcname=str(path.relative_to(workdir)))


def _refresh_source_sha(local_root, release, archive):
    """源码包被重写后更新清单里的 sha256，避免部署时校验失败。

    参数：`local_root` 表示本地制品源根；`release` 表示版本号；`archive` 表示源码包路径。
    返回：无返回值。
    副作用：改写 ``releases/<版本>/manifest.json``。
    """
    import hashlib

    manifest_path = Path(local_root) / 'releases' / str(release) / 'manifest.json'
    if not manifest_path.is_file():
        return
    try:
        payload = json.loads(manifest_path.read_text(encoding='utf-8'))
    except ValueError:
        return
    source = payload.get('source')
    if not isinstance(source, dict):
        return
    digest = hashlib.sha256(Path(archive).read_bytes()).hexdigest()
    if source.get('sha256') == digest:
        return
    source['sha256'] = digest
    manifest_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')


def rewrite_all(target=None, force=True):
    """把「当前源码树」与「本地制品源里每个版本的源码包」统一改写为目标前缀并校验。

    参数：`target` 表示仓库目标，缺省按 ``codecare_target()`` 取平台设置；
        `force` 表示已有同前缀标记也重写。
    返回：返回汇总字典，含 ``ok``、``prefix``、``trees``、``archives``、``errors``。
    副作用：原地改写源码树与源码包；不触碰集群配置目录（``clusters``）。

    这样点一次「立即改写 kubeasz」，无论是当前已解压的树，还是制品源里新增补的
    其它 kubeasz 版本（尚未解压），源包里的 ansible/配置都已指向新仓库；
    部署时 ``ensure_kubeasz_source`` 再解压即可直接用，不会出现半旧半新的地址。
    """
    from . import artifacts  # 延迟导入，避免 artifacts -> private_registry 的循环依赖

    target = target or codecare_target()
    report = {
        'ok': True, 'prefix': target.pull_prefix, 'host': target.host,
        'trees': [], 'archives': [], 'errors': [],
    }

    # 1) 当前已解压的源码树（/etc/kubeasz 之类）
    current_root = None
    try:
        from . import paths
        current_root = paths.kubeasz_root()
    except Exception as exc:  # pragma: no cover - 配置缺失时不该让整页报错
        report['errors'].append(f'取 kubeasz 安装目录失败：{exc}')
    if current_root is not None and Path(current_root, 'ezdown').is_file():
        try:
            result = rewrite_kubeasz_tree(current_root, target, force=force)
            leftovers = _scan_leftovers(current_root)
            report['trees'].append({
                'path': str(current_root),
                'changed': len(result.get('changed') or []),
                'skipped': bool(result.get('skipped')),
                'leftovers': leftovers,
                'ok': not leftovers,
            })
            if leftovers:
                report['ok'] = False
        except PrivateRegistryError as exc:
            report['ok'] = False
            report['errors'].append(f'{current_root}: {exc}')
    else:
        report['note'] = f'当前没有已解压的 kubeasz 源码（{current_root}）'

    # 2) 本地制品源里每个版本的源码包
    local_root = artifacts.local_root()
    if local_root is not None:
        for source_dir in sorted((local_root / 'releases').glob('*/source')):
            release = source_dir.parent.name
            for archive in sorted(source_dir.iterdir()):
                if not archive.is_file() or not archive.name.startswith('kubeasz-'):
                    continue
                item = {'path': str(archive), 'release': release, 'ok': True}
                tmp = Path(tempfile.mkdtemp(prefix='kubeasz-rewrite-'))
                try:
                    artifacts._extract_local_archive(archive, tmp, wipe=False)
                    tree = _find_kubeasz_dir(tmp)
                    if tree is None:
                        raise PrivateRegistryError('kubeasz_missing', f'{archive.name} 里没有 ezdown')
                    result = rewrite_kubeasz_tree(tree, target, force=force)
                    leftovers = _scan_leftovers(tree)
                    item.update({'changed': len(result.get('changed') or []), 'leftovers': leftovers})
                    if leftovers:
                        item['ok'] = False
                        report['ok'] = False
                    _repack_archive(archive, tmp)
                    _refresh_source_sha(local_root, release, archive)
                except Exception as exc:
                    item.update({'ok': False, 'error': str(exc)})
                    report['ok'] = False
                    report['errors'].append(f'{archive.name}: {exc}')
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)
                report['archives'].append(item)
    else:
        report['note_archives'] = '未配置本地制品源（K8S_DEPLOY_ARTIFACT_LOCAL_DIR），跳过源码包改写'

    return report


def _tree_checks(tree, target):
    """只读校验一棵 kubeasz 源码树是否已完整指向目标仓库。

    参数：`tree` 表示源码目录；`target` 表示仓库目标。
    返回：返回 ``{'ok', 'leftovers', 'checks'}``，``checks`` 是「检查项 → 是否满足」。
    副作用：只读文件。
    """
    tree = Path(tree)
    host, prefix = target.host, target.pull_prefix
    leftovers = _scan_leftovers(tree)
    checks = {'无旧地址残留': not leftovers}

    config = tree / 'example' / 'config.yml'
    if config.is_file():
        text = config.read_text(encoding='utf-8', errors='ignore')
        checks['INSECURE_REG'] = host in text
        checks['SANDBOX_IMAGE'] = prefix in text

    containerd = tree / 'roles' / 'containerd' / 'tasks' / 'main.yml'
    if containerd.is_file():
        checks['containerd certs.d'] = f'certs.d/{host}' in containerd.read_text(
            encoding='utf-8', errors='ignore')

    roles = tree / 'roles'
    if roles.is_dir():
        hits = 0
        for dirpath, _dirnames, filenames in os.walk(roles):
            for filename in filenames:
                if not (filename.endswith(_TEXT_SUFFIXES) or filename in _TEXT_NAMES):
                    continue
                try:
                    text = (Path(dirpath) / filename).read_text(encoding='utf-8')
                except (UnicodeDecodeError, OSError):
                    continue
                if prefix in text:
                    hits += 1
        checks['roles 已指向私有前缀'] = hits > 0

    return {'ok': all(checks.values()) and not leftovers, 'leftovers': leftovers, 'checks': checks}


def verify_all(target=None):
    """校验当前环境里全部 kubeasz（已解压树 + 制品源各版本源码包）是否改写到位。

    参数：`target` 表示仓库目标，缺省取 ``codecare_target()``（平台设置优先）。
    返回：返回汇总字典，结构同 ``rewrite_all``，另含每项的 ``checks``。
    副作用：只读；解压源码包到临时目录后立即删除，不改动制品。
    """
    from . import artifacts

    target = target or codecare_target()
    report = {
        'ok': True, 'prefix': target.pull_prefix, 'host': target.host,
        'trees': [], 'archives': [], 'errors': [],
    }

    current_root = None
    try:
        from . import paths
        current_root = paths.kubeasz_root()
    except Exception as exc:  # pragma: no cover
        report['errors'].append(f'取 kubeasz 安装目录失败：{exc}')
    if current_root is not None and Path(current_root, 'ezdown').is_file():
        checks = _tree_checks(current_root, target)
        report['trees'].append({'path': str(current_root), **checks})
        if not checks['ok']:
            report['ok'] = False
    else:
        report['note'] = f'当前没有已解压的 kubeasz 源码（{current_root}）'

    local_root = artifacts.local_root()
    if local_root is not None:
        for source_dir in sorted((local_root / 'releases').glob('*/source')):
            release = source_dir.parent.name
            for archive in sorted(source_dir.iterdir()):
                if not archive.is_file() or not archive.name.startswith('kubeasz-'):
                    continue
                item = {'path': str(archive), 'release': release}
                tmp = Path(tempfile.mkdtemp(prefix='kubeasz-verify-'))
                try:
                    artifacts._extract_local_archive(archive, tmp, wipe=False)
                    tree = _find_kubeasz_dir(tmp)
                    if tree is None:
                        raise PrivateRegistryError('kubeasz_missing', f'{archive.name} 里没有 ezdown')
                    item.update(_tree_checks(tree, target))
                    if not item['ok']:
                        report['ok'] = False
                except Exception as exc:
                    item.update({'ok': False, 'error': str(exc)})
                    report['ok'] = False
                    report['errors'].append(f'{archive.name}: {exc}')
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)
                report['archives'].append(item)
    else:
        report['note_archives'] = '未配置本地制品源，跳过源码包校验'

    return report
