/**
 * Phase 10A 前端导航与 Hash 路由注册表（5 大一级分组 × 独立权责子菜单）
 *
 * 说明：当前工程采用轻量 Hash 路由（无 vue-router 依赖），本模块作为唯一路由事实来源：
 * - 定义 5 大一级分组与 18 个权责单一功能入口（RBAC 隔离由 adminOnly 驱动）；
 * - 提供旧路由（如 #/meta、#/meta/objects、#/meta/few-shots）到新规范路由的自动重定向；
 * - 供 App.vue、AppShell.vue 与 CommandPalette.vue 统一消费。
 */

export type RouteKey =
  | 'chat'
  | 'subscriptions'
  | 'mapping-datasources'
  | 'mapping-objects'
  | 'mapping-overview'
  | 'assets-domains'
  | 'assets-entities'
  | 'assets-entity-relations'
  | 'assets-semantic-fields'
  | 'assets-dictionaries'
  | 'assets-master-values'
  | 'assets-business-rules'
  | 'governance-security-policy'
  | 'governance-lineage'
  | 'governance-audit'
  | 'ai-few-shot-memory'
  | 'ai-model-routes'
  | 'ai-rag-indexes'

export interface RouteItem {
  key: RouteKey
  label: string
  path: string
  description: string
  keywords: string[]
  adminOnly: boolean
}

export interface NavGroup {
  id: string
  label: string
  icon: string
  description: string
  adminOnly: boolean
  items: RouteItem[]
}

export const NAV_GROUPS: NavGroup[] = [
  {
    id: 'analytics',
    label: '问数分析',
    icon: 'MessageSquare',
    description: '自然语言智能问数、结果收藏与定时订阅',
    adminOnly: false,
    items: [
      {
        key: 'chat',
        label: '智能问数',
        path: '/chat',
        description: '对话式问数、归因分析与口径解释',
        keywords: ['chat', 'ask', '问答', '智能问数', '分析'],
        adminOnly: false,
      },
      {
        key: 'subscriptions',
        label: '订阅与收藏',
        path: '/subscriptions',
        description: '管理我的收藏问法与定时订阅推送',
        keywords: ['subscription', 'favorite', '订阅', '收藏'],
        adminOnly: false,
      },
    ],
  },
  {
    id: 'mapping',
    label: '数据映射管理',
    icon: 'Database',
    description: '纯物理库表层：数据源、数据对象与物理映射反查总览',
    adminOnly: true,
    items: [
      {
        key: 'mapping-datasources',
        label: '数据源管理',
        path: '/mapping/datasources',
        description: 'PostgreSQL / MySQL / ClickHouse 数据源连接与只读探针',
        keywords: ['datasource', '数据源', '连接', 'mysql', 'clickhouse'],
        adminOnly: true,
      },
      {
        key: 'mapping-objects',
        label: '数据对象管理',
        path: '/mapping/objects',
        description: '物理表浏览、逻辑 SQL 编辑、物理列提取与数据预览',
        keywords: ['object', '对象', '表', 'sql', '物理列', '预览'],
        adminOnly: true,
      },
      {
        key: 'mapping-overview',
        label: '物理映射总览',
        path: '/mapping/overview',
        description: '按库/表反查实体挂载、语义字段覆盖、字典与孤立表预警',
        keywords: ['overview', '映射', '总览', '反查', '孤立表', 'orphan'],
        adminOnly: true,
      },
    ],
  },
  {
    id: 'assets',
    label: '数据资产管理',
    icon: 'Boxes',
    description: '纯业务语义层：业务域、业务实体、关系网图、语义字段、字典、主数据与业务规则',
    adminOnly: true,
    items: [
      {
        key: 'assets-domains',
        label: '业务域管理',
        path: '/assets/domains',
        description: '业务域定义、提示词提示与专题配置入口',
        keywords: ['domain', '业务域', '域', '专题', 'prompt'],
        adminOnly: true,
      },
      {
        key: 'assets-entities',
        label: '业务实体管理',
        path: '/assets/entities',
        description: '业务实体本体、字段分组与按数据源分桶的物理对象挂载',
        keywords: ['entity', '实体', '本体', '字段分组', 'ANCHOR'],
        adminOnly: true,
      },
      {
        key: 'assets-entity-relations',
        label: '实体关系网图',
        path: '/assets/entity-relations',
        description: '全站唯一关系配置入口：实体关系白名单、角色触发词与单轨派生同步',
        keywords: ['relation', '关系', '网图', '触发词', 'join', '派生'],
        adminOnly: true,
      },
      {
        key: 'assets-semantic-fields',
        label: '语义字段与公式',
        path: '/assets/semantic-fields',
        description: '语义字段、同义词、主/副映射、衍生公式与标准字典绑定',
        keywords: ['pool', 'semantic', '字段', '公式', '口径'],
        adminOnly: true,
      },
      {
        key: 'assets-dictionaries',
        label: '标准字典管理',
        path: '/assets/dictionaries',
        description: '逻辑码、业务同义词与分数据源物理值覆盖矩阵',
        keywords: ['dictionary', '字典', '枚举', '翻译', '同义词'],
        adminOnly: true,
      },
      {
        key: 'assets-master-values',
        label: '主数据值索引',
        path: '/assets/master-values',
        description: 'ES 同步源、角色语义字段绑定与企业简称别名库',
        keywords: ['master', 'alias', '主数据', '别名', 'ES'],
        adminOnly: true,
      },
      {
        key: 'assets-business-rules',
        label: '业务口径与规则',
        path: '/assets/business-rules',
        description: '命名筛选、实体默认防坑条件与业务术语时间口径',
        keywords: ['rule', 'business', '业务口径', '规则', '命名筛选', 'YTD'],
        adminOnly: true,
      },
    ],
  },
  {
    id: 'governance',
    label: '治理与安全中心',
    icon: 'ShieldCheck',
    description: 'RLS 行级权限、敏感列脱敏策略、血缘巡检与审计标注',
    adminOnly: true,
    items: [
      {
        key: 'governance-security-policy',
        label: '安全与权限策略',
        path: '/governance/security-policy',
        description: 'RLS 行级权限规则与敏感列脱敏前置策略统一归口',
        keywords: ['rls', 'masking', '脱敏', '安全', '权限', '策略'],
        adminOnly: true,
      },
      {
        key: 'governance-lineage',
        label: '血缘与自动巡检',
        path: '/governance/lineage',
        description: '五级全链路血缘图谱与三方言健康巡检',
        keywords: ['lineage', 'inspection', '血缘', '巡检', '治理'],
        adminOnly: true,
      },
      {
        key: 'governance-audit',
        label: '审计与在线标注',
        path: '/governance/audit',
        description: '问数审计日志、答案标注与纠错沉淀',
        keywords: ['audit', '审计', '标注', '日志'],
        adminOnly: true,
      },
    ],
  },
  {
    id: 'ai',
    label: 'AI 与召回中心',
    icon: 'Sparkles',
    description: '问答样例与记忆库、模型路由评测与 RAG 向量索引版本治理',
    adminOnly: true,
    items: [
      {
        key: 'ai-few-shot-memory',
        label: '问答样例与记忆库',
        path: '/ai/few-shot-memory',
        description: '精选 Few-Shot 样例与自动回流待审记忆审核转正',
        keywords: ['few-shot', 'memory', '样例', '记忆', 'PENDING', '审核'],
        adminOnly: true,
      },
      {
        key: 'ai-model-routes',
        label: '模型路由与评测',
        path: '/ai/model-routes',
        description: '多模型路由、Prompt 模式与黄金集离线评测',
        keywords: ['model', 'eval', '模型', '评测', '路由', '标注'],
        adminOnly: true,
      },
      {
        key: 'ai-rag-indexes',
        label: 'RAG 索引版本中心',
        path: '/ai/rag-indexes',
        description: '向量索引版本构建、激活切换与召回离线评测',
        keywords: ['rag', 'index', '索引', '召回', '向量'],
        adminOnly: true,
      },
    ],
  },
]

