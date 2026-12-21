import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import { api } from '@/api/client'
import type { SessionListParams, SessionRecord, SessionTurn } from '@/api/types'

export const useSessionStore = defineStore('session', () => {
  const sessions = ref<SessionRecord[]>([])
  const activeSessionId = ref<string | null>(null)
  const activeSession = ref<SessionRecord | null>(null)
  const loading = ref(false)
  const error = ref('')

  const activeTurns = computed<SessionTurn[]>(() => activeSession.value?.turns ?? [])

  function _upsert(session: SessionRecord): void {
    const index = sessions.value.findIndex((item) => item.session_id === session.session_id)
    if (index >= 0) sessions.value.splice(index, 1, session)
    else sessions.value.unshift(session)
    sessions.value.sort((a, b) => String(b.updated_at || '').localeCompare(String(a.updated_at || '')))
  }

  async function loadSessions(params?: SessionListParams): Promise<void> {
    loading.value = true
    error.value = ''
    try {
      const data = await api.listSessions({ status: 'active', ...(params || {}) })
      sessions.value = Array.isArray(data) ? data : []
      if (activeSessionId.value) {
        const matched = sessions.value.find((item) => item.session_id === activeSessionId.value)
        if (!matched) {
          activeSessionId.value = null
          activeSession.value = null
        }
      }
    } catch (err) {
      error.value = err instanceof Error ? err.message : String(err)
      throw err
    } finally {
      loading.value = false
    }
  }

  async function createSession(title?: string): Promise<SessionRecord> {
    const session = await api.createSession(title)
    _upsert(session)
    activeSessionId.value = session.session_id
    activeSession.value = session
    return session
  }

  async function selectSession(sessionId: string): Promise<SessionRecord> {
    const session = await api.getSession(sessionId)
    _upsert(session)
    activeSessionId.value = session.session_id
    activeSession.value = session
    return session
  }

  async function refreshActiveSession(): Promise<SessionRecord | null> {
    if (!activeSessionId.value) return null
    try {
      const session = await api.getSession(activeSessionId.value)
      _upsert(session)
      activeSession.value = session
      return session
    } catch {
      return activeSession.value
    }
  }

  async function resetActiveSession(): Promise<SessionRecord> {
    if (!activeSessionId.value) throw new Error('当前没有激活会话')
    const session = await api.resetSession(activeSessionId.value)
    _upsert(session)
    activeSession.value = session
    return session
  }

  async function rollbackToTurn(turnIndex: number): Promise<SessionRecord> {
    if (!activeSessionId.value) throw new Error('当前没有激活会话')
    const session = await api.rollbackSession(activeSessionId.value, turnIndex)
    _upsert(session)
    activeSession.value = session
    return session
  }

  function clearActive(): void {
    activeSessionId.value = null
    activeSession.value = null
  }

  function reset(): void {
    sessions.value = []
    activeSessionId.value = null
    activeSession.value = null
    loading.value = false
    error.value = ''
  }

  return {
    sessions,
    activeSessionId,
    activeSession,
    activeTurns,
    loading,
    error,
    loadSessions,
    createSession,
    selectSession,
    refreshActiveSession,
    resetActiveSession,
    rollbackToTurn,
    clearActive,
    reset,
  }
})
