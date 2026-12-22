<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch, type Component } from 'vue'
import {
  BarChart3,
  BookOpen,
  Boxes,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Database,
  FlaskConical,
  GitBranch,
  Layers,
  LogOut,
  Menu,
  MessageSquare,
  Network,
  PanelLeft,
  PanelTop,
  ScrollText,
  Search,
  ShieldCheck,
  Sparkles,
  Star,
  Tags,
  Table2,
  X,
} from 'lucide-vue-next'
import { useLayoutStore, type NavMode } from '@/stores/layout'
import { useUserStore } from '@/stores/user'
import type { NavGroup, RouteKey } from '@/router'
import { GROUP_BY_ROUTE_KEY } from '@/router'
import CommandPalette from '@/components/CommandPalette.vue'

const props = defineProps<{
  groups: NavGroup[]
  activeKey: string
}>()

const emit = defineEmits<{
  (e: 'select', key: RouteKey): void
  (e: 'logout'): void
}>()

const layout = useLayoutStore()
const userStore = useUserStore()
const drawerOpen = ref(false)
const paletteOpen = ref(false)

const navModes: Array<{ mode: NavMode; label: string; icon: Component }> = [
  { mode: 'left', label: '左侧常驻菜单', icon: PanelLeft },
  { mode: 'drawer', label: '悬浮抽屉菜单', icon: Menu },
  { mode: 'top', label: '顶部通栏导航', icon: PanelTop },
]

const groupIconByKey: Record<string, Component> = {
  analytics: MessageSquare,
  assets: Boxes,
  mapping: Database,
  governance: ShieldCheck,
  ai: Sparkles,
}

const routeIconByKey: Record<string, Component> = {
  chat: MessageSquare,
  subscriptions: Star,
  'mapping-datasources': Database,
  'mapping-objects': Table2,
  'mapping-overview': GitBranch,
  'assets-domains': Layers,
  'assets-entities': Boxes,
  'assets-entity-relations': Network,
  'assets-semantic-fields': Layers,
  'assets-dictionaries': BookOpen,
  'assets-master-values': Tags,
  'assets-business-rules': ScrollText,
  'governance-security-policy': ShieldCheck,
  'governance-lineage': GitBranch,
  'governance-audit': ScrollText,
  'ai-few-shot-memory': BookOpen,
  'ai-model-routes': FlaskConical,
  'ai-rag-indexes': Sparkles,
}

function groupIcon(group: NavGroup): Component {
  return groupIconByKey[group.id] || Sparkles
}

function routeIcon(key: string): Component {
  return routeIconByKey[key] || Sparkles
}

const activeGroupId = computed<string>(() => {
  const routeKey = props.activeKey as RouteKey
  return GROUP_BY_ROUTE_KEY[routeKey]?.id || ''
})

// 默认收纳：仅展开当前路由所属分组，其余分组折叠
const collapsedGroups = ref<Record<string, boolean>>(
  Object.fromEntries(
    props.groups.map((group) => [group.id, group.id !== activeGroupId.value]),
  ),
)

const activeRouteLabel = computed<string>(() => {
  for (const group of props.groups) {
    const hit = group.items.find((item) => item.key === props.activeKey)
    if (hit) return hit.label
  }
  return ''
})

function isGroupCollapsed(groupId: string): boolean {
  return Boolean(collapsedGroups.value[groupId])
}

function toggleGroup(groupId: string): void {
  const willExpand = isGroupCollapsed(groupId)
  for (const group of props.groups) {
    collapsedGroups.value[group.id] = !(willExpand && group.id === groupId)
  }
}

function navigateToTip(group: NavGroup): void {
  const first = group.items[0]
  if (first) selectNav(first.key)
}

function selectNav(key: string): void {
  emit('select', key as RouteKey)
  drawerOpen.value = false
  paletteOpen.value = false
}

function switchMode(mode: NavMode): void {
  layout.setNavMode(mode)
  drawerOpen.value = false
}

function handleKeydown(event: KeyboardEvent): void {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault()
    paletteOpen.value = true
    drawerOpen.value = false
  } else if (event.key === 'Escape') {
    drawerOpen.value = false
    paletteOpen.value = false
  }
}

