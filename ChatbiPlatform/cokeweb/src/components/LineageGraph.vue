<script setup lang="ts">
import { computed, nextTick, onMounted, ref, shallowRef, watch } from 'vue'
import type { Component, CSSProperties } from 'vue'
import {
  BaseEdge,
  EdgeLabelRenderer,
  Handle,
  MarkerType,
  Position,
  VueFlow,
  getBezierPath,
  useVueFlow,
} from '@vue-flow/core'
import type {
  Edge as FlowEdge,
  EdgeMouseEvent,
  EdgeProps,
  Node as FlowNode,
  NodeDragEvent,
  NodeMouseEvent,
  NodeProps,
  XYPosition,
} from '@vue-flow/core'
import { Background } from '@vue-flow/background'
import { Controls } from '@vue-flow/controls'
import { MiniMap } from '@vue-flow/minimap'
import '@vue-flow/core/dist/style.css'
import '@vue-flow/core/dist/theme-default.css'
import '@vue-flow/controls/dist/style.css'
import '@vue-flow/minimap/dist/style.css'
import {
  Columns3,
  Database,
  Search,
  Send,
  Sigma,
  Star,
  Table2,
  TriangleAlert,
  X,
} from 'lucide-vue-next'
import { api } from '@/api/client'
import type {
  AffectedNode,
  DatasourceOut,
  DomainOut,
  ImpactAssessmentResponse,
  LineageEdgeOut,
  LineageGraphResponse,
  LineageNode,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = withDefaults(
  defineProps<{
    domains?: DomainOut[]
    datasources?: DatasourceOut[]
    active?: boolean
  }>(),
  {
    domains: () => [],
    datasources: () => [],
    active: true,
  },
)

interface NodeTypeMeta {
  label: string
  color: string
  border: string
  bg: string
  icon: Component
  column: number
}

const nodeTypeMeta: Record<string, NodeTypeMeta> = {
  PHYSICAL_TABLE: {
    label: '物理表',
    color: '#1d4ed8',
    border: '#1d4ed8',
    bg: '#eff6ff',
    icon: Database,
    column: 0,
  },
  DATA_OBJECT: {
    label: '数据对象',
    color: '#0891b2',
    border: '#0891b2',
    bg: '#ecfeff',
    icon: Table2,
    column: 1,
  },
  FIELD_POOL: {
    label: '基础语义字段',
    color: '#059669',
    border: '#059669',
    bg: '#ecfdf5',
    icon: Columns3,
    column: 2,
  },
  FORMULA_POOL: {
    label: '衍生公式池',
    color: '#7c3aed',
    border: '#7c3aed',
    bg: '#f5f3ff',
    icon: Sigma,
    column: 3,
  },
  SUBSCRIPTION: {
    label: '定时订阅',
    color: '#d97706',
    border: '#d97706',
    bg: '#fffbeb',
    icon: Send,
    column: 4,
  },
  FAVORITE: {
    label: '常用收藏',
    color: '#d97706',
    border: '#d97706',
    bg: '#fffbeb',
    icon: Star,
    column: 4,
  },
}

const FALLBACK_NODE_META: NodeTypeMeta = {
  label: '节点',
  color: '#64748b',
  border: '#94a3b8',
  bg: '#f8fafc',
  icon: Table2,
  column: 0,
}

const NODE_TYPE_ORDER = [
  'PHYSICAL_TABLE',
  'DATA_OBJECT',
  'FIELD_POOL',
  'FORMULA_POOL',
  'SUBSCRIPTION',
  'FAVORITE',
] as const

const RELATION_LABELS: Record<string, string> = {
  EXTRACTS_FROM: '物理表抽取',
  MAPS_TO: '字段映射',
  DERIVES_FROM: '公式依赖',
  USED_BY: '引用',
}

const FLOW_ID = 'lineage-vue-flow'
const { fitView, setCenter, getViewport } = useVueFlow(FLOW_ID)

interface LineageNodeData {
  node: LineageNode
}

interface LineageEdgeData {
  edge: LineageEdgeOut
  sourceKey: string
  targetKey: string
  index: number
}

const graph = ref<LineageGraphResponse | null>(null)
const loading = ref(false)
const domainFilter = ref('')
const datasourceFilter = ref('')
const selectedNode = ref<LineageNode | null>(null)
const impact = ref<ImpactAssessmentResponse | null>(null)
const impactLoading = ref(false)
const impactError = ref('')
const columnInput = ref('')
const layoutMode = ref<'hierarchical' | 'free'>('hierarchical')
const searchQuery = ref('')
const searchOpen = ref(false)
const hoveredEdgeId = ref('')
const flowNodes = shallowRef<FlowNode<LineageNodeData>[]>([])
const flowEdges = shallowRef<FlowEdge<LineageEdgeData>[]>([])

const positionCache = new Map<string, XYPosition>()
const edgeByFlowId = new Map<string, LineageEdgeOut>()

let impactRequestSeq = 0

const nodes = computed<LineageNode[]>(() => graph.value?.nodes || [])
const edges = computed<LineageEdgeOut[]>(() => graph.value?.edges || [])

const nodeByKey = computed(() => {
  const map = new Map<string, LineageNode>()
  for (const node of nodes.value) map.set(nodeKey(node.node_type, node.node_id), node)
  return map
})

const nodeTypeLegend = computed(() =>
  NODE_TYPE_ORDER.map((type) => ({
    type,
    ...nodeTypeMeta[type],
  })),
)

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function nodeKey(nodeType: string, nodeId: string): string {
  return `${nodeType}:${nodeId}`
}

function metaFor(type: string): NodeTypeMeta {
  return nodeTypeMeta[type] || FALLBACK_NODE_META
}

function nodeTypeLabel(type: string): string {
  return metaFor(type).label
}

function nodeIcon(type: string): Component {
  return metaFor(type).icon
}

function nodeHealth(node: LineageNode): string {
  const attrHealth = (node.attributes || {}).health_status
  return String(node.health_status || attrHealth || '').toUpperCase()
}

function healthBadgeClass(status?: string | null): string {
  const normalized = String(status || '').toUpperCase()
  if (normalized === 'BROKEN') return 'border-rose-300 bg-rose-50 text-rose-700'
  if (normalized === 'WARNING') return 'border-amber-300 bg-amber-50 text-amber-700'
  return 'border-emerald-300 bg-emerald-50 text-emerald-700'
}

function riskClass(level?: string | null): string {
  const normalized = String(level || 'LOW').toUpperCase()
  if (normalized === 'HIGH') return 'border-rose-300 bg-rose-50 text-rose-700'
  if (normalized === 'MEDIUM') return 'border-amber-300 bg-amber-50 text-amber-700'
  return 'border-emerald-300 bg-emerald-50 text-emerald-700'
}

function dialectForNode(node: LineageNode): string {
  const attrs = (node.attributes || {}) as Record<string, unknown>
  const fromAttr = String(attrs.dialect || '').toLowerCase()
  if (fromAttr) return fromAttr
  const ds = props.datasources.find((item) => item.ds_id === (node.datasource_id || ''))
  return String(ds?.dialect || 'postgres').toLowerCase()
}

function dialectCode(node: LineageNode): string {
  const dialect = dialectForNode(node)
  if (dialect === 'clickhouse' || dialect === 'ch') return 'CK'
  if (dialect === 'mysql' || dialect === 'mariadb') return 'MySQL'
  return 'PG'
}

function dialectBadgeClass(node: LineageNode): string {
  const code = dialectCode(node)
  if (code === 'CK') return 'border-amber-200 bg-amber-50 text-amber-700'
  if (code === 'MySQL') return 'border-sky-200 bg-sky-50 text-sky-700'
  return 'border-cyan-200 bg-cyan-50 text-cyan-700'
}

function nodeSubtitle(node: LineageNode): string {
  const attrs = (node.attributes || {}) as Record<string, unknown>
  if (node.node_type === 'PHYSICAL_TABLE') {
    return String(attrs.datasource_name || node.datasource_id || '')
  }
  if (node.node_type === 'DATA_OBJECT') {
    const parts: string[] = []
    if (attrs.grain) parts.push(String(attrs.grain))
    if (attrs.status) parts.push(String(attrs.status))
    return parts.join(' · ')
  }
  if (node.node_type === 'FIELD_POOL' || node.node_type === 'FORMULA_POOL') {
    const parts: string[] = []
    if (attrs.data_type) parts.push(String(attrs.data_type))
    if (attrs.unit) parts.push(String(attrs.unit))
    if (node.node_type === 'FORMULA_POOL' && attrs.formula_expr) {
      parts.push(String(attrs.formula_expr))
    }
    return parts.join(' · ')
  }
  if (node.node_type === 'SUBSCRIPTION') {
    const parts: string[] = []
    if (attrs.cron_expr) parts.push(String(attrs.cron_expr))
    if (attrs.is_enabled !== undefined) parts.push(attrs.is_enabled ? '启用中' : '已停用')
    return parts.join(' · ')
  }
  if (node.node_type === 'FAVORITE') {
    return String(attrs.user_id || '')
  }
  return node.domain_id || node.node_id
}

function affectedLabel(item: AffectedNode): string {
  return String(
    item.label ||
      item.pool_name ||
      item.obj_name ||
      item.sub_name ||
      item.fav_name ||
      item.node_id ||
      '',
  )
}

const affectedGroups = computed<
  Array<{ key: string; title: string; items: AffectedNode[] }>
>(() => {
  const current = impact.value
  if (!current) return []
  const groups = [
    { key: 'objects', title: '受影响数据对象', items: current.affected_objects || [] },
    { key: 'pools', title: '受影响基础语义字段', items: current.affected_field_pools || [] },
    { key: 'formulas', title: '受影响衍生公式池', items: current.affected_formula_pools || [] },
    { key: 'subscriptions', title: '受影响定时订阅', items: current.affected_subscriptions || [] },
    { key: 'favorites', title: '受影响常用收藏', items: current.affected_favorites || [] },
  ]
  return groups.filter((group) => group.items.length > 0)
})

function matchesImpactNode(node: LineageNode, currentImpact: ImpactAssessmentResponse): boolean {
  if (node.node_type !== String(currentImpact.node_type || '').toUpperCase()) return false
  if (node.node_id === currentImpact.node_id) return true
  if (node.node_type === 'PHYSICAL_TABLE') {
    const left = node.node_id.split('::').pop() || node.node_id
    const right = String(currentImpact.node_id || '').split('::').pop() || ''
    return left === right
  }
  return false
}

const focusActive = computed(() => Boolean(selectedNode.value && impact.value))

const focusKeys = computed<Set<string>>(() => {
  const keys = new Set<string>()
  const currentSelected = selectedNode.value
  if (!currentSelected) return keys
  const selectedKey = nodeKey(currentSelected.node_type, currentSelected.node_id)
  keys.add(selectedKey)
  const currentImpact = impact.value
  if (currentImpact) {
    for (const node of nodes.value) {
      if (matchesImpactNode(node, currentImpact)) {
        keys.add(nodeKey(node.node_type, node.node_id))
      }
    }
    for (const nodeId of currentImpact.affected_node_ids || []) {
      if (String(nodeId)) keys.add(String(nodeId))
    }
    for (const group of [
      currentImpact.affected_objects,
      currentImpact.affected_pools,
      currentImpact.affected_field_pools,
      currentImpact.affected_formula_pools,
      currentImpact.affected_subscriptions,
      currentImpact.affected_favorites,
    ]) {
      for (const item of group || []) {
        if (item?.node_type && item?.node_id) {
          keys.add(nodeKey(item.node_type, item.node_id))
        }
      }
    }
  }
  // 向上追溯选中节点的全部上游祖先，实现上下游全链路 Focus 高亮
  const reverseAdj = new Map<string, string[]>()
  for (const edge of edges.value) {
    const source = nodeKey(edge.source_type, edge.source_id)
    const target = nodeKey(edge.target_type, edge.target_id)
    const bucket = reverseAdj.get(target) || []
    bucket.push(source)
    reverseAdj.set(target, bucket)
  }
  const queue: string[] = [selectedKey]
  const visited = new Set<string>([selectedKey])
  while (queue.length > 0) {
    const current = queue.shift() as string
    for (const prev of reverseAdj.get(current) || []) {
      if (visited.has(prev)) continue
      visited.add(prev)
      keys.add(prev)
      queue.push(prev)
    }
  }
  return keys
})

function isNodeDimmed(key: string): boolean {
  return focusActive.value && !focusKeys.value.has(key)
}

function isEdgeActive(sourceKey: string, targetKey: string): boolean {
  return focusActive.value && focusKeys.value.has(sourceKey) && focusKeys.value.has(targetKey)
}

function edgeMeta(edge: LineageEdgeOut): Record<string, unknown> {
  const raw = edge.meta_json
  if (raw && typeof raw === 'object') return raw as Record<string, unknown>
  return {}
}

function relationLabel(edge: LineageEdgeOut): string {
  return RELATION_LABELS[edge.relation_type] || edge.relation_type
}

function edgeCapsuleText(edge: LineageEdgeOut): string {
  const meta = edgeMeta(edge)
  if (edge.relation_type === 'MAPS_TO') {
    const col = String(meta.physical_col || '').trim()
    return col ? `映射列: ${col}` : '字段映射'
  }
  if (edge.relation_type === 'DERIVES_FROM') return '公式依赖'
  if (edge.relation_type === 'USED_BY') {
    const targetType = String(edge.target_type || '').toUpperCase()
    if (targetType === 'SUBSCRIPTION') return '订阅引用'
    if (targetType === 'FAVORITE') return '收藏引用'
    return '引用'
  }
  if (edge.relation_type === 'EXTRACTS_FROM') return '物理表抽取'
  return relationLabel(edge)
}

function edgeFullDescription(edge: LineageEdgeOut): string {
  const source = `${nodeTypeLabel(edge.source_type)} ${edge.source_label || edge.source_id}`
  const target = `${nodeTypeLabel(edge.target_type)} ${edge.target_label || edge.target_id}`
  const meta = edgeMeta(edge)
  const details: string[] = []
  if (meta.physical_col) details.push(`映射物理列: ${meta.physical_col}`)
  if (meta.is_primary !== undefined) {
    details.push(meta.is_primary ? '主映射' : '副映射')
  }
  if (meta.formula_expr) details.push(`公式: ${meta.formula_expr}`)
  if (meta.dep_pool_id) details.push(`依赖语义字段: ${meta.dep_pool_id}`)
  if (meta.cron_expr) details.push(`调度: ${meta.cron_expr}`)
  if (meta.datasource_id) details.push(`数据源: ${meta.datasource_id}`)
  const detailText = details.length ? ` ｜ ${details.join('；')}` : ''
  return `血缘关系：${relationLabel(edge)}（${edge.relation_type}） ｜ ${source} → ${target}${detailText}`
}

const hoveredEdge = computed<LineageEdgeOut | null>(() => {
  if (!hoveredEdgeId.value) return null
  return edgeByFlowId.get(hoveredEdgeId.value) || null
})

function handleEdgeMouseEnter(event: EdgeMouseEvent): void {
  hoveredEdgeId.value = event.edge?.id || ''
}

function handleEdgeMouseLeave(): void {
  hoveredEdgeId.value = ''
}

/* ----------------------------- 布局计算 ----------------------------- */

function computeHierarchicalPositions(nodeList: LineageNode[]): Map<string, XYPosition> {
  const grouped = new Map<number, LineageNode[]>()
  for (const node of nodeList) {
    const column = metaFor(node.node_type).column + (node.node_type === 'FAVORITE' ? 0.35 : 0)
    const bucket = grouped.get(column) || []
    bucket.push(node)
    grouped.set(column, bucket)
  }
  for (const bucket of grouped.values()) {
    bucket.sort((a, b) =>
      String(a.label || a.node_id).localeCompare(String(b.label || b.node_id), 'zh-CN'),
    )
  }
  const xGap = 340
  const yGap = 96
  const positions = new Map<string, XYPosition>()
  for (const [column, bucket] of grouped.entries()) {
    const startY = -((bucket.length - 1) * yGap) / 2
    bucket.forEach((node, index) => {
      positions.set(nodeKey(node.node_type, node.node_id), {
        x: column * xGap,
        y: startY + index * yGap,
      })
    })
  }
  return positions
}

function computeFreePositions(nodeList: LineageNode[]): Map<string, XYPosition> {
  const positions = new Map<string, XYPosition>()
  const sorted = [...nodeList].sort((a, b) => {
    const left = metaFor(a.node_type).column - metaFor(b.node_type).column
    if (left !== 0) return left
    return String(a.node_id).localeCompare(String(b.node_id))
  })
  const goldenAngle = Math.PI * (3 - Math.sqrt(5))
  sorted.forEach((node, index) => {
    const radius = 130 * Math.sqrt(index + 1) * 1.55
    const angle = index * goldenAngle
    positions.set(nodeKey(node.node_type, node.node_id), {
      x: Math.cos(angle) * radius * 1.35,
      y: Math.sin(angle) * radius,
    })
  })
  return positions
}

function syncGraph(): void {
  const nodeList = nodes.value
  const edgeList = edges.value
  const layoutPositions =
    layoutMode.value === 'hierarchical'
      ? computeHierarchicalPositions(nodeList)
      : computeFreePositions(nodeList)

  flowNodes.value = nodeList.map((node) => {
    const key = nodeKey(node.node_type, node.node_id)
    const cached = positionCache.get(key)
    const position = cached || layoutPositions.get(key) || { x: 0, y: 0 }
    if (!cached) positionCache.set(key, { ...position })
    return {
      id: key,
      type: 'lineage',
      position: { ...position },
      data: { node },
    }
  })

  edgeByFlowId.clear()
  flowEdges.value = edgeList.map((edge, index) => {
    const sourceKey = nodeKey(edge.source_type, edge.source_id)
    const targetKey = nodeKey(edge.target_type, edge.target_id)
    const id = `lineage-edge-${index}`
    edgeByFlowId.set(id, edge)
    return {
      id,
      source: sourceKey,
      target: targetKey,
      sourceHandle: 'source',
      targetHandle: 'target',
      type: 'lineage',
      markerEnd: MarkerType.ArrowClosed,
      data: { edge, sourceKey, targetKey, index },
    } as FlowEdge<LineageEdgeData>
  })
}

watch(
  () => [graph.value?.nodes, graph.value?.edges],
  () => syncGraph(),
  { deep: true, immediate: true },
)

function switchLayout(mode: 'hierarchical' | 'free'): void {
  layoutMode.value = mode
  positionCache.clear()
  syncGraph()
  void nextTick(() => {
    void fitView({ padding: 0.16, duration: 350 })
  })
}

function handleNodeDragStop(event: NodeDragEvent): void {
  positionCache.set(event.node.id, { x: event.node.position.x, y: event.node.position.y })
}

/* ----------------------------- 节点卡片样式 ----------------------------- */

function cardClass(nodeProps: NodeProps): string {
  const node = (nodeProps.data as LineageNodeData).node
  const key = nodeKey(node.node_type, node.node_id)
  const selectedKey = selectedNode.value
    ? nodeKey(selectedNode.value.node_type, selectedNode.value.node_id)
    : ''
  const base =
    'relative min-w-[196px] max-w-[236px] rounded-xl border border-slate-200 border-l-4 bg-white px-3 py-2 shadow-sm transition-all duration-200'
  const parts = [base]
  if (isNodeDimmed(key)) parts.push('opacity-[0.15]')
  if (selectedKey === key) parts.push('ring-2 ring-blue-300')
  else if (focusActive.value && focusKeys.value.has(key)) parts.push('ring-1 ring-blue-200')
  return parts.join(' ')
}

function cardStyle(nodeProps: NodeProps): CSSProperties {
  const node = (nodeProps.data as LineageNodeData).node
  const meta = metaFor(node.node_type)
  if (nodeHealth(node) === 'BROKEN') {
    return { borderLeftColor: '#dc2626', borderColor: '#fca5a5' }
  }
  return { borderLeftColor: meta.border }
}

function iconWrapStyle(nodeProps: NodeProps): CSSProperties {
  const node = (nodeProps.data as LineageNodeData).node
  const meta = metaFor(node.node_type)
  return { backgroundColor: meta.bg, color: meta.color }
}

/* ----------------------------- 连线样式 ----------------------------- */

function getPath(props: EdgeProps) {
  return getBezierPath({
    sourceX: props.sourceX,
    sourceY: props.sourceY,
    targetX: props.targetX,
    targetY: props.targetY,
    sourcePosition: props.sourcePosition,
    targetPosition: props.targetPosition,
  })
}

function edgePath(props: EdgeProps): string {
  return getPath(props)[0]
}

function edgeLabelStyle(props: EdgeProps): CSSProperties {
  const [, labelX, labelY] = getPath(props)
  return {
    transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)`,
  }
}

function flowEdgeData(props: EdgeProps): LineageEdgeData {
  return props.data as LineageEdgeData
}

function edgeStyle(props: EdgeProps): CSSProperties {
  const data = flowEdgeData(props)
  const active = isEdgeActive(data.sourceKey, data.targetKey)
  if (active) {
    return {
      stroke: '#2563eb',
      strokeWidth: 2.4,
      opacity: 1,
      strokeDasharray: '7 4',
      animation: 'lineageDashFlow 0.65s linear infinite',
    }
  }
  return {
    stroke: '#cbd5e1',
    strokeWidth: 1.4,
    opacity: focusActive.value ? 0.15 : 1,
  }
}

function edgeCapsuleClass(props: EdgeProps): string {
  const data = flowEdgeData(props)
  const active = isEdgeActive(data.sourceKey, data.targetKey)
  const base =
    'lineage-edge-label pointer-events-auto inline-flex max-w-[190px] items-center gap-1 truncate rounded-full border px-2 py-0.5 text-[10px] font-medium shadow-sm transition'
  const focusClass = focusActive.value && !active ? 'opacity-[0.15]' : 'opacity-100'
  if (focusActive.value && active) {
    return `${base} ${focusClass} border-blue-300 bg-blue-50 text-blue-700`
  }
  return `${base} ${focusClass} border-slate-200 bg-white/95 text-slate-500 hover:border-blue-300 hover:text-blue-700`
}

function hoveredEdgeCardStyle(edge: LineageEdgeOut): CSSProperties {
  const meta = metaFor(edge.target_type)
  return { borderLeftColor: meta.border }
}

/* ----------------------------- 节点选择与影响评估 ----------------------------- */

function findNodeForImpact(result: ImpactAssessmentResponse): LineageNode | undefined {
  return nodes.value.find((node) => matchesImpactNode(node, result))
}

function centerOnNode(node: LineageNode): void {
  const key = nodeKey(node.node_type, node.node_id)
  const cached = positionCache.get(key)
  const flowNode = flowNodes.value.find((item) => item.id === key)
  const position = cached || flowNode?.position
  if (!position) return
  const currentZoom = Number(getViewport().zoom || 0.9)
  const zoom = Math.min(1.15, Math.max(0.8, currentZoom))
  void setCenter(position.x + 105, position.y + 38, { zoom, duration: 500 })
}

async function evaluateImpact(payload: {
  node_type: string
  node_id: string
  column_name?: string
}): Promise<ImpactAssessmentResponse | null> {
  const seq = ++impactRequestSeq
  impactLoading.value = true
  impactError.value = ''
  try {
    const result = await api.assessLineageImpact(payload)
    if (seq !== impactRequestSeq) return null
    impact.value = result
    return result
  } catch (error) {
    if (seq === impactRequestSeq) {
      impactError.value = errorMessage(error)
      showToast(`影响评估失败：${impactError.value}`, 'error')
    }
    return null
  } finally {
    if (seq === impactRequestSeq) impactLoading.value = false
  }
}

async function selectNode(node: LineageNode): Promise<void> {
  selectedNode.value = node
  impact.value = null
  impactError.value = ''
  columnInput.value = ''
  await evaluateImpact({ node_type: node.node_type, node_id: node.node_id })
}

function handleNodeClick(event: NodeMouseEvent): void {
  const node = nodeByKey.value.get(event.node?.id || '')
  if (node) void selectNode(node)
}

function evaluateColumnImpact(): void {
  if (!selectedNode.value) return
  const column = columnInput.value.trim()
  void evaluateImpact({
    node_type: selectedNode.value.node_type,
    node_id: selectedNode.value.node_id,
    ...(column ? { column_name: column } : {}),
  })
}

function clearSelection(): void {
  impactRequestSeq += 1
  selectedNode.value = null
  impact.value = null
  impactError.value = ''
  impactLoading.value = false
  columnInput.value = ''
}

/* ----------------------------- 节点模糊搜索 ----------------------------- */

function fuzzyMatch(text: string, query: string): boolean {
  if (!query) return false
  if (text.includes(query)) return true
  let cursor = 0
  for (const char of text) {
    if (char === query[cursor]) cursor += 1
    if (cursor === query.length) return true
  }
  return false
}

const searchMatches = computed<LineageNode[]>(() => {
  const query = searchQuery.value.trim().toLowerCase()
  if (!query) return []
  const matched: LineageNode[] = []
  for (const node of nodes.value) {
    const attrs = (node.attributes || {}) as Record<string, unknown>
    const haystack = [
      node.label,
      node.node_id,
      nodeTypeLabel(node.node_type),
      attrs.table_name,
      attrs.obj_name,
      attrs.pool_name,
      attrs.sub_name,
      attrs.fav_name,
      attrs.datasource_name,
      attrs.unit,
    ]
      .filter((item) => item !== undefined && item !== null && item !== '')
      .map((item) => String(item).toLowerCase())
      .join(' ')
    if (fuzzyMatch(haystack, query)) matched.push(node)
    if (matched.length >= 12) break
  }
  return matched
})

function openSearchDropdown(): void {
  if (searchQuery.value.trim()) searchOpen.value = true
}

function submitSearch(node: LineageNode): void {
  searchQuery.value = ''
  searchOpen.value = false
  void selectNode(node).then(() => {
    void nextTick(() => {
      centerOnNode(node)
    })
  })
}

function clearSearch(): void {
  searchQuery.value = ''
  searchOpen.value = false
}

/* ----------------------------- 图谱加载与外部联动 ----------------------------- */

async function loadGraph(): Promise<void> {
  loading.value = true
  try {
    const result = await api.getLineageGraph({
      domain_id: domainFilter.value || undefined,
      datasource_id: datasourceFilter.value || undefined,
    })
    graph.value = result
    if (selectedNode.value) {
      const currentKey = nodeKey(selectedNode.value.node_type, selectedNode.value.node_id)
      const matched = (result.nodes || []).find(
        (item) => nodeKey(item.node_type, item.node_id) === currentKey,
      )
      if (matched) {
        selectedNode.value = matched
      } else {
        selectedNode.value = null
        impact.value = null
      }
    }
  } catch (error) {
    graph.value = { nodes: [], edges: [], node_count: 0, edge_count: 0 }
    showToast(`加载血缘图谱失败：${errorMessage(error)}`, 'error')
  } finally {
    loading.value = false
    await nextTick()
    syncGraph()
    void nextTick(() => {
      void fitView({ padding: 0.16 })
    })
  }
}

function applyExternalImpact(result: ImpactAssessmentResponse): void {
  impact.value = result
  impactError.value = ''
  const matched = findNodeForImpact(result)
  selectedNode.value =
    matched || {
      node_type: result.node_type,
      node_id: result.node_id,
      label: result.node_id,
      health_status: null,
    }
  void nextTick(() => {
    if (matched) centerOnNode(matched)
  })
}

onMounted(() => {
  if (props.active) void loadGraph()
})

watch([domainFilter, datasourceFilter], () => {
  clearSelection()
  if (props.active) void loadGraph()
})

watch(
  () => props.active,
  (active) => {
    if (!active) return
    if (!graph.value) void loadGraph()
    else {
      void nextTick(() => {
        void fitView({ padding: 0.16 })
      })
    }
  },
)

defineExpose({
  reloadGraph: loadGraph,
  applyImpact: applyExternalImpact,
  evaluateImpact,
})
</script>

<template>
  <div
    class="grid gap-4"
    :class="selectedNode ? 'grid-cols-1 xl:grid-cols-[minmax(0,1fr)_360px]' : 'grid-cols-1'"
  >
    <div class="rounded-2xl border border-slate-200 bg-white p-3 shadow-card">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 pb-3">
        <div class="flex flex-wrap items-center gap-2">
          <label class="text-[11px] font-semibold text-slate-500">
            业务域
            <select
              v-model="domainFilter"
              class="ml-1 rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs font-normal text-slate-700 focus:border-blue-500 focus:outline-none"
            >
              <option value="">全部业务域</option>
              <option v-for="domain in props.domains" :key="domain.domain_id" :value="domain.domain_id">
                {{ domain.domain_name }}（{{ domain.domain_id }}）
              </option>
            </select>
          </label>
          <label class="text-[11px] font-semibold text-slate-500">
            数据源
            <select
              v-model="datasourceFilter"
              class="ml-1 rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs font-normal text-slate-700 focus:border-blue-500 focus:outline-none"
            >
              <option value="">全部数据源</option>
              <option v-for="ds in props.datasources" :key="ds.ds_id" :value="ds.ds_id">
                {{ ds.ds_name }}（{{ ds.dialect }}）
              </option>
            </select>
          </label>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <div class="relative">
            <Search class="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
            <input
              v-model="searchQuery"
              placeholder="搜索表名 / 对象名 / 指标名…"
              class="w-56 rounded-lg border border-slate-200 bg-white py-1.5 pl-8 pr-7 text-xs text-slate-700 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
              @focus="openSearchDropdown"
              @input="openSearchDropdown"
              @keydown.escape="searchOpen = false"
            />
            <button
              v-if="searchQuery"
              type="button"
              class="absolute right-2 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600"
              @click="clearSearch"
            >
              <X class="h-3.5 w-3.5" />
            </button>
            <div
              v-if="searchOpen && searchQuery.trim()"
              class="absolute right-0 top-full z-40 mt-1.5 max-h-72 w-80 overflow-y-auto rounded-xl border border-slate-200 bg-white p-1.5 shadow-xl"
            >
              <button
                v-for="item in searchMatches"
                :key="nodeKey(item.node_type, item.node_id)"
                type="button"
                class="flex w-full items-start gap-2 rounded-lg px-2 py-1.5 text-left transition hover:bg-blue-50"
                @mousedown.prevent="submitSearch(item)"
              >
                <span
                  class="mt-0.5 inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-md"
                  :style="{
                    backgroundColor: metaFor(item.node_type).bg,
                    color: metaFor(item.node_type).color,
                  }"
                >
                  <component :is="nodeIcon(item.node_type)" class="h-3 w-3" />
                </span>
                <span class="min-w-0 flex-1">
                  <span class="block truncate text-xs font-medium text-slate-700">
                    {{ item.label || item.node_id }}
                  </span>
                  <span class="block truncate font-mono text-[10px] text-slate-400">
                    {{ nodeTypeLabel(item.node_type) }} · {{ item.node_id }}
                  </span>
                </span>
              </button>
              <div
                v-if="searchMatches.length === 0"
                class="px-3 py-3 text-center text-xs text-slate-400"
              >
                未匹配到血缘节点
              </div>
            </div>
          </div>

          <div class="inline-flex rounded-xl border border-slate-200 bg-slate-50 p-0.5">
            <button
              type="button"
              class="rounded-lg px-2.5 py-1.5 text-[11px] font-medium transition"
              :class="
                layoutMode === 'hierarchical'
                  ? 'bg-white text-blue-700 shadow-sm'
                  : 'text-slate-500 hover:text-slate-700'
              "
              @click="switchLayout('hierarchical')"
            >
              层次拓扑布局
            </button>
            <button
              type="button"
              class="rounded-lg px-2.5 py-1.5 text-[11px] font-medium transition"
              :class="
                layoutMode === 'free'
                  ? 'bg-white text-blue-700 shadow-sm'
                  : 'text-slate-500 hover:text-slate-700'
              "
              @click="switchLayout('free')"
            >
              自由网状分布
            </button>
          </div>

          <span v-if="graph" class="text-[11px] text-slate-400">
            节点 {{ graph.node_count }} · 边 {{ graph.edge_count }}
          </span>
        </div>
      </div>

      <div class="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1.5 text-[11px] text-slate-500">
        <span
          v-for="item in nodeTypeLegend"
          :key="item.type"
          class="inline-flex items-center gap-1.5"
        >
          <span class="inline-block h-2.5 w-2.5 rounded-full" :style="{ backgroundColor: item.color }"></span>
          {{ item.label }}
        </span>
        <span class="inline-flex items-center gap-1.5">
          <span class="inline-block h-2.5 w-2.5 rounded-full border-2 border-rose-600 bg-white"></span>
          熔断 BROKEN（红色呼吸光圈）
        </span>
        <span class="inline-flex items-center gap-1.5">
          <span class="inline-block h-2.5 w-2.5 rounded-full border-2 border-amber-500 bg-white"></span>
          预警 WARNING
        </span>
      </div>

      <div class="relative mt-2 h-[560px] w-full overflow-hidden rounded-xl border border-slate-100 bg-slate-50/70">
        <VueFlow
          :id="FLOW_ID"
          v-model:nodes="flowNodes"
          v-model:edges="flowEdges"
          :min-zoom="0.2"
          :max-zoom="2"
          fit-view-on-init
          :nodes-draggable="true"
          :nodes-connectable="false"
          :elements-selectable="true"
          :default-edge-options="{ type: 'lineage', markerEnd: MarkerType.ArrowClosed }"
          @node-click="handleNodeClick"
          @node-drag-stop="handleNodeDragStop"
          @edge-mouse-enter="handleEdgeMouseEnter"
          @edge-mouse-leave="handleEdgeMouseLeave"
          @pane-click="clearSelection"
        >
          <Background pattern-color="#cbd5e1" :gap="24" :size="1.1" />
          <Controls position="bottom-left" />
          <MiniMap
            position="bottom-right"
            pannable
            zoomable
            :node-color="
              (node: FlowNode) =>
                metaFor((node.data as LineageNodeData)?.node?.node_type || '').color
            "
          />

          <template #node-lineage="nodeProps">
            <div :class="cardClass(nodeProps)" :style="cardStyle(nodeProps)">
              <Handle
                id="target"
                type="target"
                :position="Position.Left"
                class="!h-2.5 !w-2.5 !border-2 !border-white !bg-blue-500"
              />
              <Handle
                id="source"
                type="source"
                :position="Position.Right"
                class="!h-2.5 !w-2.5 !border-2 !border-white !bg-blue-500"
              />

              <!-- 熔断节点红色呼吸光圈 + 故障叹号角标 -->
              <template v-if="nodeHealth((nodeProps.data as LineageNodeData).node) === 'BROKEN'">
                <span class="lineage-broken-ring pointer-events-none absolute -inset-1 rounded-2xl border-2 border-rose-400"></span>
                <span
                  class="absolute -right-2 -top-2 inline-flex h-5 w-5 items-center justify-center rounded-full bg-rose-600 text-white shadow-md"
                  title="节点已熔断 BROKEN"
                >
                  <TriangleAlert class="h-3 w-3" />
                </span>
              </template>

              <div class="flex items-center gap-2">
                <span
                  class="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-lg"
                  :style="iconWrapStyle(nodeProps)"
                >
                  <component
                    :is="nodeIcon((nodeProps.data as LineageNodeData).node.node_type)"
                    class="h-3.5 w-3.5"
                  />
                </span>
                <div class="min-w-0 flex-1">
                  <div class="truncate text-xs font-semibold text-slate-800">
                    {{ (nodeProps.data as LineageNodeData).node.label || (nodeProps.data as LineageNodeData).node.node_id }}
                  </div>
                  <div class="truncate font-mono text-[10px] text-slate-400">
                    {{ (nodeProps.data as LineageNodeData).node.node_id }}
                  </div>
                </div>
                <span
                  v-if="(nodeProps.data as LineageNodeData).node.node_type === 'DATA_OBJECT'"
                  class="shrink-0 rounded border px-1 py-0.5 font-mono text-[9px] font-semibold"
                  :class="dialectBadgeClass((nodeProps.data as LineageNodeData).node)"
                >
                  {{ dialectCode((nodeProps.data as LineageNodeData).node) }}
                </span>
              </div>
              <div class="mt-1.5 flex items-center gap-1.5 text-[10px] text-slate-500">
                <span
                  class="shrink-0 rounded-full px-1.5 py-0.5 font-medium"
                  :style="{
                    backgroundColor: metaFor((nodeProps.data as LineageNodeData).node.node_type).bg,
                    color: metaFor((nodeProps.data as LineageNodeData).node.node_type).color,
                  }"
                >
                  {{ nodeTypeLabel((nodeProps.data as LineageNodeData).node.node_type) }}
                </span>
                <span class="truncate">{{ nodeSubtitle((nodeProps.data as LineageNodeData).node) }}</span>
              </div>
            </div>
          </template>

          <template #edge-lineage="edgeProps">
            <BaseEdge
              :id="edgeProps.id"
              :path="edgePath(edgeProps)"
              :marker-end="edgeProps.markerEnd"
              :style="edgeStyle(edgeProps)"
            />
            <EdgeLabelRenderer>
              <button
                type="button"
                :class="edgeCapsuleClass(edgeProps)"
                :style="edgeLabelStyle(edgeProps)"
                :title="edgeFullDescription(flowEdgeData(edgeProps).edge)"
                class="nodrag nopan absolute"
                @mouseenter="hoveredEdgeId = edgeProps.id"
                @mouseleave="hoveredEdgeId = ''"
              >
                <span class="truncate">{{ edgeCapsuleText(flowEdgeData(edgeProps).edge) }}</span>
              </button>
            </EdgeLabelRenderer>
          </template>
        </VueFlow>

        <!-- 悬浮连线完整说明卡 -->
        <div
          v-if="hoveredEdge"
          class="pointer-events-none absolute left-1/2 top-3 z-20 w-full max-w-xl -translate-x-1/2"
        >
          <div
            class="rounded-xl border border-l-4 border-slate-200 bg-white/95 px-3 py-2 text-[11px] leading-relaxed text-slate-600 shadow-lg"
            :style="hoveredEdgeCardStyle(hoveredEdge)"
          >
            {{ edgeFullDescription(hoveredEdge) }}
          </div>
        </div>

        <div
          v-if="loading"
          class="absolute inset-0 z-10 flex items-center justify-center rounded-xl bg-white/75 text-sm text-slate-500"
        >
          <svg class="spin mr-2 h-5 w-5 text-blue-600" viewBox="0 0 24 24" fill="none">
            <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4" />
            <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v4a4 4 0 00-4 4H4z" />
          </svg>
          正在加载五级血缘图谱…
        </div>
        <div
          v-else-if="nodes.length === 0"
          class="absolute inset-0 z-10 flex flex-col items-center justify-center gap-2 rounded-xl border border-dashed border-slate-200 bg-slate-50/70 px-4 text-center text-sm text-slate-500"
        >
          <span>当前筛选条件下暂无可展示的血缘节点</span>
          <span class="text-xs text-slate-400">可尝试清空筛选或点击「重建血缘索引」后重试</span>
        </div>
      </div>

      <div class="mt-2 flex flex-wrap items-center justify-between gap-2 text-[11px] text-slate-400">
        <span>五级结构：物理表 → 数据对象 → 基础语义字段 → 衍生公式池 → 订阅 / 收藏</span>
        <span>点击任意节点 Focus 聚焦上下游链路，点击画布空白处恢复全图；悬浮连线查看完整说明</span>
      </div>
    </div>

    <aside
      v-if="selectedNode"
      class="flex max-h-[860px] min-w-0 flex-col overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card"
    >
      <div class="flex items-start justify-between gap-2 border-b border-slate-100 bg-slate-50/70 px-3.5 py-3">
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-1.5">
            <span
              class="rounded-full px-2 py-0.5 text-[10px] font-semibold text-white"
              :style="{ backgroundColor: metaFor(selectedNode.node_type).color }"
            >
              {{ nodeTypeLabel(selectedNode.node_type) }}
            </span>
            <span
              v-if="nodeHealth(selectedNode)"
              class="rounded-full border px-2 py-0.5 text-[10px] font-semibold"
              :class="healthBadgeClass(nodeHealth(selectedNode))"
            >
              {{ nodeHealth(selectedNode) }}
            </span>
          </div>
          <div class="mt-1.5 truncate text-sm font-semibold text-slate-800">
            {{ selectedNode.label || selectedNode.node_id }}
          </div>
          <div class="mt-0.5 break-all font-mono text-[10px] text-slate-400">
            {{ selectedNode.node_type }} · {{ selectedNode.node_id }}
          </div>
        </div>
        <button
          class="shrink-0 rounded-lg border border-slate-200 bg-white px-2 py-1 text-[11px] text-slate-500 hover:border-slate-300 hover:text-slate-700"
          @click="clearSelection"
        >
          关闭
        </button>
      </div>

      <div v-if="selectedNode.node_type === 'PHYSICAL_TABLE'" class="border-b border-slate-100 px-3.5 py-2.5">
        <div class="text-[11px] font-semibold text-slate-500">列级影响评估</div>
        <div class="mt-1.5 flex items-center gap-2">
          <input
            v-model="columnInput"
            placeholder="物理列名（可选，如 holding_share）"
            class="min-w-0 flex-1 rounded-lg border border-slate-200 px-2 py-1.5 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
            @keydown.enter.prevent="evaluateColumnImpact"
          />
          <button
            class="shrink-0 rounded-lg bg-blue-600 px-2.5 py-1.5 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            :disabled="impactLoading"
            @click="evaluateColumnImpact"
          >
            {{ impactLoading ? '评估中…' : '评估' }}
          </button>
        </div>
      </div>

      <div class="custom-scrollbar min-h-0 flex-1 space-y-3 overflow-y-auto px-3.5 py-3">
        <div v-if="impactLoading" class="flex items-center gap-2 text-xs text-slate-500">
          <svg class="spin h-4 w-4 text-blue-600" viewBox="0 0 24 24" fill="none">
            <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4" />
            <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v4a4 4 0 00-4 4H4z" />
          </svg>
          正在评估变更影响…
        </div>
        <div
          v-else-if="impactError"
          class="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700"
        >
          {{ impactError }}
        </div>
        <template v-else-if="impact">
          <div class="flex items-center justify-between gap-2">
            <span class="text-xs font-semibold text-slate-700">变更影响评估结果</span>
            <span
              class="rounded-full border px-2.5 py-0.5 text-[11px] font-bold"
              :class="riskClass(impact.risk_level)"
            >
              风险等级 {{ impact.risk_level }}
            </span>
          </div>
          <p class="text-xs leading-relaxed text-slate-600">{{ impact.summary }}</p>
          <div v-if="impact.column_name" class="text-[11px] text-slate-500">
            评估列：<code class="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-slate-700">{{ impact.column_name }}</code>
          </div>
          <div class="rounded-lg border border-blue-100 bg-blue-50/60 px-2.5 py-2 text-[11px] leading-relaxed text-blue-700">
            已进入 Focus 聚焦高亮模式：上下游关联节点与连线高亮流动，其余无关节点淡出至 15% 透明度。
          </div>
          <ul v-if="(impact.risk_reasons || []).length" class="space-y-1">
            <li
              v-for="(reason, idx) in impact.risk_reasons"
              :key="idx"
              class="rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-[11px] leading-relaxed text-slate-600"
            >
              {{ reason }}
            </li>
          </ul>
          <div class="grid grid-cols-2 gap-1.5 text-[11px]">
            <div class="rounded-lg border border-indigo-100 bg-indigo-50/60 px-2 py-1.5">
              <div class="text-slate-500">数据对象</div>
              <div class="text-base font-bold text-indigo-700">{{ (impact.affected_objects || []).length }}</div>
            </div>
            <div class="rounded-lg border border-emerald-100 bg-emerald-50/60 px-2 py-1.5">
              <div class="text-slate-500">基础语义字段</div>
              <div class="text-base font-bold text-emerald-700">{{ (impact.affected_field_pools || []).length }}</div>
            </div>
            <div class="rounded-lg border border-violet-100 bg-violet-50/60 px-2 py-1.5">
              <div class="text-slate-500">衍生公式池</div>
              <div class="text-base font-bold text-violet-700">{{ (impact.affected_formula_pools || []).length }}</div>
            </div>
            <div class="rounded-lg border border-amber-100 bg-amber-50/60 px-2 py-1.5">
              <div class="text-slate-500">定时订阅</div>
              <div class="text-base font-bold text-amber-700">{{ (impact.affected_subscriptions || []).length }}</div>
            </div>
          </div>
          <div v-if="affectedGroups.length" class="space-y-2.5">
            <div v-for="group in affectedGroups" :key="group.key">
              <div class="mb-1 text-[11px] font-semibold text-slate-500">
                {{ group.title }}（{{ group.items.length }}）
              </div>
              <ul class="space-y-1">
                <li
                  v-for="item in group.items"
                  :key="`${item.node_type}:${item.node_id}`"
                  class="flex flex-wrap items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-[11px] text-slate-700"
                >
                  <span class="font-medium">{{ affectedLabel(item) }}</span>
                  <span class="break-all font-mono text-[10px] text-slate-400">{{ item.node_id }}</span>
                  <span
                    v-if="item.is_enabled !== undefined && item.is_enabled !== null"
                    class="rounded-full px-1.5 py-0.5 text-[10px]"
                    :class="item.is_enabled ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'"
                  >
                    {{ item.is_enabled ? '启用中' : '已停用' }}
                  </span>
                </li>
              </ul>
            </div>
          </div>
          <div
            v-else
            class="rounded-xl border border-dashed border-slate-200 px-3 py-4 text-center text-xs text-slate-400"
          >
            该节点变更未波及任何下游对象、语义字段、公式池、订阅或收藏。
          </div>
        </template>
        <div v-else class="text-xs text-slate-400">点击节点后将在此展示影响评估详情。</div>
      </div>
    </aside>
  </div>
</template>

<style scoped>
@keyframes lineageDashFlow {
  to {
    stroke-dashoffset: -22;
  }
}

@keyframes lineageBrokenRing {
  0%,
  100% {
    opacity: 0.9;
    box-shadow: 0 0 0 0 rgba(220, 38, 38, 0.35);
  }
  50% {
    opacity: 0.35;
    box-shadow: 0 0 0 6px rgba(220, 38, 38, 0.08);
  }
}

.lineage-broken-ring {
  animation: lineageBrokenRing 1.8s ease-in-out infinite;
}

:deep(.vue-flow__handle) {
  width: 10px;
  height: 10px;
}

:deep(.vue-flow__controls) {
  border-radius: 12px;
  border: 1px solid #e2e8f0;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
}

:deep(.vue-flow__minimap) {
  border-radius: 12px;
  border: 1px solid #e2e8f0;
  overflow: hidden;
}

:deep(.vue-flow__node) {
  cursor: pointer;
}
</style>
