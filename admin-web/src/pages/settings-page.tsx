import { useEffect, useMemo, useRef, useState } from "react";
import { useLocation } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus, RotateCcw, Save, Settings2, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { APP_BASE, apiDelete, apiGet, apiPatch, apiPost, apiUpload } from "../lib/api";
import type {
  AdminSettings,
  ConcurrencyInfo,
  InstanceInfo,
  MaintenanceJob,
  MaintenanceStatus,
  UpdateInfo,
  UpdateJob,
  UpdateStatus,
} from "../lib/types";
import { formatTime } from "../lib/format";
import { Badge, Progress } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { SectionCard } from "../components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "../components/ui/dialog";
import { PageHeader } from "../components/ui/feedback";
import { FormField } from "../components/ui/form-field";
import { IconAction } from "../components/ui/icon-action";
import { Input } from "../components/ui/input";
import { Label } from "../components/ui/label";
import { SegmentedControl, type SegmentOption } from "../components/ui/segmented";
import { Skeleton } from "../components/ui/skeleton";
import { Switch } from "../components/ui/switch";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "../components/ui/table";
import { AccessTokensSection } from "./access-tokens-section";

type SettingsResponse = AdminSettings & {
  settings?: Record<string, unknown>;
  raw?: Record<string, unknown>;
};

const SETTINGS_TABS = [
  { value: "general", label: "通用" },
  { value: "account", label: "账号" },
  { value: "system", label: "系统" },
  { value: "tokens", label: "访问令牌" },
] as const;

type SettingsTab = (typeof SETTINGS_TABS)[number]["value"];

function readSettingsTab(): SettingsTab {
  const hash = window.location.hash.replace("#", "");
  return SETTINGS_TABS.some((item) => item.value === hash)
    ? (hash as SettingsTab)
    : "general";
}

// 模型返回：哪些通道的模型出现在 /v1/models 里；r / w 只在 web 通道启用时可用
const MODEL_RESPONSE_KEYS = [
  "models_list_ide",
  "models_list_solo",
  "models_list_remote",
  "models_list_work",
] as const;

const BOOLEAN_KEYS = [
  "reasoning_as_content",
  "strict_tool_args",
  "native_early_tool_header",
  "global_ide",
  "prewarm_catalogs",
  "fingerprint_clean",
  "native_tools",
  "native_v5",
  "prefer_expiring_credits",
  "refresh_device_info",
  "token_refresh_enabled",
] as const;

// 自动更新允许的范围：补丁（1.6.1 → 1.6.2）、小版本（→ 1.7.0）；大版本留给「一键更新」手动确认
type AutoUpdateScope = "patch" | "minor";
const AUTO_UPDATE_SCOPES: readonly SegmentOption<AutoUpdateScope>[] = [
  { value: "patch", label: "仅补丁" },
  { value: "minor", label: "补丁和小版本" },
];

// 重启期间服务不可达属于正常现象，超过这个时长才判定失败
const UPDATE_OFFLINE_LIMIT = 10 * 60_000;
// 重启后前端文件已整体替换，用它记下结果，刷新后再提示
const UPDATE_DONE_KEY = "trae-mouth:update-done";

function isActiveJob(job: UpdateJob | null) {
  return (
    job?.status === "downloading" ||
    job?.status === "installing" ||
    job?.status === "restarting"
  );
}

function updateButtonLabel(job: UpdateJob | null, pending: boolean) {
  // 进度放在卡片下方的进度条里，按钮只表明当前阶段
  if (job?.status === "downloading") return "下载中…";
  if (job?.status === "installing") return "安装中…";
  if (job?.status === "restarting") return "重启中…";
    return pending ? "准备中…" : "一键更新";
}

