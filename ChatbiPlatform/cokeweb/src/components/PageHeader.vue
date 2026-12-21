<script setup lang="ts">
withDefaults(
  defineProps<{
    title: string
    description?: string
    compact?: boolean
  }>(),
  {
    description: '',
    compact: false,
  },
)
</script>

<template>
  <div
    class="flex min-w-0 flex-wrap items-start justify-between gap-3"
    :class="compact ? 'mb-2' : 'mb-4'"
  >
    <div class="min-w-[220px] flex-1">
      <h1
        class="truncate font-semibold tracking-tight text-slate-900"
        :class="compact ? 'text-sm' : 'text-lg'"
      >
        {{ title }}
      </h1>
      <p
        v-if="description || $slots.description"
        class="mt-1 text-xs leading-relaxed text-slate-500"
      >
        <slot name="description">{{ description }}</slot>
      </p>
    </div>
    <div
      v-if="$slots.default"
      class="flex max-w-full shrink-0 flex-wrap items-center justify-end gap-2"
    >
      <slot />
    </div>
  </div>
</template>
