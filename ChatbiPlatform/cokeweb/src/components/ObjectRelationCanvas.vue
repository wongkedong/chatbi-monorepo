<script setup lang="ts">
import { computed, nextTick, ref, shallowRef, watch } from 'vue'
import type { CSSProperties } from 'vue'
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
  Connection,
  Edge as FlowEdge,
  EdgeMouseEvent,
  EdgeProps,
  Node as FlowNode,
  NodeDragEvent,
  NodeProps,
} from '@vue-flow/core'
import { Background } from '@vue-flow/background'
import { Controls } from '@vue-flow/controls'
import { MiniMap } from '@vue-flow/minimap'
import '@vue-flow/core/dist/style.css'
import '@vue-flow/core/dist/theme-default.css'
import '@vue-flow/controls/dist/style.css'
import '@vue-flow/minimap/dist/style.css'
import type { DataObjectOut, DatasourceOut, EdgeOut } from '@/api/types'
import { showToast } from '@/composables/useToast'

interface ObjectNodeData {
  obj: DataObjectOut
  dialectLabel: string
  dialectClass: string
  healthy: boolean
  grain: string
  keyColumnsText: string
  timeColumnsText: string
  isOrphan: boolean
  highlightOrphan: boolean
}

interface RelationEdgeData {
  edgeId: number
  cardinality: string
  relation_label: string
}

const props = withDefaults(
  defineProps<{
    objects: DataObjectOut[]
    edges: EdgeOut[]
    datasources?: DatasourceOut[]
    objectColumns?: Record<string, string[]>
  }>(),
  {
    datasources: () => [],
    objectColumns: () => ({}),
  },
)

const emit = defineEmits<{
  (event: 'create-edge', payload: { left_obj_id: string; right_obj_id: string }): void
  (event: 'edit-edge', edge: EdgeOut): void
}>()

const FLOW_ID = 'object-relation-canvas'
const { fitView } = useVueFlow(FLOW_ID)

const datasourceFilter = ref('')
const highlightOrphans = ref(false)
const flowNodes = shallowRef<FlowNode<ObjectNodeData>[]>([])
const flowEdges = shallowRef<FlowEdge<RelationEdgeData>[]>([])
const positionCache = new Map<string, { x: number; y: number }>()

const objectMap = computed(() => {
  const map = new Map<string, DataObjectOut>()
  for (const obj of props.objects) map.set(obj.obj_id, obj)
  return map
})

const datasourceOptions = computed(() => {
  const map = new Map<string, string>()
  for (const ds of props.datasources) map.set(ds.ds_id, ds.ds_name || ds.ds_id)
  for (const obj of props.objects) {
    const dsId = obj.datasource_id || 'ds_default_pg'
    if (!map.has(dsId)) map.set(dsId, dsId)
  }
  return Array.from(map.entries()).map(([value, label]) => ({ value, label }))
})

function dialectCode(dialect?: string | null): string {
  const normalized = String(dialect || 'postgres').toLowerCase()
  if (normalized === 'clickhouse' || normalized === 'ch') return 'CK'
  if (normalized === 'mysql' || normalized === 'mariadb') return 'MySQL'
  return 'PG'
}

function dialectBadgeClass(dialect?: string | null): string {
  const code = dialectCode(dialect)
  if (code === 'CK') return 'border-amber-200 bg-amber-50 text-amber-800'
  if (code === 'MySQL') return 'border-sky-200 bg-sky-50 text-sky-800'
  return 'border-cyan-200 bg-cyan-50 text-cyan-800'
}

function objectDialect(obj: DataObjectOut): string {
  const dsId = obj.datasource_id || 'ds_default_pg'
  const ds = props.datasources.find((item) => item.ds_id === dsId)
  return ds?.dialect || 'postgres'
}

function columnsFor(objId: string): string[] {
  const cols = props.objectColumns[objId]
  return Array.isArray(cols) ? cols : []
}

function pickKeyColumns(columns: string[]): string[] {
  const keyCols = columns.filter((col) =>
    /(^|_)(id|code)$|^id$|^code$|_id$|_code$/i.test(col),
  )
  return (keyCols.length > 0 ? keyCols : columns.slice(0, 1)).slice(0, 3)
}

function pickTimeColumns(columns: string[]): string[] {
  return columns.filter((col) => /(date|time|dt$|_day$)/i.test(col)).slice(0, 2)
}

function nodeCardClass(props: NodeProps): string {
  const data = props.data as ObjectNodeData
  const base =
    'relative min-w-[228px] max-w-[260px] rounded-2xl border bg-white px-4 py-3 shadow-card transition'
  if (data.highlightOrphan && data.isOrphan) {
    return `${base} border-amber-400 ring-2 ring-amber-300/70`
  }
  if (data.highlightOrphan && !data.isOrphan) {
    return `${base} border-slate-200 opacity-40`
  }
  if (props.selected) {
    return `${base} border-blue-400 ring-2 ring-blue-200`
  }
  return `${base} border-slate-200`
}

