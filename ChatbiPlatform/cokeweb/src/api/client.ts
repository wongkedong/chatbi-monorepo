import type {
  AlertChannelCreate,
  AlertChannelOut,
  AlertChannelTestResponse,
  AlertChannelUpdate,
  AbMetricsResponse,
  AnnotateAuditRequest,
  AnnotateAuditResponse,
  AskRequest,
  AskResponse,
  AuditLogItem,
  AuthUser,
  BatchCreatePoolsRequest,
  BatchCreatePoolsResponse,
  BusinessRuleCreate,
  BusinessRuleRecord,
  BusinessRuleUpdate,
  DataObjectCreate,
  DataObjectOut,
  DataObjectUpdate,
  DatasourceCreate,
  DatasourceOut,
  DatasourceTestResponse,
  DatasourceUpdate,
  DeleteResponse,
  DomainCreate,
  DomainOut,
  DomainUpdate,
  DslDryRunResponse,
  DryRunResponse,
  EdgeCreate,
  EdgeOut,
  EdgeUpdate,
  EntityConfigCreate,
  EntityConfigOut,
  EntityConfigUpdate,
  EvalRunDetailOut,
  EvalRunListResponse,
  EvalRunRequest,
  FeedbackRequest,
  FeedbackResponse,
  FavoriteCreatePayload,
  FavoriteRecord,
  FewShotCreate,
  FewShotOut,
  FewShotUpdate,
  FieldPoolCreate,
  FieldPoolOut,
  FieldPoolUpdate,
  InspectAndExpandSqlRequest,
  InspectAndExpandSqlResponse,
  GoldenCaseCreate,
  GoldenCaseOut,
  GoldenCaseUpdate,
  ImpactAssessmentRequest,
  ImpactAssessmentResponse,
  InspectionRunListResponse,
  InspectionRunOut,
  InspectionRunRequest,
  InspectionSummaryResponse,
  LineageGraphResponse,
  LineageRebuildResponse,
  MappingCreate,
  MappingOut,
  ModelRouteCreate,
  ModelRouteOut,
  ModelRouteUpdate,
  RlsRuleCreate,
  RlsRuleOut,
  RlsRuleUpdate,
  RagDebugRecallRequest,
  RagDebugRecallResponse,
  RagEvalRunDetailOut,
  RagEvalRunListResponse,
  RagEvalRunRequest,
  RagTripletExportParams,
  RagVersionBuildRequest,
  RagVersionOut,
  SemanticFieldImportActionItem,
  SemanticFieldImportPreviewResponse,
  SemanticFieldImportResponse,
  EntityCreatePayload,
  EntityUpdatePayload,
  EntityRecord,
  EntityBindingCreatePayload,
  EntityBindingUpdatePayload,
  EntityBindingView,
  FieldGroupCreate,
  FieldGroupRecord,
  FieldGroupUpdate,
  EntityRelationCreatePayload,
  EntityRelationUpdatePayload,
  EntityRelationRecord,
  DictionaryRecord,
  DictionaryItemRecord,
  DictPhysicalOverrideRecord,
  DictionaryTranslationPreviewRecord,
  DictionaryPreviewPayload,
  MasterValueSourceRecord,
  MasterAliasRecord,
  MasterAliasPayload,
  MasterAliasBatchPayload,
  MasterValueSyncResult,
  MappingOverviewRecord,
  MappingOverviewQuery,
  MemoryCandidate,
  MemoryReviewResponse,
  SessionBatchRequestPayload,
  SessionBatchResponse,
  SessionListParams,
  SessionRecord,
  SessionTurn,
  SessionUpdatePayload,
  SnapshotRecord,
  SubscriptionCreatePayload,
  SubscriptionLogRecord,
  SubscriptionRecord,
  SubscriptionRunResult,
  SubscriptionUpdatePayload,
  SuggestTermsResponse,
  SyncAIResponse,
  TokenResponse,
  UserInfo,
} from './types'

export const ACCESS_TOKEN_KEY = 'chatbi:access-token'
export const USER_PROFILE_KEY = 'chatbi:user-profile'

export function getStoredToken(): string | null {
  try {
    return window.localStorage.getItem(ACCESS_TOKEN_KEY)
  } catch {
    return null
  }
}

export function setStoredToken(token: string): void {
  try {
    window.localStorage.setItem(ACCESS_TOKEN_KEY, token)
  } catch {
    // localStorage 不可用时忽略
  }
}

export function getStoredUser(): AuthUser | null {
  try {
    const raw = window.localStorage.getItem(USER_PROFILE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as AuthUser
    if (!parsed || typeof parsed !== 'object' || !parsed.user_id) return null
    return parsed
  } catch {
    return null
  }
}

export function setStoredUser(user: AuthUser): void {
  try {
    window.localStorage.setItem(USER_PROFILE_KEY, JSON.stringify(user))
  } catch {
    // localStorage 不可用时忽略
  }
}

export function clearStoredAuth(): void {
  try {
    window.localStorage.removeItem(ACCESS_TOKEN_KEY)
    window.localStorage.removeItem(USER_PROFILE_KEY)
  } catch {
    // localStorage 不可用时忽略
  }
}

export function handleUnauthorized(): void {
  clearStoredAuth()
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent('chatbi:unauthorized'))
  }
}

