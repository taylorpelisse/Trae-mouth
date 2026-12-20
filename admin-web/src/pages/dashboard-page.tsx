import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
} from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import {
  Activity,
  ArrowUp,
  ArrowUpRight,
  Clock3,
  Coins,
  Cpu,
  TriangleAlert,
  Users,
} from "lucide-react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip as ChartTooltip,
  XAxis,
  YAxis,
} from "recharts";
import { apiGet } from "../lib/api";
import type { Account, CreditSummary, DashboardMetrics, UpdateInfo } from "../lib/types";
import {
  formatDuration,
  formatFullNumber,
  formatMillion,
  formatNumber,
  formatTokenCount,
} from "../lib/format";
import { Button } from "../components/ui/button";
import { SectionCard } from "../components/ui/card";
import { EmptyState, PageHeader, StatCard } from "../components/ui/feedback";
import { Hint } from "../components/ui/hint";
import { Skeleton } from "../components/ui/skeleton";
import { SegmentedControl } from "../components/ui/segmented";

const RANGE_OPTIONS = [
  { value: "week", label: "本周" },
  { value: "month", label: "本月" },
] as const;

const USAGE_RANGE_OPTIONS = [
  { value: "7d", label: "7 天" },
  { value: "14d", label: "14 天" },
  { value: "30d", label: "30 天" },
] as const;

// 三处图表共用同一套提示框样式：内边距、圆角、边框、字号一致，
// 日期与数值之间也统一留出间距，避免有的紧凑有的松散。
const CHART_TOOLTIP_CONTENT_STYLE: CSSProperties = {
  borderRadius: "var(--radius-tile)",
  border: "1px solid #E3EBE6",
  fontSize: 12,
  padding: "10px 14px",
};

const CHART_TOOLTIP_LABEL_STYLE: CSSProperties = {
  color: "#74807A",
  marginBottom: 6,
};

const CHART_TOOLTIP_ITEM_STYLE: CSSProperties = { padding: 0 };

/**
 * 每次切换区间都重播一次入场动画。
 *
 * Recharts 在 data 变化时会重新定向动画；仪表盘会定时轮询，若动画期间吃到
 * 轮询结果，曲线会中途跳变。这里按区间（trigger）重播：触发瞬间进入播放态，
 * 图表随之重挂载，动画期间冻结该区间的数据，结束后再恢复实时数据。
 * 同一区间内的轮询更新不重播，也不改动正在播放的画面。
 */
