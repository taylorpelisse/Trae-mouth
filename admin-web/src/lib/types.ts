export type AccountStatus =
  | "active"
  | "cooldown"
  | "relogin_required"
  | "invalid"
  | "disabled";

export type Account = {
  id: string;
  user_id: string;
  label: string;
  username: string;
  avatar_url: string;
  edition: string;
  host: string;
  client_id: string;
  plan: string;
  status: AccountStatus | string;
  status_reason: string;
  cooldown_until: number | null;
  concurrency_limit: number;
  last_used_at: number | null;
  last_refreshed_at: number | null;
  last_error: string;
  source: string;
  created_at: number;
  updated_at: number;
  token_expires_at: number | null;
  refresh_expires_at: number | null;
  has_refresh_token: boolean;
  /** 关闭后不再接收模型请求；签到与令牌刷新不受影响 */
  model_requests_enabled: boolean;
  note?: string;
  credits?: number | null;
  /** 所属账号池；空字符串表示未分组 */
  pool_id: string;
  /** 被上游 4031 摘除的模型；账号本身仍是正常状态 */
  detached_models?: string[];
};

export type AccountPool = {
  id: string;
  name: string;
  note: string;
  sort_order: number;
  created_at: number;
  updated_at: number;
  /** 池里的账号数（含未启用的） */
  account_count: number;
  /** 选了这个池的密钥数；不为 0 时池不能删 */
  key_count: number;
  /** 是否参与每日自动签到；关闭后仍可手动签到 */
  checkin_enabled: boolean;
};

export type ApiKey = {
  id: string;
  name: string;
  note?: string;
  prefix: string;
  /** 完整密钥明文，可反复复制；旧版本创建的 Key 为空字符串 */
  secret?: string;
  scopes: string[];
  allowed_ips: string;
  /** Key 级账号绑定：空数组表示全部账号，非空时只在这些账号里挑号 */
  allowed_accounts: string[];
  /** 服务账号池：非空时该 Key 只用这个池里的账号，优先于 allowed_accounts */
  pool_id: string;
  quota_tokens: number;
  quota_requests: number;
  used_tokens: number;
  used_requests: number;
  created_at: number;
  updated_at: number;
  last_used_at: number | null;
  expires_at: number | null;
  disabled: boolean;
};

export type AdminLog = {
  id: number;
  request_id: string;
  time: number;
  key_id: string;
  ip: string;
  account_id: string;
  account_label: string;
  endpoint: string;
  model: string;
  reasoning_effort: string;
  context_window: number | null;
  first_token_ms: number;
  total_ms: number;
  credits: number | null;
  /** 账单回查得到的缓存命中 token 数；0 表示未命中或还没查到 */
  cached_tokens: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  status: number;
  /** 本轮是否声明了工具 */
  tools_used: boolean;
  /** 本轮实际产出的工具调用数 */
  tool_calls: number;
  /** native=原生工具，raw/web=文本桥；旧日志为空 */
  transport: string;
  /** 本轮是否因输出额度耗尽丢弃了残缺的工具调用 */
  truncated: boolean;
  error_code: string;
  /** bill=真实账单，observed=观测扣费，unmetered=未计费，unknown=未知 */
  billing_type: string;
  /** text=文本扣费，image=图片扣费，video=视频扣费 */
  charge_type: "text" | "image" | "video" | string;
};

export type AdminModel = {
  id: string;
  name: string;
  series: string;
  channels: string[];
  context_window: number | null;
  max_context: number | null;
  max_output: number | null;
  prompt_max_tokens: number | null;
  reasoning_levels: string[];
  default_reasoning_level: string;
  multimodal: boolean;
  tools_supported: boolean;
  max_mode: boolean;
  account_count: number;
  provider_models: string[];
  /** Trae 目录里的计费倍率；目录没给时为 null */
  usage_cost: number | null;
};

export type ModelAlias = {
  alias: string;
  target: string;
  note: string;
};

export type AdminSettings = {
  ok: boolean;
  version: string;
  relay: string;
  auth_host: string;
  model_gateway: string;
  web_api_base: string;
  refresh_window: number;
  refresh_interval: number;
  default_concurrency: number;
  allow_local_import: boolean;
  client_id: string;
  instance?: InstanceInfo;
};

export type InstanceInfo = {
  version: string;
  started_at: number;
  uptime_seconds: number;
  mode: string;
  pid: number;
  workers?: number;
  leader?: boolean;
  boot_id?: string;
  accounts: number;
  active_accounts: number;
  database: string;
};

export type ConcurrencyAccount = {
  id: string;
  name: string;
  limit: number;
  inflight: number;
  status: string;
};

export type ConcurrencyInfo = {
  default_limit: number;
  accounts: ConcurrencyAccount[];
  updated_at: number;
};