function extractDetail(data: unknown, fallback: string): string {
  if (data && typeof data === 'object' && 'detail' in data) {
    const detail = (data as { detail: unknown }).detail
    if (typeof detail === 'string') return detail
    try {
      return JSON.stringify(detail)
    } catch {
      return String(detail)
    }
  }
  if (typeof data === 'string' && data) return data
  return fallback
}

export async function apiRequest<T>(
  path: string,
  options: RequestInit = {},
): Promise<T> {
  const headers = new Headers(options.headers)
  if (options.body !== undefined && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }
  const token = getStoredToken()
  if (token) {
    headers.set('Authorization', `Bearer ${token}`)
  }
  let response: Response
  try {
    response = await fetch(path, { ...options, headers })
  } catch (error) {
    throw new Error(`网络请求失败：${error instanceof Error ? error.message : String(error)}`)
  }
  const text = await response.text()
  let data: unknown = null
  if (text) {
    try {
      data = JSON.parse(text)
    } catch {
      data = text
    }
  }
  if (response.status === 401) {
    handleUnauthorized()
    throw new Error(extractDetail(data, '登录已过期，请重新登录'))
  }
  if (!response.ok) {
    throw new Error(extractDetail(data, `HTTP ${response.status}`))
  }
  return data as T
}

function withQuery(
  path: string,
  params: Record<string, string | number | undefined | null>,
): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '') continue
    search.set(key, String(value))
  }
  const query = search.toString()
  return query ? `${path}?${query}` : path
}

