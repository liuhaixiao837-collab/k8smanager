<script setup lang="ts">
/**
 * 私有镜像仓库配置（平台设置 → 基础配置内的独立卡片）。
 *
 * 配置保存在 SystemSetting(key='k8s.registry')，后端优先于环境变量读取；
 * 保存后下一次集群部署即按该仓库改写 kubeasz 的 ansible/配置镜像地址。
 * 「测试连接」探测 /v2/ 并用配置的账号尝试登录；「立即改写」对已解压的
 * kubeasz 源码执行一次地址改写，便于手工核对。
 */
import { onMounted, reactive, ref } from 'vue'

import { api } from '../../api'

type RegistryForm = {
  mode: string
  host: string
  project: string
  insecure: boolean
  username: string
  password: string
}

const form = reactive<RegistryForm>({
  mode: 'external',
  host: '',
  project: '',
  insecure: true,
  username: '',
  password: '',
})

const info = reactive({
  pull_prefix: '',
  preloaded: false,
  from_db: false,
  offline_dir: '',
  artifact_local_dir: '',
})

const loading = ref(false)
const saving = ref(false)
const testing = ref(false)
const rewriting = ref(false)
const verifying = ref(false)
const message = ref('')
const error = ref('')

/** 把后端返回的配置回填到表单（口令显示为掩码占位）。 */
function applyPayload(data: any) {
  if (!data) return
  form.mode = data.mode || 'external'
  form.host = data.host || ''
  form.project = data.project || ''
  form.insecure = data.insecure !== false
  form.username = data.username || ''
  form.password = data.has_password ? '********' : ''
  info.pull_prefix = data.pull_prefix || ''
  info.preloaded = Boolean(data.preloaded)
  info.from_db = Boolean(data.from_db)
  info.offline_dir = data.offline_dir || ''
  info.artifact_local_dir = data.artifact_local_dir || ''
}

/** 读取当前生效的仓库配置并回填表单。 */
async function load() {
  loading.value = true
  error.value = ''
  try {
    applyPayload(await api('/k8s/config/registry'))
  } catch (exc: any) {
    error.value = exc?.message || '读取配置失败'
  } finally {
    loading.value = false
  }
}

/** 保存表单到平台设置（口令收到掩码时保留原值）。 */
async function save() {
  saving.value = true
  message.value = ''
  error.value = ''
  try {
    const payload = { ...form, mode: form.host ? 'external' : 'local' }
    const data = await api('/k8s/config/registry', { method: 'PUT', body: JSON.stringify(payload) })
    applyPayload(data)
    message.value = '已保存，下一次部署（或点「立即改写」）即生效。'
  } catch (exc: any) {
    error.value = exc?.message || '保存失败'
  } finally {
    saving.value = false
  }
}

/** 探测仓库可达性，并在配置了账号时尝试登录。 */
async function test() {
  testing.value = true
  message.value = ''
  error.value = ''
  try {
    const data = await api('/k8s/config/registry', {
      method: 'POST',
      body: JSON.stringify({ action: 'test' }),
    })
    if (data?.reachable) {
      message.value = `${data.message}${data.auth ? '；' + data.auth_message : '；' + (data.auth_message || '')}`
    } else {
      error.value = data?.message || '仓库不可达'
    }
  } catch (exc: any) {
    error.value = exc?.message || '测试失败'
  } finally {
    testing.value = false
  }
}

/** 对已解压的 kubeasz 源码立即执行一次镜像地址改写。 */
async function rewrite() {
  rewriting.value = true
  message.value = ''
  error.value = ''
  try {
    const data = await api('/k8s/config/registry', {
      method: 'POST',
      body: JSON.stringify({ action: 'rewrite', force: true }),
    })
    if (data?.ok) {
      // 全量改写结果：源码树 + 制品源里各版本的源码包，任一残留都会让 ok=false。
      const trees = data.trees || []
      const archives = data.archives || []
      const treeFiles = trees.reduce((sum: number, item: any) => sum + (item.changed || 0), 0)
      const archiveFiles = archives.reduce((sum: number, item: any) => sum + (item.changed || 0), 0)
      const parts = [
        `源码树 ${trees.length} 棵（改写 ${treeFiles} 个文件）`,
        `源码包 ${archives.length} 个（改写 ${archiveFiles} 个文件）`,
      ]
      message.value = `已全部改写为 ${data.prefix}：${parts.join('，')}，校验无旧地址残留。`
      if (data.note) message.value += `（${data.note}）`
    } else {
      const errors = (data?.errors || []).join('；')
      error.value = `改写校验未通过：${errors || data?.error || '仍有旧地址残留，请检查制品源权限'}`
    }
  } catch (exc: any) {
    error.value = exc?.message || '改写失败'
  } finally {
    rewriting.value = false
  }
}

