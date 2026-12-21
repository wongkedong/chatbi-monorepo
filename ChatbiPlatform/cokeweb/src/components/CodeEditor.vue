<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { basicSetup } from 'codemirror'
import { Compartment, EditorState } from '@codemirror/state'
import {
  EditorView,
  placeholder as cmPlaceholder,
} from '@codemirror/view'
import { HighlightStyle, syntaxHighlighting } from '@codemirror/language'
import { tags } from '@lezer/highlight'
import { sql } from '@codemirror/lang-sql'
import { json } from '@codemirror/lang-json'
import { showToast } from '@/composables/useToast'

const props = withDefaults(
  defineProps<{
    modelValue: string
    lang?: 'sql' | 'json' | 'text'
    readonly?: boolean
    placeholder?: string
    minHeight?: string
    maxHeight?: string
    showToolbar?: boolean
  }>(),
  {
    lang: 'sql',
    readonly: false,
    placeholder: '',
    minHeight: '140px',
    maxHeight: '',
    showToolbar: true,
  },
)

const emit = defineEmits<{
  (event: 'update:modelValue', value: string): void
}>()

const host = ref<HTMLDivElement | null>(null)
let view: EditorView | null = null
const langCompartment = new Compartment()
const readonlyCompartment = new Compartment()

const langLabel = computed(() => {
  if (props.lang === 'sql') return 'SQL'
  if (props.lang === 'json') return 'JSON'
  return 'TEXT'
})

const lightTheme = EditorView.theme(
  {
    '&': {
      backgroundColor: '#ffffff',
      color: '#0f172a',
      fontSize: '12.5px',
      borderRadius: '10px',
    },
    '.cm-content': {
      padding: '10px 0',
      caretColor: '#2563eb',
      fontFamily:
        "'JetBrains Mono', 'Fira Code', 'Cascadia Code', Consolas, 'Courier New', monospace",
    },
    '.cm-scroller': {
      fontFamily:
        "'JetBrains Mono', 'Fira Code', 'Cascadia Code', Consolas, 'Courier New', monospace",
      lineHeight: '1.7',
    },
    '.cm-gutters': {
      backgroundColor: '#f8fafc',
      color: '#94a3b8',
      border: 'none',
      borderRight: '1px solid #e2e8f0',
      fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
    },
    '.cm-activeLine': { backgroundColor: '#f8fafc' },
    '.cm-activeLineGutter': { backgroundColor: '#eff6ff', color: '#2563eb' },
    '&.cm-focused': { outline: 'none' },
    '.cm-selectionBackground, &.cm-focused .cm-selectionBackground, ::selection': {
      backgroundColor: '#bfdbfe !important',
    },
    '.cm-matchingBracket': {
      backgroundColor: '#fef3c7',
      outline: '1px solid #f59e0b',
    },
    '.cm-placeholder': { color: '#94a3b8' },
    '.cm-tooltip': {
      border: '1px solid #e2e8f0',
      borderRadius: '8px',
      backgroundColor: '#ffffff',
    },
  },
  { dark: false },
)

const lightHighlight = HighlightStyle.define([
  { tag: [tags.keyword, tags.operatorKeyword], color: '#2563eb', fontWeight: '600' },
  { tag: [tags.string, tags.special(tags.string)], color: '#059669' },
  { tag: [tags.number, tags.bool, tags.null], color: '#d97706' },
  { tag: [tags.comment, tags.lineComment, tags.blockComment], color: '#94a3b8', fontStyle: 'italic' },
  { tag: [tags.propertyName, tags.attributeName], color: '#7c3aed' },
  { tag: [tags.typeName, tags.className], color: '#0891b2' },
  { tag: [tags.variableName, tags.name], color: '#0f172a' },
  { tag: [tags.punctuation, tags.separator], color: '#64748b' },
])

function languageExtension() {
  if (props.lang === 'sql') return sql()
  if (props.lang === 'json') return json()
  return []
}

function buildState(doc: string): EditorState {
  return EditorState.create({
    doc,
    extensions: [
      basicSetup,
      EditorView.lineWrapping,
      lightTheme,
      syntaxHighlighting(lightHighlight),
      langCompartment.of(languageExtension()),
      readonlyCompartment.of([
        EditorState.readOnly.of(props.readonly),
        EditorView.editable.of(!props.readonly),
      ]),
      props.placeholder ? cmPlaceholder(props.placeholder) : [],
      EditorView.updateListener.of((update) => {
        if (update.docChanged) {
          emit('update:modelValue', update.state.doc.toString())
        }
      }),
    ],
  })
}

function createEditor(): void {
  if (!host.value) return
  if (view) view.destroy()
  view = new EditorView({
    state: buildState(props.modelValue || ''),
    parent: host.value,
  })
}

watch(
  () => props.modelValue,
  (value) => {
    if (!view) return
    const current = view.state.doc.toString()
    const next = value || ''
    if (current === next) return
    view.dispatch({
      changes: { from: 0, to: current.length, insert: next },
    })
  },
)

watch(
  () => props.readonly,
  (readonly) => {
    if (!view) return
    view.dispatch({
      effects: readonlyCompartment.reconfigure([
        EditorState.readOnly.of(readonly),
        EditorView.editable.of(!readonly),
      ]),
    })
  },
)

watch(
  () => props.lang,
  () => {
    if (!view) return
    view.dispatch({
      effects: langCompartment.reconfigure(languageExtension()),
    })
  },
)

