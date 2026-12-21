<script setup lang="ts">
import { useToast } from '@/composables/useToast'

const { toast } = useToast()
</script>

<template>
  <Transition
    enter-active-class="transition duration-200 ease-out"
    enter-from-class="opacity-0 translate-y-2"
    leave-active-class="transition duration-150 ease-in"
    leave-to-class="opacity-0 translate-y-1"
  >
    <div
      v-if="toast"
      class="fixed bottom-6 right-6 z-[60] max-w-sm rounded-xl px-4 py-3 text-sm text-white shadow-2xl"
      :class="toast.type === 'error' ? 'bg-rose-600' : 'bg-slate-900'"
    >
      {{ toast.message }}
    </div>
  </Transition>
</template>
