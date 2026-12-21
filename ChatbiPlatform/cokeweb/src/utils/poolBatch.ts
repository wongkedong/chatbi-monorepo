import type {
  BatchCreatePoolItem,
  FieldPoolOut,
} from '@/api/types'

export interface BatchPoolRow {
  physical_col: string
  data_type: string
  pool_id: string
  pool_name: string
  agg_rule: string
  is_primary: boolean
  is_time_axis: boolean
  selected: boolean
}

export const AGG_RULE_OPTIONS = [
  { value: 'ADDITIVE', label: '完全可加（ADDITIVE）' },
  { value: 'SEMI_ADDITIVE_LAST', label: '时点半可加-取期末（SEMI_ADDITIVE_LAST）' },
  { value: 'SEMI_ADDITIVE_AVG', label: '时点均值（SEMI_ADDITIVE_AVG）' },
  { value: 'NON_ADDITIVE', label: '不可加（NON_ADDITIVE）' },
] as const

const COLUMN_CN_DEFAULTS: Record<string, string> = {
  prod_code: '产品代码',
  prod_name: '产品名称',
  prod_type: '产品类型',
  risk_level: '风险等级',
  manager_id: '基金经理ID',
  manager_name: '基金经理',
  setup_date: '成立日期',
  trade_date: '交易日期',
  holding_share: '持仓份额',
  nav: '单位净值',
  aum: '资产规模',
  return_1m: '近1月收益率',
  return_ytd: '今年以来收益率',
  max_drawdown: '最大回撤',
  flow_id: '流水ID',
  flow_type: '申赎类型',
  amount: '申赎金额',
  limit_id: '限额ID',
  limit_name: '限额名称',
  limit_cap: '限额上限',
  warn_ratio: '预警比例',
  used_exposure: '已用敞口',
  desk_id: '交易台',
  portfolio_id: '组合ID',
  exec_id: '执行ID',
  side: '买卖方向',
  trade_amount: '成交金额',
}

export function inferColumnType(column: string): string {
  const name = String(column || '').toLowerCase()
  if (/(date|time|dt)$/.test(name) || name.includes('date')) return 'DATE'
  if (
    /(amount|share|nav|aum|ratio|rate|price|cap|exposure|balance|qty|count|weight|score|return|drawdown|value)/.test(
      name,
    )
  ) {
    return 'NUMBER'
  }
  if (/^(is_|has_)/.test(name) || name.endsWith('_flag')) return 'BOOLEAN'
  return 'STRING'
}

export function defaultPoolName(column: string): string {
  return COLUMN_CN_DEFAULTS[column] || column
}

export function toPoolId(column: string): string {
  const safe = String(column || '')
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_]+/g, '_')
    .replace(/^_+|_+$/g, '')
  return `pool_${safe || 'field'}`
}

export function defaultAggRule(column: string, dataType: string): string {
  if (dataType === 'DATE' || dataType === 'STRING' || dataType === 'BOOLEAN') {
    return 'ADDITIVE'
  }
  if (/(aum|share|nav|balance|exposure|asset|scale)/i.test(column)) {
    return 'SEMI_ADDITIVE_LAST'
  }
  return 'ADDITIVE'
}

export function buildPoolRows(
  columns: string[],
  existingPools: FieldPoolOut[] = [],
): BatchPoolRow[] {
  const existingPoolIds = new Set(existingPools.map((pool) => pool.pool_id))
  return Array.from(new Set(columns)).map((column) => {
    const dataType = inferColumnType(column)
    const poolId = toPoolId(column)
    const isTimeAxis = /(date|time|dt)$/i.test(column)
    return {
      physical_col: column,
      data_type: dataType,
      pool_id: poolId,
      pool_name: defaultPoolName(column),
      agg_rule: defaultAggRule(column, dataType),
      is_primary: !existingPoolIds.has(poolId),
      is_time_axis: isTimeAxis,
      selected: true,
    }
  })
}

export function rowsToBatchItems(rows: BatchPoolRow[]): BatchCreatePoolItem[] {
  return rows
    .filter((row) => row.selected)
    .map((row) => ({
      physical_col: row.physical_col,
      pool_id: row.pool_id.trim(),
      pool_name: row.pool_name.trim() || row.physical_col,
      pool_desc: '',
      data_type: row.data_type,
      lock_level: 'SOFT',
      synonyms: [],
      agg_rule: row.agg_rule,
      is_primary: row.is_primary,
      is_time_axis: row.is_time_axis,
    }))
}