function defaultPosition(index: number): { x: number; y: number } {
  const columns = 3
  const col = index % columns
  const row = Math.floor(index / columns)
  return { x: 60 + col * 320, y: 60 + row * 200 }
}

function syncGraph(): void {
  const visibleObjects = props.objects.filter((obj) => {
    if (!datasourceFilter.value) return true
    return (obj.datasource_id || 'ds_default_pg') === datasourceFilter.value
  })

  const visibleIds = new Set(visibleObjects.map((obj) => obj.obj_id))
  const connectedIds = new Set<string>()
  for (const edge of props.edges) {
    if (visibleIds.has(edge.left_obj_id) && visibleIds.has(edge.right_obj_id)) {
      connectedIds.add(edge.left_obj_id)
      connectedIds.add(edge.right_obj_id)
    }
  }

  for (const node of flowNodes.value) {
    positionCache.set(node.id, { x: node.position.x, y: node.position.y })
  }

  flowNodes.value = visibleObjects.map((obj, index) => {
    const columns = columnsFor(obj.obj_id)
    const keyCols = pickKeyColumns(columns)
    const timeCols = pickTimeColumns(columns)
    const healthStatus = String(
      (obj as DataObjectOut & { health_status?: string }).health_status || 'HEALTHY',
    ).toUpperCase()
    const saved = positionCache.get(obj.obj_id)
    const position = saved || defaultPosition(index)
    return {
      id: obj.obj_id,
      type: 'object',
      position: { ...position },
      data: {
        obj,
        dialectLabel: dialectCode(objectDialect(obj)),
        dialectClass: dialectBadgeClass(objectDialect(obj)),
        healthy: healthStatus === 'HEALTHY',
        grain: obj.grain || 'UNKNOWN',
        keyColumnsText: keyCols.length ? keyCols.join(' / ') : '-',
        timeColumnsText: timeCols.length ? timeCols.join(' / ') : '-',
        isOrphan: !connectedIds.has(obj.obj_id),
        highlightOrphan: highlightOrphans.value,
      },
    }
  })

  flowEdges.value = props.edges
    .filter(
      (edge) =>
        visibleIds.has(edge.left_obj_id) && visibleIds.has(edge.right_obj_id),
    )
    .map((edge) => {
      const isManyToMany = edge.cardinality === 'N:M'
      return {
        id: `edge-${edge.edge_id}`,
        source: edge.left_obj_id,
        target: edge.right_obj_id,
        sourceHandle: 'source',
        targetHandle: 'target',
        type: 'relation',
        markerEnd: MarkerType.ArrowClosed,
        style: {
          stroke: isManyToMany ? '#8b5cf6' : '#64748b',
          strokeWidth: isManyToMany ? 2.2 : 1.8,
        },
        data: {
          edgeId: edge.edge_id,
          cardinality: edge.cardinality,
          relation_label: edge.relation_label || '关联关系',
        },
      } as FlowEdge<RelationEdgeData>
    })
}

watch(
  () => [
    props.objects,
    props.edges,
    props.objectColumns,
    props.datasources,
    datasourceFilter.value,
    highlightOrphans.value,
  ],
  () => syncGraph(),
  { deep: true, immediate: true },
)

function handleNodeDragStop(event: NodeDragEvent): void {
  const node = event.node
  positionCache.set(node.id, { x: node.position.x, y: node.position.y })
}

function handleConnect(connection: Connection): void {
  const source = connection.source
  const target = connection.target
  if (!source || !target) return
  if (source === target) {
    showToast('不支持将数据对象连接到自身', 'error')
    return
  }
  const left = objectMap.value.get(source)
  const right = objectMap.value.get(target)
  if (!left || !right) return
  const leftDs = left.datasource_id || 'ds_default_pg'
  const rightDs = right.datasource_id || 'ds_default_pg'
  if (leftDs !== rightDs) {
    showToast('不支持跨物理数据源建立 JOIN 关系', 'error')
    return
  }
  const duplicated = props.edges.some(
    (edge) =>
      (edge.left_obj_id === source && edge.right_obj_id === target) ||
      (edge.left_obj_id === target && edge.right_obj_id === source),
  )
  if (duplicated) {
    showToast('该对象对已存在关联关系，请直接点击连线进行编辑', 'error')
    return
  }
  emit('create-edge', { left_obj_id: source, right_obj_id: target })
}

