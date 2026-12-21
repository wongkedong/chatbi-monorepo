<script setup lang="ts">
import { onMounted } from 'vue'
import { useUserStore } from '@/stores/user'
import { showToast } from '@/composables/useToast'
import type { AuthUser } from '@/api/types'

const userStore = useUserStore()

const roleLabels: Record<string, string> = {
  ADMIN: '系统管理员',
  FUND_MANAGER: '基金经理',
  COMPLIANCE_OFFICER: '合规官',
}

const roleStyles: Record<string, string> = {
  ADMIN: 'border-rose-200 bg-rose-50 text-rose-700',
  FUND_MANAGER: 'border-blue-200 bg-blue-50 text-blue-700',
  COMPLIANCE_OFFICER: 'border-emerald-200 bg-emerald-50 text-emerald-700',
}

function roleLabel(role: string): string {
  return roleLabels[role] || role
}

function roleClass(role: string): string {
  return roleStyles[role] || 'border-slate-200 bg-slate-50 text-slate-600'
}

function formatAttributes(user: AuthUser): string {
  const attrs = user.attributes || {}
  const parts: string[] = []
  for (const key of ['dept', 'desk', 'manager']) {
    const value = attrs[key]
    if (Array.isArray(value)) parts.push(`${key}=${value.join('/')}`)
    else if (typeof value === 'string' && value) parts.push(`${key}=${value}`)
  }
  if (parts.length === 0) {
    const keys = Object.keys(attrs)
    if (keys.length === 0) return '全量数据权限（规则引擎角色放行）'
    return keys
      .slice(0, 3)
      .map((key) => {
        const value = attrs[key]
        return `${key}=${Array.isArray(value) ? value.join('/') : String(value)}`
      })
      .join(' · ')
  }
  return parts.join(' · ')
}

async function selectIdentity(userId: string): Promise<void> {
  try {
    const user = await userStore.loginAs(userId)
    showToast(`已登录：${user.display_name}`)
  } catch (error) {
    showToast(
      `登录失败：${error instanceof Error ? error.message : String(error)}`,
      'error',
    )
  }
}

onMounted(() => {
  if (userStore.ssoUsers.length === 0) void userStore.loadSsoUsers()
})
</script>

<template>
  <div class="flex min-h-screen flex-col bg-gradient-to-br from-slate-100 via-blue-50 to-indigo-100">
    <div class="mx-auto flex w-full max-w-5xl flex-1 flex-col justify-center px-4 py-10 sm:px-6">
      <div class="mb-8 text-center">
        <div
          class="mx-auto mb-4 flex h-14 w-14 items-center justify-center rounded-2xl bg-gradient-to-br from-blue-600 to-indigo-600 text-white shadow-lg"
        >
          <svg class="h-8 w-8" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M4 19V5m0 14h16M8 15l3-4 3 2 4-6" />
          </svg>
        </div>
        <h1 class="text-2xl font-bold tracking-tight text-slate-900">智能问数平台 · 企业 SSO 登录</h1>
        <p class="mx-auto mt-2 max-w-xl text-sm leading-relaxed text-slate-500">
          选择下方企业演示身份，通过 Mock-SSO 获取 HS256 JWT。问数、元数据与审计接口均强制校验
          <code class="font-mono text-blue-600">Authorization: Bearer &lt;token&gt;</code>，并按角色动态注入 RLS 与脱敏策略。
        </p>
      </div>

      <div
        v-if="userStore.error"
        class="mb-4 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700"
      >
        {{ userStore.error }}
        <button class="ml-3 font-medium underline" @click="userStore.loadSsoUsers()">重试</button>
      </div>

      <div v-if="userStore.ssoLoading" class="grid grid-cols-1 gap-4 sm:grid-cols-2">
        <div
          v-for="idx in 4"
          :key="idx"
          class="h-44 animate-pulse rounded-2xl border border-slate-200 bg-white/70"
        ></div>
      </div>

      <div v-else class="grid grid-cols-1 gap-4 sm:grid-cols-2">
        <button
          v-for="identity in userStore.ssoUsers"
          :key="identity.user_id"
          :disabled="userStore.loading"
          class="group flex flex-col rounded-2xl border border-slate-200 bg-white p-5 text-left shadow-sm transition hover:-translate-y-0.5 hover:border-blue-400 hover:shadow-lg disabled:cursor-not-allowed disabled:opacity-60"
          @click="selectIdentity(identity.user_id)"
        >
          <div class="flex items-start justify-between gap-3">
            <div>
              <div class="text-base font-semibold text-slate-900">{{ identity.display_name }}</div>
              <div class="mt-0.5 font-mono text-xs text-blue-600">{{ identity.username || identity.user_id }}</div>
            </div>
            <div
              class="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-slate-100 text-sm font-bold text-slate-600 group-hover:bg-blue-50 group-hover:text-blue-600"
            >
              {{ identity.user_id.slice(0, 2).toUpperCase() }}
            </div>
          </div>

          <div class="mt-3 flex flex-wrap gap-1.5">
            <span
              v-for="role in identity.roles"
              :key="role"
              class="rounded-full border px-2 py-0.5 text-[11px] font-semibold"
              :class="roleClass(role)"
            >
              {{ roleLabel(role) }} · {{ role }}
            </span>
          </div>

          <p class="mt-3 flex-1 text-xs leading-relaxed text-slate-500">
            {{ identity.description }}
          </p>
          <div class="mt-3 flex items-center justify-between gap-2 border-t border-slate-100 pt-3">
            <span class="truncate font-mono text-[11px] text-slate-400">{{ formatAttributes(identity) }}</span>
            <span class="shrink-0 text-xs font-medium text-blue-600 group-hover:text-blue-700">
              {{ userStore.loading ? '登录中…' : '选择并登录 →' }}
            </span>
          </div>
        </button>
      </div>

      <div class="mt-8 text-center text-[11px] text-slate-400">
        大模型管语义 · 规则引擎管确定性 · JWT/SSO 鉴权 + 通用动态 RLS + 敏感列脱敏前置
      </div>
    </div>
  </div>
</template>