/** 只读校验：确认当前环境里全部 kubeasz（已解压树 + 制品源各版本源码包）都已指向配置的仓库。 */
async function verify() {
  verifying.value = true
  message.value = ''
  error.value = ''
  try {
    const data = await api('/k8s/config/registry', {
      method: 'POST',
      body: JSON.stringify({ action: 'verify' }),
    })
    if (data?.ok) {
      const trees = data.trees || []
      const archives = data.archives || []
      message.value = `验证通过：源码树 ${trees.length} 棵、源码包 ${archives.length} 个均指向 ${data.prefix}，无旧地址残留。`
      if (data.note) message.value += `（${data.note}）`
    } else {
      const failed = [...(data.trees || []), ...(data.archives || [])].filter((item: any) => !item.ok)
      const detail = failed
        .map((item: any) => `${item.path}：${(item.leftovers || []).length} 处旧地址残留`)
        .join('；')
      error.value = `验证未通过：${detail || (data.errors || []).join('；') || '存在未改写项'}`
    }
  } catch (exc: any) {
    error.value = exc?.message || '验证失败'
  } finally {
    verifying.value = false
  }
}

onMounted(load)
</script>

<template>
  <section class="registry-card">
    <div class="registry-head">
      <div>
        <h3>私有镜像仓库</h3>
        <p>kubeasz 安装集群时的镜像来源。保存后，平台的 ansible/配置会被改写到该仓库（如 registry.example.com/ks）。</p>
      </div>
      <span class="registry-badge" :class="{ on: info.from_db }">{{ info.from_db ? '来自平台设置' : '来自环境变量' }}</span>
    </div>

    <div class="registry-grid">
      <label>
        <span>仓库地址</span>
        <input v-model.trim="form.host" placeholder="registry.example.com" :disabled="loading" />
      </label>
      <label>
        <span>项目前缀</span>
        <input v-model.trim="form.project" placeholder="ks（可留空）" :disabled="loading" />
      </label>
      <label>
        <span>推送账号</span>
        <input v-model.trim="form.username" placeholder="可留空（匿名拉取）" :disabled="loading" />
      </label>
      <label>
        <span>推送口令</span>
        <input v-model="form.password" type="password" placeholder="********" :disabled="loading" />
      </label>
      <label class="registry-check">
        <input v-model="form.insecure" type="checkbox" :disabled="loading" />
        <span>信任自签证书（内网仓库通常需要）</span>
      </label>
    </div>

    <p class="registry-hint">
      生效前缀：<code>{{ info.pull_prefix || '（未配置）' }}</code>
      <template v-if="info.preloaded">；镜像预置模式已开启（部署时跳过推送）</template>
      <template v-if="info.artifact_local_dir">；本地制品源：<code>{{ info.artifact_local_dir }}</code></template>
    </p>

    <div class="registry-actions">
      <button class="primary" type="button" :disabled="saving || loading" @click="save">{{ saving ? '保存中…' : '保存' }}</button>
      <button type="button" :disabled="testing" @click="test">{{ testing ? '测试中…' : '测试连接' }}</button>
      <button type="button" :disabled="rewriting" @click="rewrite">{{ rewriting ? '改写中…' : '立即改写 kubeasz' }}</button>
      <button type="button" :disabled="verifying" @click="verify">{{ verifying ? '验证中…' : '验证改写' }}</button>
    </div>

    <p v-if="message" class="registry-ok">{{ message }}</p>
    <p v-if="error" class="registry-err">{{ error }}</p>
  </section>
</template>

<style scoped>
.registry-card {
  border: 1px solid rgba(148, 163, 184, 0.22);
  border-radius: 14px;
  background: #16202b;
  padding: 18px 20px;
  margin-bottom: 18px;
}
.registry-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 14px;
}
.registry-head h3 {
  margin: 0 0 4px;
  font-size: 16px;
  color: #e5edf7;
}
.registry-head p {
  margin: 0;
  font-size: 13px;
  color: #93a4b8;
  line-height: 1.6;
}
.registry-badge {
  flex: none;
  font-size: 12px;
  padding: 3px 10px;
  border-radius: 999px;
  border: 1px solid rgba(148, 163, 184, 0.35);
  color: #93a4b8;
}
.registry-badge.on {
  border-color: rgba(52, 211, 153, 0.55);
  color: #34d399;
}
.registry-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px 18px;
}
.registry-grid label {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 13px;
  color: #93a4b8;
}
.registry-grid input[type='text'],
.registry-grid input:not([type]) {
  width: 100%;
}
.registry-grid input {
  background: #0f1720;
  border: 1px solid rgba(148, 163, 184, 0.28);
  border-radius: 8px;
  padding: 8px 10px;
  color: #e5edf7;
  font-size: 13px;
}
.registry-check {
  grid-column: 1 / -1;
  flex-direction: row !important;
  align-items: center;
  gap: 8px !important;
}
.registry-hint {
  margin: 12px 0 0;
  font-size: 12.5px;
  color: #93a4b8;
  line-height: 1.7;
}
.registry-hint code {
  background: rgba(148, 163, 184, 0.14);
  padding: 1px 6px;
  border-radius: 6px;
  color: #cbd5e1;
}
.registry-actions {
  display: flex;
  gap: 10px;
  margin-top: 16px;
}
.registry-actions button {
  border: 1px solid rgba(148, 163, 184, 0.35);
  background: transparent;
  color: #cbd5e1;
  border-radius: 8px;
  padding: 8px 14px;
  cursor: pointer;
  font-size: 13px;
}
.registry-actions button.primary {
  background: #2f6fed;
  border-color: #2f6fed;
  color: #fff;
}
.registry-actions button:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
.registry-ok {
  margin: 12px 0 0;
  font-size: 13px;
  color: #34d399;
}
.registry-err {
  margin: 12px 0 0;
  font-size: 13px;
  color: #f87171;
}
</style>
