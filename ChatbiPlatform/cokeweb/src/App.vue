<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import AuditLogView from '@/views/AuditLogView.vue'
import ChatView from '@/views/ChatView.vue'
import GovernanceView from '@/views/GovernanceView.vue'
import LoginView from '@/views/LoginView.vue'
import ModelOpsView from '@/views/ModelOpsView.vue'
import RagOpsView from '@/views/RagOpsView.vue'
import SnapshotView from '@/views/SnapshotView.vue'
import SubscriptionView from '@/views/SubscriptionView.vue'
import DatasourceView from '@/views/mapping/DatasourceView.vue'
import DataObjectView from '@/views/mapping/DataObjectView.vue'
import MappingOverviewView from '@/views/mapping/MappingOverviewView.vue'
import SecurityPolicyView from '@/views/governance/SecurityPolicyView.vue'
import DomainView from '@/views/assets/DomainView.vue'
import EntityView from '@/views/assets/EntityView.vue'
import EntityRelationView from '@/views/assets/EntityRelationView.vue'
import SemanticFieldView from '@/views/assets/SemanticFieldView.vue'
import DictionaryView from '@/views/assets/DictionaryView.vue'
import MasterValueView from '@/views/assets/MasterValueView.vue'
import BusinessRuleView from '@/views/assets/BusinessRuleView.vue'
import FewShotMemoryView from '@/views/ai/FewShotMemoryView.vue'
import AppShell from '@/components/AppShell.vue'
import ToastHost from '@/components/ToastHost.vue'
import { useUserStore } from '@/stores/user'
import { useSessionStore } from '@/stores/session'
import {
  ROUTE_BY_KEY,
  isAdminRoute,
  pathForRoute,
  resolveHashRoute,
  visibleNavGroups,
  type RouteKey,
} from '@/router'

const userStore = useUserStore()
const sessionStore = useSessionStore()
const activeKey = ref<RouteKey>('chat')
const authReady = ref(false)
const snapshotId = ref<string | null>(null)

const visibleGroups = computed(() => visibleNavGroups(userStore.isAdmin))

const REDIRECT_KEY = 'chatbi:redirect'
const FOCUS_OBJECT_KEY = 'chatbi:focus-object-id'