function openEdgeById(flowEdgeId: string): void {
  const rawId = String(flowEdgeId || '').replace(/^edge-/, '')
  const edgeId = Number(rawId)
  if (!Number.isFinite(edgeId)) return
  const target = props.edges.find((edge) => edge.edge_id === edgeId)
  if (target) emit('edit-edge', target)
}

function handleEdgeClick(event: EdgeMouseEvent): void {
  if (event.edge?.id) openEdgeById(event.edge.id)
}

function getEdgePath(props: EdgeProps) {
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
  return getEdgePath(props)[0]
}

function edgeLabelStyle(props: EdgeProps): CSSProperties {
  const [, labelX, labelY] = getEdgePath(props)
  return {
    transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)`,
  }
}

function edgeCapsuleClass(props: EdgeProps): string {
  const data = props.data as RelationEdgeData | undefined
  const isManyToMany = data?.cardinality === 'N:M'
  const base =
    'pointer-events-auto inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[11px] font-medium shadow-sm transition hover:shadow'
  if (isManyToMany) {
    return `${base} border-violet-300 bg-violet-50 text-violet-700 hover:bg-violet-100`
  }
  return `${base} border-slate-200 bg-white text-slate-600 hover:border-blue-300 hover:text-blue-700`
}

function edgeStroke(props: EdgeProps): string {
  const data = props.data as RelationEdgeData | undefined
  return data?.cardinality === 'N:M' ? '#8b5cf6' : '#64748b'
}

function edgeStrokeWidth(props: EdgeProps): number {
  const data = props.data as RelationEdgeData | undefined
  return data?.cardinality === 'N:M' ? 2.2 : 1.8
}

function autoLayout(): void {
  const nodes = flowNodes.value
  if (nodes.length === 0) return
  const adjacency = new Map<string, string[]>()
  const indegree = new Map<string, number>()
  for (const node of nodes) {
    adjacency.set(node.id, [])
    indegree.set(node.id, 0)
  }
  for (const edge of flowEdges.value) {
    if (!adjacency.has(edge.source) || !adjacency.has(edge.target)) continue
    adjacency.get(edge.source)!.push(edge.target)
    indegree.set(edge.target, (indegree.get(edge.target) || 0) + 1)
  }
  const levels = new Map<string, number>()
  const queue: string[] = []
  for (const node of nodes) {
    if ((indegree.get(node.id) || 0) === 0) {
      queue.push(node.id)
      levels.set(node.id, 0)
    }
  }
  let cursor = 0
  while (cursor < queue.length) {
    const current = queue[cursor]
    cursor += 1
    const level = levels.get(current) || 0
    for (const next of adjacency.get(current) || []) {
      const candidate = level + 1
      if (!levels.has(next) || candidate > (levels.get(next) || 0)) {
        levels.set(next, candidate)
      }
      const remaining = (indegree.get(next) || 0) - 1
      indegree.set(next, remaining)
      if (remaining === 0) queue.push(next)
    }
  }
  const grouped = new Map<number, string[]>()
  for (const node of nodes) {
    const level = levels.get(node.id) ?? 0
    if (!grouped.has(level)) grouped.set(level, [])
    grouped.get(level)!.push(node.id)
  }
  const orderedLevels = Array.from(grouped.keys()).sort((a, b) => a - b)
  const nextPositions = new Map<string, { x: number; y: number }>()
  let columnIndex = 0
  for (const level of orderedLevels) {
    const ids = grouped.get(level) || []
    ids.forEach((id, rowIndex) => {
      nextPositions.set(id, {
        x: 70 + columnIndex * 330,
        y: 60 + rowIndex * 190,
      })
    })
    columnIndex += 1
  }
  flowNodes.value = nodes.map((node) => {
    const next = nextPositions.get(node.id) || node.position
    positionCache.set(node.id, { ...next })
    return { ...node, position: { ...next } }
  })
  void nextTick(() => {
    void fitView({ padding: 0.18 })
  })
}
</script>

<template>
  <div class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
    <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3">
      <div>
        <div class="text-sm font-semibold text-slate-800">数据对象 JOIN 关系编排画布</div>
        <p class="mt-0.5 text-xs text-slate-500">
          从对象右侧连接桩拖拽到另一对象左侧连接桩即可建立关联关系；跨物理数据源连线会被实时拦截。
        </p>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <select
          v-model="datasourceFilter"
          class="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-700 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
        >
          <option value="">全部数据源</option>
          <option v-for="item in datasourceOptions" :key="item.value" :value="item.value">
            {{ item.label }}
          </option>
        </select>
        <button
          type="button"
          class="rounded-lg border px-2.5 py-1.5 text-xs font-medium transition"
          :class="
            highlightOrphans
              ? 'border-amber-300 bg-amber-50 text-amber-700'
              : 'border-slate-300 bg-white text-slate-600 hover:bg-slate-50'
          "
          @click="highlightOrphans = !highlightOrphans"
        >
          {{ highlightOrphans ? '取消高亮孤立对象' : '高亮孤立未关联对象' }}
        </button>
        <button
          type="button"
          class="rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1.5 text-xs font-medium text-blue-700 transition hover:bg-blue-100"
          @click="autoLayout"
        >
          一键自动布局
        </button>
      </div>
    </div>

    <div class="relative h-[560px] w-full bg-slate-50/70">
      <VueFlow
        :id="FLOW_ID"
        v-model:nodes="flowNodes"
        v-model:edges="flowEdges"
        :min-zoom="0.25"
        :max-zoom="1.8"
        fit-view-on-init
        :default-edge-options="{ type: 'relation', markerEnd: MarkerType.ArrowClosed }"
        :connect-on-click="false"
        @connect="handleConnect"
        @edge-click="handleEdgeClick"
        @node-drag-stop="handleNodeDragStop"
      >
        <Background pattern-color="#cbd5e1" :gap="22" :size="1.2" />
        <Controls position="bottom-left" />
        <MiniMap
          position="bottom-right"
          pannable
          zoomable
          :node-color="
            (node: FlowNode) =>
              (node.data as ObjectNodeData)?.dialectLabel === 'CK'
                ? '#f59e0b'
                : (node.data as ObjectNodeData)?.dialectLabel === 'MySQL'
                  ? '#0ea5e9'
                  : '#06b6d4'
          "
        />

        <template #node-object="nodeProps">
          <div :class="nodeCardClass(nodeProps)">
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
            <div class="flex items-center justify-between gap-2">
              <span
                class="inline-flex rounded border px-1.5 py-0.5 font-mono text-[10px] font-semibold"
                :class="(nodeProps.data as ObjectNodeData).dialectClass"
              >
                {{ (nodeProps.data as ObjectNodeData).dialectLabel }}
              </span>
              <span class="flex items-center gap-1 text-[11px] text-slate-400">
                <span
                  class="h-2 w-2 rounded-full"
                  :class="
                    (nodeProps.data as ObjectNodeData).healthy
                      ? 'bg-emerald-500'
                      : 'bg-rose-500'
                  "
                />
                {{ (nodeProps.data as ObjectNodeData).healthy ? '健康' : '异常' }}
              </span>
            </div>
            <div class="mt-2 text-sm font-semibold text-slate-800">
              {{ (nodeProps.data as ObjectNodeData).obj.obj_name }}
            </div>
            <div class="font-mono text-[11px] text-blue-600">
              {{ (nodeProps.data as ObjectNodeData).obj.obj_id }}
            </div>
            <div class="mt-2 space-y-1 text-[11px] leading-relaxed text-slate-500">
              <div>
                <span class="text-slate-400">粒度 </span>
                <span class="font-medium text-slate-600">
                  {{ (nodeProps.data as ObjectNodeData).grain }}
                </span>
              </div>
              <div>
                <span class="text-slate-400">主键 </span>
                <span class="font-mono text-slate-600">
                  {{ (nodeProps.data as ObjectNodeData).keyColumnsText }}
                </span>
              </div>
              <div>
                <span class="text-slate-400">时间列 </span>
                <span class="font-mono text-slate-600">
                  {{ (nodeProps.data as ObjectNodeData).timeColumnsText }}
                </span>
              </div>
            </div>
          </div>
        </template>

        <template #edge-relation="edgeProps">
          <BaseEdge
            :id="edgeProps.id"
            :path="edgePath(edgeProps)"
            :marker-end="edgeProps.markerEnd"
            :style="{ stroke: edgeStroke(edgeProps), strokeWidth: edgeStrokeWidth(edgeProps) }"
          />
          <EdgeLabelRenderer>
            <button
              type="button"
              :class="edgeCapsuleClass(edgeProps)"
              :style="edgeLabelStyle(edgeProps)"
              class="nodrag nopan absolute"
              @click.stop="openEdgeById(edgeProps.id)"
            >
              <span>{{ (edgeProps.data as RelationEdgeData).cardinality }}</span>
              <span class="text-slate-300">·</span>
              <span>{{ (edgeProps.data as RelationEdgeData).relation_label }}</span>
            </button>
          </EdgeLabelRenderer>
        </template>
      </VueFlow>

      <div
        v-if="objects.length === 0"
        class="pointer-events-none absolute inset-0 flex items-center justify-center text-sm text-slate-400"
      >
        暂无数据对象，请先在“数据对象管理”中创建对象
      </div>
    </div>
  </div>
</template>

<style scoped>
:deep(.vue-flow__edge-path) {
  stroke-linecap: round;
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
</style>
