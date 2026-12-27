# 私有镜像仓库与离线镜像

平台安装 K8s 集群时，kubeasz 生成的清单需要能拉到 pause / calico / coredns / metrics-server 等镜像。
上游默认做法是**在部署机临时起一个 `registry:2`**，把制品里的镜像 tar 导进去，再让节点从
`easzlab.io.local:5000` 拉取。这种方式要求部署机能跑 docker、节点能回连部署机，在已经统一了
私有仓库的内网环境里既不必要也不稳定。

本仓库新增「外部私有仓库」模式：**仓库地址可配置，kubeasz 的镜像地址由平台自动改写，离线镜像
直接从 `docker save` 归档导入并推送**。

## 配置

### 配置写在哪（按生效顺序）

| 层 | 位置 | 说明 |
|---|---|---|
| 1. **平台设置（UI，推荐）** | 平台设置 → 基础配置 → **私有镜像仓库** 卡片 | 存在 `SystemSetting(key='k8s.registry')`，保存即生效；优先级最高（高于环境变量） |
| 2. 运行配置（兜底） | `/opt/opic/apps/k8smanager/.env` | `docker compose` 自动读取，权限 600；UI 未配置时用这里的值 |
| 3. 编排透传 | `deploy/docker-compose.yml` 的 `x-app-env` | 用 `${VAR:-默认值}` 把 .env 传给 app/worker/registry-import 三个容器 |
| 4. 应用解析 | `backend/backend/settings.py` → `private_registry.codecare_target()` | 显式参数 > 平台设置 > 环境变量 > 默认值 |
| 5. 命令行覆盖 | `python manage.py kubeasz_registry --registry H --project P ...` | 临时验证用，不改任何配置 |

界面入口：**登录 → 平台管理 → 平台设置 → 基础配置**，页面顶部的「私有镜像仓库」卡片提供
仓库地址 / 项目前缀 / 推送账号 / 推送口令 / 信任自签证书，以及「保存」「测试连接」「立即改写 kubeasz」三个按钮；
卡片右上角徽标会显示当前配置「来自平台设置」还是「来自环境变量」。

改完 `.env` 后执行 `docker compose up -d` 生效（app 与 worker 都要重建）。
当前环境的实际值可用 `docker exec k8smanager-app python manage.py kubeasz_registry show` 查看（不回显口令）。

全部走环境变量（`backend/backend/settings.py`），也可以命令行参数临时覆盖：

| 变量 | 默认 | 说明 |
|---|---|---|
| `K8S_DEPLOY_REGISTRY_MODE` | 空（配了 HOST 即视为 `external`） | `local` 或 `external` |
| `K8S_DEPLOY_REGISTRY_HOST` | 空 | 仓库地址，不含协议，如 `registry.example.com` |
| `K8S_DEPLOY_REGISTRY_PROJECT` | 空 | 项目前缀，如 `ks` → 镜像前缀 `registry.example.com/ks` |
| `K8S_DEPLOY_REGISTRY_INSECURE` | `true` | 内网自签证书时保持 true |
| `K8S_DEPLOY_REGISTRY_USERNAME` / `..._PASSWORD` | 空 | 推送凭据（只用于推送） |
| `K8S_DEPLOY_OFFLINE_IMAGES_DIR` | 空 | `docker save` 归档目录；配了就优先走离线导入 |
| `K8S_DEPLOY_CRANE_PATH` | 自动探测 | crane 可执行文件路径（镜像内已内置 `/usr/local/bin/crane`） |
| `K8S_DEPLOY_REGISTRY_PRELOADED` | `false` | 镜像已灌入私有仓库时置 `true`：部署阶段只改写 kubeasz 地址，不重复推送 |
| `K8S_DEPLOY_ARTIFACT_LOCAL_DIR` | 空 | 本地制品源目录（内网自备 kubeasz 版本，见下节） |

示例（`deploy/docker-compose.yml` 已内置同名变量）：

```yaml
K8S_DEPLOY_REGISTRY_MODE: external
K8S_DEPLOY_REGISTRY_HOST: registry.example.com
K8S_DEPLOY_REGISTRY_PROJECT: ks
K8S_DEPLOY_OFFLINE_IMAGES_DIR: /data/offline-images
```

## 行为

启用 `external` 后，`registry.publish_images` 不再起临时 registry、不再改节点 `/etc/hosts`，
改由 `private_registry.publish_external` 完成：