function UpdateNotes({ notes }: { notes: string }) {
  // Release 正文是 markdown；这里只做分段、条目和加粗的轻量还原
  const lines = notes
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
  if (!lines.length) return null;
  return (
    <div className="mt-3 max-h-56 space-y-1 overflow-auto rounded-tile bg-canvas px-3 py-3 text-xs leading-relaxed text-muted">
      {lines.map((line, index) => {
        const text = line.replace(/\*\*/g, "");
        if (line.startsWith("#")) {
          return (
            // 首个标题不再额外加上内边距，保证日志块上下都是 12px
            <p key={index} className="pt-2 first:pt-0 font-medium text-ink">
              {text.replace(/^#+\s*/, "")}
            </p>
          );
        }
        if (line.startsWith("- ")) {
          return (
            <p key={index} className="pl-3">
              · {text.slice(2)}
            </p>
          );
        }
        return <p key={index}>{text}</p>;
      })}
    </div>
  );
}

export function SettingsPage() {
  const queryClient = useQueryClient();
  const [values, setValues] = useState<Record<string, unknown>>({});
  const timers = useRef<Record<string, number>>({});
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [passwordPending, setPasswordPending] = useState(false);
  const [job, setJob] = useState<UpdateJob | null>(null);
  const importInputRef = useRef<HTMLInputElement | null>(null);
  const jobActive = isActiveJob(job);
  const [tab, setTab] = useState<SettingsTab>(readSettingsTab);

  // 分类写进 hash，刷新或从别处跳回来都能停在原来那一页
  useEffect(() => {
    const sync = () => setTab(readSettingsTab());
    window.addEventListener("hashchange", sync);
    return () => window.removeEventListener("hashchange", sync);
  }, []);

  function changeTab(next: SettingsTab) {
    setTab(next);
    window.location.hash = next === "general" ? "" : next;
  }

  const settingsQuery = useQuery({
    queryKey: ["admin", "settings"],
    queryFn: () => apiGet<SettingsResponse>("/settings"),
  });

  // 从仪表盘或页头的更新标记跳进来时，直接落在系统页并滚到「版本更新」卡片。
  // 用 location 而不是首次渲染读取：已经停在设置页时点标记不会重新挂载。
  const location = useLocation();
  const focusUpdate = useMemo(
    () => new URLSearchParams(location.search).get("focus") === "update",
    [location.search],
  );
  const focusConsumed = useRef(false);

  useEffect(() => {
    if (focusUpdate && !focusConsumed.current) setTab("system");
  }, [focusUpdate]);

  useEffect(() => {
    if (
      !focusUpdate ||
      focusConsumed.current ||
      tab !== "system" ||
      settingsQuery.isLoading
    ) {
      return;
    }
    const card = document.getElementById("update-card");
    if (!card) return;
    focusConsumed.current = true;
    card.scrollIntoView({ behavior: "smooth", block: "start" });
    // 参数只用来定位一次，清掉后再切标签或刷新不会反复滚动
    const url = new URL(window.location.href);
    url.searchParams.delete("focus");
    window.history.replaceState(null, "", url.pathname + url.search + url.hash);
  }, [focusUpdate, tab, settingsQuery.isLoading]);
  const concurrencyQuery = useQuery({
    queryKey: ["admin", "concurrency"],
    queryFn: () =>
      apiGet<
        Omit<ConcurrencyInfo, "accounts"> & {
          accounts: Record<string, { active: number; limit: number }>;
        }
      >("/concurrency"),
    refetchInterval: 15_000,
  });
  const instanceQuery = useQuery({
    queryKey: ["admin", "instance"],
    queryFn: () => apiGet<InstanceInfo>("/instance"),
  });
  const updateQuery = useQuery({
    queryKey: ["admin", "update"],
    // 打开或刷新页面时立即检查一次；后端有最短间隔，不会打爆 GitHub 额度
    queryFn: () => apiGet<UpdateInfo>("/update?fresh=1", { silent: true }),
    refetchInterval: 3_600_000,
    staleTime: 0,
  });
  const maintenanceQuery = useQuery({
    queryKey: ["admin", "maintenance"],
    queryFn: () => apiGet<MaintenanceStatus>("/maintenance"),
    refetchInterval: 15_000,
  });

  const settings = useMemo(() => {
    const source = settingsQuery.data;
    return {
      ...(source?.raw ?? {}),
      ...(source?.settings ?? {}),
      ...(source ?? {}),
    } as Record<string, unknown>;
  }, [settingsQuery.data]);

  useEffect(() => {
    setValues(settings);
  }, [settings]);

  useEffect(
    () => () => {
      Object.values(timers.current).forEach((timer) => window.clearTimeout(timer));
    },
    [],
  );

  const saveMutation = useMutation({
    mutationFn: ({ key, value }: { key: string; value: unknown }) =>
      apiPatch<{
        ok: boolean;
        persisted: boolean;
        changed: string[];
        settings?: Record<string, unknown>;
      }>("/settings", { values: { [key]: value } }),
    onSuccess: (data, variables) => {
      const actual = data.settings?.[variables.key];
      setValues((current) => {
        if (actual === undefined || current[variables.key] !== variables.value) {
          return current;
        }
        return { ...current, [variables.key]: actual };
      });
      queryClient.invalidateQueries({ queryKey: ["admin", "concurrency"] });
      queryClient.invalidateQueries({ queryKey: ["admin", "models"] });
    },
    onError: (error: Error) => toast.error(error.message),
  });
  const updateMutation = useMutation({
    mutationFn: () =>
      apiPost<{
        ok: boolean;
        started?: boolean;
        latest?: string;
        error?: string;
        job?: UpdateJob;
      }>("/update/apply", {}),
    onSuccess: (data) => {
      if (!data.ok) {
        toast.error(
          data.error === "no_update"
            ? "当前已是最新版本"
            : data.error || "更新失败",
        );
        return;
      }
      if (data.job) setJob(data.job);
    },
    onError: (error: Error) => toast.error(error.message),
  });
  const importMutation = useMutation({
    mutationFn: (file: File) =>
      apiUpload<{
        ok: boolean;
        started?: boolean;
        latest?: string;
        error?: string;
        job?: UpdateJob;
      }>("/update/import", file, { contentType: "application/zip" }),
    onSuccess: (data) => {
      if (!data.ok) {
        toast.error(data.error || "导入失败");
        return;
      }
      if (data.job) setJob(data.job);
      toast.success(`已开始安装导入的 ${data.latest || "安装包"}`);
    },
    onError: (error: Error) => toast.error(error.message),
  });
  const checkUpdateMutation = useMutation({
    mutationFn: () => apiGet<UpdateInfo>("/update?force=1", { silent: true }),    onSuccess: (data) => {
      queryClient.setQueryData(["admin", "update"], data);
      if (data.error) {
        toast.error(`检查失败：${data.error}`);
      } else if (data.available) {
        toast.success(`发现新版本 ${data.latest}`);
      } else {
        toast.success("已是最新版本");
      }
    },
    onError: (error: Error) => toast.error(error.message),
  });

  // 进度由服务端保存，进入页面时先同步一次：刷新或换设备都能接着看到
  useEffect(() => {
    let cancelled = false;
    const flash = window.localStorage.getItem(UPDATE_DONE_KEY);
    apiGet<UpdateStatus>("/update/status", { silent: true })
      .then((data) => {
        if (cancelled) return;
        if (data.job) setJob(data.job);
        if (data.job?.status === "done") {
          toast.success(`已更新到 ${data.job.target}`);
          void apiDelete("/update", { silent: true });
          setJob(null);
        } else if (flash) {
          toast.success(`已更新到 ${flash}`);
        }
        if (flash) window.localStorage.removeItem(UPDATE_DONE_KEY);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (!jobActive) return;
    let cancelled = false;
    let inFlight = false;
    let offlineSince = 0;

    const timer = window.setInterval(async () => {
      if (inFlight) return;
      inFlight = true;
      try {
        const data = await apiGet<UpdateStatus>("/update/status", { silent: true });
        if (cancelled) return;
        offlineSince = 0;
        if (!data.job) {
          setJob(null);
          return;
        }
        if (data.job.status === "done") {
          window.localStorage.setItem(UPDATE_DONE_KEY, data.job.target);
          window.location.reload();
          return;
        }
        setJob(data.job);
        if (data.job.status === "failed") {
          toast.error(`更新失败：${data.job.error || "未知原因"}`);
        }
      } catch {
        if (cancelled) return;
        if (!offlineSince) offlineSince = Date.now();
        if (Date.now() - offlineSince > UPDATE_OFFLINE_LIMIT) {
          window.clearInterval(timer);
          setJob((current) =>
            current
              ? {
                  ...current,
                  status: "failed",
                  error: "服务长时间无响应，请检查 data/update/update.log",
                }
              : current,
          );
          toast.error("更新未完成，服务长时间无响应");
        } else {
          // 安装和重启期间服务不可达，按重启中展示
          setJob((current) =>
            current ? { ...current, status: "restarting" } : current,
          );
        }
      } finally {
        inFlight = false;
      }
    }, 1000);
    return () => {
      window.clearInterval(timer);
      cancelled = true;
    };
  }, [jobActive]);

  function setField(key: string, value: unknown) {
    setValues((current) => ({ ...current, [key]: value }));
    const currentTimer = timers.current[key];
    if (currentTimer) window.clearTimeout(currentTimer);
    if ((BOOLEAN_KEYS as readonly string[]).includes(key) || key === "auto_update") {
      delete timers.current[key];
      saveMutation.mutate({ key, value });
      return;
    }
    timers.current[key] = window.setTimeout(() => {
      delete timers.current[key];
      saveMutation.mutate({ key, value });
    }, 400);
  }

  // 积分刷新时刻可以填多个，全部写合法了才保存
  function saveCreditTimes(value: string) {
    setValues((current) => ({ ...current, credit_refresh_times: value }));
    if (splitTimes(value) === null) return;
    saveMutation.mutate({ key: "credit_refresh_times", value });
  }

  // 自动更新允许的范围：改完立即保存
  function changeAutoUpdateScope(value: AutoUpdateScope) {
    setValues((current) => ({ ...current, auto_update_scope: value }));
    saveMutation.mutate({ key: "auto_update_scope", value });
  }

  async function changePassword(event: React.FormEvent) {
    event.preventDefault();
    if (newPassword.length < 8) {
      toast.error("新密码至少 8 位");
      return;
    }
    setPasswordPending(true);
    try {
      await apiPost("/password", {
        current_password: currentPassword,
        new_password: newPassword,
      });
      // 改密后服务端会清掉全部旧会话，这里直接回到登录页
      toast.success("管理员密码已更新，请重新登录");
      setCurrentPassword("");
      setNewPassword("");
      window.location.assign(`${APP_BASE}/login`);
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "修改失败");
    } finally {
      setPasswordPending(false);
    }
  }

  const instance = instanceQuery.data ?? settingsQuery.data?.instance;
  const accounts = concurrencyQuery.data?.accounts ?? {};
  const totalConcurrency = Object.values(accounts).reduce(
    (sum, item) => sum + (item.limit ?? 0),
    0,
  );
  const updateInfo = updateQuery.data;
  const hasUpdate = Boolean(updateInfo?.available);
  const autoUpdateScope: AutoUpdateScope =
    values.auto_update_scope === "minor" ? "minor" : "patch";
  const autoUpdateDisabled =
    Boolean(updateInfo?.disabled) || Boolean(updateInfo?.self_update_disabled);
  const autoUpdateOptions = useMemo(
    () =>
      AUTO_UPDATE_SCOPES.map((option) => ({
        ...option,
        disabled: autoUpdateDisabled,
      })),
    [autoUpdateDisabled],
  );
  // 后端按阶段给出 1-100 的单调曲线，页面只展示这一条进度
  const progressPercent = !job
    ? 0
    : Math.min(100, Math.max(0, job.percent ?? 0));
  const progressLabel =
    job?.status === "downloading"
      ? "下载更新包"
      : job?.status === "installing"
        ? "安装文件"
        : job?.status === "restarting"
          ? "重启服务"
          : "更新";

  return (
    <>
      <PageHeader
        title="设置"
        description="并发、上游、安全与运行信息，修改后自动保存"
        actions={
          <span className="text-xs text-muted">
            {saveMutation.isPending ? "保存中…" : "修改后自动保存"}
          </span>
        }
      />

      {/* 页头自带 32px 下边距，这里抵掉一半，让 Tab 上下间距与卡片间距一致（16px） */}
      <div className="-mt-4 mb-4">
        <SegmentedControl
          value={tab}
          onChange={changeTab}
          options={SETTINGS_TABS}
          ariaLabel="设置分类"
        />
      </div>

      {settingsQuery.isLoading ? (
        <div className="space-y-4">
          <Skeleton className="h-40 w-full rounded-panel" />
          <Skeleton className="h-40 w-full rounded-panel" />
          <Skeleton className="h-40 w-full rounded-panel" />
        </div>
      ) : (
        <div className="space-y-4">
          {tab === "tokens" ? <AccessTokensSection /> : null}
          {tab === "account" ? (
          <>
          <SectionCard
            title="账号设置"
            description="针对全部账号的定时任务和批量刷新都按错峰方式执行：每次打乱顺序，账号之间留出间隔和随机抖动"
          >
            <div className="grid gap-3 md:grid-cols-2">
              <NumberField
                label="账号间隔（秒）"
                hint="每个账号之间至少隔多久"
                value={values.account_stagger_seconds}
                onChange={(value) => setField("account_stagger_seconds", value)}
              />
              <NumberField
                label="随机抖动上限（秒）"
                hint="在间隔之上再随机多等一段时间"
                value={values.account_jitter_seconds}
                onChange={(value) => setField("account_jitter_seconds", value)}
              />
              <NumberField
                label="令牌刷新提前量（小时）"
                hint="令牌剩余不足这么多时间才续期；每个账号按自己的到期时间错开刷新，与真实客户端一致默认 24"
                value={values.token_refresh_margin_hours}
                onChange={(value) => setField("token_refresh_margin_hours", value)}
              />
              <TimeField
                label="账号保活时刻"
                hint="每天这时逐个账号确认状态；留空则关闭"
                value={values.keepalive_time}
                onChange={(value) => setField("keepalive_time", value)}
              />
              <TextField
                label="积分刷新时刻"
                hint="多个用逗号隔开，例如 08:30, 14:30, 20:30；留空则关闭"
                value={values.credit_refresh_times}
                onChange={saveCreditTimes}
              />
              <TimeField
                label="模型目录刷新时刻"
                hint="每天这时用一个账号拉一次目录，账号轮流使用；留空则关闭"
                value={values.catalog_refresh_time}
                onChange={(value) => setField("catalog_refresh_time", value)}
              />
            </div>
            <MaintenanceStatusLines status={maintenanceQuery.data} />
          </SectionCard>

          <SectionCard
            title="并发与限流"
            description="账号并发、冷却、失败换号与首字超时；换号次数最大为账号数 - 1"
          >
            <div className="grid grid-cols-2 gap-3">
              <NumberField
                label="单账号并发数"
                hint="同一账号同时处理多少个请求，超出后排队等号"
                value={values.default_concurrency}
                onChange={(value) => setField("default_concurrency", value)}
              />
              <NumberField
                label="冷却时长（秒）"
                hint="账号失败或被限流后，这么多秒内不再接新请求"
                value={values.account_cooldown}
                onChange={(value) => setField("account_cooldown", value)}
              />
              <NumberField
                label="最多换号次数"
                hint="一次请求失败后最多换几个账号重试，最大为账号数 - 1"
                value={values.account_failover_limit}
                onChange={(value) => setField("account_failover_limit", value)}
              />
              <NumberField
                label="首字超时（秒）"
                hint="上游这么久还没返回第一个字就判失败并换号"
                value={values.first_token_timeout}
                onChange={(value) => setField("first_token_timeout", value)}
              />
              <NumberField
                label="最低积分闸值"
                hint="余额低于它的账号不接新请求，0 表示不限制；未刷新过积分的账号不受限"
                value={values.min_account_credits}
                onChange={(value) => setField("min_account_credits", value)}
              />
              <NumberField
                label="单会话消耗占比（%）"
                hint="一个对话吃掉账号余额的这么多后允许换号，0 表示不换"
                value={values.session_credit_share}
                onChange={(value) => setField("session_credit_share", value)}
              />
              <NumberField
                label="原生通道最小间隔（秒）"
                hint="同一账号两次原生请求的最小间隔，0 表示不等待；撞到上游限流时由重试兜底"
                value={values.native_interval}
                onChange={(value) => setField("native_interval", value)}
              />
              <NumberField
                label="原生通道重试次数"
                hint="连接失败、5xx 与 4011 突发限流时重试几次，0 表示失败即回退文本通道"
                value={values.native_retries}
                onChange={(value) => setField("native_retries", value)}
              />
              <NumberField
                label="原生通道历史占比"
                hint="按模型输入上限的比例裁剪历史，0.875 表示用到 87.5%；0 表示不主动裁剪"
                value={values.native_history_ratio}
                onChange={(value) => setField("native_history_ratio", value)}
              />
              <NumberField
                label="文本通道历史占比"
                hint="同上，作用于回退的文本通道；0 表示不主动裁剪，交给上游决定"
                value={values.text_history_ratio}
                onChange={(value) => setField("text_history_ratio", value)}
              />
            </div>
          </SectionCard>
          </>
          ) : null}

          {tab === "general" ? (
          <>
          <SectionCard
            title="管理员安全"
            description="修改管理员登录密码；更新后其他会话按现有策略继续有效"
          >
            <form onSubmit={changePassword} className="flex flex-wrap items-end gap-3">
              <div className="flex min-w-[180px] flex-1 flex-col gap-1.5">
                <Label htmlFor="current-password">当前密码</Label>
                <Input
                  id="current-password"
                  type="password"
                  autoComplete="current-password"
                  value={currentPassword}
                  onChange={(event) => setCurrentPassword(event.target.value)}
                  placeholder="请输入当前密码"
                />
              </div>
              <div className="flex min-w-[180px] flex-1 flex-col gap-1.5">
                <Label htmlFor="new-password">新密码（至少 8 位）</Label>
                <Input
                  id="new-password"
                  type="password"
                  autoComplete="new-password"
                  value={newPassword}
                  onChange={(event) => setNewPassword(event.target.value)}
                  placeholder="留空则不修改"
                />
              </div>
              <Button type="submit" variant="outline" disabled={passwordPending || !newPassword}>
                {passwordPending ? "更新中…" : "更新密码"}
              </Button>
            </form>
          </SectionCard>

          <SectionCard
            title="行为开关"
            description="保存后影响新请求；V5 原生通道默认关闭，开启后失败自动回退 V3"
          >
            <div className="grid gap-3 md:grid-cols-2">
              {BOOLEAN_KEYS.map((key) => (
                <ToggleRow
                  key={key}
                  label={BOOLEAN_LABELS[key]}
                  hint={BOOLEAN_HINTS[key]}
                  checked={Boolean(values[key])}
                  onChange={(checked) => setField(key, checked)}
                />
              ))}
            </div>
          </SectionCard>

          <FingerprintRulesSection enabled={Boolean(values.fingerprint_clean)} />

          <SectionCard
            title="请求限制"
            description="限制请求体、工具输出和历史上下文大小"
          >
            <div className="grid grid-cols-2 gap-3">
              <NumberField
                label="请求体上限（字节）"
                hint="超过直接拒绝（413）；带多张图片的请求会更大"
                value={values.max_request_bytes}
                onChange={(value) => setField("max_request_bytes", value)}
              />
              <NumberField
                label="工具结果最大字符"
                hint="仅文本通道；原生通道固定 1.9 万字符"
                value={values.tool_result_max_chars}
                onChange={(value) => setField("tool_result_max_chars", value)}
              />
              <NumberField
                label="历史最大字符"
                hint="0 = 按模型上下文自动计算"
                value={values.history_max_chars}
                onChange={(value) => setField("history_max_chars", value)}
              />
              <NumberField
                label="历史最大消息数（0 = 不限）"
                hint="只保留最近这么多条消息，0 表示不限制"
                value={values.history_max_messages}
                onChange={(value) => setField("history_max_messages", value)}
              />
            </div>
          </SectionCard>

          <SectionCard
            title="账单结算"
            description="上游多久没给账单就按模型倍率估算；两项都按秒填"
          >
            <div className="grid grid-cols-2 gap-3">
              <NumberField
                label="结算窗口（秒）"
                hint="原生轮询与文本补查的总等待，超过后按估算落账并标 ≈"
                value={values.billing_window_seconds}
                onChange={(value) => setField("billing_window_seconds", value)}
              />
              <NumberField
                label="轮询间隔（秒）"
                hint="每隔多久查询一次上游是否有真实账单；达到结算窗口仍未到账就按估算落账"
                value={values.billing_scan_seconds}
                onChange={(value) => setField("billing_scan_seconds", value)}
              />
            </div>
          </SectionCard>

          <SectionCard
            title="模型返回"
            description="哪些通道的模型出现在 /v1/models；关闭 web 通道时 remote / work 不可用"
          >
            <div className="grid gap-3 md:grid-cols-2">
              {MODEL_RESPONSE_KEYS.map((key) => {
                const webChannel =
                  key === "models_list_remote" || key === "models_list_work";
                const disabled = webChannel && Boolean(values.global_ide);
                return (
                  <ToggleRow
                    key={key}
                    label={BOOLEAN_LABELS[key]}
                    hint={
                      disabled
                        ? "关闭 web 通道时不返回该通道的模型"
                        : BOOLEAN_HINTS[key]
                    }
                    checked={disabled ? false : Boolean(values[key])}
                    disabled={disabled}
                    onChange={(checked) => setField(key, checked)}
                  />
                );
              })}
            </div>
          </SectionCard>
          </>
          ) : null}

          {tab === "system" ? (
          <>
          <SectionCard
            title="上游配置"
            description="地址与超时修改后需重启服务生效"
          >
            <div className="grid gap-3">
              <TextField
                label="上游地址"
                hint="Trae API 基地址，修改后需重启服务生效"
                value={values.model_gateway}
                onChange={(value) => setField("model_gateway", value)}
              />
              <div className="grid gap-3 md:grid-cols-2">
                <TextField
                  label="IDE 版本"
                  hint="X-Ide-Version 头；实测 3.4.30 可正常使用"
                  value={values.ide_version}
                  onChange={(value) => setField("ide_version", value)}
                />
                <TextField
                  label="IDE 版本码"
                  hint="chat_v3 / 模型目录 / 上传 / 图片视频；改动后自动重拉目录"
                  value={values.ide_version_code}
                  onChange={(value) => setField("ide_version_code", value)}
                />
                <TextField
                  label="Solo 版本码"
                  hint="solo_agent 文本与原生通道；默认 20261216（含 1214 与 1M 变体）"
                  value={values.solo_version_code}
                  onChange={(value) => setField("solo_version_code", value)}
                />
                <TextField
                  label="Remote 版本码"
                  hint="remote- 通道；0 或留空表示不发这个头"
                  value={values.remote_version_code}
                  onChange={(value) => setField("remote_version_code", value)}
                />
                <TextField
                  label="Work 版本码"
                  hint="work- 通道；0 或留空表示不发这个头"
                  value={values.work_version_code}
                  onChange={(value) => setField("work_version_code", value)}
                />
              </div>
              <div className="grid grid-cols-2 gap-3">
                <NumberField
                  label="刷新间隔（秒）"
                  hint="后台多久检查一次账号令牌的剩余时间"
                  value={values.refresh_interval}
                  onChange={(value) => setField("refresh_interval", value)}
                />
                <NumberField
                  label="模型目录缓存（秒）"
                  hint="模型列表快照的复用时长，过期后重新拉取"
                  value={values.model_catalog_ttl}
                  onChange={(value) => setField("model_catalog_ttl", value)}
                />
              </div>
            </div>
          </SectionCard>

          <div id="update-card" className="scroll-mt-20">
          <SectionCard
            title="版本更新"
            description={
              updateInfo?.self_update_disabled
                ? "容器部署已关闭自更新，请拉取新镜像重建容器"
                : updateInfo?.disabled
                  ? "未配置更新源，当前版本不提供在线更新"
                  : "从 GitHub Release 检查并安装更新"
            }
            actions={
              // 自动更新开关与范围固定在标题右侧：切换时只改状态，不改变卡片布局
              <div className="flex flex-wrap items-center gap-3">
                <label className="flex items-center gap-2 text-13 text-ink">
                  <Switch
                    checked={Boolean(values.auto_update)}
                    onCheckedChange={(checked) => setField("auto_update", checked)}
                    disabled={autoUpdateDisabled}
                    aria-label="自动更新"
                  />
                  自动更新
                </label>
                <SegmentedControl
                  value={autoUpdateScope}
                  onChange={changeAutoUpdateScope}
                  options={autoUpdateOptions}
                  ariaLabel="自动更新的范围"
                  size="sm"
                />
              </div>
            }
          >
            {updateQuery.isLoading ? (
              <p className="text-13 text-muted">正在检查更新…</p>
            ) : (
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <p className="text-13 text-ink">
                    当前版本{" "}
                    <span className="font-mono">
                      {updateInfo?.current || String(settings.version ?? "—")}
                    </span>
                    {hasUpdate ? (
                      <span className="text-muted">
                        {" → "}
                        <span className="font-mono text-accent">
                          {updateInfo?.latest}
                        </span>
                      </span>
                    ) : null}
                  </p>
                  <p className="mt-1 text-xs text-muted">
                    {updateInfo?.disabled
                      ? "未配置更新源"
                      : updateInfo?.error
                        ? `检查失败：${updateInfo.error}`
                        : hasUpdate
                          ? "发现新版本"
                          : "已是最新版本"}
                  </p>
                  <p className="mt-1 text-xs text-muted">
                    开启自动更新后每小时检查一次，发现允许范围内的新版本会自动安装并重启（等到没有请求在处理时）；大版本请用「一键更新」
                  </p>
                </div>
                <div className="flex items-center gap-2">
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => checkUpdateMutation.mutate()}
                    disabled={
                      checkUpdateMutation.isPending ||
                      jobActive ||
                      Boolean(updateInfo?.disabled)
                    }
                  >
                    {checkUpdateMutation.isPending ? "检查中…" : "检查更新"}
                  </Button>
                  {updateInfo?.release_url ? (
                    <Button variant="outline" size="sm" asChild>
                      <a
                        href={updateInfo.release_url}
                        target="_blank"
                        rel="noreferrer"
                      >
                        Release
                      </a>
                    </Button>
                  ) : null}
                  <input
                    ref={importInputRef}
                    type="file"
                    accept=".zip,application/zip"
                    className="hidden"
                    onChange={(event) => {
                      const file = event.target.files?.[0];
                      event.target.value = "";
                      if (file) importMutation.mutate(file);
                    }}
                  />
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => importInputRef.current?.click()}
                    disabled={
                      importMutation.isPending ||
                      jobActive ||
                      updateInfo?.self_update_disabled
                    }
                  >
                    {importMutation.isPending ? "上传中…" : "导入安装包"}
                  </Button>
                  {hasUpdate ? (
                    <Button
                      size="sm"
                      className="min-w-[6.5rem]"
                      onClick={() => updateMutation.mutate()}
                      disabled={
                        updateMutation.isPending ||
                        jobActive ||
                        updateInfo?.self_update_disabled
                      }
                    >
                      {updateButtonLabel(job, updateMutation.isPending)}
                    </Button>
                  ) : null}
                </div>
              </div>
            )}
            {jobActive ? (
              <div className="mt-4 space-y-2">
                <div className="flex items-center justify-between text-xs">
                  <span className="text-muted">
                    {progressLabel}
                    {job?.detail ? ` · ${job.detail}` : ""}
                  </span>
                  <span className="font-mono text-ink">{progressPercent}%</span>
                </div>
                <Progress value={progressPercent} />
                <p className="text-xs text-accent">
                  {job?.status === "restarting"
                    ? "更新已安装，服务重启后页面会自动刷新。"
                    : "正在更新，请勿关闭页面。"}
                </p>
              </div>
            ) : null}
            {updateInfo?.notes ? <UpdateNotes notes={updateInfo.notes} /> : null}
            {job?.status === "done" && job.notes && !updateInfo?.notes ? (
              <UpdateNotes notes={job.notes} />
            ) : null}
            {job?.status === "failed" ? (
              <p className="mt-3 text-xs text-danger">
                更新失败：{job.error || "未知原因"}
              </p>
            ) : null}
          </SectionCard>
          </div>

          <SectionCard
            title="运行信息"
            description="并发状态与实例信息"
          >
            <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
              <InfoTile label="版本" value={instance?.version || String(settings.version ?? "—")} />
              <InfoTile label="账号数" value={instance?.accounts ?? "—"} />
              <InfoTile
                label="总并发上限"
                value={concurrencyQuery.isLoading ? "—" : totalConcurrency}
              />
              <InfoTile label="PID" value={instance?.pid ?? "—"} />
              <InfoTile label="运行时长" value={instance?.uptime_seconds ? `${Math.floor(instance.uptime_seconds / 60)} 分钟` : "—"} />
              <InfoTile label="启动时间" value={formatTime(instance?.started_at)} />
              <InfoTile label="运行模式" value={instance?.mode || "—"} />
              <InfoTile label="数据库" value={instance?.database || "—"} />
            </div>
            <div className="mt-4 overflow-hidden rounded-tile border border-border">
              <div className="grid grid-cols-3 bg-canvas px-3 py-2 text-xs text-muted">
                <span>账号</span>
                <span className="text-center">占用</span>
                <span className="text-right">上限</span>
              </div>
              {Object.keys(accounts).length === 0 ? (
                <p className="px-3 py-4 text-center text-xs text-muted">
                  当前没有正在跟踪的账号并发。
                </p>
              ) : (
                Object.entries(accounts).map(([id, value]) => (
                  <div key={id} className="grid grid-cols-3 border-t border-border px-3 py-2 text-13">
                    <span className="truncate font-mono text-xs">{id}</span>
                    <span className="text-center">{value.active}</span>
                    <span className="text-right">{value.limit}</span>
                  </div>
                ))
              )}
            </div>
          </SectionCard>

          <SectionCard title="只读配置" description="以下字段需修改 .env 并重启服务">
            <details>
              <summary className="cursor-pointer text-13 text-muted">
                展开查看 {Object.keys(settings).length} 项
              </summary>
              <dl className="mt-3 divide-y divide-border/70 text-13">
                {Object.entries(settings)
                  .filter(([key]) => key !== "ok" && key !== "settings" && key !== "raw")
                  .map(([key, value]) => (
                    <div key={key} className="flex items-center justify-between gap-4 py-2">
                      <dt className="font-mono text-xs text-muted">{key}</dt>
                      <dd className="break-all text-right text-xs text-ink">
                        {typeof value === "object" ? JSON.stringify(value) : String(value)}
                      </dd>
                    </div>
                  ))}
              </dl>
            </details>
          </SectionCard>
          </>
          ) : null}
        </div>
      )}
    </>
  );
}

// 请求指纹清洗：rule.builtin 区分内置规则和自定义追加的规则
type FingerprintRule = {
  source: string;
  target: string;
  disabled: boolean;
  builtin: boolean;
};

type FingerprintRulesResponse = {
  builtin: { source: string; target: string }[];
  custom: { source: string; target: string; disabled?: boolean }[];
};

const EMPTY_FINGERPRINT_RULES: FingerprintRulesResponse = { builtin: [], custom: [] };

function fingerprintRows(data: FingerprintRulesResponse): FingerprintRule[] {
  const rows: FingerprintRule[] = (data.builtin ?? []).map((item) => ({
    source: item.source,
    target: item.target,
    disabled: false,
    builtin: true,
  }));
  for (const item of data.custom ?? []) {
    // 自定义规则的原文与内置规则相同时，是对该内置规则的覆盖或停用
    const row = rows.find((candidate) => candidate.source === item.source);
    if (row) {
      row.target = item.target;
      row.disabled = Boolean(item.disabled);
    } else {
      rows.push({
        source: item.source,
        target: item.target,
        disabled: Boolean(item.disabled),
        builtin: false,
      });
    }
  }
  return rows;
}

function fingerprintPayload(
  rows: FingerprintRule[],
  data: FingerprintRulesResponse,
) {
  const defaults = new Map(
    (data.builtin ?? []).map((item) => [item.source, item.target]),
  );
  return rows
    .map((row) => ({
      source: row.source.trim(),
      target: row.target.trim(),
      disabled: row.disabled,
    }))
    .filter((item) => !(defaults.get(item.source) === item.target && !item.disabled));
}

function FingerprintRulesSection({ enabled }: { enabled: boolean }) {
  const queryClient = useQueryClient();
  const [rows, setRows] = useState<FingerprintRule[]>([]);
  const [dirty, setDirty] = useState(false);
  const [open, setOpen] = useState(false);

  const rulesQuery = useQuery({
    queryKey: ["admin", "feature", "fingerprint-rules"],
    queryFn: () => apiGet<FingerprintRulesResponse>("/features/fingerprint-rules"),
    staleTime: 30_000,
  });
  const data = rulesQuery.data ?? EMPTY_FINGERPRINT_RULES;

  useEffect(() => {
    if (rulesQuery.data && !dirty) {
      setRows(fingerprintRows(rulesQuery.data));
    }
  }, [rulesQuery.data, dirty]);

  const save = useMutation({
    mutationFn: () => {
      const seen = new Set<string>();
      for (const row of rows) {
        const source = row.source.trim();
        if (!source) throw new Error("原文不能为空");
        if (seen.has(source)) throw new Error(`原文 ${source} 重复`);
        seen.add(source);
      }
      return apiPost<FingerprintRulesResponse>("/features/fingerprint-rules", {
        items: fingerprintPayload(rows, data),
      });
    },
    onSuccess: (response) => {
      setRows(fingerprintRows(response));
      setDirty(false);
      toast.success("请求指纹清洗规则已保存，对下一条请求生效");
      queryClient.invalidateQueries({ queryKey: ["admin", "feature", "fingerprint-rules"] });
    },
    onError: (error: Error) => toast.error(error.message),
  });

  function update(index: number, patch: Partial<FingerprintRule>) {
    setRows((current) =>
      current.map((row, position) => (position === index ? { ...row, ...patch } : row)),
    );
    setDirty(true);
  }

  const defaults = new Map(
    (data.builtin ?? []).map((item) => [item.source, item.target]),
  );
  const activeCount = rows.filter((row) => !row.disabled && row.source.trim()).length;

  return (
    <>
      <SectionCard
        title="请求指纹清洗规则"
        description="把系统提示和工具描述里的客户端名称逐字替换成中性说法；不改用户消息、历史对话和工具结果"
      >
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="min-w-0">
            <p className="text-13 text-ink">
              共 {rows.length} 条规则，生效 {activeCount} 条
            </p>
            <p className="mt-1 text-xs text-muted">
              {enabled
                ? "点击管理规则，查看或编辑内置与自定义规则"
                : "请求指纹清洗已关闭，规则暂不生效"}
            </p>
          </div>
          <Button variant="outline" onClick={() => setOpen(true)}>
            <Settings2 className="h-4 w-4" />
            管理规则
          </Button>
        </div>
      </SectionCard>

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-h-[85vh] max-w-3xl overflow-y-auto">
          <DialogHeader>
            <DialogTitle>请求指纹清洗规则</DialogTitle>
            <DialogDescription>
              内置规则始终生效，可以覆盖改写结果、停用或追加新规则；保存后对下一条请求生效，无需重启。
            </DialogDescription>
          </DialogHeader>
          {!enabled ? (
            <p className="text-13 text-warning">请求指纹清洗已关闭，以下规则暂不生效。</p>
          ) : null}
          <div className="flex flex-wrap items-center justify-between gap-3">
            <p className="text-13 text-muted">
              共 {rows.length} 条，生效 {activeCount} 条
            </p>
            <div className="flex items-center gap-2">
              <Button
                variant="outline"
                onClick={() => {
                  setRows((current) => [
                    ...current,
                    { source: "", target: "", disabled: false, builtin: false },
                  ]);
                  setDirty(true);
                }}
              >
                <Plus className="h-4 w-4" />
                新增规则
              </Button>
              <Button onClick={() => save.mutate()} disabled={!dirty || save.isPending}>
                <Save className="h-4 w-4" />
                {save.isPending ? "保存中…" : "保存"}
              </Button>
            </div>
          </div>
          {rulesQuery.isLoading ? (
            <p className="text-13 text-muted">正在加载规则…</p>
          ) : rulesQuery.isError ? (
            <p className="text-13 text-danger">
              {rulesQuery.error instanceof Error ? rulesQuery.error.message : "规则加载失败"}
            </p>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  {["原文", "改写为", "来源", "启用", "操作"].map((label) => (
                    <TableHead key={label}>{label}</TableHead>
                  ))}
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((row, index) => {
                  // 内置规则被改过（改写结果不同或已停用）时可以一键恢复
                  const changed =
                    row.builtin &&
                    (row.target.trim() !== (defaults.get(row.source) ?? "") || row.disabled);
                  return (
                    <TableRow
                      key={row.builtin ? row.source : `custom-${index}`}
                      className={row.disabled ? "opacity-60" : undefined}
                    >
                      <TableCell className="w-[30%]">
                        {row.builtin ? (
                          <span className="text-13 text-ink">{row.source}</span>
                        ) : (
                          <Input
                            value={row.source}
                            placeholder="要替换的原文，例如 Claude Code"
                            onChange={(event) => update(index, { source: event.target.value })}
                          />
                        )}
                      </TableCell>
                      <TableCell>
                        <Input
                          value={row.target}
                          placeholder="留空表示直接删除该名称"
                          onChange={(event) => update(index, { target: event.target.value })}
                        />
                      </TableCell>
                      <TableCell>
                        {row.builtin ? (
                          <Badge variant="muted">内置</Badge>
                        ) : (
                          <Badge variant="accent">自定义</Badge>
                        )}
                      </TableCell>
                      <TableCell>
                        <Switch
                          checked={!row.disabled}
                          onCheckedChange={(checked) => update(index, { disabled: !checked })}
                          aria-label={`启用规则 ${row.source || index + 1}`}
                        />
                      </TableCell>
                      <TableCell>
                        <div className="flex items-center gap-1">
                          {changed ? (
                            <IconAction
                              label="恢复内置默认"
                              onClick={() =>
                                update(index, {
                                  target: defaults.get(row.source) ?? "",
                                  disabled: false,
                                })
                              }
                            >
                              <RotateCcw className="h-4 w-4" />
                            </IconAction>
                          ) : null}
                          {!row.builtin ? (
                            <IconAction
                              label="删除该规则"
                              onClick={() => {
                                setRows((current) =>
                                  current.filter((_, position) => position !== index),
                                );
                                setDirty(true);
                              }}
                            >
                              <Trash2 className="h-4 w-4" />
                            </IconAction>
                          ) : null}
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}

const BOOLEAN_LABELS: Record<string, string> = {
  reasoning_as_content: "推理内容回退正文",
  strict_tool_args: "严格工具参数",
  native_early_tool_header: "工具调用提前显示",
  global_ide: "关闭 web 通道",
  models_list_ide: "模型列表包含 IDE",
  models_list_solo: "模型列表包含 SOLO",
  models_list_remote: "模型列表包含 Remote",
  models_list_work: "模型列表包含 Work",
  native_tools: "原生工具通道",
  native_v5: "V5 原生通道",
  prewarm_catalogs: "模型目录预热",
  fingerprint_clean: "请求指纹清洗",
  prefer_expiring_credits: "临期积分优先",
  refresh_device_info: "续期走设备签名",
  token_refresh_enabled: "令牌自动续期",
};

const BOOLEAN_HINTS: Record<string, string> = {
  reasoning_as_content: "仅返回推理时回退为正文",
  strict_tool_args: "按 schema 校验和修复工具参数",
  native_early_tool_header: "参数生成期间先显示工具名，避免这段完全空白；参数被截断时本轮按错误收尾，不会执行空参数",
  global_ide: "开启后只走 IDE / SOLO，remote / work 不可用；关闭它才启用 web 通道",
  models_list_ide: "关闭后 /v1/models 不返回 ide- 前缀的模型；手写 ide- 仍可调用",
  models_list_solo: "开启后 /v1/models 追加 solo- 前缀的 SOLO 模型（含独占的 auto 档）",
  models_list_remote: "开启后 /v1/models 追加 remote- 前缀的模型；关闭 web 通道时该项不可用",
  models_list_work: "开启后 /v1/models 追加 work- 前缀的模型；关闭 web 通道时该项不可用",
  native_tools: "工具走 /api/agent/v3 原生调用，失败自动退回文本通道",
  native_v5: "独立开关，默认关闭；开启后工具走 V5 增量通道，失败或大上下文自动回退 V3",
  prewarm_catalogs: "启动时预加载模型目录，首次打开更快（下次启动生效）",
  fingerprint_clean: "转发前把系统提示和工具描述里的第三方客户端名称改成中性说法，默认关闭；规则在下方调整",
  prefer_expiring_credits: "新对话优先挑选 14 天内有过期积分的账号，先花会作废的额度",
  refresh_device_info: "开启时续期走带设备签名的原生接口；反复失败可关闭改走旧接口",
  token_refresh_enabled: "关闭后所有账号都不再自动换新令牌；同一账号还在本地 Trae 等处登录时可关闭，避免互相顶掉（令牌过期后需重新导入）",
};

function NumberField({
  label,
  hint,
  value,
  onChange,
}: {
  label: string;
  hint?: string;
  value: unknown;
  onChange: (value: number) => void;
}) {
  // 输入框保留原始文本：受控回填成 Number 会把「0.」变成「0」，小数点打不进去
  const [text, setText] = useState(
    value === undefined || value === null ? "" : String(value),
  );
  const lastValue = useRef(value);
  useEffect(() => {
    if (value !== lastValue.current) {
      lastValue.current = value;
      setText(value === undefined || value === null ? "" : String(value));
    }
  }, [value]);
  const handle = (raw: string) => {
    const clean = raw.replace(/[^\d.-]/g, "");
    setText(clean);
    // 允许「0.」「-.」这类还没输完的中间状态，不往上抛
    if (
      clean === "" ||
      clean === "-" ||
      clean === "." ||
      clean === "-." ||
      clean.endsWith(".")
    ) {
      return;
    }
    const parsed = Number(clean);
    if (Number.isFinite(parsed)) {
      lastValue.current = parsed;
      onChange(parsed);
    }
  };
  return (
    <FormField label={label} hint={hint}>
      <Input
        inputMode="decimal"
        value={text}
        onChange={(event) => handle(event.target.value)}
      />
    </FormField>
  );
}

function TextField({
  label,
  hint,
  value,
  onChange,
}: {
  label: string;
  hint?: string;
  value: unknown;
  onChange: (value: string) => void;
}) {
  return (
    <FormField label={label} hint={hint}>
      <Input
        value={value === undefined || value === null ? "" : String(value)}
        onChange={(event) => onChange(event.target.value)}
      />
    </FormField>
  );
}

function TimeField({
  label,
  hint,
  value,
  onChange,
}: {
  label: string;
  hint?: string;
  value: unknown;
  onChange: (value: string) => void;
}) {
  return (
    <FormField label={label} hint={hint}>
      <Input
        type="time"
        value={value === undefined || value === null ? "" : String(value)}
        onChange={(event) => onChange(event.target.value)}
      />
    </FormField>
  );
}

const TIME_PART = /^([01]\d|2[0-3]):[0-5]\d$/;

/** 拆出多个时刻；返回 null 表示还有没写完整的项。 */
function splitTimes(value: string): string[] | null {
  const parts = value
    .trim()
    .split(/[,，;；\s]+/)
    .filter(Boolean);
  return parts.every((part) => TIME_PART.test(part)) ? parts : null;
}

function describeClock(epoch: number): string {
  const date = new Date(epoch * 1000);
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getMonth() + 1}/${date.getDate()} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function describeNext(job: MaintenanceJob, idle = "未设定"): string {
  if (job.running) return "进行中…";
  if (job.next_run) return describeClock(job.next_run);
  return idle;
}

function describeResult(job: MaintenanceJob): {
  time: string;
  ok: string;
  failed: string;
  skipped: string;
  failedCount: number;
} {
  const last = job.last;
  if (!last) {
    return { time: "未运行", ok: "—", failed: "—", skipped: "—", failedCount: 0 };
  }
  return {
    time: describeClock(last.finished),
    ok: String(last.ok),
    failed: String(last.failed),
    skipped: String(last.skipped),
    failedCount: last.failed,
  };
}

function MaintenanceStatusLines({ status }: { status?: MaintenanceStatus }) {
  if (!status) {
    return <p className="mt-4 text-xs text-muted">正在读取账号维护状态…</p>;
  }
  const { jobs, safety, endpoints, invalid_times: invalid } = status;
  const errors = [
    invalid.keepalive_time
      ? "账号保活时刻格式无效，任务已停用；请改成 HH:MM 或留空"
      : "",
    invalid.credit_refresh_times
      ? "积分刷新时刻格式无效，任务已停用；请写成 HH:MM，多个用逗号隔开"
      : "",
    invalid.catalog_refresh_time
      ? "模型目录刷新时刻格式无效，任务已停用；请改成 HH:MM 或留空"
      : "",
  ].filter(Boolean);
  const safetyJob: MaintenanceJob = {
    ...jobs.token,
    slots: ["hourly"],
    next_run: safety.next_run,
    running: false,
    last: safety.last,
  };
  const rows: { label: string; job: MaintenanceJob; idle?: string }[] = [
    { label: "令牌刷新", job: jobs.token, idle: "按到期时间" },
    { label: "令牌兜底", job: safetyJob },
    { label: "账号保活", job: jobs.keepalive },
    { label: "积分刷新", job: jobs.credits },
    { label: "模型目录", job: jobs.catalogs },
  ];
  return (
    <div className="mt-4">
      {errors.length ? (
        <div className="mb-3 space-y-1">
          {errors.map((text) => (
            <p key={text} className="text-xs text-danger">
              {text}
            </p>
          ))}
        </div>
      ) : null}
      <div className="overflow-hidden rounded-tile border border-border">
        {/* 一行放两件任务，五个任务加底部说明正好三行 */}
        <div className="grid lg:grid-cols-2">
          {rows.map(({ label, job, idle }, index) => {
            const result = describeResult(job);
            return (
              <div
                key={label}
                className={`flex items-center gap-3 px-4 py-2.5 ${
                  index >= 2 ? "border-t border-border" : ""
                } ${index % 2 === 0 ? "lg:border-r lg:border-border" : ""}`}
              >
                <span className="w-20 shrink-0 text-xs font-medium text-ink">
                  {label}
                </span>
                <span className="min-w-0 flex-1 text-xs text-muted tabular-nums">
                  <span className="block truncate">
                    下次 {describeNext(job, idle)}
                  </span>
                  <span className="block truncate">上次 {result.time}</span>
                </span>
                <span className="flex shrink-0 items-center gap-2.5 text-xs tabular-nums">
                  <span className={result.ok !== "0" ? "text-success" : "text-muted"}>
                    成功 {result.ok}
                  </span>
                  <span
                    className={
                      result.failedCount > 0 ? "text-danger" : "text-muted"
                    }
                  >
                    失败 {result.failed}
                  </span>
                  <span className="text-muted">跳过 {result.skipped}</span>
                </span>
              </div>
            );
          })}
          <div className="flex items-center px-4 py-2.5 text-xs text-muted border-t border-border lg:border-t">
            <span className="min-w-0 leading-relaxed">
              {status.catalog_account
                ? `模型目录由 ${status.catalog_account.label} 拉取；`
                : ""}
              令牌刷新接口 {endpoints.native} 原生 · {endpoints.legacy} 旧接口 ·{" "}
              {endpoints.unknown} 待判断
            </span>
          </div>
        </div>
      </div>
    </div>
  );
}

function ToggleRow({
  label,
  hint,
  checked,
  onChange,
  disabled = false,
}: {
  label: string;
  hint: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
}) {
  return (
    <div
      className={`flex items-center justify-between gap-3 rounded-tile border border-border bg-canvas px-3 py-2.5${
        disabled ? " opacity-50" : ""
      }`}
    >
      <div>
        <p className={`text-13 ${disabled ? "text-muted" : "text-ink"}`}>{label}</p>
        <p className="mt-0.5 text-xs text-muted">{hint}</p>
      </div>
      <Switch
        checked={checked}
        onCheckedChange={onChange}
        disabled={disabled}
        aria-disabled={disabled}
      />
    </div>
  );
}

function InfoTile({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="rounded-tile bg-canvas p-3">
      <p className="text-xs text-muted">{label}</p>
      <p className="mt-1 truncate text-13 font-medium text-ink">{value}</p>
    </div>
  );
}