function parseSnapshotHash(hash: string): string | null {
  const match = String(hash || '').match(/^#\/snapshots\/([^/?]+)/)
  return match ? decodeURIComponent(match[1]) : null
}

function rememberRedirect(hash: string): void {
  try {
    if (hash) window.localStorage.setItem(REDIRECT_KEY, hash)
  } catch {
    // localStorage 不可用时忽略
  }
}

function consumeRedirect(): string | null {
  try {
    const value = window.localStorage.getItem(REDIRECT_KEY)
    if (value) window.localStorage.removeItem(REDIRECT_KEY)
    return value
  } catch {
    return null
  }
}

function replaceHashSilently(path: string): void {
  const target = `#${path}`
  try {
    window.history.replaceState(
      null,
      '',
      `${window.location.pathname}${window.location.search}${target}`,
    )
  } catch {
    window.location.hash = target
  }
}

function syncFromHash(): void {
  const hash = window.location.hash || ''
  const targetSnapshot = parseSnapshotHash(hash)
  snapshotId.value = targetSnapshot
  if (targetSnapshot) {
    if (!userStore.isAuthenticated) rememberRedirect(hash)
    return
  }
  const resolved = resolveHashRoute(hash)
  const blocked = isAdminRoute(resolved.key) && !userStore.isAdmin
  const allowedKey = blocked ? 'chat' : resolved.key
  activeKey.value = allowedKey
  const canonicalPath = pathForRoute(allowedKey)
  // 登录前保留原深链接 Hash（登录成功后按角色自动进入）；已登录越权则回落到问数首页
  if ((!blocked || userStore.isAuthenticated) && hash && hash !== `#${canonicalPath}`) {
    replaceHashSilently(canonicalPath)
  }
}

function clearSnapshotRoute(): void {
  if (snapshotId.value || window.location.hash.startsWith('#/snapshots/')) {
    snapshotId.value = null
    try {
      window.history.replaceState(null, '', window.location.pathname + window.location.search)
    } catch {
      window.location.hash = ''
    }
  }
}

function navigateTo(key: RouteKey): void {
  if (isAdminRoute(key) && !userStore.isAdmin) {
    activeKey.value = 'chat'
    return
  }
  clearSnapshotRoute()
  activeKey.value = key
  const target = `#${pathForRoute(key)}`
  if (window.location.hash !== target) {
    window.location.hash = target
  }
}

function handleShellSelect(key: string): void {
  if (key in ROUTE_BY_KEY) {
    navigateTo(key as RouteKey)
  }
}

function handleNavigateEvent(event: Event): void {
  const detail = (event as CustomEvent<Record<string, unknown>>).detail || {}
  if (detail.objectId) {
    try {
      window.sessionStorage.setItem(FOCUS_OBJECT_KEY, String(detail.objectId))
    } catch {
      // sessionStorage 不可用时忽略
    }
  }
  if (typeof detail.key === 'string' && detail.key in ROUTE_BY_KEY) {
    navigateTo(detail.key as RouteKey)
    return
  }
  if (typeof detail.path === 'string') {
    const resolved = resolveHashRoute(detail.path)
    navigateTo(resolved.key)
  }
}

function backToChat(): void {
  clearSnapshotRoute()
  navigateTo('chat')
}

function continueFromSnapshot(payload: {
  question: string
  dsl: Record<string, unknown> | null
}): void {
  clearSnapshotRoute()
  navigateTo('chat')
  window.dispatchEvent(new CustomEvent('chatbi:snapshot-continue', { detail: payload }))
}

function openSubscriptionFromEvent(): void {
  clearSnapshotRoute()
  navigateTo('subscriptions')
}

function askQuestionFromEvent(): void {
  clearSnapshotRoute()
  navigateTo('chat')
}

function onUnauthorized(): void {
  userStore.handleUnauthorized()
  sessionStore.reset()
  activeKey.value = 'chat'
}

function logout(): void {
  userStore.logout()
  sessionStore.reset()
  activeKey.value = 'chat'
}

watch(
  () => userStore.isAdmin,
  (isAdmin) => {
    if (isAdmin) {
      syncFromHash()
    } else if (isAdminRoute(activeKey.value)) {
      activeKey.value = 'chat'
      replaceHashSilently(pathForRoute('chat'))
    }
  },
)

watch(
  () => userStore.isAuthenticated,
  (authenticated) => {
    if (authenticated) {
      const redirect = consumeRedirect()
      if (redirect && redirect.startsWith('#/snapshots/')) {
        const targetId = parseSnapshotHash(redirect)
        if (targetId) {
          snapshotId.value = targetId
          if (window.location.hash !== redirect) {
            window.location.hash = redirect
          }
        }
      }
    } else if (snapshotId.value) {
      rememberRedirect(window.location.hash || `#/snapshots/${snapshotId.value}`)
    }
  },
)

onMounted(async () => {
  syncFromHash()
  if (snapshotId.value && !userStore.isAuthenticated) {
    rememberRedirect(window.location.hash || `#/snapshots/${snapshotId.value}`)
  }
  window.addEventListener('hashchange', syncFromHash)
  window.addEventListener('chatbi:unauthorized', onUnauthorized)
  window.addEventListener('chatbi:open-subscription', openSubscriptionFromEvent)
  window.addEventListener('chatbi:ask-question', askQuestionFromEvent)
  window.addEventListener('chatbi:navigate', handleNavigateEvent)
  try {
    await userStore.restoreSession()
  } finally {
    authReady.value = true
    syncFromHash()
  }
})

onUnmounted(() => {
  window.removeEventListener('hashchange', syncFromHash)
  window.removeEventListener('chatbi:unauthorized', onUnauthorized)
  window.removeEventListener('chatbi:open-subscription', openSubscriptionFromEvent)
  window.removeEventListener('chatbi:ask-question', askQuestionFromEvent)
  window.removeEventListener('chatbi:navigate', handleNavigateEvent)
})
</script>

<template>
  <div v-if="!authReady" class="flex min-h-screen items-center justify-center bg-slate-100">
    <div class="flex items-center gap-3 text-sm text-slate-500">
      <svg class="spin h-5 w-5 text-blue-600" viewBox="0 0 24 24" fill="none">
        <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4" />
        <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v4a4 4 0 00-4 4H4z" />
      </svg>
      正在校验登录态…
    </div>
  </div>

  <LoginView v-else-if="!userStore.isAuthenticated" />

  <template v-else>
    <AppShell
      :groups="visibleGroups"
      :active-key="activeKey"
      @select="handleShellSelect"
      @logout="logout"
    >
      <SnapshotView
        v-if="snapshotId"
        :snapshot-id="snapshotId"
        @back="backToChat"
        @continue="continueFromSnapshot"
      />
      <template v-else>
        <ChatView v-show="activeKey === 'chat'" />
        <SubscriptionView
          v-show="activeKey === 'subscriptions'"
          :active="activeKey === 'subscriptions'"
        />
        <template v-if="userStore.isAdmin">
          <DatasourceView
            v-show="activeKey === 'mapping-datasources'"
            :active="activeKey === 'mapping-datasources'"
          />
          <DataObjectView
            v-show="activeKey === 'mapping-objects'"
            :active="activeKey === 'mapping-objects'"
          />
          <MappingOverviewView
            v-show="activeKey === 'mapping-overview'"
            :active="activeKey === 'mapping-overview'"
          />
          <DomainView
            v-show="activeKey === 'assets-domains'"
            :active="activeKey === 'assets-domains'"
          />
          <EntityView
            v-show="activeKey === 'assets-entities'"
            :active="activeKey === 'assets-entities'"
          />
          <EntityRelationView
            v-show="activeKey === 'assets-entity-relations'"
            :active="activeKey === 'assets-entity-relations'"
          />
          <SemanticFieldView
            v-show="activeKey === 'assets-semantic-fields'"
            :active="activeKey === 'assets-semantic-fields'"
          />
          <DictionaryView
            v-show="activeKey === 'assets-dictionaries'"
            :active="activeKey === 'assets-dictionaries'"
          />
          <MasterValueView
            v-show="activeKey === 'assets-master-values'"
            :active="activeKey === 'assets-master-values'"
          />
          <BusinessRuleView
            v-show="activeKey === 'assets-business-rules'"
            :active="activeKey === 'assets-business-rules'"
          />
          <SecurityPolicyView
            v-show="activeKey === 'governance-security-policy'"
            :active="activeKey === 'governance-security-policy'"
          />
          <GovernanceView
            v-show="activeKey === 'governance-lineage'"
            :active="activeKey === 'governance-lineage'"
          />
          <AuditLogView
            v-show="activeKey === 'governance-audit'"
            :active="activeKey === 'governance-audit'"
          />
          <FewShotMemoryView
            v-show="activeKey === 'ai-few-shot-memory'"
            :active="activeKey === 'ai-few-shot-memory'"
          />
          <ModelOpsView
            v-show="activeKey === 'ai-model-routes'"
            :active="activeKey === 'ai-model-routes'"
          />
          <RagOpsView
            v-show="activeKey === 'ai-rag-indexes'"
            :active="activeKey === 'ai-rag-indexes'"
          />
        </template>
      </template>
    </AppShell>
    <ToastHost />
  </template>
</template>
