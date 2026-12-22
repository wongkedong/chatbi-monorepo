<script setup lang="ts">
import { computed } from 'vue'
import { ArrowRight, BookOpen, CheckCircle2, Compass, X } from 'lucide-vue-next'

const props = defineProps<{
  open: boolean
}>()

const emit = defineEmits<{
  (event: 'close'): void
}>()

interface GuideStep {
  index: number
  title: string
  menu: string
  action: string
  principle: string
  links: Array<{ label: string; href: string }>
}

interface DecisionRow {
  question: string
  answer: string
}

const GUIDE_STEPS: GuideStep[] = [
  {
    index: 1,
    title: '接入物理数据源',
    menu: '数据映射管理 · 数据源管理',
    action: '录入 PostgreSQL / MySQL / ClickHouse 连接信息，点击「测试连接」确认只读探针通过。',
    principle: '只负责连接是否可用，不涉及任何业务口径。',
    links: [{ label: '数据源管理', href: '#/mapping/datasources' }],
  },
  {
    index: 2,
    title: '创建数据对象并提取物理列',
    menu: '数据映射管理 · 数据对象管理',
    action: '选择数据源，浏览物理表或编写规范只读逻辑 SQL，点击「提取物理列」并预览数据。',
    principle: '只把物理表变成干净的逻辑 SQL 对象，不在此处纠结局口径。',
    links: [{ label: '数据对象管理', href: '#/mapping/objects' }],
  },
  {
    index: 3,
    title: '划分业务域',
    menu: '数据资产管理 · 业务域管理',
    action: '按业务条线新建或复用主题域，如资管产品域、交易执行域、合规风控域。',
    principle: '业务域是顶层目录，隔离不同条线的同名指标。',
    links: [{ label: '业务域管理', href: '#/assets/domains' }],
  },
  {
    index: 4,
    title: '定义业务实体、字段分组并 1:N 挂载物理对象',
    menu: '数据资产管理 · 业务实体管理',
    action: '新建实体与唯一业务主键，划分 2～5 个字段分组并配置触发词，同源 1:N 挂载多张表并明确 ANCHOR 主表。',
    principle: '同实体用字段分组与 1:N 挂载，不在关系网图重复画线。',
    links: [{ label: '业务实体管理', href: '#/assets/entities' }],
  },
  {
    index: 5,
    title: '在实体关系网图配置跨实体关联',
    menu: '数据资产管理 · 实体关系网图',
    action: '拖拽连接两个不同业务实体，配置基数（1:1 / 1:N / N:M）、角色触发词与逻辑关联键。',
    principle: '全站唯一关系画布；仅物理列名不规范时才指定物理列覆盖。',
    links: [{ label: '实体关系网图', href: '#/assets/entity-relations' }],
  },
  {
    index: 6,
    title: '配置语义字段与衍生公式',
    menu: '数据映射管理 · 数据对象管理 + 数据资产管理 · 语义字段与公式',
    action: '通过防重名智能同步处理重复列，再到语义字段与公式核对归属分组、字段角色与可加性。',
    principle: '同实体共享业务键绑副映射，跨实体外键与技术列标 JOIN_ONLY 对 AI 隐身。',
    links: [
      { label: '语义字段与公式', href: '#/assets/semantic-fields' },
      { label: '数据对象管理', href: '#/mapping/objects' },
    ],
  },
  {
    index: 7,
    title: '配置标准字典与主数据值索引',
    menu: '数据资产管理 · 标准字典管理 & 主数据值索引',
    action: '低基数枚举维护标准项、业务同义词与分数据源物理码；高基数实体名维护 ES 同步源与企业简称别名。',
    principle: '枚举值不确定或底层存物理码必须绑字典；高基数名称走主数据值索引。',
    links: [
      { label: '标准字典管理', href: '#/assets/dictionaries' },
      { label: '主数据值索引', href: '#/assets/master-values' },
    ],
  },
  {
    index: 8,
    title: '配置业务口径与规则',
    menu: '数据资产管理 · 业务口径与规则',
    action: '沉淀命名筛选（存续产品）、实体默认口径（默认最新交易日）与业务术语时间约定（YTD）。',
    principle: '把不在单一列里的隐含前提沉淀为可复用业务规则。',
    links: [{ label: '业务口径与规则', href: '#/assets/business-rules' }],
  },
]

