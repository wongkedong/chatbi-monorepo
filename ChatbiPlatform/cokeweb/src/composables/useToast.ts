import { ref } from 'vue'

export type ToastType = 'success' | 'error'

interface ToastState {
  message: string
  type: ToastType
}

const toast = ref<ToastState | null>(null)
let timer: ReturnType<typeof setTimeout> | null = null

export function showToast(message: string, type: ToastType = 'success'): void {
  toast.value = { message, type }
  if (timer) clearTimeout(timer)
  timer = setTimeout(() => {
    toast.value = null
    timer = null
  }, 3200)
}

export function useToast() {
  return { toast, showToast }
}