function useEntranceChart<T>(
  data: T,
  ready: boolean,
  trigger: string,
  duration = 1200,
): { data: T; active: boolean } {
  const [anim, setAnim] = useState<{ trigger: string | null; snapshot: T | null; playing: boolean }>({
    trigger: null,
    snapshot: null,
    playing: false,
  });

  // trigger 变化后立即进入播放态，且整个动画窗口保持 playing，直到计时结束才释放。
  const active = ready && (anim.playing || anim.trigger !== trigger);
  const shown = anim.trigger === trigger ? (anim.snapshot ?? data) : data;

  useEffect(() => {
    if (!active) return undefined;
    setAnim({ trigger, snapshot: data, playing: true });
    const timer = window.setTimeout(() => {
      // 播放结束：释放快照，回落到实时数据。
      setAnim({ trigger, snapshot: null, playing: false });
    }, duration + 500);
    return () => window.clearTimeout(timer);
    // 冻结本区间数据；轮询更新不参与入场动画。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, trigger, duration]);

  return { data: shown, active };
}

/**
 * 区间切换的淡出淡入：先淡出 87ms，到点再应用新区间，随后淡入 87ms，合计约 175ms。
 * 区间延迟应用，旧图在淡出期间原地保持不动，不会先跳数据再淡。
 */
function useFadedValue<T>(value: T, half = 87) {
  const [shown, setShown] = useState(value);
  const [fading, setFading] = useState(false);
  const shownRef = useRef(shown);
  shownRef.current = shown;

  useEffect(() => {
    if (shownRef.current === value) {
      setFading(false);
      return undefined;
    }
    setFading(true);
    const timer = window.setTimeout(() => {
      setShown(value);
      setFading(false);
    }, half);
    return () => window.clearTimeout(timer);
  }, [value, half]);

  return { shown, fading };
}

/** 内容区淡入淡出的类名，单程 87ms，和分段控件滑块的 175ms 对齐 */
function fadeClass(fading: boolean) {
  return `transition-opacity duration-[87ms] ${
    fading ? "pointer-events-none opacity-0" : "opacity-100"
  }`;
}

/**
 * 首屏加载：骨架先停留，数据到达后淡出 87ms 再交棒给内容，
 * 避免浅色占位块突然消失。有缓存时（loading 从 false 开始）直接出内容，不播动画。
 */
function ChartSwap({
  loading,
  skeleton,
  children,
}: {
  loading: boolean;
  skeleton: ReactNode;
  children: ReactNode;
}) {
  const [phase, setPhase] = useState<"load" | "out" | "ready">(
    loading ? "load" : "ready",
  );

  useEffect(() => {
    if (loading) {
      setPhase("load");
      return;
    }
    setPhase((prev) => (prev === "load" ? "out" : prev));
  }, [loading]);

  useEffect(() => {
    if (phase !== "out") return undefined;
    const timer = window.setTimeout(() => setPhase("ready"), 87);
    return () => window.clearTimeout(timer);
  }, [phase]);

  return (
    <div className={fadeClass(phase === "out")}>
      {phase === "ready" ? children : skeleton}
    </div>
  );
}

function healthQuery() {
  return {
    queryKey: ["healthz"],
    queryFn: async () => {
      const response = await fetch("/healthz");
      if (!response.ok) throw new Error("healthz failed");
      return (await response.json()) as {
        ok: boolean;
        version: string;
        accounts: number;
        active: number;
        mode?: string;
      };
    },
    refetchInterval: 2000,
    refetchIntervalInBackground: true,
    staleTime: 0,
  };
}

function FlowDiagram() {
  return (
    <div className="relative flex h-28 items-center overflow-hidden rounded-tile bg-canvas">
      <style>{`
        @keyframes tm-beam {
          0% { left: 0%; opacity: 0; }
          4% { opacity: 1; }
          46% { left: 100%; opacity: 1; }
          54% { left: 100%; opacity: .55; }
          96% { left: 0%; opacity: 1; }
          100% { left: 0%; opacity: 0; }
        }
      `}</style>
      <div className="relative z-10 grid w-full grid-cols-3 items-center gap-2 px-4 text-center">
        <div>
          <div className="mx-auto flex h-10 w-10 items-center justify-center rounded-control border border-border bg-card text-muted">
            <Cpu className="h-5 w-5" />
          </div>
          <p className="mt-2 text-xs text-muted">客户端</p>
        </div>
        <div>
          <div className="mx-auto flex h-10 w-10 items-center justify-center rounded-control border border-accent/30 bg-card">
            <img src={`${import.meta.env.BASE_URL}logo.svg`} alt="" className="h-6 w-6 rounded-tile" />
          </div>
          <p className="mt-2 text-xs font-medium text-ink">Trae Mouth</p>
        </div>
        <div>
          <div className="mx-auto flex h-10 w-10 items-center justify-center rounded-control border border-border bg-card text-muted">
            <ArrowUpRight className="h-5 w-5" />
          </div>
          <p className="mt-2 text-xs text-muted">Trae 上游</p>
        </div>
      </div>
      <div
        className="pointer-events-none absolute top-[44px] z-0 h-px bg-border"
        style={{
          left: "calc(16px + (100% - 48px) / 6)",
          right: "calc(16px + (100% - 48px) / 6)",
        }}
      >
        <span
          className="absolute -top-1 h-2 w-2 -translate-x-1/2 rounded-full bg-accent shadow-[0_0_10px_3px_rgba(21,128,61,0.35)] motion-reduce:hidden"
          style={{ animation: "tm-beam 10s cubic-bezier(0.65,0,0.35,1) infinite" }}
        />
      </div>
    </div>
  );
}

export function DashboardPage() {
  const [creditRange, setCreditRange] = useState<"week" | "month">("week");
  const [usageTrendRange, setUsageTrendRange] = useState<"week" | "month">("week");
  const [usageRange, setUsageRange] = useState<"7d" | "14d" | "30d">("14d");
  // 按钮立刻跟手，图表与汇总数字延后 87ms 再切，中间用淡出淡入遮住跳变
  const usageFade = useFadedValue(usageRange);
  const usageTrendFade = useFadedValue(usageTrendRange);
  const creditFade = useFadedValue(creditRange);

  // 仪表盘要实时：后台标签页也继续轮询，切回来时立刻补一次，不依赖窗口焦点
  const LIVE = { refetchInterval: 2_000, refetchIntervalInBackground: true, staleTime: 0 } as const;
  const metrics = useQuery({
    queryKey: ["admin", "metrics", usageFade.shown],
    queryFn: () =>
      apiGet<DashboardMetrics>(`/metrics?range=${usageFade.shown}`, { silent: true }),
    ...LIVE,
  });
  const accounts = useQuery({
    queryKey: ["admin", "accounts"],
    queryFn: () => apiGet<{ ok: boolean; accounts: Account[] }>("/accounts"),
    ...LIVE,
  });
  const credits = useQuery({
    queryKey: ["admin", "credits"],
    queryFn: () => apiGet<CreditSummary>("/credits", { silent: true }),
    ...LIVE,
  });
  const creditHistory = useQuery({
    queryKey: ["admin", "credits", "history", creditFade.shown],
    queryFn: () =>
      apiGet<{ series: { date: string; income: number; expense: number }[]; totals: { income: number; expense: number; net: number } }>(
        `/credits/history?range=${creditFade.shown}`,
        { silent: true },
      ),
    refetchInterval: 60_000,
  });
  const usageHistory = useQuery({
    queryKey: ["admin", "usage", "history", usageTrendFade.shown],
    queryFn: () =>
      apiGet<{
        series: {
          date: string;
          requests: number;
          prompt_tokens: number;
          completion_tokens: number;
          tokens: number;
          credits: number;
        }[];
        totals: {
          requests: number;
          errors: number;
          prompt_tokens: number;
          completion_tokens: number;
          tokens: number;
          credits: number;
          first_token_total: number;
          first_token_count: number;
          billed_cached: number;
          billed_prompt: number;
          billed_count: number;
        };
      }>(`/usage/history?range=${usageTrendFade.shown}`, { silent: true }),
    refetchInterval: 60_000,
  });
  const health = useQuery(healthQuery());
  const update = useQuery({
    queryKey: ["admin", "update"],
    queryFn: () => apiGet<UpdateInfo>("/update", { silent: true }),
    refetchInterval: 3_600_000,
    staleTime: 3_600_000,
  });

  const rows = accounts.data?.accounts ?? [];
  const normal = rows.filter(
    (row) => row.status === "active" && row.model_requests_enabled !== false,
  ).length;
  const abnormal = rows.filter((row) => row.status === "cooldown").length;
  const invalid = rows.filter(
    (row) => row.status === "relogin_required" || row.status === "invalid",
  ).length;
  const today = metrics.data?.today;
  const trend = metrics.data?.trend ?? [];
  const usage = metrics.data?.usage;
  const creditData = creditHistory.data;
  const creditSeries = creditData?.series ?? [];
  const historyTotals = creditData?.totals;
  const usageSeries = usageHistory.data?.series ?? [];
  const usageTotals = usageHistory.data?.totals;
  const usageCacheRate = usageTotals?.billed_prompt
    ? Math.round((usageTotals.billed_cached / usageTotals.billed_prompt) * 1000) / 10
    : 0;
  const animateTrend = useEntranceChart(trend, trend.length > 0, usageFade.shown);
  const animateCredit = useEntranceChart(creditSeries, creditSeries.length > 0, creditFade.shown);
  const animateUsage = useEntranceChart(usageSeries, usageSeries.length > 0, usageTrendFade.shown);

  const healthRows = useMemo(
    () => [
      ["运行模式", health.data?.mode || "IDE / SOLO"],
      ["账号总数", String(rows.length)],
      ["正常账号", String(normal)],
      ["粘性会话", String(metrics.data?.upstream?.sticky_sessions ?? 0)],
      ["服务版本", health.data?.version || metrics.data?.version || "—"],
    ],
    [
      health.data,
      rows.length,
      normal,
      metrics.data?.version,
      metrics.data?.upstream?.sticky_sessions,
    ],
  );

  return (
    <>
      <PageHeader
        title="仪表盘"
        description="账号健康与调用概览，每 2 秒自动刷新"
        actions={
          <Button variant="outline" asChild>
            <Link to="/accounts">
              <Users className="h-4 w-4" />
              管理账号
            </Link>
          </Button>
        }
      />

      <div className="mb-4 grid grid-cols-2 gap-3 md:grid-cols-3 lg:grid-cols-6">
        <StatCard
          label="剩余积分"
          loading={credits.isLoading}
          value={
              credits.data?.available === null || credits.data?.available === undefined
                ? "—"
                : formatFullNumber(credits.data.available)
          }
          hint={credits.data?.supported ? "Trae 账号余额合计" : "等待首次余额查询"}
          tone="success"
          icon={<Coins className="h-4 w-4" />}
        />
        <StatCard
          label="今日已用"
          loading={metrics.isLoading}
          value={formatNumber(today?.credits ?? 0)}
          hint="逐请求账单累计的真实扣费"
          icon={<Activity className="h-4 w-4" />}
        />
        <StatCard
          label="今日 Token"
          loading={metrics.isLoading}
          value={formatMillion(today?.tokens ?? 0)}
          hint="prompt + completion"
          icon={<Cpu className="h-4 w-4" />}
        />
        <StatCard
          label="正常账号"
          loading={accounts.isLoading}
          value={formatNumber(normal)}
          hint="状态正常"
          tone="success"
          icon={<Users className="h-4 w-4" />}
        />
        <StatCard
          label="异常账号"
          loading={accounts.isLoading}
          value={formatNumber(abnormal)}
          hint="上游错误 / 风控冷却中"
          tone="warning"
          icon={<Clock3 className="h-4 w-4" />}
        />
        <StatCard
          label="失效账号"
          loading={accounts.isLoading}
          value={formatNumber(invalid)}
          hint="需要重新登录"
          tone="danger"
          icon={<TriangleAlert className="h-4 w-4" />}
        />
      </div>

      <div className="mb-4 grid gap-4 lg:grid-cols-3">
        <SectionCard
          className="flex h-full flex-col lg:col-span-2"
          contentClassName={`flex flex-1 flex-col ${fadeClass(usageFade.fading)}`}
          title={`近 ${usageFade.shown.replace("d", "")} 天调用趋势`}
          description="成功与失败调用数"
          actions={
            <SegmentedControl
              ariaLabel="趋势区间"
              size="sm"
              value={usageRange}
              onChange={setUsageRange}
              options={USAGE_RANGE_OPTIONS}
            />
          }
        >
          <ChartSwap
            loading={metrics.isLoading}
            skeleton={<Skeleton className="h-64 w-full rounded-tile" />}
          >
          {trend.length ? (
            <>
              <div className="h-64 w-full">
                <ResponsiveContainer width="100%" height="100%">
                  <AreaChart key={usageFade.shown} data={animateTrend.data} margin={{ top: 8, right: 8, left: -16, bottom: 0 }}>
                    <defs>
                      <linearGradient id="tm-success" x1="0" y1="0" x2="0" y2="1">
                        <stop offset="0%" stopColor="#15803D" stopOpacity={0.28} />
                        <stop offset="100%" stopColor="#15803D" stopOpacity={0.02} />
                      </linearGradient>
                      <linearGradient id="tm-error" x1="0" y1="0" x2="0" y2="1">
                        <stop offset="0%" stopColor="#DC2626" stopOpacity={0.3} />
                        <stop offset="100%" stopColor="#DC2626" stopOpacity={0.02} />
                      </linearGradient>
                    </defs>
                    <CartesianGrid strokeDasharray="3 3" stroke="#E3EBE6" vertical={false} />
                    <XAxis dataKey="day" tick={{ fontSize: 11, fill: "#74807A" }} tickLine={false} axisLine={false} />
                    <YAxis
                      tick={{ fontSize: 11, fill: "#74807A" }}
                      tickLine={false}
                      axisLine={false}
                      allowDecimals={false}
                    />
                    <ChartTooltip
                      contentStyle={CHART_TOOLTIP_CONTENT_STYLE}
                      labelStyle={CHART_TOOLTIP_LABEL_STYLE}
                      itemStyle={CHART_TOOLTIP_ITEM_STYLE}
                      formatter={(value) => formatNumber(value)}
                    />
                    <Area
                      type="monotone"
                      dataKey="requests"
                      name="调用"
                      stroke="#15803D"
                      strokeWidth={2}
                      fill="url(#tm-success)"
                      isAnimationActive={animateTrend.active}
                      animationDuration={1200}
                    />
                    <Area
                      type="monotone"
                      dataKey="errors"
                      name="失败"
                      stroke="#DC2626"
                      strokeWidth={2}
                      fill="url(#tm-error)"
                      isAnimationActive={animateTrend.active}
                      animationDuration={1200}
                    />
                  </AreaChart>
                </ResponsiveContainer>
              </div>
              <div className="mt-4 grid grid-cols-2 gap-3 border-t border-border pt-3 text-xs text-muted md:grid-cols-4">
                <div>
                  总调用
                  <p className="mt-1 text-base font-medium tabular-nums text-ink">
                    {formatNumber(usage?.requests ?? 0)}
                  </p>
                </div>
                <div>
                  总错误
                  <p className="mt-1 text-base font-medium tabular-nums text-danger">
                    {formatNumber(usage?.errors ?? 0)}
                  </p>
                </div>
                <div>
                  Token
                  <p className="mt-1 text-base font-medium tabular-nums text-ink">
                    {formatMillion(usage?.total_tokens ?? 0)}
                  </p>
                </div>
                <div>
                  平均首字
                  <p className="mt-1 text-base font-medium tabular-nums text-ink">
                    {formatDuration(usage?.avg_first_token_ms ?? 0)}
                  </p>
                </div>
              </div>
            </>
          ) : (
            <EmptyState
              title="暂无统计数据"
              description="近 14 天暂无调用记录，产生流量后自动显示"
            />
          )}
          </ChartSwap>
        </SectionCard>

        <SectionCard
          className="flex h-full flex-col"
          contentClassName="flex flex-1 flex-col"
          title="上游状态"
          description="服务运行信息（GET /healthz）"
        >
          <FlowDiagram />
          <dl className="mt-4 flex flex-1 flex-col divide-y divide-border/70 text-13">
            {healthRows.map(([label, value]) => (
              <Hint
                key={label}
                label={
                  label === "粘性会话"
                    ? "近期绑定到固定账号的会话数（默认 7 天）"
                    : ""
                }
              >
                <div
                  className={`flex flex-1 justify-between gap-4 py-2.5 ${
                    label === "服务版本"
                      ? "items-end pb-1"
                      : "items-center"
                  }`}
                >
                  <dt className="text-muted">{label}</dt>
                  <dd className={label === "运行模式" ? "font-medium text-accent" : "text-ink"}>
                    <span className="inline-flex items-center gap-1.5">
                      {value}
                      {label === "服务版本" && update.data?.available ? (
                        <Hint label={`发现新版本 ${update.data.latest}，点击前往更新`}>
                          <Link
                            to="/settings?focus=update#system"
                            aria-label={`发现新版本 ${update.data.latest}`}
                            className="inline-flex h-5 w-5 items-center justify-center rounded-full bg-accent/10 text-accent transition-colors hover:bg-accent hover:text-white"
                          >
                            <ArrowUp className="h-3.5 w-3.5" />
                          </Link>
                        </Hint>
                      ) : null}
                    </span>
                  </dd>
                </div>
              </Hint>
            ))}
          </dl>
        </SectionCard>
      </div>

      <SectionCard
        className="mb-4"
        contentClassName={fadeClass(usageTrendFade.fading)}
        title="使用趋势"
        description="本周 / 本月每日 Token 与积分消耗（Asia/Shanghai）"
        actions={
          <SegmentedControl
            ariaLabel="使用趋势区间"
            size="sm"
            value={usageTrendRange}
            onChange={setUsageTrendRange}
            options={RANGE_OPTIONS}
          />
        }
      >
        <ChartSwap
          loading={usageHistory.isLoading}
          skeleton={<Skeleton className="h-56 w-full rounded-tile" />}
        >
          <>
            <div className="mb-4 grid grid-cols-3 gap-3">
              {[
                ["Token 消耗", formatMillion(usageTotals?.tokens ?? 0), "text-ink"],
                ["积分消耗", formatNumber(usageTotals?.credits ?? 0), "text-danger"],
                ["调用次数", formatNumber(usageTotals?.requests ?? 0), "text-ink"],
              ].map(([label, value, tone]) => (
                <div key={String(label)} className="rounded-tile bg-canvas p-3">
                  <p className="text-xs text-muted">{label}</p>
                  <p className={`mt-1 text-lg font-medium tabular-nums ${tone}`}>
                    {value}
                  </p>
                </div>
              ))}
            </div>
            <div className="h-56 w-full">
              <ResponsiveContainer width="100%" height="100%">
                <LineChart key={usageTrendFade.shown} data={animateUsage.data} margin={{ top: 8, right: 8, left: -8, bottom: 0 }}>
                  <CartesianGrid strokeDasharray="3 3" stroke="#E3EBE6" vertical={false} />
                  <XAxis dataKey="date" tick={{ fontSize: 11, fill: "#74807A" }} tickLine={false} axisLine={false} />
                  <YAxis
                    yAxisId="tokens"
                    tick={{ fontSize: 11, fill: "#74807A" }}
                    tickLine={false}
                    axisLine={false}
                    width={56}
                    tickFormatter={(value) => formatTokenCount(value)}
                  />
                  <YAxis
                    yAxisId="credits"
                    orientation="right"
                    tick={{ fontSize: 11, fill: "#74807A" }}
                    tickLine={false}
                    axisLine={false}
                    width={44}
                  />
                  <ChartTooltip
                    contentStyle={CHART_TOOLTIP_CONTENT_STYLE}
                    labelStyle={CHART_TOOLTIP_LABEL_STYLE}
                    itemStyle={CHART_TOOLTIP_ITEM_STYLE}
                    formatter={(value) => formatNumber(value)}
                  />
                  <Line
                    yAxisId="tokens"
                    type="monotone"
                    dataKey="tokens"
                    name="Token"
                    stroke="#15803D"
                    strokeWidth={2}
                    dot={usageSeries.length <= 2}
                    isAnimationActive={animateUsage.active}
                    animationDuration={1200}
                  />
                  <Line
                    yAxisId="credits"
                    type="monotone"
                    dataKey="credits"
                    name="积分"
                    stroke="#B45309"
                    strokeWidth={2}
                    dot={usageSeries.length <= 2}
                    isAnimationActive={animateUsage.active}
                    animationDuration={1200}
                  />
                </LineChart>
              </ResponsiveContainer>
            </div>
            <div className="mt-3 flex flex-wrap gap-x-6 gap-y-1 border-t border-border/70 pt-3 text-xs text-muted">
              <span>
                输入 Token{" "}
                <span className="font-medium tabular-nums text-ink">
                  {formatTokenCount(usageTotals?.prompt_tokens ?? 0)}
                </span>
              </span>
              <span>
                输出 Token{" "}
                <span className="font-medium tabular-nums text-ink">
                  {formatTokenCount(usageTotals?.completion_tokens ?? 0)}
                </span>
              </span>
              <Hint label="只统计账单已回查的请求">
                <span>
                  缓存命中{" "}
                  <span
                    className={
                      usageCacheRate < 90
                        ? "font-medium tabular-nums text-warning"
                        : "font-medium tabular-nums text-ink"
                    }
                  >
                    {usageCacheRate.toFixed(1)}%
                  </span>
                </span>
              </Hint>
              <span>
                已结算{" "}
                <span className="font-medium tabular-nums text-ink">
                  {formatNumber(usageTotals?.billed_count ?? 0)}
                </span>{" "}
                / {formatNumber(usageTotals?.requests ?? 0)}
              </span>
            </div>
          </>
        </ChartSwap>
      </SectionCard>

      <SectionCard
        contentClassName={fadeClass(creditFade.fading)}
        title="积分收支"
        description="收入来自签到/奖励记录，支出按每日积分消耗统计（Asia/Shanghai）"
        actions={
          <SegmentedControl
            ariaLabel="统计区间"
            size="sm"
            value={creditRange}
            onChange={setCreditRange}
            options={RANGE_OPTIONS}
          />
        }
      >
        <ChartSwap
          loading={creditHistory.isLoading}
          skeleton={<Skeleton className="h-56 w-full rounded-tile" />}
        >
          {creditSeries.length ? (
          <>
            <div className="mb-4 grid grid-cols-3 gap-3">
              {[
                ["收入", historyTotals?.income ?? 0, "text-success"],
                ["支出", historyTotals?.expense ?? 0, "text-danger"],
                ["净增", historyTotals?.net ?? 0, (historyTotals?.net ?? 0) >= 0 ? "text-success" : "text-danger"],
              ].map(([label, value, tone]) => (
                <div key={String(label)} className="rounded-tile bg-canvas p-3">
                  <p className="text-xs text-muted">{label}</p>
                  <p className={`mt-1 text-lg font-medium tabular-nums ${tone}`}>
                    {Number(value) >= 0 ? "+" : ""}
                    {formatNumber(value)}
                  </p>
                </div>
              ))}
            </div>
            <div className="h-56 w-full">
              <ResponsiveContainer width="100%" height="100%">
                <LineChart key={creditFade.shown} data={animateCredit.data} margin={{ top: 8, right: 8, left: -16, bottom: 0 }}>
                  <CartesianGrid strokeDasharray="3 3" stroke="#E3EBE6" vertical={false} />
                  <XAxis dataKey="date" tick={{ fontSize: 11, fill: "#74807A" }} tickLine={false} axisLine={false} />
                  <YAxis tick={{ fontSize: 11, fill: "#74807A" }} tickLine={false} axisLine={false} />
                  <ChartTooltip
                    contentStyle={CHART_TOOLTIP_CONTENT_STYLE}
                    labelStyle={CHART_TOOLTIP_LABEL_STYLE}
                    itemStyle={CHART_TOOLTIP_ITEM_STYLE}
                    formatter={(value) => formatNumber(value)}
                  />
                  <Line
                    type="monotone"
                    dataKey="income"
                    name="收入"
                    stroke="#15803D"
                    strokeWidth={2}
                    dot={creditSeries.length <= 2}
                    isAnimationActive={animateCredit.active}
                    animationDuration={1200}
                  />
                  <Line
                    type="monotone"
                    dataKey="expense"
                    name="支出"
                    stroke="#DC2626"
                    strokeWidth={2}
                    dot={creditSeries.length <= 2}
                    isAnimationActive={animateCredit.active}
                    animationDuration={1200}
                  />
                </LineChart>
              </ResponsiveContainer>
            </div>
          </>
        ) : (
          <EmptyState
            title="暂无收支记录"
            description={
              credits.data?.supported
                ? "从本次部署起统计：收入来自签到与充值，支出为逐请求账单回查的真实扣费"
                : "收支接口不可用，请检查服务状态"
            }
          />
        )}
        </ChartSwap>
      </SectionCard>
    </>
  );
}