watch(
  () => props.activeKey,
  () => {
    drawerOpen.value = false
    const routeKey = props.activeKey as RouteKey
    const groupId = GROUP_BY_ROUTE_KEY[routeKey]?.id
    if (groupId) {
      for (const group of props.groups) {
        collapsedGroups.value[group.id] = group.id !== groupId
      }
    }
  },
)

watch(
  () => layout.navMode,
  () => {
    drawerOpen.value = false
  },
)

onMounted(() => {
  window.addEventListener('keydown', handleKeydown)
})

onUnmounted(() => {
  window.removeEventListener('keydown', handleKeydown)
})
</script>

<template>
  <div class="flex h-screen w-screen overflow-hidden bg-canvas text-slate-900">
    <!-- 左侧常驻菜单栏 -->
    <aside
      v-if="layout.navMode === 'left'"
      class="flex h-full shrink-0 flex-col border-r border-slate-200 bg-white transition-[width] duration-200 ease-out"
      :class="layout.sidebarCollapsed ? 'w-16' : 'w-60'"
    >
      <div
        class="flex h-16 items-center gap-2.5 border-b border-slate-100"
        :class="layout.sidebarCollapsed ? 'justify-center px-2' : 'px-3'"
      >
        <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-blue-600 text-white shadow-sm">
          <BarChart3 class="h-5 w-5" />
        </div>
        <div v-if="!layout.sidebarCollapsed" class="min-w-0 flex-1">
          <div class="truncate text-sm font-bold tracking-tight text-slate-900">
            智能问数平台 <span class="text-blue-600">·</span> ChatBI
          </div>
          <div class="truncate text-[11px] text-slate-500">大模型管语义 · 规则引擎管确定性</div>
        </div>
      </div>

      <!-- 侧栏展开：按 5 大分组折叠展开 -->
      <nav
        v-if="!layout.sidebarCollapsed"
        class="custom-scrollbar flex-1 space-y-1.5 overflow-y-auto px-2 py-3"
      >
        <div v-for="group in groups" :key="group.id" class="space-y-0.5">
          <button
            type="button"
            class="flex w-full items-center gap-2 rounded-xl px-2 py-1.5 text-[11px] font-semibold uppercase tracking-wide text-slate-400 transition hover:bg-slate-50 hover:text-slate-600"
            :title="`${group.label}：${group.description}`"
            :aria-expanded="!isGroupCollapsed(group.id)"
            @click="toggleGroup(group.id)"
          >
            <component :is="groupIcon(group)" class="h-3.5 w-3.5 shrink-0" />
            <span class="min-w-0 flex-1 truncate text-left text-xs font-semibold tracking-normal text-slate-500">
              {{ group.label }}
            </span>
            <ChevronDown
              class="h-3.5 w-3.5 shrink-0 transition-transform"
              :class="isGroupCollapsed(group.id) ? '-rotate-90' : ''"
            />
          </button>

          <div v-show="!isGroupCollapsed(group.id)" class="space-y-0.5 pl-1">
            <button
              v-for="item in group.items"
              :key="item.key"
              type="button"
              class="group relative flex w-full items-center gap-2.5 rounded-xl border px-2.5 py-2 text-sm transition"
              :class="
                activeKey === item.key
                  ? 'border-blue-100 bg-blue-50 font-medium text-blue-700'
                  : 'border-transparent text-slate-600 hover:bg-slate-50 hover:text-slate-900'
              "
              :title="item.description"
              @click="selectNav(item.key)"
            >
              <component :is="routeIcon(item.key)" class="h-4 w-4 shrink-0" />
              <span class="truncate">{{ item.label }}</span>
            </button>
          </div>
        </div>
      </nav>

      <!-- 侧栏收起：仅图标导航，分组以分隔线区分 -->
      <nav
        v-else
        class="custom-scrollbar flex-1 space-y-1 overflow-y-auto px-2 py-3"
      >
        <template v-for="(group, groupIndex) in groups" :key="group.id">
          <div v-if="groupIndex > 0" class="mx-auto my-2 h-px w-6 bg-slate-200" />
          <button
            v-for="item in group.items"
            :key="item.key"
            type="button"
            class="group relative flex w-full items-center justify-center rounded-xl border px-0 py-2 text-sm transition"
            :class="
              activeKey === item.key
                ? 'border-blue-100 bg-blue-50 font-medium text-blue-700'
                : 'border-transparent text-slate-600 hover:bg-slate-50 hover:text-slate-900'
            "
            :title="item.label"
            :aria-label="item.label"
            @click="selectNav(item.key)"
          >
            <component :is="routeIcon(item.key)" class="h-4 w-4 shrink-0" />
            <span
              class="pointer-events-none absolute left-full z-50 ml-2 hidden whitespace-nowrap rounded-md bg-slate-900 px-2 py-1 text-xs font-medium text-white shadow-lg group-hover:block"
            >
              {{ item.label }}
            </span>
          </button>
        </template>
      </nav>

      <div
        class="space-y-2 border-t border-slate-100"
        :class="layout.sidebarCollapsed ? 'p-1.5' : 'p-2.5'"
      >
        <button
          v-if="!layout.sidebarCollapsed"
          type="button"
          class="flex w-full items-center justify-between gap-2 rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-left text-[11px] text-slate-500 transition hover:border-blue-200 hover:text-blue-700"
          title="快捷跳转（Ctrl / ⌘ + K）"
          @click="paletteOpen = true"
        >
          <span class="inline-flex items-center gap-1.5">
            <Search class="h-3.5 w-3.5" />
            快捷跳转
          </span>
          <span class="rounded border border-slate-200 bg-white px-1 font-mono text-[10px]">⌘K</span>
        </button>

        <div class="grid grid-cols-3 gap-1 rounded-xl bg-slate-100 p-1" title="切换导航布局">
          <button
            v-for="item in navModes"
            :key="item.mode"
            type="button"
            class="flex items-center justify-center rounded-lg py-1.5 transition"
            :class="
              layout.navMode === item.mode
                ? 'bg-white text-blue-700 shadow-sm'
                : 'text-slate-500 hover:text-slate-900'
            "
            :title="item.label"
            :aria-label="item.label"
            :aria-pressed="layout.navMode === item.mode"
            @click="switchMode(item.mode)"
          >
            <component :is="item.icon" class="h-3.5 w-3.5" />
          </button>
        </div>

        <div
          v-if="!layout.sidebarCollapsed"
          class="rounded-xl border border-slate-100 bg-slate-50 px-2.5 py-2"
        >
          <div class="truncate text-xs font-semibold text-slate-800">
            {{ userStore.currentUser.display_name }}
          </div>
          <div class="mt-0.5 flex items-center justify-between gap-1">
            <span class="truncate font-mono text-[10px] text-slate-400">
              {{ userStore.currentUser.user_id }}
            </span>
            <span class="truncate text-[10px] text-slate-500">
              {{ userStore.roles.join(' / ') || 'NONE' }}
            </span>
          </div>
        </div>

        <div class="flex items-center gap-1">
          <button
            type="button"
            class="flex flex-1 items-center justify-center gap-1 rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs text-slate-600 transition hover:border-rose-200 hover:text-rose-600"
            title="退出登录"
            @click="emit('logout')"
          >
            <LogOut class="h-3.5 w-3.5" />
            <span v-if="!layout.sidebarCollapsed">退出登录</span>
          </button>
          <button
            type="button"
            class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-500 transition hover:border-blue-200 hover:text-blue-700"
            :title="layout.sidebarCollapsed ? '展开侧栏' : '收起侧栏'"
            :aria-label="layout.sidebarCollapsed ? '展开侧栏' : '收起侧栏'"
            @click="layout.toggleSidebar()"
          >
            <ChevronRight v-if="layout.sidebarCollapsed" class="h-4 w-4" />
            <ChevronLeft v-else class="h-4 w-4" />
          </button>
        </div>
      </div>
    </aside>

    <div class="flex min-h-0 min-w-0 flex-1 flex-col">
      <!-- 顶部通栏导航：5 个一级菜单 + 悬浮下拉子菜单 -->
      <header
        v-if="layout.navMode === 'top'"
        class="relative z-30 flex h-14 shrink-0 items-center gap-2 border-b border-slate-200 bg-white px-3 sm:px-5"
      >
        <div class="flex shrink-0 items-center gap-2.5">
          <div class="flex h-8 w-8 items-center justify-center rounded-lg bg-blue-600 text-white shadow-sm">
            <BarChart3 class="h-4 w-4" />
          </div>
          <div class="hidden min-w-0 xl:block">
            <div class="truncate text-sm font-bold tracking-tight text-slate-900">
              智能问数平台 <span class="text-blue-600">·</span> ChatBI
            </div>
          </div>
        </div>

        <nav class="no-scrollbar flex min-w-0 flex-1 items-center gap-0.5 overflow-visible">
          <div
            v-for="group in groups"
            :key="group.id"
            class="group/nav relative"
          >
            <button
              type="button"
              class="inline-flex shrink-0 items-center gap-1 rounded-lg px-2 py-1.5 text-[13px] transition"
              :class="
                activeGroupId === group.id
                  ? 'bg-blue-50 font-medium text-blue-700'
                  : 'text-slate-600 hover:bg-slate-50 hover:text-slate-900'
              "
              :aria-haspopup="true"
              :title="group.description"
              @click="navigateToTip(group)"
            >
              <component :is="groupIcon(group)" class="h-4 w-4 shrink-0" />
              <span class="whitespace-nowrap">{{ group.label }}</span>
              <ChevronDown class="h-3 w-3 shrink-0 opacity-60" />
            </button>

            <!-- 轻量悬浮下拉子菜单 -->
            <div
              class="invisible absolute left-0 top-full z-50 w-60 translate-y-1 pt-2 opacity-0 transition-all duration-150 group-hover/nav:visible group-hover/nav:translate-y-0 group-hover/nav:opacity-100 group-focus-within/nav:visible group-focus-within/nav:translate-y-0 group-focus-within/nav:opacity-100"
            >
              <div class="overflow-hidden rounded-2xl border border-slate-200 bg-white p-1.5 shadow-xl">
                <div class="px-2.5 py-1.5 text-[11px] font-medium text-slate-400">
                  {{ group.label }}
                </div>
                <button
                  v-for="item in group.items"
                  :key="item.key"
                  type="button"
                  class="flex w-full items-start gap-2.5 rounded-xl px-2.5 py-2 text-left transition"
                  :class="
                    activeKey === item.key
                      ? 'bg-blue-50 text-blue-700'
                      : 'text-slate-600 hover:bg-slate-50 hover:text-slate-900'
                  "
                  @click="selectNav(item.key)"
                >
                  <component :is="routeIcon(item.key)" class="mt-0.5 h-4 w-4 shrink-0" />
                  <span class="min-w-0">
                    <span class="block truncate text-sm font-medium">{{ item.label }}</span>
                    <span class="mt-0.5 block truncate text-[11px] text-slate-400">
                      {{ item.description }}
                    </span>
                  </span>
                </button>
              </div>
            </div>
          </div>
        </nav>

        <div class="flex shrink-0 items-center gap-1.5">
          <button
            type="button"
            class="inline-flex h-8 items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50 px-2.5 text-xs text-slate-500 transition hover:border-blue-200 hover:text-blue-700"
            title="快捷跳转（Ctrl / ⌘ + K）"
            aria-label="快捷跳转"
            @click="paletteOpen = true"
          >
            <Search class="h-3.5 w-3.5" />
            <span class="hidden font-mono text-[10px] 2xl:inline">⌘K</span>
          </button>

          <div class="flex items-center gap-1 rounded-xl bg-slate-100 p-1" title="切换导航布局">
            <button
              v-for="item in navModes"
              :key="item.mode"
              type="button"
              class="flex items-center justify-center rounded-lg p-1.5 transition"
              :class="
                layout.navMode === item.mode
                  ? 'bg-white text-blue-700 shadow-sm'
                  : 'text-slate-500 hover:text-slate-900'
              "
              :title="item.label"
              :aria-label="item.label"
              :aria-pressed="layout.navMode === item.mode"
              @click="switchMode(item.mode)"
            >
              <component :is="item.icon" class="h-3.5 w-3.5" />
            </button>
          </div>

          <div class="hidden text-right xl:block">
            <div class="text-xs font-semibold text-slate-800">
              {{ userStore.currentUser.display_name }}
            </div>
            <div class="font-mono text-[10px] text-slate-400">
              {{ userStore.roles.join(' / ') || 'NONE' }}
            </div>
          </div>

          <button
            type="button"
            class="inline-flex h-8 items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 text-xs text-slate-600 transition hover:border-rose-200 hover:text-rose-600"
            title="退出登录"
            @click="emit('logout')"
          >
            <LogOut class="h-3.5 w-3.5" />
            <span class="hidden xl:inline">退出登录</span>
          </button>
        </div>
      </header>

      <!-- 抽屉模式顶栏 -->
      <header
        v-else-if="layout.navMode === 'drawer'"
        class="flex h-14 shrink-0 items-center justify-between gap-3 border-b border-slate-200 bg-white px-4 sm:px-6"
      >
        <div class="flex min-w-0 items-center gap-2.5">
          <button
            type="button"
            class="flex h-9 w-9 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-600 transition hover:border-blue-200 hover:text-blue-700"
            title="打开导航菜单"
            aria-label="打开导航菜单"
            @click="drawerOpen = true"
          >
            <Menu class="h-5 w-5" />
          </button>
          <div class="flex h-8 w-8 items-center justify-center rounded-lg bg-blue-600 text-white shadow-sm">
            <BarChart3 class="h-4 w-4" />
          </div>
          <div class="min-w-0">
            <div class="truncate text-sm font-bold tracking-tight text-slate-900">
              智能问数平台 <span class="text-blue-600">·</span> ChatBI
            </div>
            <div v-if="activeRouteLabel" class="truncate text-[11px] text-slate-400">
              当前：{{ activeRouteLabel }}
            </div>
          </div>
        </div>

        <div class="flex shrink-0 items-center gap-2">
          <button
            type="button"
            class="inline-flex h-8 items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50 px-2.5 text-xs text-slate-500 transition hover:border-blue-200 hover:text-blue-700"
            title="快捷跳转（Ctrl / ⌘ + K）"
            aria-label="快捷跳转"
            @click="paletteOpen = true"
          >
            <Search class="h-3.5 w-3.5" />
            <span class="hidden font-mono text-[10px] lg:inline">⌘K</span>
          </button>

          <div class="flex items-center gap-1 rounded-xl bg-slate-100 p-1" title="切换导航布局">
            <button
              v-for="item in navModes"
              :key="item.mode"
              type="button"
              class="flex items-center justify-center rounded-lg p-1.5 transition"
              :class="
                layout.navMode === item.mode
                  ? 'bg-white text-blue-700 shadow-sm'
                  : 'text-slate-500 hover:text-slate-900'
              "
              :title="item.label"
              :aria-label="item.label"
              :aria-pressed="layout.navMode === item.mode"
              @click="switchMode(item.mode)"
            >
              <component :is="item.icon" class="h-3.5 w-3.5" />
            </button>
          </div>

          <div class="hidden text-right lg:block">
            <div class="text-xs font-semibold text-slate-800">
              {{ userStore.currentUser.display_name }}
            </div>
            <div class="font-mono text-[10px] text-slate-400">
              {{ userStore.roles.join(' / ') || 'NONE' }}
            </div>
          </div>

          <button
            type="button"
            class="inline-flex h-8 items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 text-xs text-slate-600 transition hover:border-rose-200 hover:text-rose-600"
            title="退出登录"
            @click="emit('logout')"
          >
            <LogOut class="h-3.5 w-3.5" />
            <span class="hidden sm:inline">退出登录</span>
          </button>
        </div>
      </header>

      <!-- 100vh 锁定视口：仅主内容区内部独立滚动 -->
      <main class="min-h-0 flex-1 overflow-hidden">
        <div class="custom-scrollbar h-full overflow-y-auto px-4 py-5 sm:px-6">
          <slot />
        </div>
      </main>
    </div>

    <!-- 悬浮抽屉菜单：按 5 大分组清晰排版 -->
    <Transition name="drawer-fade">
      <div v-if="layout.navMode === 'drawer' && drawerOpen" class="fixed inset-0 z-40 flex">
        <div
          class="absolute inset-0 bg-slate-900/30 backdrop-blur-[1px]"
          @click="drawerOpen = false"
        />
        <aside class="relative z-50 flex h-full w-72 flex-col border-r border-slate-200 bg-white shadow-2xl">
          <div class="flex h-16 items-center justify-between gap-2 border-b border-slate-100 px-4">
            <div class="flex min-w-0 items-center gap-2.5">
              <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-blue-600 text-white shadow-sm">
                <BarChart3 class="h-5 w-5" />
              </div>
              <div class="min-w-0">
                <div class="truncate text-sm font-bold tracking-tight text-slate-900">
                  智能问数平台 <span class="text-blue-600">·</span> ChatBI
                </div>
                <div class="truncate text-[11px] text-slate-500">选择要进入的功能模块</div>
              </div>
            </div>
            <button
              type="button"
              class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-slate-400 transition hover:bg-slate-100 hover:text-slate-700"
              title="关闭菜单"
              aria-label="关闭菜单"
              @click="drawerOpen = false"
            >
              <X class="h-4 w-4" />
            </button>
          </div>

          <nav class="custom-scrollbar flex-1 space-y-4 overflow-y-auto p-3">
            <div v-for="group in groups" :key="group.id" class="space-y-1">
              <div class="flex items-center gap-2 px-2 py-1 text-[11px] font-semibold text-slate-400">
                <component :is="groupIcon(group)" class="h-3.5 w-3.5 shrink-0" />
                <span class="truncate">{{ group.label }}</span>
              </div>
              <button
                v-for="item in group.items"
                :key="item.key"
                type="button"
                class="flex w-full items-start gap-2.5 rounded-xl border px-3 py-2 text-left text-sm transition"
                :class="
                  activeKey === item.key
                    ? 'border-blue-100 bg-blue-50 font-medium text-blue-700'
                    : 'border-transparent text-slate-600 hover:bg-slate-50 hover:text-slate-900'
                "
                @click="selectNav(item.key)"
              >
                <component :is="routeIcon(item.key)" class="mt-0.5 h-4 w-4 shrink-0" />
                <span class="min-w-0">
                  <span class="block truncate">{{ item.label }}</span>
                  <span class="mt-0.5 block truncate text-[11px] font-normal text-slate-400">
                    {{ item.description }}
                  </span>
                </span>
              </button>
            </div>
          </nav>

          <div class="space-y-2 border-t border-slate-100 p-3">
            <div class="rounded-xl border border-slate-100 bg-slate-50 px-3 py-2.5">
              <div class="truncate text-sm font-semibold text-slate-800">
                {{ userStore.currentUser.display_name }}
              </div>
              <div class="mt-1 flex flex-wrap items-center gap-1.5">
                <span class="font-mono text-[10px] text-slate-400">
                  {{ userStore.currentUser.user_id }}
                </span>
                <span
                  v-for="role in userStore.roles"
                  :key="role"
                  class="rounded-full border border-blue-200 bg-blue-50 px-1.5 py-0.5 text-[10px] font-semibold text-blue-700"
                >
                  {{ role }}
                </span>
                <span v-if="!userStore.roles.length" class="text-[10px] text-slate-500">NONE</span>
              </div>
            </div>
            <button
              type="button"
              class="flex w-full items-center justify-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs text-slate-600 transition hover:border-rose-200 hover:text-rose-600"
              @click="emit('logout')"
            >
              <LogOut class="h-3.5 w-3.5" />
              退出登录
            </button>
          </div>
        </aside>
      </div>
    </Transition>

    <!-- Ctrl / ⌘ + K 快捷跳转目录 -->
    <CommandPalette
      :open="paletteOpen"
      :groups="groups"
      @close="paletteOpen = false"
      @select="selectNav"
    />
  </div>
</template>

<style scoped>
.drawer-fade-enter-active,
.drawer-fade-leave-active {
  transition: opacity 0.18s ease;
}
.drawer-fade-enter-active aside,
.drawer-fade-leave-active aside {
  transition: transform 0.2s ease;
}
.drawer-fade-enter-from,
.drawer-fade-leave-to {
  opacity: 0;
}
.drawer-fade-enter-from aside,
.drawer-fade-leave-to aside {
  transform: translateX(-100%);
}
</style>