export type DashboardMetrics = {
  range: string;
  generated_at: number;
  accounts: {
    total: number;
    active: number;
    cooldown: number;
    expiring: number;
    relogin: number;
    disabled: number;
  };
  usage: {
    requests: number;
    errors: number;
    total_tokens: number;
    prompt_tokens: number;
    completion_tokens: number;
    /** 账单回查得到的缓存命中 token 合计 */
    cached_tokens: number;
    /** 缓存命中率，百分比（0-100） */
    cache_hit_rate: number;
    /** 账单回查得到的真实扣费合计 */
    credits: number;
    /** 账单已回查的请求数；与 requests 的差额是还在结算中的 */
    billed_requests: number;
    avg_first_token_ms: number;
    success_rate: number;
  };
  today: {
    requests: number;
    tokens: number;
    errors: number;
    cached_tokens: number;
    /** 今日真实消耗，逐请求账单累计 */
    credits: number;
  };
  trend: {
    day: string;
    requests: number;
    errors: number;
    total_tokens: number;
    /** 输入 / 输出 token 拆分，供趋势统计使用 */
    prompt_tokens?: number;
    completion_tokens?: number;
    cached_tokens: number;
    credits: number;
  }[];
  credits: {
    available: number | null;
    used_today: number | null;
    changed: number | null;
    supported: boolean;
  };
  upstream: {
    status: string;
    healthy_accounts: number;
    cooldown_accounts: number;
    relogin_accounts: number;
    sticky_sessions: number;
    redis_mode: string;
  };
  version: string;
};

export type CreditEntry = {
  id: number;
  kind: "income" | "expense" | string;
  account_id: string;
  account_name: string;
  amount: number;
  balance: number | null;
  reason: string;
  created_at: number;
};

export type CreditSummary = {
  supported: boolean;
  available: number | null;
  today_used: number | null;
  week_net: number | null;
  month_net: number | null;
  entries: CreditEntry[];
};

export type UpdateInfo = {
  ok: boolean;
  current: string;
  latest: string;
  available: boolean;
  notes?: string;
  release_url?: string;
  published_at?: string;
  error?: string;
  /** 容器部署时后端关闭自更新，由镜像升级代替 */
  self_update_disabled?: boolean;
  /** 未配置更新源（1.0 默认），不请求外网 */
  disabled?: boolean;
};

export type UpdateJob = {
  id: string;
  target: string;
  from: string;
  status: "downloading" | "installing" | "restarting" | "done" | "failed";
  /** 0-100；无法计算时为 null */
  percent: number | null;
  detail?: string;
  error?: string;
  /** 本次更新内容，完成后仍可回看 */
  notes?: string;
  started_at: number;
  updated_at: number;
};

export type UpdateStatus = {
  ok: boolean;
  version: string;
  job: UpdateJob | null;
};

export type CheckinPassItem = {
  account_id: string;
  label: string;
  status: "signed" | "rate_limited" | "failed" | "cooldown";
  detail: string;
};

export type CheckinPassSummary = {
  at: number;
  trigger: string;
  day: string;
  total: number;
  signed: number;
  rate_limited: number;
  failed: number;
  pending: number;
  /** 所在账号池关闭自动签到、本轮跳过的账号数 */
  skipped?: number;
  items: CheckinPassItem[];
};

export type CheckinAutoStatus = {
  ok: boolean;
  enabled: boolean;
  time: string;
  time_valid: boolean;
  next_run: number | null;
  running: boolean;
  last: CheckinPassSummary | null;
  pending: string[];
  cooldown: Record<string, number>;
  /** 参与自动签到的启用账号数 */
  eligible?: number;
  /** 因账号池关闭而被排除的启用账号数 */
  skipped?: number;
};

export type MaintenanceItem = {
  account_id: string;
  label: string;
  status: "ok" | "skipped" | "failed";
  detail: string;
};

export type MaintenanceSummary = {
  job: string;
  trigger: string;
  label: string;
  at: number;
  finished: number;
  total: number;
  ok: number;
  failed: number;
  skipped: number;
  items: MaintenanceItem[];
};

export type MaintenanceJob = {
  label: string;
  slots: string[];
  next_run: number | null;
  running: boolean;
  /** 进行中时已处理的账号数 */
  progress: { done: number; total: number } | null;
  last: MaintenanceSummary | null;
};

export type MaintenanceStatus = {
  ok: boolean;
  stagger_seconds: number;
  jitter_seconds: number;
  token_refresh_margin_hours: number;
  keepalive_time: string;
  credit_refresh_times: string[];
  catalog_refresh_time: string;
  catalog_account: { account_id: string; label: string } | null;
  invalid_times: Record<string, boolean>;
  safety: { next_run: number; last: MaintenanceSummary | null };
  jobs: Record<string, MaintenanceJob>;
  endpoints: { native: number; legacy: number; unknown: number };
};

export type PlaygroundResult = {
  content: string;
  reasoning: string;
  tool_calls: unknown[];
  usage: Record<string, unknown> | null;
};

/** 模型拥堵探针的单个结果 */
export type ModelHealthItem = {
  model: string;
  name: string;
  status: "smooth" | "normal" | "busy" | "unknown";
  first_token_ms: number | null;
  queue_position: number | null;
  error: string;
  checked_at: number;
};

export type ModelHealthState = {
  ok: boolean;
  /** 探针开关；关闭时模型页不显示状态 */
  enabled: boolean;
  /** 选中的模型；空数组表示全部 */
  models: string[];
  checked_at: number;
  items: Record<string, ModelHealthItem>;
};

/** 图片/视频生成任务与历史 */
export type MediaJob = {
  id: string;
  kind: "image" | "video";
  prompt: string;
  params: Record<string, string | number | boolean>;
  status: "queued" | "running" | "succeeded" | "failed" | "cancelled";
  progress: string;
  error: string;
  model: string;
  account_id: string;
  credits: number;
  billing_type: "bill" | "observed" | "unmetered" | "unknown" | "";
  created_at: number;
  finished_at: number;
  latency_ms: number;
  file_url: string;
  poster_url: string;
};