1. **登录**：优先 `crane auth login`（容器化部署没有 docker daemon），口令只走 stdin；
2. **改写 kubeasz 源码**：`easzlab.io.local:5000` → `<host>/<project>`，并处理命名映射：

   | 占位符 | 私有仓库路径 |
   |---|---|
   | `easzlab/cni` | `calico/cni` |
   | `easzlab/node` | `calico/node` |
   | `easzlab/kube-controllers` | `calico/kube-controllers` |
   | `easzlab/coredns` | `coredns/coredns` |
   | `easzlab/k8s-dns-node-cache` | `dns/k8s-dns-node-cache` |
   | `easzlab/metrics-server` | `metrics-server/metrics-server` |
   | `easzlab/pause` | `easzlab/pause` |
   | 其它（cilium/argocd/rocketmq…） | 原命名空间平移 |

   同时改 `example/config.yml`：`ENABLE_MIRROR_REGISTRY: false`、`INSECURE_REG: ["https://<host>"]`、
   `SANDBOX_IMAGE` 指向私有前缀；containerd 的 `certs.d` 目录保持纯主机名。
   改写幂等（写 `.private-registry.json` 标记），重复部署不会叠加。
3. **分镜像**：
   - 配了 `K8S_DEPLOY_OFFLINE_IMAGES_DIR`：`crane push <归档> <目标>`（从归档 `manifest.json`
     的 `RepoTags` 推导目标名，已带项目前缀时不会重复拼接）；
   - 否则从制品缓存（OSS）取 tar，同样用 `crane push` 推进私有仓库。

## 运维命令

```bash
python manage.py kubeasz_registry show              # 生效配置 + 离线归档数量
python manage.py kubeasz_registry plan    --root /etc/kubeasz   # 预演：统计待改写占位符
python manage.py kubeasz_registry rewrite --root /etc/kubeasz   # 改写（幂等，--force 强制）
python manage.py kubeasz_registry import-offline                # 导入离线镜像并推送
```

容器化部署里离线导入用一次性工具服务（不需要 docker.sock）：

```bash
docker compose --profile tools run --rm registry-import kubeasz_registry import-offline
```

## 验证

```bash
# 源码改写
python manage.py kubeasz_registry plan --root /etc/kubeasz     # 应为 0 处
grep -m1 'image: ' /etc/kubeasz/roles/calico/templates/calico-v3.32.yaml.j2
#   image: registry.example.com/ks/calico/cni:{{ calico_ver }}

# 仓库侧
crane digest --insecure registry.example.com/ks/easzlab/pause:3.10.2
```

单测：`python manage.py test k8s_deployment.test_private_registry`（15 例，含改写映射/幂等/离线归档解析）。

## 内网自备 kubeasz 版本（本地制品源）

上游 OSS 只同步到某个版本（当前到 3.7.0）时，内网可以自己提供更新的 kubeasz
（例如 **3.7.1**）：把制品按 OSS 的目录约定放到 `K8S_DEPLOY_ARTIFACT_LOCAL_DIR`，
平台会**优先读本地**，读不到才回落 OSS。

    /opt/opic/kubeasz-artifacts/            # 挂载到容器 /data/kubeasz-artifacts
    ├── index.json                          # 版本总览（可选）
    └── releases/3.7.1/
        ├── manifest.json                   # default_images / image_archives / selected_systems
        └── source/kubeasz-3.7.1.tar.gz     # 上游 tag 的源码包（也支持 .zip）

配合两开关即可在无外网环境部署新版本：

    K8S_DEPLOY_ARTIFACT_LOCAL_DIR=/data/kubeasz-artifacts
    K8S_DEPLOY_REGISTRY_PRELOADED=true          # 镜像已推送到 ks，跳过重复推送
    K8S_DEPLOY_REGISTRY_HOST=registry.example.com
    K8S_DEPLOY_REGISTRY_PROJECT=ks

版本出现在部署向导的前提是**部署基线**里有对应行（`k8s_config.K8sVersionMapping`，
平台「配置中心 → 版本对应关系」）。3.7.1 已由数据迁移 `k8s_config/0008_add_kubeasz_371`
补入：`Kubernetes 1.36.6 ↔ kubeasz 3.7.1`，支持系统沿用 3.7.0 的 13 项。

> 版本号对应关系：kubeasz 3.7.0 自带 K8s v1.36.3，3.7.1 自带 **v1.36.6**，
> 因此基线里用 `1.36.6` 作为该行的 Kubernetes 版本标签（`kubernetes_version` 唯一）。

## 已知限制

1. **内网 DNS 可能解析错**：本环境 `registry.example.com` 被解析到不可用地址，容器内需用
   `extra_hosts`（compose 的 `REGISTRY_PIN_IP`）钉住真实 VIP；新建集群节点同理。
2. **离线归档按单镜像处理**：一个 tar 建议只放一个镜像（`docker save` 单个镜像）；多镜像归档会重复推送。
3. **local 模式仍需宿主 docker**：容器化部署请使用 `external` 模式；`local` 为上游行为保留。
4. **附加组件镜像**：cilium/flannel/prometheus 等 `ezdown -X` 组件需要先导入私有仓库（可用
   `import-offline` 或另行 `crane copy`），否则启用对应组件时会拉取失败。