export const api = {
  /* ----------------------------- 认证 / SSO ----------------------------- */
  fetchSsoUsers: () => apiRequest<AuthUser[]>('/api/v1/auth/sso/users'),
  mockLogin: (userId: string) =>
    apiRequest<TokenResponse>('/api/v1/auth/sso/mock-login', {
      method: 'POST',
      body: JSON.stringify({ user_id: userId }),
    }),
  fetchMe: () => apiRequest<AuthUser>('/api/v1/auth/me'),

  /* ----------------------------- 旧用户列表 / 反馈 / 审计 ----------------------------- */
  askQuestion: (payload: AskRequest) =>
    apiRequest<AskResponse>('/api/v1/query/ask', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  fetchUsers: () => apiRequest<UserInfo[]>('/api/v1/users'),
  submitFeedback: (payload: FeedbackRequest) =>
    apiRequest<FeedbackResponse>('/api/v1/query/feedback', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  listAuditLogs: (limit = 20) =>
    apiRequest<AuditLogItem[]>(`/api/v1/audit/logs?limit=${limit}`),
  fetchSuggestTerms: (q = '', limit = 10) =>
    apiRequest<SuggestTermsResponse>(
      withQuery('/api/v1/query/suggest-terms', { q: q.trim(), limit }),
    ),

  /* ----------------------------- 多轮会话 ----------------------------- */
  createSession: (title?: string) =>
    apiRequest<SessionRecord>('/api/v1/sessions', {
      method: 'POST',
      body: JSON.stringify(title ? { title } : {}),
    }),
  listSessions: (params?: SessionListParams) =>
    apiRequest<SessionRecord[]>(
      withQuery('/api/v1/sessions', {
        status: params?.status,
        q: params?.q,
        limit: params?.limit,
        offset: params?.offset,
      }),
    ),
  getSession: (sessionId: string) =>
    apiRequest<SessionRecord>(`/api/v1/sessions/${encodeURIComponent(sessionId)}`),
  updateSession: (sessionId: string, payload: SessionUpdatePayload) =>
    apiRequest<SessionRecord>(`/api/v1/sessions/${encodeURIComponent(sessionId)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  batchManageSessions: (payload: SessionBatchRequestPayload) =>
    apiRequest<SessionBatchResponse>('/api/v1/sessions/batch', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  listSessionTurns: (sessionId: string) =>
    apiRequest<SessionTurn[]>(`/api/v1/sessions/${encodeURIComponent(sessionId)}/turns`),
  resetSession: (sessionId: string) =>
    apiRequest<SessionRecord>(`/api/v1/sessions/${encodeURIComponent(sessionId)}/reset`, {
      method: 'POST',
    }),
  rollbackSession: (sessionId: string, turnIndex: number) =>
    apiRequest<SessionRecord>(
      `/api/v1/sessions/${encodeURIComponent(sessionId)}/rollback/${turnIndex}`,
      { method: 'POST' },
    ),

  /* ----------------------------- 多数据源管理 ----------------------------- */
  listDatasources: () => apiRequest<DatasourceOut[]>('/api/v1/meta/datasources'),
  createDatasource: (payload: DatasourceCreate) =>
    apiRequest<DatasourceOut>('/api/v1/meta/datasources', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateDatasource: (dsId: string, payload: DatasourceUpdate) =>
    apiRequest<DatasourceOut>(`/api/v1/meta/datasources/${encodeURIComponent(dsId)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deleteDatasource: (dsId: string) =>
    apiRequest<DeleteResponse>(`/api/v1/meta/datasources/${encodeURIComponent(dsId)}`, {
      method: 'DELETE',
    }),
  testDatasource: (dsId: string) =>
    apiRequest<DatasourceTestResponse>(
      `/api/v1/meta/datasources/${encodeURIComponent(dsId)}/test`,
      { method: 'POST' },
    ),

  /* ----------------------------- 通用 RLS 策略管理 ----------------------------- */
  listRlsRules: () => apiRequest<RlsRuleOut[]>('/api/v1/meta/rls-rules'),
  createRlsRule: (payload: RlsRuleCreate) =>
    apiRequest<RlsRuleOut>('/api/v1/meta/rls-rules', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateRlsRule: (ruleKey: string, payload: RlsRuleUpdate) =>
    apiRequest<RlsRuleOut>(`/api/v1/meta/rls-rules/${encodeURIComponent(ruleKey)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deleteRlsRule: (ruleKey: string) =>
    apiRequest<DeleteResponse>(`/api/v1/meta/rls-rules/${encodeURIComponent(ruleKey)}`, {
      method: 'DELETE',
    }),

  /* ----------------------------- 元数据：语义字段等 ----------------------------- */
  listPools: () => apiRequest<FieldPoolOut[]>('/api/v1/meta/pools'),
  createPool: (payload: FieldPoolCreate) =>
    apiRequest<FieldPoolOut>('/api/v1/meta/pools', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updatePool: (poolId: string, payload: FieldPoolUpdate) =>
    apiRequest<FieldPoolOut>(`/api/v1/meta/pools/${encodeURIComponent(poolId)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deletePool: (poolId: string) =>
    apiRequest<DeleteResponse>(`/api/v1/meta/pools/${encodeURIComponent(poolId)}`, {
      method: 'DELETE',
    }),

  listObjects: () => apiRequest<DataObjectOut[]>('/api/v1/meta/objects'),
  createObject: (payload: DataObjectCreate) =>
    apiRequest<DataObjectOut>('/api/v1/meta/objects', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateObject: (objId: string, payload: DataObjectUpdate) =>
    apiRequest<DataObjectOut>(`/api/v1/meta/objects/${encodeURIComponent(objId)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deleteObject: (objId: string) =>
    apiRequest<DeleteResponse>(`/api/v1/meta/objects/${encodeURIComponent(objId)}`, {
      method: 'DELETE',
    }),
  dryRunObject: (sqlTemplate: string, datasourceId?: string) =>
    apiRequest<DryRunResponse>('/api/v1/meta/objects/dry-run', {
      method: 'POST',
      body: JSON.stringify(
        datasourceId
          ? { sql_template: sqlTemplate, datasource_id: datasourceId }
          : { sql_template: sqlTemplate },
      ),
    }),

  batchCreatePools: (payload: BatchCreatePoolsRequest) =>
    apiRequest<BatchCreatePoolsResponse>('/api/v1/meta/objects/batch-create-pools', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  inspectAndExpandSql: (payload: InspectAndExpandSqlRequest) =>
    apiRequest<InspectAndExpandSqlResponse>('/api/v1/meta/objects/inspect-and-expand-sql', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  previewSemanticImport: (objectId: string) =>
    apiRequest<SemanticFieldImportPreviewResponse>(
      `/api/v1/meta/objects/${encodeURIComponent(objectId)}/import-preview`,
      { method: 'POST' },
    ),
  importSemanticFields: (
    objectId: string,
    payload?: { items?: SemanticFieldImportActionItem[] } | SemanticFieldImportActionItem[],
  ) =>
    apiRequest<SemanticFieldImportResponse>(
      `/api/v1/meta/objects/${encodeURIComponent(objectId)}/import-semantic-fields`,
      payload === undefined
        ? { method: 'POST' }
        : { method: 'POST', body: JSON.stringify(payload) },
    ),

  listMappings: () => apiRequest<MappingOut[]>('/api/v1/meta/mappings'),
  createMapping: (payload: MappingCreate) =>
    apiRequest<MappingOut>('/api/v1/meta/mappings', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  deleteMapping: (mappingId: number) =>
    apiRequest<DeleteResponse>(`/api/v1/meta/mappings/${mappingId}`, {
      method: 'DELETE',
    }),

  listEdges: () => apiRequest<EdgeOut[]>('/api/v1/meta/edges'),
  createEdge: (payload: EdgeCreate) =>
    apiRequest<EdgeOut>('/api/v1/meta/edges', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateEdge: (edgeId: number, payload: EdgeUpdate) =>
    apiRequest<EdgeOut>(`/api/v1/meta/edges/${edgeId}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deleteEdge: (edgeId: number) =>
    apiRequest<DeleteResponse>(`/api/v1/meta/edges/${edgeId}`, {
      method: 'DELETE',
    }),

  syncAiIndex: () =>
    apiRequest<SyncAIResponse>('/api/v1/meta/sync-ai', {
      method: 'POST',
    }),

  listDomains: () => apiRequest<DomainOut[]>('/api/v1/meta/domains'),
  createDomain: (payload: DomainCreate) =>
    apiRequest<DomainOut>('/api/v1/meta/domains', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateDomain: (domainId: string, payload: DomainUpdate) =>
    apiRequest<DomainOut>(`/api/v1/meta/domains/${encodeURIComponent(domainId)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deleteDomain: (domainId: string) =>
    apiRequest<DeleteResponse>(`/api/v1/meta/domains/${encodeURIComponent(domainId)}`, {
      method: 'DELETE',
    }),

  listFewShots: (domainId?: string) =>
    apiRequest<FewShotOut[]>(withQuery('/api/v1/meta/few-shots', { domain_id: domainId })),
  createFewShot: (payload: FewShotCreate) =>
    apiRequest<FewShotOut>('/api/v1/meta/few-shots', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateFewShot: (shotId: string, payload: FewShotUpdate) =>
    apiRequest<FewShotOut>(`/api/v1/meta/few-shots/${encodeURIComponent(shotId)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deleteFewShot: (shotId: string) =>
    apiRequest<DeleteResponse>(`/api/v1/meta/few-shots/${encodeURIComponent(shotId)}`, {
      method: 'DELETE',
    }),

  /* ----------------------------- Phase 10A：字段分组 / 业务口径规则 ----------------------------- */
  listEntityFieldGroups: (entityId: string) =>
    apiRequest<FieldGroupRecord[]>(
      `/api/v1/assets/entities/${encodeURIComponent(entityId)}/groups`,
    ),
  createEntityFieldGroup: (entityId: string, payload: FieldGroupCreate) =>
    apiRequest<FieldGroupRecord>(
      `/api/v1/assets/entities/${encodeURIComponent(entityId)}/groups`,
      { method: 'POST', body: JSON.stringify(payload) },
    ),
  updateEntityFieldGroup: (entityId: string, groupId: string, payload: FieldGroupUpdate) =>
    apiRequest<FieldGroupRecord>(
      `/api/v1/assets/entities/${encodeURIComponent(entityId)}/groups/${encodeURIComponent(groupId)}`,
      { method: 'PUT', body: JSON.stringify(payload) },
    ),
  deleteEntityFieldGroup: (entityId: string, groupId: string) =>
    apiRequest<DeleteResponse>(
      `/api/v1/assets/entities/${encodeURIComponent(entityId)}/groups/${encodeURIComponent(groupId)}`,
      { method: 'DELETE' },
    ),
  listBusinessRules: (params?: {
    rule_type?: string
    domain_id?: string
    entity_id?: string
    is_active?: boolean
  }) =>
    apiRequest<BusinessRuleRecord[]>(
      withQuery('/api/v1/assets/business-rules', {
        rule_type: params?.rule_type,
        domain_id: params?.domain_id,
        entity_id: params?.entity_id,
        is_active:
          params?.is_active === undefined ? undefined : params.is_active ? 'true' : 'false',
      }),
    ),
  createBusinessRule: (payload: BusinessRuleCreate) =>
    apiRequest<BusinessRuleRecord>('/api/v1/assets/business-rules', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateBusinessRule: (ruleId: string, payload: BusinessRuleUpdate) =>
    apiRequest<BusinessRuleRecord>(
      `/api/v1/assets/business-rules/${encodeURIComponent(ruleId)}`,
      { method: 'PUT', body: JSON.stringify(payload) },
    ),
  deleteBusinessRule: (ruleId: string) =>
    apiRequest<DeleteResponse>(
      `/api/v1/assets/business-rules/${encodeURIComponent(ruleId)}`,
      { method: 'DELETE' },
    ),

  listEntities: () => apiRequest<EntityConfigOut[]>('/api/v1/meta/entities'),
  createEntity: (payload: EntityConfigCreate) =>
    apiRequest<EntityConfigOut>('/api/v1/meta/entities', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateEntity: (entityKey: string, payload: EntityConfigUpdate) =>
    apiRequest<EntityConfigOut>(`/api/v1/meta/entities/${encodeURIComponent(entityKey)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deleteEntity: (entityKey: string) =>
    apiRequest<DeleteResponse>(`/api/v1/meta/entities/${encodeURIComponent(entityKey)}`, {
      method: 'DELETE',
    }),

  /* ----------------------------- Phase 3A：收藏 / 快照 / 订阅 ----------------------------- */
  listFavorites: () => apiRequest<FavoriteRecord[]>('/api/v1/favorites'),
  createFavorite: (payload: FavoriteCreatePayload) =>
    apiRequest<FavoriteRecord>('/api/v1/favorites', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  deleteFavorite: (favId: string) =>
    apiRequest<{ success: boolean; fav_id: string }>(
      `/api/v1/favorites/${encodeURIComponent(favId)}`,
      { method: 'DELETE' },
    ),
  getSnapshot: (snapshotId: string) =>
    apiRequest<SnapshotRecord>(`/api/v1/snapshots/${encodeURIComponent(snapshotId)}`),
  listSubscriptions: () => apiRequest<SubscriptionRecord[]>('/api/v1/subscriptions'),
  createSubscription: (payload: SubscriptionCreatePayload) =>
    apiRequest<SubscriptionRecord>('/api/v1/subscriptions', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateSubscription: (subId: string, payload: SubscriptionUpdatePayload) =>
    apiRequest<SubscriptionRecord>(`/api/v1/subscriptions/${encodeURIComponent(subId)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deleteSubscription: (subId: string) =>
    apiRequest<{ success: boolean; sub_id: string }>(
      `/api/v1/subscriptions/${encodeURIComponent(subId)}`,
      { method: 'DELETE' },
    ),
  toggleSubscription: (subId: string, isEnabled?: boolean) =>
    apiRequest<SubscriptionRecord>(
      `/api/v1/subscriptions/${encodeURIComponent(subId)}/toggle`,
      {
        method: 'POST',
        body: JSON.stringify(isEnabled === undefined ? {} : { is_enabled: isEnabled }),
      },
    ),
  runSubscriptionNow: (subId: string) =>
    apiRequest<SubscriptionRunResult>(
      `/api/v1/subscriptions/${encodeURIComponent(subId)}/run-now`,
      { method: 'POST' },
    ),
  listSubscriptionLogs: (subId: string, limit = 50) =>
    apiRequest<SubscriptionLogRecord[]>(
      withQuery(`/api/v1/subscriptions/${encodeURIComponent(subId)}/logs`, { limit }),
    ),

  /* ----------------------------- Phase 3B-1：治理血缘 / 巡检 / 告警通道 ----------------------------- */
  getLineageGraph: (params?: { domain_id?: string; datasource_id?: string }) =>
    apiRequest<LineageGraphResponse>(
      withQuery('/api/v1/governance/lineage/graph', {
        domain_id: params?.domain_id,
        datasource_id: params?.datasource_id,
      }),
    ),
  rebuildLineage: () =>
    apiRequest<LineageRebuildResponse>('/api/v1/governance/lineage/rebuild', {
      method: 'POST',
    }),
  assessLineageImpact: (payload: ImpactAssessmentRequest) =>
    apiRequest<ImpactAssessmentResponse>('/api/v1/governance/lineage/impact', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  runInspection: (payload: InspectionRunRequest = { trigger_type: 'MANUAL' }) =>
    apiRequest<InspectionRunOut>('/api/v1/governance/inspection/run', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  getInspectionSummary: () =>
    apiRequest<InspectionSummaryResponse>('/api/v1/governance/inspection/summary'),
  listInspectionRuns: (page = 1, pageSize = 20, objectId?: string) =>
    apiRequest<InspectionRunListResponse>(
      withQuery('/api/v1/governance/inspection/runs', {
        page,
        page_size: pageSize,
        object_id: objectId,
      }),
    ),
  getInspectionRun: (runId: string) =>
    apiRequest<InspectionRunOut>(
      `/api/v1/governance/inspection/runs/${encodeURIComponent(runId)}`,
    ),
  listAlertChannels: () =>
    apiRequest<AlertChannelOut[]>('/api/v1/governance/alert-channels'),
  createAlertChannel: (payload: AlertChannelCreate) =>
    apiRequest<AlertChannelOut>('/api/v1/governance/alert-channels', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateAlertChannel: (channelId: string, payload: AlertChannelUpdate) =>
    apiRequest<AlertChannelOut>(
      `/api/v1/governance/alert-channels/${encodeURIComponent(channelId)}`,
      {
        method: 'PUT',
        body: JSON.stringify(payload),
      },
    ),
  deleteAlertChannel: (channelId: string) =>
    apiRequest<DeleteResponse>(
      `/api/v1/governance/alert-channels/${encodeURIComponent(channelId)}`,
      { method: 'DELETE' },
    ),
  testAlertChannel: (channelId: string) =>
    apiRequest<AlertChannelTestResponse>(
      `/api/v1/governance/alert-channels/${encodeURIComponent(channelId)}/test`,
      { method: 'POST' },
    ),

  /* ----------------------------- Phase 3B-2：ModelOps ----------------------------- */
  validateAuditDsl: (auditId: number | string, payload: { dsl_json?: unknown; sample_user?: string }) =>
    apiRequest<DslDryRunResponse>(
      `/api/v1/modelops/audit/${encodeURIComponent(String(auditId))}/validate-dsl`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),
  annotateAudit: (auditId: number | string, payload: AnnotateAuditRequest) =>
    apiRequest<AnnotateAuditResponse>(
      `/api/v1/modelops/audit/${encodeURIComponent(String(auditId))}/annotate`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),
  listGoldenCases: (params?: { domain_id?: string; split?: string; status?: string; tag?: string }) =>
    apiRequest<GoldenCaseOut[]>(
      withQuery('/api/v1/modelops/golden', {
        domain_id: params?.domain_id,
        split: params?.split,
        status: params?.status,
        tag: params?.tag,
      }),
    ),
  createGoldenCase: (payload: GoldenCaseCreate) =>
    apiRequest<GoldenCaseOut>('/api/v1/modelops/golden', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateGoldenCase: (caseId: string, payload: GoldenCaseUpdate) =>
    apiRequest<GoldenCaseOut>(`/api/v1/modelops/golden/${encodeURIComponent(caseId)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deleteGoldenCase: (caseId: string) =>
    apiRequest<DeleteResponse>(`/api/v1/modelops/golden/${encodeURIComponent(caseId)}`, {
      method: 'DELETE',
    }),
  exportGoldenJsonl: async (params: {
    domain_id?: string
    split?: string
    fmt?: string
    prompt_mode?: string
  }): Promise<{ blob: Blob; filename: string }> => {
    const url = withQuery('/api/v1/modelops/golden/export-jsonl', {
      domain_id: params.domain_id,
      split: params.split,
      fmt: params.fmt,
      prompt_mode: params.prompt_mode,
    })
    const headers = new Headers()
    const token = getStoredToken()
    if (token) headers.set('Authorization', `Bearer ${token}`)
    let response: Response
    try {
      response = await fetch(url, { headers })
    } catch (error) {
      throw new Error(`网络请求失败：${error instanceof Error ? error.message : String(error)}`)
    }
    if (response.status === 401) {
      handleUnauthorized()
      throw new Error('登录已过期，请重新登录')
    }
    if (!response.ok) {
      let data: unknown = null
      try {
        data = await response.json()
      } catch {
        data = null
      }
      throw new Error(extractDetail(data, `HTTP ${response.status}`))
    }
    const disposition = response.headers.get('content-disposition') || ''
    const match = disposition.match(/filename="?([^";]+)"?/i)
    return {
      blob: await response.blob(),
      filename: match?.[1] || 'golden_export.jsonl',
    }
  },
  runEvaluation: (payload: EvalRunRequest) =>
    apiRequest<EvalRunDetailOut>('/api/v1/modelops/eval/run', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  listEvalRuns: (params?: { page?: number; page_size?: number; model_version?: string; domain_id?: string }) =>
    apiRequest<EvalRunListResponse>(
      withQuery('/api/v1/modelops/eval/runs', {
        page: params?.page,
        page_size: params?.page_size,
        model_version: params?.model_version,
        domain_id: params?.domain_id,
      }),
    ),
  getEvalRun: (evalId: string) =>
    apiRequest<EvalRunDetailOut>(`/api/v1/modelops/eval/runs/${encodeURIComponent(evalId)}`),
  listModelRoutes: () => apiRequest<ModelRouteOut[]>('/api/v1/modelops/routes'),
  createModelRoute: (payload: ModelRouteCreate) =>
    apiRequest<ModelRouteOut>('/api/v1/modelops/routes', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateModelRoute: (routeId: string, payload: ModelRouteUpdate) =>
    apiRequest<ModelRouteOut>(`/api/v1/modelops/routes/${encodeURIComponent(routeId)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deleteModelRoute: (routeId: string) =>
    apiRequest<DeleteResponse>(`/api/v1/modelops/routes/${encodeURIComponent(routeId)}`, {
      method: 'DELETE',
    }),
  getAbMetrics: (params?: { days?: number; domain_id?: string }) =>
    apiRequest<AbMetricsResponse>(
      withQuery('/api/v1/modelops/ab-metrics', {
        days: params?.days,
        domain_id: params?.domain_id,
      }),
    ),
  listMemories: (params?: { status?: string; limit?: number }) =>
    apiRequest<MemoryCandidate[]>(
      withQuery('/api/v1/modelops/memories', {
        status: params?.status,
        limit: params?.limit,
      }),
    ),
  approveMemory: (memoryId: string) =>
    apiRequest<MemoryReviewResponse>(
      `/api/v1/modelops/memories/${encodeURIComponent(memoryId)}/approve`,
      { method: 'POST' },
    ),
  rejectMemory: (memoryId: string) =>
    apiRequest<MemoryReviewResponse>(
      `/api/v1/modelops/memories/${encodeURIComponent(memoryId)}/reject`,
      { method: 'POST' },
    ),

  /* ----------------------------- Phase 6B：RAG 索引与召回治理 ----------------------------- */
  listRagVersions: () => apiRequest<RagVersionOut[]>('/api/v1/rag/versions'),
  buildRagVersion: (payload: RagVersionBuildRequest) =>
    apiRequest<RagVersionOut>('/api/v1/rag/versions/build', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  activateRagVersion: (versionId: string) =>
    apiRequest<RagVersionOut>(
      `/api/v1/rag/versions/${encodeURIComponent(versionId)}/activate`,
      { method: 'POST' },
    ),
  markBestRagVersion: (versionId: string) =>
    apiRequest<RagVersionOut>(
      `/api/v1/rag/versions/${encodeURIComponent(versionId)}/mark-best`,
      { method: 'POST' },
    ),
  deleteRagVersion: (versionId: string) =>
    apiRequest<DeleteResponse>(
      `/api/v1/rag/versions/${encodeURIComponent(versionId)}`,
      { method: 'DELETE' },
    ),
  runRagEvaluation: (payload: RagEvalRunRequest) =>
    apiRequest<RagEvalRunDetailOut>('/api/v1/rag/eval/run', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  listRagEvalRuns: (params?: {
    version_id?: string
    dataset_tag?: string
    page?: number
    page_size?: number
  }) =>
    apiRequest<RagEvalRunListResponse>(
      withQuery('/api/v1/rag/eval/runs', {
        version_id: params?.version_id,
        dataset_tag: params?.dataset_tag,
        page: params?.page,
        page_size: params?.page_size,
      }),
    ),
  getRagEvalRun: (evalId: string) =>
    apiRequest<RagEvalRunDetailOut>(
      `/api/v1/rag/eval/runs/${encodeURIComponent(evalId)}`,
    ),
  debugRagRecall: (payload: RagDebugRecallRequest) =>
    apiRequest<RagDebugRecallResponse>('/api/v1/rag/debug-recall', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  exportRagTriplets: async (
    params: RagTripletExportParams = {},
  ): Promise<{ blob: Blob; filename: string }> => {
    const url = withQuery('/api/v1/rag/export-triplets', {
      version_id: params.version_id,
      dataset_tag: params.dataset_tag,
      max_cases: params.max_cases,
    })
    const headers = new Headers()
    const token = getStoredToken()
    if (token) headers.set('Authorization', `Bearer ${token}`)
    let response: Response
    try {
      response = await fetch(url, { headers })
    } catch (error) {
      throw new Error(`网络请求失败：${error instanceof Error ? error.message : String(error)}`)
    }
    if (response.status === 401) {
      handleUnauthorized()
      throw new Error('登录已过期，请重新登录')
    }
    if (!response.ok) {
      let data: unknown = null
      try {
        data = await response.json()
      } catch {
        data = null
      }
      throw new Error(extractDetail(data, `HTTP ${response.status}`))
    }
    const disposition = response.headers.get('content-disposition') || ''
    const match = disposition.match(/filename="?([^";]+)"?/i)
    return {
      blob: await response.blob(),
      filename: match?.[1] || 'embedding_triplets.jsonl',
    }
  },

  /* ----------------------------- Phase 7A：数据资产 / 映射反查 ----------------------------- */
  listAssetEntities: (includeInactive = false) =>
    apiRequest<EntityRecord[]>(
      withQuery('/api/v1/assets/entities', {
        include_inactive: includeInactive ? 'true' : undefined,
      }),
    ),
  createAssetEntity: (payload: EntityCreatePayload) =>
    apiRequest<EntityRecord>('/api/v1/assets/entities', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  getAssetEntity: (entityId: string) =>
    apiRequest<EntityRecord>(`/api/v1/assets/entities/${encodeURIComponent(entityId)}`),
  updateAssetEntity: (entityId: string, payload: EntityUpdatePayload) =>
    apiRequest<EntityRecord>(`/api/v1/assets/entities/${encodeURIComponent(entityId)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deleteAssetEntity: (entityId: string) =>
    apiRequest<DeleteResponse>(`/api/v1/assets/entities/${encodeURIComponent(entityId)}`, {
      method: 'DELETE',
    }),
  listEntityBindings: (entityId: string) =>
    apiRequest<EntityBindingView[]>(
      `/api/v1/assets/entities/${encodeURIComponent(entityId)}/bindings`,
    ),
  createEntityBinding: (entityId: string, payload: EntityBindingCreatePayload) =>
    apiRequest<EntityBindingView>(
      `/api/v1/assets/entities/${encodeURIComponent(entityId)}/bindings`,
      { method: 'POST', body: JSON.stringify(payload) },
    ),
  updateEntityBinding: (
    entityId: string,
    bindingId: number,
    payload: EntityBindingUpdatePayload,
  ) =>
    apiRequest<EntityBindingView>(
      `/api/v1/assets/entities/${encodeURIComponent(entityId)}/bindings/${bindingId}`,
      { method: 'PUT', body: JSON.stringify(payload) },
    ),
  deleteEntityBinding: (entityId: string, bindingId: number) =>
    apiRequest<DeleteResponse>(
      `/api/v1/assets/entities/${encodeURIComponent(entityId)}/bindings/${bindingId}`,
      { method: 'DELETE' },
    ),
  listEntityRelations: (params?: { source_entity_id?: string; target_entity_id?: string }) =>
    apiRequest<EntityRelationRecord[]>(
      withQuery('/api/v1/assets/entity-relations', {
        source_entity_id: params?.source_entity_id,
        target_entity_id: params?.target_entity_id,
      }),
    ),
  createEntityRelation: (payload: EntityRelationCreatePayload) =>
    apiRequest<EntityRelationRecord>('/api/v1/assets/entity-relations', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  getEntityRelation: (relationId: string) =>
    apiRequest<EntityRelationRecord>(
      `/api/v1/assets/entity-relations/${encodeURIComponent(relationId)}`,
    ),
  updateEntityRelation: (relationId: string, payload: EntityRelationUpdatePayload) =>
    apiRequest<EntityRelationRecord>(
      `/api/v1/assets/entity-relations/${encodeURIComponent(relationId)}`,
      { method: 'PUT', body: JSON.stringify(payload) },
    ),
  deleteEntityRelation: (relationId: string) =>
    apiRequest<DeleteResponse>(
      `/api/v1/assets/entity-relations/${encodeURIComponent(relationId)}`,
      { method: 'DELETE' },
    ),
  listDictionaries: () => apiRequest<DictionaryRecord[]>('/api/v1/assets/dictionaries'),
  getDictionary: (dictId: string) =>
    apiRequest<DictionaryRecord>(`/api/v1/assets/dictionaries/${encodeURIComponent(dictId)}`),
  createDictionary: (payload: Record<string, unknown>) =>
    apiRequest<DictionaryRecord>('/api/v1/assets/dictionaries', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateDictionary: (dictId: string, payload: Record<string, unknown>) =>
    apiRequest<DictionaryRecord>(
      `/api/v1/assets/dictionaries/${encodeURIComponent(dictId)}`,
      { method: 'PUT', body: JSON.stringify(payload) },
    ),
  deleteDictionary: (dictId: string) =>
    apiRequest<DeleteResponse>(
      `/api/v1/assets/dictionaries/${encodeURIComponent(dictId)}`,
      { method: 'DELETE' },
    ),
  createDictionaryItem: (dictId: string, payload: Record<string, unknown>) =>
    apiRequest<DictionaryItemRecord>(
      `/api/v1/assets/dictionaries/${encodeURIComponent(dictId)}/items`,
      { method: 'POST', body: JSON.stringify(payload) },
    ),
  updateDictionaryItem: (dictId: string, itemId: number, payload: Record<string, unknown>) =>
    apiRequest<DictionaryItemRecord>(
      `/api/v1/assets/dictionaries/${encodeURIComponent(dictId)}/items/${itemId}`,
      { method: 'PUT', body: JSON.stringify(payload) },
    ),
  deleteDictionaryItem: (dictId: string, itemId: number) =>
    apiRequest<DeleteResponse>(
      `/api/v1/assets/dictionaries/${encodeURIComponent(dictId)}/items/${itemId}`,
      { method: 'DELETE' },
    ),
  createDictionaryOverride: (dictId: string, itemId: number, payload: Record<string, unknown>) =>
    apiRequest<DictPhysicalOverrideRecord>(
      `/api/v1/assets/dictionaries/${encodeURIComponent(dictId)}/items/${itemId}/overrides`,
      { method: 'POST', body: JSON.stringify(payload) },
    ),
  updateDictionaryOverride: (
    dictId: string,
    itemId: number,
    overrideId: number,
    payload: Record<string, unknown>,
  ) =>
    apiRequest<DictPhysicalOverrideRecord>(
      `/api/v1/assets/dictionaries/${encodeURIComponent(dictId)}/items/${itemId}/overrides/${overrideId}`,
      { method: 'PUT', body: JSON.stringify(payload) },
    ),
  deleteDictionaryOverride: (dictId: string, itemId: number, overrideId: number) =>
    apiRequest<DeleteResponse>(
      `/api/v1/assets/dictionaries/${encodeURIComponent(dictId)}/items/${itemId}/overrides/${overrideId}`,
      { method: 'DELETE' },
    ),
  previewDictionaryTranslation: (dictId: string, payload: DictionaryPreviewPayload) =>
    apiRequest<DictionaryTranslationPreviewRecord>(
      `/api/v1/assets/dictionaries/${encodeURIComponent(dictId)}/preview`,
      { method: 'POST', body: JSON.stringify(payload) },
    ),
  listMasterSources: (entityId?: string) =>
    apiRequest<MasterValueSourceRecord[]>(
      withQuery('/api/v1/assets/master-values/sources', { entity_id: entityId }),
    ),
  createMasterSource: (payload: Record<string, unknown>) =>
    apiRequest<MasterValueSourceRecord>('/api/v1/assets/master-values/sources', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateMasterSource: (sourceId: string, payload: Record<string, unknown>) =>
    apiRequest<MasterValueSourceRecord>(
      `/api/v1/assets/master-values/sources/${encodeURIComponent(sourceId)}`,
      { method: 'PUT', body: JSON.stringify(payload) },
    ),
  deleteMasterSource: (sourceId: string) =>
    apiRequest<DeleteResponse>(
      `/api/v1/assets/master-values/sources/${encodeURIComponent(sourceId)}`,
      { method: 'DELETE' },
    ),
  syncMasterSource: (sourceId: string) =>
    apiRequest<MasterValueSyncResult>(
      `/api/v1/assets/master-values/sources/${encodeURIComponent(sourceId)}/sync`,
      { method: 'POST' },
    ),
  listMasterAliases: (entityId?: string) =>
    apiRequest<MasterAliasRecord[]>(
      withQuery('/api/v1/assets/master-values/aliases', { entity_id: entityId }),
    ),
  createMasterAlias: (payload: MasterAliasPayload) =>
    apiRequest<MasterAliasRecord>('/api/v1/assets/master-values/aliases', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  batchImportMasterAliases: (payload: MasterAliasBatchPayload) =>
    apiRequest<Record<string, unknown>>('/api/v1/assets/master-values/aliases/batch', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateMasterAlias: (aliasId: number, payload: Record<string, unknown>) =>
    apiRequest<MasterAliasRecord>(`/api/v1/assets/master-values/aliases/${aliasId}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deleteMasterAlias: (aliasId: number) =>
    apiRequest<DeleteResponse>(`/api/v1/assets/master-values/aliases/${aliasId}`, {
      method: 'DELETE',
    }),
  getMappingOverview: (params?: MappingOverviewQuery) =>
    apiRequest<MappingOverviewRecord>(
      withQuery('/api/v1/mapping/overview', {
        datasource_id: params?.datasource_id,
      }),
    ),
}