const SQL_KEYWORDS = [
  'SELECT',
  'DISTINCT',
  'FROM',
  'WHERE',
  'INNER JOIN',
  'LEFT JOIN',
  'RIGHT JOIN',
  'FULL JOIN',
  'CROSS JOIN',
  'JOIN',
  'ON',
  'GROUP BY',
  'ORDER BY',
  'HAVING',
  'LIMIT',
  'OFFSET',
  'UNION ALL',
  'UNION',
  'WITH',
  'AS',
  'AND',
  'OR',
  'NOT',
  'IN',
  'EXISTS',
  'BETWEEN',
  'LIKE',
  'IS',
  'NULL',
  'CASE',
  'WHEN',
  'THEN',
  'ELSE',
  'END',
  'SUM',
  'AVG',
  'COUNT',
  'MIN',
  'MAX',
  'ROUND',
  'COALESCE',
  'NULLIF',
]

const SQL_BREAK_BEFORE = [
  'SELECT',
  'FROM',
  'WHERE',
  'INNER JOIN',
  'LEFT JOIN',
  'RIGHT JOIN',
  'FULL JOIN',
  'CROSS JOIN',
  'JOIN',
  'GROUP BY',
  'ORDER BY',
  'HAVING',
  'LIMIT',
  'OFFSET',
  'UNION ALL',
  'UNION',
  'WITH',
]

function formatSql(source: string): string {
  const raw = source.trim()
  if (!raw) return ''
  const literals: string[] = []
  const protectedText = raw.replace(
    /('(?:''|[^'])*'|"(?:""|[^"])*"|--[^\n]*|\/\*[\s\S]*?\*\/)/g,
    (match) => {
      const token = `__CM_LITERAL_${literals.length}__`
      literals.push(match)
      return token
    },
  )
  let text = protectedText.replace(/\s+/g, ' ').trim()
  for (const keyword of [...SQL_KEYWORDS].sort((a, b) => b.length - a.length)) {
    const pattern = new RegExp(`\\b${keyword.replace(/\s+/g, '\\s+')}\\b`, 'gi')
    text = text.replace(pattern, keyword)
  }
  for (const keyword of SQL_BREAK_BEFORE) {
    const pattern = new RegExp(`\\s+${keyword.replace(/\s+/g, '\\s+')}\\b`, 'g')
    text = text.replace(pattern, `\n${keyword}`)
  }
  text = text.replace(/\n{2,}/g, '\n')
  literals.forEach((literal, index) => {
    text = text.replace(`__CM_LITERAL_${index}__`, literal)
  })
  return text
}

function formatDocument(): void {
  if (!view) return
  const current = view.state.doc.toString()
  if (!current.trim()) return
  let formatted = current
  if (props.lang === 'json') {
    try {
      formatted = JSON.stringify(JSON.parse(current), null, 2)
    } catch {
      showToast('JSON 格式不合法，无法格式化', 'error')
      return
    }
  } else if (props.lang === 'sql') {
    formatted = formatSql(current)
  } else {
    formatted = current.trim()
  }
  if (formatted === current) return
  view.dispatch({
    changes: { from: 0, to: current.length, insert: formatted },
  })
  showToast(`${langLabel.value} 已格式化`)
}

async function copyDocument(): Promise<void> {
  const text = view ? view.state.doc.toString() : props.modelValue
  if (!text) return
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
    } else {
      const area = document.createElement('textarea')
      area.value = text
      document.body.appendChild(area)
      area.select()
      document.execCommand('copy')
      document.body.removeChild(area)
    }
    showToast(`${langLabel.value} 已复制到剪贴板`)
  } catch {
    showToast('复制失败，请手动选择复制', 'error')
  }
}

onMounted(() => {
  createEditor()
})

onBeforeUnmount(() => {
  if (view) {
    view.destroy()
    view = null
  }
})
</script>

<template>
  <div
    class="code-editor overflow-hidden rounded-xl border border-slate-200 bg-white"
    :style="{
      '--cm-min-height': props.minHeight,
      '--cm-max-height': props.maxHeight || 'none',
    }"
  >
    <div
      v-if="props.showToolbar"
      class="flex items-center justify-between gap-2 border-b border-slate-100 bg-slate-50/80 px-2.5 py-1.5"
    >
      <div class="flex items-center gap-1.5">
        <span class="rounded border border-slate-200 bg-white px-1.5 py-0.5 font-mono text-[10px] font-semibold text-slate-500">
          {{ langLabel }}
        </span>
        <span v-if="props.readonly" class="text-[10px] text-slate-400">只读</span>
      </div>
      <div class="flex items-center gap-1">
        <button
          v-if="!props.readonly"
          type="button"
          class="rounded-md border border-slate-200 bg-white px-2 py-0.5 text-[11px] font-medium text-slate-600 transition hover:border-blue-300 hover:text-blue-700"
          @click="formatDocument"
        >
          一键格式化
        </button>
        <button
          type="button"
          class="rounded-md border border-slate-200 bg-white px-2 py-0.5 text-[11px] font-medium text-slate-600 transition hover:border-blue-300 hover:text-blue-700"
          @click="copyDocument"
        >
          复制
        </button>
      </div>
    </div>
    <div ref="host" class="code-editor-host w-full"></div>
  </div>
</template>

<style scoped>
.code-editor-host :deep(.cm-editor) {
  min-height: var(--cm-min-height);
}

.code-editor-host :deep(.cm-editor.cm-focused) {
  outline: none;
}

.code-editor-host :deep(.cm-scroller) {
  max-height: var(--cm-max-height);
  overflow: auto;
}
</style>
