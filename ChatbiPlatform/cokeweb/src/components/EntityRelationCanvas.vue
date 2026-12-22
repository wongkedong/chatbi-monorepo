<script setup lang="ts">
import { computed, nextTick, shallowRef, watch } from 'vue'
import type { CSSProperties } from 'vue'
import {
  BaseEdge,
  EdgeLabelRenderer,
  Handle,
  MarkerType,
  Position,
  VueFlow,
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
import type { EntityRecord, EntityRelationRecord } from '@/api/types'
import { showToast } from '@/composables/useToast'

interface EntityNodeData {
  entity: EntityRecord
  bindingCount: number
  datasourceText: string
}

interface RelationEdgeData {
  relationId: string
  relation_label: string
  cardinality: string
  trigger_keywords: string[]
  parallelIndex: number
  parallelCount: number
  physicalOverrideCount: number
}

const props = defineProps<{
  entities: EntityRecord[]
  relations: EntityRelationRecord[]
}>()

const emit = defineEmits<{
  (event: 'create-edge', payload: { source_entity_id: string; target_entity_id: string }): void
  (event: 'edit-relation', relation: EntityRelationRecord): void
}>()

const FLOW_ID = 'entity-relation-canvas'
const { fitView } = useVueFlow(FLOW_ID)

const flowNodes = shallowRef<FlowNode<EntityNodeData>[]>([])
const flowEdges = shallowRef<FlowEdge<RelationEdgeData>[]>([])
const positionCache = new Map<string, { x: number; y: number }>()

const entityMap = computed(() => {
  const map = new Map<string, EntityRecord>()
  for (const entity of props.entities) map.set(entity.entity_id, entity)
  return map
})

function defaultPosition(index: number, total: number): { x: number; y: number } {
  if (total <= 2) return { x: 80 + index * 360, y: 170 }
  if (total <= 4) return { x: 70 + (index % 2) * 380, y: 80 + Math.floor(index / 2) * 230 }
  const columns = 3
  return {
    x: 70 + (index % columns) * 350,
    y: 70 + Math.floor(index / columns) * 210,
  }
}

function pairKey(source: string, target: string): string {
  return [source, target].sort().join('::')
}

function overridePairCount(value?: Record<string, unknown> | null): number {
  if (!value || typeof value !== 'object') return 0
  let total = 0
  for (const raw of Object.values(value)) {
    if (Array.isArray(raw)) total += raw.length
    else if (raw && typeof raw === 'object') {
      const keys = Object.keys(raw as Record<string, unknown>)
      total += keys.some((key) =>
        [
          'source_field',
          'source_col',
          'source_key',
          'target_field',
          'target_col',
          'target_key',
          'left_field',
          'right_field',
        ].includes(key),
      )
        ? 1
        : keys.length
    }
  }
  return total
}

function syncGraph(): void {
  for (const node of flowNodes.value) {
    positionCache.set(node.id, { x: node.position.x, y: node.position.y })
  }
  const activeRelations = props.relations.filter((relation) => relation.is_active !== false)
  const pairCounts = new Map<string, number>()
  const pairSeen = new Map<string, number>()
  for (const relation of activeRelations) {
    const key = pairKey(relation.source_entity_id, relation.target_entity_id)
    pairCounts.set(key, (pairCounts.get(key) || 0) + 1)
  }

  flowNodes.value = props.entities.map((entity, index) => {
    const saved = positionCache.get(entity.entity_id)
    const position = saved || defaultPosition(index, props.entities.length)
    const buckets = entity.datasource_buckets || []
    const datasourceText = buckets.length
      ? buckets
          .map((bucket) => {
            const dialect = String(bucket.dialect || '').toLowerCase()
            if (dialect === 'clickhouse' || dialect === 'ch') return 'CK'
            if (dialect === 'mysql') return 'MySQL'
            return 'PG'
          })
          .join(' / ')
      : '未挂载物理库'
    return {
      id: entity.entity_id,
      type: 'entity',
      position: { ...position },
      data: {
        entity,
        bindingCount: entity.bindings?.length || 0,
        datasourceText,
      },
    }
  })

  flowEdges.value = activeRelations.map((relation) => {
    const key = pairKey(relation.source_entity_id, relation.target_entity_id)
    const index = pairSeen.get(key) || 0
    pairSeen.set(key, index + 1)
    const color =
      relation.cardinality === 'N:M'
        ? '#8b5cf6'
        : relation.cardinality === '1:N' || relation.cardinality === 'N:1'
          ? '#2563eb'
          : '#64748b'
    return {
      id: `relation-${relation.relation_id}`,
      source: relation.source_entity_id,
      target: relation.target_entity_id,
      sourceHandle: 'source',
      targetHandle: 'target',
      type: 'entity-relation',
      markerEnd: MarkerType.ArrowClosed,
      style: { stroke: color, strokeWidth: 2 },
      data: {
        relationId: relation.relation_id,
        relation_label: relation.relation_label || '业务关系',
        cardinality: relation.cardinality || '1:1',
        trigger_keywords: relation.trigger_keywords || [],
        parallelIndex: index,
        parallelCount: pairCounts.get(key) || 1,
        physicalOverrideCount: overridePairCount(relation.physical_override_json),
      },
    } as FlowEdge<RelationEdgeData>
  })
}

watch(
  () => [props.entities, props.relations],
  () => syncGraph(),
  { deep: true, immediate: true },
)

function handleNodeDragStop(event: NodeDragEvent): void {
  positionCache.set(event.node.id, {
    x: event.node.position.x,
    y: event.node.position.y,
  })
}

function handleConnect(connection: Connection): void {
  const source = connection.source
  const target = connection.target
  if (!source || !target) return
  if (source === target) {
    showToast('不支持将业务实体连接到自身', 'error')
    return
  }
  if (!entityMap.value.has(source) || !entityMap.value.has(target)) return
  emit('create-edge', { source_entity_id: source, target_entity_id: target })
}

function openRelationById(relationId: string): void {
  const target = props.relations.find((relation) => relation.relation_id === relationId)
  if (target) emit('edit-relation', target)
}

function handleEdgeClick(event: EdgeMouseEvent): void {
  const data = event.edge?.data as RelationEdgeData | undefined
  if (data?.relationId) openRelationById(data.relationId)
}

interface EdgeGeometry {
  path: string
  labelX: number
  labelY: number
}

function edgeGeometry(edgeProps: EdgeProps): EdgeGeometry {
  const data = edgeProps.data as RelationEdgeData | undefined
  const total = Math.max(1, Number(data?.parallelCount || 1))
  const index = Math.max(0, Number(data?.parallelIndex || 0))
  const sx = edgeProps.sourceX
  const sy = edgeProps.sourceY
  const tx = edgeProps.targetX
  const ty = edgeProps.targetY
  const dx = tx - sx
  const dy = ty - sy
  const length = Math.hypot(dx, dy) || 1
  const normalX = -dy / length
  const normalY = dx / length
  const spread = (index - (total - 1) / 2) * 52
  const controlX = (sx + tx) / 2 + normalX * spread
  const controlY = (sy + ty) / 2 + normalY * spread
  const labelX = 0.25 * sx + 0.5 * controlX + 0.25 * tx
  const labelY = 0.25 * sy + 0.5 * controlY + 0.25 * ty
  return {
    path: `M ${sx},${sy} Q ${controlX},${controlY} ${tx},${ty}`,
    labelX,
    labelY,
  }
}

function edgePath(edgeProps: EdgeProps): string {
  return edgeGeometry(edgeProps).path
}

function edgeLabelStyle(edgeProps: EdgeProps): CSSProperties {
  const geometry = edgeGeometry(edgeProps)
  return {
    transform: `translate(-50%, -50%) translate(${geometry.labelX}px, ${geometry.labelY}px)`,
  }
}

function edgeStroke(edgeProps: EdgeProps): string {
  const data = edgeProps.data as RelationEdgeData | undefined
  if (data?.cardinality === 'N:M') return '#8b5cf6'
  if (data?.cardinality === '1:N' || data?.cardinality === 'N:1') return '#2563eb'
  return '#64748b'
}

function edgeCapsuleClass(edgeProps: EdgeProps): string {
  const data = edgeProps.data as RelationEdgeData | undefined
  const base =
    'pointer-events-auto inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[11px] font-medium shadow-sm transition'
  if (data?.cardinality === 'N:M') {
    return `${base} border-violet-300 bg-violet-50 text-violet-700 hover:bg-violet-100`
  }
  if (data?.cardinality === '1:N' || data?.cardinality === 'N:1') {
    return `${base} border-blue-200 bg-blue-50 text-blue-700 hover:bg-blue-100`
  }
  return `${base} border-slate-200 bg-white text-slate-600 hover:border-blue-300 hover:text-blue-700`
}

function nodeCardClass(nodeProps: NodeProps): string {
  const base =
    'relative min-w-[220px] max-w-[250px] rounded-2xl border bg-white px-4 py-3 shadow-card transition'
  if (nodeProps.selected) return `${base} border-blue-400 ring-2 ring-blue-200`
  return `${base} border-slate-200 hover:border-blue-300`
}

function autoLayout(): void {
  if (props.entities.length === 0) return
  const next = props.entities.map((entity, index) => {
    const position = defaultPosition(index, props.entities.length)
    positionCache.set(entity.entity_id, position)
    return {
      id: entity.entity_id,
      type: 'entity',
      position,
      data: {
        entity,
        bindingCount: entity.bindings?.length || 0,
        datasourceText: (entity.datasource_buckets || [])
          .map((bucket) => {
            const dialect = String(bucket.dialect || '').toLowerCase()
            if (dialect === 'clickhouse' || dialect === 'ch') return 'CK'
            if (dialect === 'mysql') return 'MySQL'
            return 'PG'
          })
          .join(' / '),
      },
    }
  })
  flowNodes.value = next
  void nextTick(() => {
    void fitView({ padding: 0.2 })
  })
}
</script>

<template>
  <div class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
    <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3">
      <div>
        <div class="text-sm font-semibold text-slate-800">实体关系网图画布</div>
        <p class="mt-0.5 text-xs text-slate-500">
          从实体右侧连接桩拖拽到另一实体左侧连接桩即可创建关系；同一对实体间可并存多条不同业务角色的平行连线。
        </p>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <span class="rounded-full border border-slate-200 bg-slate-50 px-2.5 py-1 text-[11px] text-slate-500">
          实体 {{ entities.length }} · 关系 {{ relations.filter((item) => item.is_active !== false).length }}
        </span>
        <button
          type="button"
          class="rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1.5 text-xs font-medium text-blue-700 transition hover:bg-blue-100"
          @click="autoLayout"
        >
          一键自动布局
        </button>
      </div>
    </div>

    <div class="relative h-[540px] w-full bg-slate-50/70">
      <VueFlow
        :id="FLOW_ID"
        v-model:nodes="flowNodes"
        v-model:edges="flowEdges"
        :min-zoom="0.3"
        :max-zoom="1.8"
        fit-view-on-init
        :default-edge-options="{ type: 'entity-relation', markerEnd: MarkerType.ArrowClosed }"
        :connect-on-click="false"
        @connect="handleConnect"
        @edge-click="handleEdgeClick"
        @node-drag-stop="handleNodeDragStop"
      >
        <Background pattern-color="#cbd5e1" :gap="22" :size="1.2" />
        <Controls position="bottom-left" />
        <MiniMap position="bottom-right" pannable zoomable :node-color="() => '#2563eb'" />

        <template #node-entity="nodeProps">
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
                class="inline-flex rounded-full border px-1.5 py-0.5 text-[10px] font-semibold"
                :class="
                  (nodeProps.data as EntityNodeData).entity.entity_type === 'EVENT'
                    ? 'border-violet-200 bg-violet-50 text-violet-700'
                    : 'border-blue-200 bg-blue-50 text-blue-700'
                "
              >
                {{ (nodeProps.data as EntityNodeData).entity.entity_type === 'EVENT' ? '事件' : '主数据' }}
              </span>
              <span class="text-[10px] text-slate-400">
                {{ (nodeProps.data as EntityNodeData).bindingCount }} 挂载
              </span>
            </div>
            <div class="mt-2 text-sm font-semibold text-slate-800">
              {{ (nodeProps.data as EntityNodeData).entity.entity_name }}
            </div>
            <div class="font-mono text-[11px] text-blue-600">
              {{ (nodeProps.data as EntityNodeData).entity.entity_id }}
            </div>
            <div class="mt-2 space-y-1 text-[11px] text-slate-500">
              <div>
                <span class="text-slate-400">业务键 </span>
                <span class="font-medium text-slate-700">
                  {{ (nodeProps.data as EntityNodeData).entity.business_key_name }}
                </span>
              </div>
              <div>
                <span class="text-slate-400">物理库 </span>
                <span class="font-mono text-[10px] text-slate-600">
                  {{ (nodeProps.data as EntityNodeData).datasourceText }}
                </span>
              </div>
            </div>
          </div>
        </template>

        <template #edge-entity-relation="edgeProps">
          <BaseEdge
            :id="edgeProps.id"
            :path="edgePath(edgeProps)"
            :marker-end="edgeProps.markerEnd"
            :style="{ stroke: edgeStroke(edgeProps), strokeWidth: 2 }"
          />
          <EdgeLabelRenderer>
            <button
              type="button"
              :class="edgeCapsuleClass(edgeProps)"
              :style="edgeLabelStyle(edgeProps)"
              class="nodrag nopan absolute"
              :title="
                (edgeProps.data as RelationEdgeData).trigger_keywords.length ||
                (edgeProps.data as RelationEdgeData).physicalOverrideCount
                  ? [
                      (edgeProps.data as RelationEdgeData).trigger_keywords.length
                        ? `触发词：${(edgeProps.data as RelationEdgeData).trigger_keywords.join('、')}`
                        : '',
                      (edgeProps.data as RelationEdgeData).physicalOverrideCount
                        ? `已启用高级物理列覆盖 ${(edgeProps.data as RelationEdgeData).physicalOverrideCount} 组`
                        : '',
                    ]
                      .filter(Boolean)
                      .join(' · ')
                  : '点击编辑关系'
              "
              @click.stop="openRelationById((edgeProps.data as RelationEdgeData).relationId)"
            >
              <span class="font-mono text-[10px]">{{ (edgeProps.data as RelationEdgeData).cardinality }}</span>
              <span class="opacity-40">·</span>
              <span>{{ (edgeProps.data as RelationEdgeData).relation_label }}</span>
              <span
                v-if="(edgeProps.data as RelationEdgeData).physicalOverrideCount"
                class="rounded-full border border-amber-200 bg-amber-50 px-1 text-[9px] font-semibold text-amber-700"
              >
                覆盖{{ (edgeProps.data as RelationEdgeData).physicalOverrideCount }}
              </span>
            </button>
          </EdgeLabelRenderer>
        </template>
      </VueFlow>

      <div
        v-if="entities.length === 0"
        class="pointer-events-none absolute inset-0 flex items-center justify-center text-sm text-slate-400"
      >
        暂无可连线的业务实体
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
