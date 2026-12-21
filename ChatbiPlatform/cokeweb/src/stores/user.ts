import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import {
  api,
  clearStoredAuth,
  getStoredToken,
  getStoredUser,
  setStoredToken,
  setStoredUser,
} from '@/api/client'
import type { AuthUser } from '@/api/types'

function normalizeUser(raw: AuthUser | null): AuthUser | null {
  if (!raw || !raw.user_id) return null
  return {
    user_id: String(raw.user_id),
    username: raw.username || String(raw.user_id),
    display_name: raw.display_name || String(raw.user_id),
    roles: Array.isArray(raw.roles) ? raw.roles.map((role) => String(role)) : [],
    attributes:
      raw.attributes && typeof raw.attributes === 'object' && !Array.isArray(raw.attributes)
        ? raw.attributes
        : {},
    description: raw.description || '',
  }
}

function emptyUser(): AuthUser {
  return {
    user_id: '',
    username: '',
    display_name: '未登录',
    roles: [],
    attributes: {},
    description: '',
  }
}

export const useUserStore = defineStore('user', () => {
  const token = ref<string | null>(getStoredToken())
  const user = ref<AuthUser | null>(normalizeUser(getStoredUser()))
  const ssoUsers = ref<AuthUser[]>([])
  const loading = ref(false)
  const ssoLoading = ref(false)
  const restoring = ref(false)
  const error = ref('')

  const isAuthenticated = computed<boolean>(() => Boolean(token.value && user.value))
  const currentUser = computed<AuthUser>(() => user.value ?? emptyUser())
  const roles = computed<string[]>(() => user.value?.roles ?? [])
  const isAdmin = computed<boolean>(() =>
    roles.value.some((role) => role.trim().toUpperCase() === 'ADMIN'),
  )

  async function loadSsoUsers(): Promise<void> {
    ssoLoading.value = true
    error.value = ''
    try {
      ssoUsers.value = await api.fetchSsoUsers()
    } catch (err) {
      error.value = err instanceof Error ? err.message : String(err)
    } finally {
      ssoLoading.value = false
    }
  }

  async function loginAs(userId: string): Promise<AuthUser> {
    loading.value = true
    error.value = ''
    try {
      const response = await api.mockLogin(userId)
      token.value = response.access_token
      user.value = normalizeUser(response.user) ?? emptyUser()
      setStoredToken(response.access_token)
      setStoredUser(user.value)
      return user.value
    } catch (err) {
      error.value = err instanceof Error ? err.message : String(err)
      throw err
    } finally {
      loading.value = false
    }
  }

  async function restoreSession(): Promise<boolean> {
    if (!token.value) return false
    restoring.value = true
    try {
      const profile = await api.fetchMe()
      user.value = normalizeUser(profile)
      if (user.value) setStoredUser(user.value)
      return Boolean(user.value)
    } catch {
      logout()
      return false
    } finally {
      restoring.value = false
    }
  }

  function logout(): void {
    token.value = null
    user.value = null
    clearStoredAuth()
  }

  function handleUnauthorized(): void {
    token.value = null
    user.value = null
    clearStoredAuth()
  }

  return {
    token,
    user,
    currentUser,
    roles,
    isAdmin,
    isAuthenticated,
    ssoUsers,
    loading,
    ssoLoading,
    restoring,
    error,
    loadSsoUsers,
    loginAs,
    restoreSession,
    logout,
    handleUnauthorized,
  }
})