export const ALL_ROUTES: RouteItem[] = NAV_GROUPS.flatMap((group) => group.items)

export const ROUTE_BY_KEY: Record<RouteKey, RouteItem> = ALL_ROUTES.reduce(
  (acc, item) => {
    acc[item.key] = item
    return acc
  },
  {} as Record<RouteKey, RouteItem>,
)

export const ROUTE_BY_PATH: Record<string, RouteItem> = ALL_ROUTES.reduce(
  (acc, item) => {
    acc[item.path] = item
    return acc
  },
  {} as Record<string, RouteItem>,
)

export const GROUP_BY_ROUTE_KEY: Record<RouteKey, NavGroup> = ALL_ROUTES.reduce(
  (acc, item) => {
    const group = NAV_GROUPS.find((candidate) => candidate.items.some((child) => child.key === item.key))
    if (group) acc[item.key] = group
    return acc
  },
  {} as Record<RouteKey, NavGroup>,
)

/** 旧版 Hash 路由到 Phase 10A 规范路由的自动重定向表 */
export const LEGACY_REDIRECTS: Record<string, string> = {
  '/': '/chat',
  '/meta': '/mapping/objects',
  '/meta/': '/mapping/objects',
  '/meta/pools': '/assets/semantic-fields',
  '/meta/semantic': '/assets/semantic-fields',
  '/meta/objects': '/mapping/objects',
  '/meta/datasources': '/mapping/datasources',
  '/meta/topology': '/assets/entity-relations',
  '/meta/entities': '/assets/entities',
  '/meta/domains': '/assets/domains',
  '/meta/few-shots': '/ai/few-shot-memory',
  '/meta/few_shots': '/ai/few-shot-memory',
  '/meta/business-rules': '/assets/business-rules',
  '/meta/rls': '/governance/security-policy',
  '/meta/masking': '/governance/security-policy',
  '/meta/security': '/governance/security-policy',
  '/meta/audit': '/governance/audit',
  '/meta/modelops': '/ai/model-routes',
  '/meta/ragops': '/ai/rag-indexes',
  '/rls': '/governance/security-policy',
  '/security-policy': '/governance/security-policy',
  '/mapping': '/mapping/overview',
  '/overview': '/mapping/overview',
  '/audit': '/governance/audit',
  '/governance': '/governance/lineage',
  '/lineage': '/governance/lineage',
  '/modelops': '/ai/model-routes',
  '/ragops': '/ai/rag-indexes',
  '/subscription': '/subscriptions',
  '/favorites': '/subscriptions',
  '/entities': '/assets/entities',
  '/entity-relations': '/assets/entity-relations',
  '/relations': '/assets/entity-relations',
  '/semantic-fields': '/assets/semantic-fields',
  '/dictionaries': '/assets/dictionaries',
  '/master-values': '/assets/master-values',
  '/domains': '/assets/domains',
  '/business-rules': '/assets/business-rules',
  '/datasources': '/mapping/datasources',
  '/objects': '/mapping/objects',
  '/few-shots': '/ai/few-shot-memory',
  '/few_shots': '/ai/few-shot-memory',
  '/memories': '/ai/few-shot-memory',
  '/ai/memories': '/ai/few-shot-memory',
  '/ai/few-shots': '/ai/few-shot-memory',
}

