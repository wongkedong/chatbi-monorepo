import { ref, watch } from 'vue'
import { defineStore } from 'pinia'

export type NavMode = 'left' | 'drawer' | 'top'

const NAV_MODE_KEY = 'chatbi:layout:navMode'
const SIDEBAR_COLLAPSED_KEY = 'chatbi:layout:sidebarCollapsed'

function readNavMode(): NavMode {
  try {
    const stored = window.localStorage.getItem(NAV_MODE_KEY)
    if (stored === 'left' || stored === 'drawer' || stored === 'top') return stored
  } catch {
    // localStorage 不可用时回退默认布局
  }
  return 'left'
}

function readSidebarCollapsed(): boolean {
  try {
    return window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === 'true'
  } catch {
    return false
  }
}

function writeStorage(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value)
  } catch {
    // localStorage 不可用时忽略持久化
  }
}

export const useLayoutStore = defineStore('layout', () => {
  const navMode = ref<NavMode>(readNavMode())
  const sidebarCollapsed = ref<boolean>(readSidebarCollapsed())

  watch(navMode, (mode) => writeStorage(NAV_MODE_KEY, mode))
  watch(sidebarCollapsed, (collapsed) =>
    writeStorage(SIDEBAR_COLLAPSED_KEY, collapsed ? 'true' : 'false'),
  )

  function setNavMode(mode: NavMode): void {
    navMode.value = mode
  }

  function toggleSidebar(): void {
    sidebarCollapsed.value = !sidebarCollapsed.value
  }

  return {
    navMode,
    sidebarCollapsed,
    setNavMode,
    toggleSidebar,
  }
})