const DECISION_ROWS: DecisionRow[] = [
  {
    question: '拆成 2 个实体 vs 放进同实体的 2 个字段分组？',
    answer: '看主键与业务粒度：主键相同、描述同一主体 → 1 个实体 + 多个字段分组；主键不同、是另一类独立主体或明细流水 → 拆成 2 个实体。',
  },
  {
    question: '同实体 1:N 挂载 vs 实体关系网图连线？',
    answer: '同一实体下多张表（主表 + 快照表）在业务实体管理做 1:N 挂载，不画线；不同实体之间在实体关系网图画连线。',
  },
  {
    question: '标准字典 vs 主数据值索引？',
    answer: '看值数量与变化频率：几十个以内、相对固定的状态/类型/方向 → 标准字典；成百上千、持续新增的实体名称 → 主数据值索引。',
  },
  {
    question: '衍生公式 vs 业务口径与规则？',
    answer: '产出是一个新数值列（净流入、限额使用率）→ 语义字段与公式做衍生公式；产出是筛选前提或时间约束（存续产品、最新交易日）→ 业务口径与规则。',
  },
  {
    question: '主映射 / 副映射 vs JOIN_ONLY？',
    answer: '同一实体多张表共享的业务键绑为副映射（支撑智能 0-JOIN）；跨实体从表引用外键或技术列标 JOIN_ONLY，对 AI 隐身。',
  },
]

const CHECKLIST = [
  {
    title: '物理侧体检（1 分钟）',
    detail: '打开物理映射总览，确认目标物理表均已挂载到正确实体、无孤立数据对象，核心业务列均已绑定语义字段。',
    href: '#/mapping/overview',
    linkLabel: '物理映射总览',
  },
  {
    title: '召回侧体检（1 分钟）',
    detail: '在 RAG 索引版本中心触发增量同步，并到召回调试沙箱测泛化主题词、业务黑话规则与噪声过滤计数。',
    href: '#/ai/rag-indexes',
    linkLabel: 'RAG 索引版本中心',
  },
  {
    title: '问数侧体检（1 分钟）',
    detail: '在智能问数实测单表 0-JOIN 与跨实体问题，展开执行轨迹确认召回理由、智能 0-JOIN 与关联数据正确。',
    href: '#/chat',
    linkLabel: '智能问数',
  },
]

const visible = computed(() => props.open)

function close(): void {
  emit('close')
}
</script>