export interface ResolvedRoute {
  key: RouteKey
  canonicalPath: string
  snapshotId: string | null
  redirectedFrom: string | null
}

function normalizePath(raw: string): string {
  let path = String(raw || '').trim()
  if (path.startsWith('#!')) path = path.slice(2)
  else if (path.startsWith('#')) path = path.slice(1)
  const queryIndex = path.indexOf('?')
  if (queryIndex >= 0) path = path.slice(0, queryIndex)
  const hashIndex = path.indexOf('#')
  if (hashIndex >= 0) path = path.slice(0, hashIndex)
  if (!path) path = '/chat'
  if (!path.startsWith('/')) path = `/${path}`
  if (path.length > 1 && path.endsWith('/')) path = path.slice(0, -1)
  return path
}

function parseSnapshotFromPath(path: string): string | null {
  const match = path.match(/^\/snapshots\/([^/?]+)/)
  return match ? decodeURIComponent(match[1]) : null
}

export function resolveHashRoute(hash: string): ResolvedRoute {
  const rawPath = normalizePath(hash)
  const snapshotId = parseSnapshotFromPath(rawPath)
  if (snapshotId) {
    return {
      key: 'chat',
      canonicalPath: `/snapshots/${encodeURIComponent(snapshotId)}`,
      snapshotId,
      redirectedFrom: null,
    }
  }
  if (ROUTE_BY_PATH[rawPath]) {
    return {
      key: ROUTE_BY_PATH[rawPath].key,
      canonicalPath: ROUTE_BY_PATH[rawPath].path,
      snapshotId: null,
      redirectedFrom: null,
    }
  }
  const redirectedPath = LEGACY_REDIRECTS[rawPath]
  if (redirectedPath && ROUTE_BY_PATH[redirectedPath]) {
    return {
      key: ROUTE_BY_PATH[redirectedPath].key,
      canonicalPath: ROUTE_BY_PATH[redirectedPath].path,
      snapshotId: null,
      redirectedFrom: rawPath,
    }
  }
  return {
    key: 'chat',
    canonicalPath: '/chat',
    snapshotId: null,
    redirectedFrom: rawPath === '/chat' ? null : rawPath,
  }
}

export function pathForRoute(key: RouteKey): string {
  return ROUTE_BY_KEY[key]?.path || '/chat'
}

export function isAdminRoute(key: RouteKey): boolean {
  return Boolean(ROUTE_BY_KEY[key]?.adminOnly)
}

export function routeLabel(key: RouteKey): string {
  return ROUTE_BY_KEY[key]?.label || ''
}

export function visibleNavGroups(isAdmin: boolean): NavGroup[] {
  if (isAdmin) return NAV_GROUPS
  return NAV_GROUPS.filter((group) => !group.adminOnly)
    .map((group) => ({
      ...group,
      items: group.items.filter((item) => !item.adminOnly),
    }))
    .filter((group) => group.items.length > 0)
}

export function allVisibleRoutes(isAdmin: boolean): RouteItem[] {
  return visibleNavGroups(isAdmin).flatMap((group) => group.items)
}