<template>
  <Teleport to="body">
    <Transition name="guide-drawer-fade">
      <div v-if="visible" class="fixed inset-0 z-50 flex justify-end">
        <div class="absolute inset-0 bg-slate-900/30 backdrop-blur-[1px]" @click="close" />
        <aside class="relative flex h-full w-full max-w-2xl flex-col border-l border-slate-200 bg-white shadow-2xl">
          <header class="flex items-start justify-between gap-3 border-b border-slate-200 px-5 py-4">
            <div>
              <div class="flex items-center gap-2 text-base font-semibold text-slate-900">
                <BookOpen class="h-4 w-4 text-blue-600" />
                建模指南
              </div>
              <p class="mt-1 text-xs leading-relaxed text-slate-500">
                数据资产与实体配置精华版：物理归物理、业务归业务、AI 只看业务；标准 8 步 SOP + 高频决策速查 + 3 分钟验收自检。
              </p>
            </div>
            <button
              type="button"
              class="rounded-lg border border-slate-200 bg-white p-1.5 text-slate-400 transition hover:text-slate-700"
              aria-label="关闭建模指南"
              @click="close"
            >
              <X class="h-4 w-4" />
            </button>
          </header>

          <div class="custom-scrollbar flex-1 overflow-y-auto px-5 py-4">
            <section>
              <div class="flex items-center gap-1.5 text-sm font-semibold text-slate-800">
                <Compass class="h-4 w-4 text-blue-600" />
                标准 8 步配置 SOP
                <span class="text-[11px] font-normal text-slate-400">严格按先后顺序，照做不返工</span>
              </div>
              <div class="mt-3 space-y-2">
                <div
                  v-for="step in GUIDE_STEPS"
                  :key="step.index"
                  class="rounded-xl border border-slate-200 bg-slate-50/60 p-3"
                >
                  <div class="flex flex-wrap items-center gap-2">
                    <span class="flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-blue-600 text-[11px] font-semibold text-white">
                      {{ step.index }}
                    </span>
                    <span class="text-xs font-semibold text-slate-800">{{ step.title }}</span>
                    <span class="rounded-full border border-slate-200 bg-white px-2 py-0.5 text-[10px] text-slate-500">
                      {{ step.menu }}
                    </span>
                  </div>
                  <p class="mt-1.5 text-[11px] leading-relaxed text-slate-600">{{ step.action }}</p>
                  <p class="mt-1 text-[11px] leading-relaxed text-slate-500">原则：{{ step.principle }}</p>
                  <div class="mt-2 flex flex-wrap gap-1.5">
                    <a
                      v-for="link in step.links"
                      :key="link.href"
                      :href="link.href"
                      class="inline-flex items-center gap-1 rounded-lg border border-blue-200 bg-blue-50 px-2 py-1 text-[11px] font-medium text-blue-700 transition hover:bg-blue-100"
                      @click="close"
                    >
                      {{ link.label }}
                      <ArrowRight class="h-3 w-3" />
                    </a>
                  </div>
                </div>
              </div>
            </section>

            <section class="mt-5">
              <div class="text-sm font-semibold text-slate-800">“我该放哪儿？”高频决策速查表</div>
              <div class="mt-2 overflow-hidden rounded-xl border border-slate-200">
                <table class="w-full border-collapse text-left text-[11px]">
                  <thead class="bg-slate-50 text-slate-500">
                    <tr>
                      <th class="w-[38%] border-b border-slate-200 px-3 py-2 font-medium">你在纠结什么？</th>
                      <th class="border-b border-slate-200 px-3 py-2 font-medium">判断标准（一句话拍板）</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="(row, idx) in DECISION_ROWS" :key="idx" class="align-top">
                      <td class="border-b border-slate-100 px-3 py-2 font-medium text-slate-700">
                        {{ row.question }}
                      </td>
                      <td class="border-b border-slate-100 px-3 py-2 leading-relaxed text-slate-600">
                        {{ row.answer }}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </section>

            <section class="mt-5">
              <div class="flex items-center gap-1.5 text-sm font-semibold text-slate-800">
                <CheckCircle2 class="h-4 w-4 text-emerald-600" />
                配置完成后的 3 分钟验收自检清单
              </div>
              <div class="mt-2 space-y-2">
                <div
                  v-for="(item, idx) in CHECKLIST"
                  :key="idx"
                  class="rounded-xl border border-emerald-100 bg-emerald-50/40 p-3"
                >
                  <div class="flex flex-wrap items-center justify-between gap-2">
                    <span class="text-xs font-semibold text-emerald-900">{{ item.title }}</span>
                    <a
                      :href="item.href"
                      class="inline-flex items-center gap-1 rounded-lg border border-emerald-200 bg-white px-2 py-1 text-[11px] font-medium text-emerald-700 transition hover:bg-emerald-50"
                      @click="close"
                    >
                      {{ item.linkLabel }}
                      <ArrowRight class="h-3 w-3" />
                    </a>
                  </div>
                  <p class="mt-1 text-[11px] leading-relaxed text-emerald-800/80">{{ item.detail }}</p>
                </div>
              </div>
            </section>
          </div>
        </aside>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.guide-drawer-fade-enter-active,
.guide-drawer-fade-leave-active {
  transition: opacity 0.18s ease;
}
.guide-drawer-fade-enter-from,
.guide-drawer-fade-leave-to {
  opacity: 0;
}
</style>
