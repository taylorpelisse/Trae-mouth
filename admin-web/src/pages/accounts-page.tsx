import { useEffect, useMemo, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowLeftRight,
  CheckCircle2,
  CircleAlert,
  Coins,
  Download,
  FileJson,
  Fingerprint,
  FolderInput,
  FolderOutput,
  GripVertical,
  Keyboard,
  Layers,
  LoaderCircle,
  Pencil,
  Plus,
  Power,
  RefreshCw,
  ScrollText,
  Search,
  Trash2,
  UserRound,
} from "lucide-react";
import { toast } from "sonner";
import { apiDelete, apiGet, apiPatch, apiPost, queryString } from "../lib/api";
import type {
  Account,
  AccountPool,
  ApiKey,
  CheckinAutoStatus,
  CreditSummary,
} from "../lib/types";
import {
  daysUntil,
  formatNumber,
  formatRemaining,
  formatTime,
} from "../lib/format";
import { cn } from "../lib/cn";
import { describeAccountReason, extractErrorCode } from "../lib/error-codes";
import { Badge, Progress } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { CopyButton } from "../components/ui/copy-button";
import { StatusBadge } from "../components/ui/status-badge";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  SheetContent,
} from "../components/ui/dialog";
import { EmptyState, PageHeader } from "../components/ui/feedback";
import { Hint } from "../components/ui/hint";
import { IconAction } from "../components/ui/icon-action";
import { Input } from "../components/ui/input";
import { Label } from "../components/ui/label";
import { Switch } from "../components/ui/switch";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "../components/ui/select";
import { TableSkeleton } from "../components/ui/skeleton";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "../components/ui/tooltip";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "../components/ui/table";

type AccountList = { ok: boolean; accounts: Account[] };
type PoolList = { ok: boolean; pools: AccountPool[] };
type KeyList = { ok: boolean; keys: ApiKey[] };
// 积分接口按账号给出的那一行
type CreditRow = {
  account_id: string;
  balance: number | null;
  used_today?: number;
  /** 14 天内会过期的权益包 */
  expiring?: { name: string; remaining: number; expire_at: number }[];
};
type ImportCode = {
  ok: boolean;
  code: string;
  expires_at: number;
  relay: string;
  bundle_url: string;
  oneclick_url: string;
  command: string;
};

// 拖拽排序的视觉状态：dy 是被拖动行相对原位的位移，其余行按 to 让位
type AccountDragView = {
  id: string;
  from: number;
  to: number;
  dy: number;
  height: number;
};

// 名称列与操作列等宽，其余六列平分剩下的宽度。
// 固定布局表格不解析「百分比 ± 像素」的写法，这里只能用纯百分比。
const WIDE_COLUMN_WIDTH = "17.9%";
const SHARED_COLUMN_WIDTH = "10.7%";
const ACCOUNT_COLUMNS: { label: string; width?: string }[] = [
  { label: "名称", width: WIDE_COLUMN_WIDTH },
  { label: "权限", width: SHARED_COLUMN_WIDTH },
  { label: "备注", width: SHARED_COLUMN_WIDTH },
  { label: "UID", width: SHARED_COLUMN_WIDTH },
  { label: "状态", width: SHARED_COLUMN_WIDTH },
  { label: "积分余额", width: SHARED_COLUMN_WIDTH },
  { label: "有效期", width: SHARED_COLUMN_WIDTH },
  { label: "操作", width: WIDE_COLUMN_WIDTH },
];

const STATUS_OPTIONS = [
  { value: "all", label: "全部" },
  { value: "normal", label: "正常" },
  { value: "abnormal", label: "异常" },
  { value: "checkin_only", label: "仅签到" },
  { value: "disabled", label: "停用" },
  { value: "invalid", label: "失效" },
];

// 账号池下拉的三个固定选项；其余选项是各个池，值就是池 id
const POOL_ALL = "all";
const POOL_NONE = "none";
const POOL_NEW = "new";

function accountHealth(account: Account) {
  if (account.status === "disabled") {
    return {
      key: "disabled",
      label: "停用",
      detail: describeAccountReason(account.status_reason) || "已停用",
      tone: "pending" as const,
    };
  }
  if (account.status === "cooldown") {
    // 原因里带状态码（HTTP 429 / HTTP 502 / code 4001 …）：直接显示在状态上，
    // 不打开详情也能区分是哪类异常。
    const reason = account.status_reason || "";
    const code = extractErrorCode(reason);
    return {
      key: "abnormal",
      label: code ? `异常（${code}）` : "异常",
      detail: describeAccountReason(reason) || "风控/配额冷却",
      tone: "warning" as const,
    };
  }
  if (account.status === "relogin_required" || account.status === "invalid") {
    return {
      key: "invalid",
      label: "失效",
      detail: describeAccountReason(account.status_reason) || "需要重新登录",
      tone: "danger" as const,
    };
  }
  // 请求 / 上游 / 模型输出类失败不改账号状态：last_error 只作详情，
  // 不把健康账号表面成「异常」。
  return {
    key: "normal",
    label: "正常",
    detail: describeAccountReason(account.last_error) || account.last_error || "可用",
    tone: "success" as const,
  };
}

function AccountValidity({ account }: { account: Account }) {
  const days = daysUntil(account.token_expires_at);
  if (days === null) {
    return <span className="text-muted">—</span>;
  }
  const expired = days <= 0;
  const warning = !expired && days <= 7;
  const remaining = formatRemaining(account.token_expires_at);
  return (
    <div className="mx-auto w-28 whitespace-nowrap text-center">
      <p className={`text-xs ${expired ? "text-danger" : warning ? "text-warning" : "text-ink"}`}>
        {expired ? "已过期" : remaining}
      </p>
      <Progress
        value={Math.min(100, Math.max(0, (days / 14) * 100))}
        className="mt-1"
        indicatorClassName={expired ? "bg-danger" : warning ? "bg-warning" : "bg-success"}
      />
    </div>
  );
}

/** 距到期多久：1 天内按小时，更久按天，不带空格。 */
function describeExpiry(expireAt: number): string {
  const seconds = expireAt - Date.now() / 1000;
  if (seconds <= 0) return "已过期";
  const hours = Math.floor(seconds / 3600);
  if (hours < 1) return "不到1小时";
  if (hours < 24) return `${hours}小时`;
  return `${Math.floor(hours / 24)}天`;
}

export function AccountsPage() {
  const queryClient = useQueryClient();
  const [search, setSearch] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");
  const [poolFilter, setPoolFilter] = useState(POOL_ALL);
  const [newPoolOpen, setNewPoolOpen] = useState(false);
  const [poolDataOpen, setPoolDataOpen] = useState(false);
  const [deviceOpen, setDeviceOpen] = useState(false);
  const [moving, setMoving] = useState<Account | null>(null);
  const [addOpen, setAddOpen] = useState(false);
  const [exportOpen, setExportOpen] = useState(false);
  const [detail, setDetail] = useState<Account | null>(null);
  const [editing, setEditing] = useState<Account | null>(null);
  const [deleting, setDeleting] = useState<Account | null>(null);
  const [powerFor, setPowerFor] = useState<Account | null>(null);
  const [modelOnly, setModelOnly] = useState(true);
  const [checkinOpen, setCheckinOpen] = useState(false);
  const [logsFor, setLogsFor] = useState<Account | null>(null);
  const [dragView, setDragView] = useState<AccountDragView | null>(null);
  const rowRefs = useRef(new Map<string, HTMLTableRowElement>());
  // 长按计时与 window 监听器的清理入口，组件卸载时兜底
  const pressCleanup = useRef<(() => void) | null>(null);

  useEffect(() => () => pressCleanup.current?.(), []);

  const accountsQuery = useQuery({
    queryKey: ["admin", "accounts"],
    queryFn: () => apiGet<AccountList>("/accounts"),
    refetchInterval: 30_000,
  });
  const creditsQuery = useQuery({
    queryKey: ["admin", "credits"],
    queryFn: () =>
      apiGet<
        CreditSummary & {
          refreshing?: boolean;
          accounts?: {
            account_id: string;
            balance: number;
            plan?: string;
            /** 14 天内会过期的权益包，按到期时间升序 */
            expiring?: { name: string; remaining: number; expire_at: number }[];
          }[];
        }
      >(
        "/credits",
        { silent: true },
      ),
    // 后台刷新进行中时加快轮询，结果出来得更快；空闲时保持 60 秒
    refetchInterval: (query) =>
      query.state.data?.refreshing ? 2_000 : 60_000,
  });
  const poolsQuery = useQuery({
    queryKey: ["admin", "pools"],
    queryFn: () => apiGet<PoolList>("/pools"),
    refetchInterval: 60_000,
  });
  const detailQuery = useQuery({
    queryKey: ["admin", "account-detail", detail?.id],
    queryFn: () =>
      apiGet<{
        ok: boolean;
        account: Account;
        device: Record<string, unknown> | null;
      }>(`/accounts/${detail?.id}`, { silent: true }),
    enabled: Boolean(detail?.id),
    staleTime: 10_000,
  });

  const accounts = accountsQuery.data?.accounts ?? [];
  const pools = poolsQuery.data?.pools ?? [];
  const poolNames = new Map(pools.map((pool) => [pool.id, pool.name]));
  // 选了具体的池：列表只看这个池，新添加的账号也进这个池
  const selectedPoolId =
    poolFilter === POOL_ALL || poolFilter === POOL_NONE ? "" : poolFilter;
  const credits = new Map(
    (creditsQuery.data?.accounts ?? []).map((item) => [item.account_id, item.balance]),
  );
  const creditPlans = new Map(
    (creditsQuery.data?.accounts ?? [])
      .filter((item) => item.plan)
      .map((item) => [item.account_id, item.plan as string]),
  );
  const expiringCredits = new Map(
    (creditsQuery.data?.accounts ?? [])
      .filter((item) => item.expiring?.length)
      .map((item) => [item.account_id, item.expiring ?? []]),
  );
  const powerDisabled = Boolean(
    powerFor &&
      (powerFor.status === "disabled" ||
        powerFor.model_requests_enabled === false),
  );
  const deviceInfo = (detailQuery.data?.device ?? {}) as Record<string, unknown>;
  const memoryMb = Math.round(Number(deviceInfo.memory || 0) / 1024 / 1024);
  const cpuText =
    [deviceInfo.cpu_brand, deviceInfo.cpu_model].filter(Boolean).join(" ") ||
    String(deviceInfo.cpu || "—");

  const filtered = useMemo(() => {
    const term = search.trim().toLowerCase();
    return accounts.filter((account) => {
      if (term) {
        const haystack = [
          account.label,
          account.username,
          account.user_id,
          account.id,
        ]
          .join(" ")
          .toLowerCase();
        if (!haystack.includes(term)) return false;
      }
      if (statusFilter === "checkin_only") {
        if (
          accountHealth(account).key !== "normal" ||
          account.model_requests_enabled !== false
        ) {
          return false;
        }
      } else if (
        statusFilter !== "all" &&
        accountHealth(account).key !== statusFilter
      ) {
        return false;
      }
      if (poolFilter === POOL_NONE) {
        if (account.pool_id) return false;
      } else if (selectedPoolId && account.pool_id !== selectedPoolId) {
        return false;
      }
      return true;
    });
  }, [accounts, search, statusFilter, poolFilter, selectedPoolId]);

  // 搜索或筛选生效时列表不是完整顺序，不开放拖动
  const sortable =
    !search.trim() && statusFilter === "all" && poolFilter === POOL_ALL;

  const reorderAccounts = useMutation({
    mutationFn: (ids: string[]) => apiPost("/accounts/order", { ids }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin", "accounts"] });
    },
    onError: (error: Error) => {
      toast.error(error.message);
      queryClient.invalidateQueries({ queryKey: ["admin", "accounts"] });
    },
  });

  // 长按 260ms 激活拖动；激活前位移超过 8px 视为滚动，取消长按
  function beginSort(event: React.PointerEvent<HTMLButtonElement>, accountId: string) {
    if (!sortable || filtered.length < 2) return;
    if (event.pointerType === "mouse" && event.button !== 0) return;
    event.preventDefault();
    pressCleanup.current?.();
    // 多指同时按到两行时，丢弃上一段拖拽的视觉状态
    setDragView(null);

    const from = filtered.findIndex((item) => item.id === accountId);
    if (from < 0) return;
    const pointerId = event.pointerId;
    const handle = event.currentTarget;
    const startX = event.clientX;
    const startY = event.clientY;
    let timer = 0;
    let active = false;
    let dy = 0;
    let to = from;
    let metrics: { tops: number[]; heights: number[] } | null = null;

    function cleanup() {
      window.clearTimeout(timer);
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onCancel);
      document.body.classList.remove("account-sorting");
      // 指针移出窗口再松手也能收到 pointerup
      if (handle.hasPointerCapture(pointerId)) {
        handle.releasePointerCapture(pointerId);
      }
      if (pressCleanup.current === cleanup) pressCleanup.current = null;
    }

    function activate() {
      const rows = filtered.map((item) => rowRefs.current.get(item.id));
      if (rows.some((row) => !row)) return;
      const rects = (rows as HTMLTableRowElement[]).map((row) =>
        row.getBoundingClientRect(),
      );
      metrics = {
        tops: rects.map((rect) => rect.top),
        heights: rects.map((rect) => rect.height),
      };
      active = true;
      document.body.classList.add("account-sorting");
      setDragView({
        id: accountId,
        from,
        to: from,
        dy: 0,
        height: rects[from].height,
      });
    }

    function onMove(moveEvent: PointerEvent) {
      if (moveEvent.pointerId !== pointerId) return;
      if (!active) {
        if (
          Math.abs(moveEvent.clientY - startY) > 8 ||
          Math.abs(moveEvent.clientX - startX) > 8
        ) {
          cleanup();
        }
        return;
      }
      if (!metrics) return;
      moveEvent.preventDefault();
      dy = moveEvent.clientY - startY;
      const center = metrics.tops[from] + metrics.heights[from] / 2 + dy;
      to = from;
      while (
        to < metrics.tops.length - 1 &&
        center > metrics.tops[to + 1] + metrics.heights[to + 1] / 2
      ) {
        to += 1;
      }
      while (to > 0 && center < metrics.tops[to - 1] + metrics.heights[to - 1] / 2) {
        to -= 1;
      }
      setDragView({ id: accountId, from, to, dy, height: metrics.heights[from] });
    }

    function onUp(upEvent: PointerEvent) {
      if (upEvent.pointerId !== pointerId) return;
      const target = to;
      const commit = active && to !== from;
      cleanup();
      if (!commit) {
        setDragView(null);
        return;
      }
      finishSort(accountId, from, target);
    }

    function onCancel(cancelEvent: PointerEvent) {
      if (cancelEvent.pointerId !== pointerId) return;
      cleanup();
      setDragView(null);
    }

    pressCleanup.current = cleanup;
    try {
      handle.setPointerCapture(pointerId);
    } catch {
      // 指针已失效时忽略，仍然靠 window 监听兜底
    }
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onCancel);
    timer = window.setTimeout(activate, 260);
  }

  // 落位：先按新顺序改本地缓存，再补一段反位移动画，最后写回后端
  function finishSort(accountId: string, from: number, to: number) {
    const ids = filtered.map((item) => item.id);
    if (from < 0 || from >= ids.length) {
      setDragView(null);
      return;
    }
    const next = [...ids];
    const [moved] = next.splice(from, 1);
    next.splice(to, 0, moved);

    const row = rowRefs.current.get(accountId);
    const first = row?.getBoundingClientRect();
    flushSync(() => {
      setDragView(null);
      queryClient.setQueryData<AccountList>(["admin", "accounts"], (current) => {
        if (!current) return current;
        const byId = new Map(current.accounts.map((item) => [item.id, item]));
        const ordered = next
          .map((id) => byId.get(id))
          .filter((item): item is Account => Boolean(item));
        // 旧快照里没参与排序的账号（比如刚被导入）保持原顺序接在后面
        const untouched = current.accounts.filter((item) => !next.includes(item.id));
        return { ...current, accounts: [...ordered, ...untouched] };
      });
    });
    if (row && first) {
      const delta = first.top - row.getBoundingClientRect().top;
      if (delta) {
        row.style.transition = "none";
        row.style.transform = `translateY(${delta}px)`;
        row.style.position = "relative";
        row.style.zIndex = "20";
        window.requestAnimationFrame(() => {
          row.style.transition = "transform 200ms cubic-bezier(0.22, 1, 0.36, 1)";
          row.style.transform = "";
          window.setTimeout(() => {
            row.style.transition = "";
            row.style.position = "";
            row.style.zIndex = "";
          }, 220);
        });
      }
    }
    reorderAccounts.mutate(next);
  }

  // 两个批量刷新都在后台按错峰间隔进行，这里只提示已开始，列表会定时自动刷新
  // 两个批量刷新跟随左上角选中的池：全部账号、未分组或某个池
  const refreshScope = poolFilter === POOL_NONE ? "none" : selectedPoolId;
  const refreshTarget =
    poolFilter === POOL_NONE
      ? "未分组账号"
      : poolNames.get(selectedPoolId)
        ? `「${poolNames.get(selectedPoolId)}」`
        : "";
  const refreshCredits = useMutation({
    mutationFn: () =>
      apiPost(
        refreshScope
          ? `/credits?refresh=1&pool_id=${encodeURIComponent(refreshScope)}`
          : "/credits?refresh=1",
      ),
    onSuccess: () => {
      toast.success(
        `已开始刷新${refreshTarget ? `${refreshTarget}的` : ""}积分，按错峰间隔在后台进行，稍后自动更新`,
      );
      queryClient.invalidateQueries({ queryKey: ["admin", "credits"] });
    },
    onError: (error: Error) => toast.error(error.message),
  });
  const refreshAccountCredits = useMutation({
    mutationFn: (account: Account) =>
      apiPost(`/credits?refresh=1&account_id=${encodeURIComponent(account.id)}`),
    onSuccess: (_, account) => {
      const name = account.username || account.label || account.id;
      toast.success(`已开始刷新「${name}」的积分，稍后自动更新`);
      queryClient.invalidateQueries({ queryKey: ["admin", "credits"] });
    },
    onError: (error: Error) => toast.error(error.message),
  });
  const refreshAll = useMutation({
    mutationFn: () =>
      apiPost(
        refreshScope
          ? `/accounts/refresh-all?pool_id=${encodeURIComponent(refreshScope)}`
          : "/accounts/refresh-all",
      ),
    onSuccess: () => {
      toast.success(
        `已开始刷新${refreshTarget ? `${refreshTarget}的` : ""}令牌、资料和积分，按错峰间隔在后台进行`,
      );
      queryClient.invalidateQueries({ queryKey: ["admin", "accounts"] });
    },
    onError: (error: Error) => toast.error(error.message),
  });

  const toggleStatus = useMutation({
    mutationFn: ({
      account,
      disable,
      modelOnly,
    }: {
      account: Account;
      disable: boolean;
      modelOnly: boolean;
    }) =>
      apiPatch(
        `/accounts/${account.id}`,
        !disable
          ? { disabled: false, model_requests_enabled: true }
          : modelOnly
            // 只停模型请求：账号保持启用，签到、续期与积分照常
            ? { model_requests_enabled: false }
            : { disabled: true },
      ),
    onSuccess: (_, { disable, modelOnly }) => {
      toast.success(
        !disable
          ? "账号已启用"
          : modelOnly
            ? "已停用模型请求，签到继续"
            : "账号已停用",
      );
      setPowerFor(null);
      queryClient.invalidateQueries({ queryKey: ["admin", "accounts"] });
    },
    onError: (error: Error) => toast.error(error.message),
  });
  const refreshToken = useMutation({
    mutationFn: (account: Account) =>
      apiPost<{ ok?: boolean; skipped?: boolean; message?: string }>(
        `/accounts/${account.id}/refresh`,
      ),
    onSuccess: (data) => {
      if (data?.skipped) {
        toast.info(
          data.message === "token refresh disabled"
            ? "令牌续期已关闭，未刷新"
            : data.message || "已跳过刷新",
        );
      } else {
        toast.success("令牌已刷新");
      }
      queryClient.invalidateQueries({ queryKey: ["admin", "accounts"] });
    },
    onError: (error: Error) => toast.error(error.message),
  });
  const deleteAccount = useMutation({
    mutationFn: (account: Account) => apiDelete(`/accounts/${account.id}`),
    onSuccess: () => {
      toast.success("账号已删除");
      setDeleting(null);
      queryClient.invalidateQueries({ queryKey: ["admin", "accounts"] });
    },
    onError: (error: Error) => toast.error(error.message),
  });

  return (
    <>
      <PageHeader
        title="账号"
        description="管理 Trae Mouth 使用的 Trae 账号，状态每 30 秒刷新"
        actions={
          <>
            <Button variant="outline" onClick={() => setPoolDataOpen(true)}>
              <Layers className="h-4 w-4" />
              池子数据
            </Button>
            <Hint label={refreshTarget ? `只刷新${refreshTarget}` : "刷新全部账号"}>
              <Button
                variant="outline"
                disabled={refreshCredits.isPending}
                onClick={() => refreshCredits.mutate()}
              >
                <RefreshCw className={cn("h-4 w-4", refreshCredits.isPending && "animate-spin")} />
                刷新积分
              </Button>
            </Hint>
            <Hint label={refreshTarget ? `只刷新${refreshTarget}` : "刷新全部账号"}>
              <Button
                variant="outline"
                disabled={refreshAll.isPending}
                onClick={() => refreshAll.mutate()}
              >
                <RefreshCw className={cn("h-4 w-4", refreshAll.isPending && "animate-spin")} />
                刷新令牌
              </Button>
            </Hint>
            <Button variant="outline" onClick={() => setCheckinOpen(true)}>
              <CheckCircle2 className="h-4 w-4" />
              每日签到
            </Button>
            <Button variant="outline" onClick={() => setDeviceOpen(true)}>
              <Fingerprint className="h-4 w-4" />
              设备注册
            </Button>
            <Button onClick={() => setAddOpen(true)}>
              <ArrowLeftRight className="h-4 w-4" />
              账号出入
            </Button>
          </>
        }
      />

      <div className="mb-4 flex flex-wrap items-center gap-3">
        <Select
          value={poolFilter}
          onValueChange={(value) => {
            // 「新增池子」不是筛选项：选它只弹新建框，当前筛选不变。
            // 下拉带着 110ms 收起动画，等它收完、焦点回到触发器之后再弹窗，
            // 否则弹窗会把它当成「点到外面」而立刻关掉
            if (value === POOL_NEW) {
              window.setTimeout(() => setNewPoolOpen(true), 250);
              return;
            }
            setPoolFilter(value);
          }}
        >
          <SelectTrigger className="w-40" aria-label="账号池">
            <SelectValue placeholder="账号池" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={POOL_ALL}>全部账号</SelectItem>
            <SelectItem value={POOL_NONE}>未分组</SelectItem>
            {pools.map((pool) => (
              <SelectItem key={pool.id} value={pool.id}>
                {pool.name}
              </SelectItem>
            ))}
            {/* 加号放在左侧图标列，和选中项的对勾同一位置。这里的图标会被包进
                文字层，拿不到 flex 的自动居中，所以要显式居中 */}
            <SelectItem value={POOL_NEW} className="text-accent">
              <span className="absolute left-2 top-1/2 flex h-3.5 w-3.5 -translate-y-1/2 items-center justify-center">
                <Plus className="h-3.5 w-3.5" />
              </span>
              新增池子
            </SelectItem>
          </SelectContent>
        </Select>
        <div className="relative w-64">
          <Search className="absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted" />
          <Input
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="搜索名称 / 备注 / UID"
            aria-label="搜索账号"
            className="pl-9"
          />
        </div>
        <Select value={statusFilter} onValueChange={setStatusFilter}>
          <SelectTrigger className="w-36" aria-label="状态筛选">
            <SelectValue placeholder="状态" />
          </SelectTrigger>
          <SelectContent>
            {STATUS_OPTIONS.map((option) => (
              <SelectItem key={option.value} value={option.value}>
                {option.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <p className="ml-auto text-13 text-muted">共 {filtered.length} 个账号</p>
      </div>

      {accountsQuery.isLoading ? (
        <TableSkeleton columns={8} />
      ) : filtered.length === 0 ? (
        <EmptyState
          title={accounts.length ? "没有匹配的账号" : "暂无账号"}
          description={
            accounts.length
              ? "调整搜索词或状态筛选后重试。"
              : "通过「账号出入」添加或导出账号。"
          }
          action={
            accounts.length ? undefined : (
              <Button onClick={() => setAddOpen(true)}>
                <ArrowLeftRight className="h-4 w-4" />
                账号出入
              </Button>
            )
          }
        />
      ) : (
        <div className="overflow-hidden rounded-card border border-border bg-card">
          <Table className="table-fixed">
            <TableHeader>
              <TableRow>
                {ACCOUNT_COLUMNS.map((column) => (
                  <TableHead
                    key={column.label}
                    className="text-center"
                    style={column.width ? { width: column.width } : undefined}
                  >
                    {column.label}
                  </TableHead>
                ))}
              </TableRow>
            </TableHeader>
            <TableBody>
              {filtered.map((account, index) => {
                const health = accountHealth(account);
                const plan = account.plan || creditPlans.get(account.id) || "";
                const dragging = dragView?.id === account.id;
                const powerOff =
                  account.status === "disabled" ||
                  account.model_requests_enabled === false;
                let shift = 0;
                if (dragView && !dragging) {
                  if (index > dragView.from && index <= dragView.to) {
                    shift = -dragView.height;
                  } else if (index < dragView.from && index >= dragView.to) {
                    shift = dragView.height;
                  }
                }
                return (
                  <TableRow
                    key={account.id}
                    ref={(node) => {
                      if (node) rowRefs.current.set(account.id, node);
                      else rowRefs.current.delete(account.id);
                    }}
                    className={cn(
                      dragging && "relative z-20 bg-card shadow-lg hover:bg-card",
                      dragView && !dragging && "transition-transform duration-150 ease-out",
                    )}
                    style={
                      dragging && dragView
                        ? { transform: `translateY(${dragView.dy}px)` }
                        : shift
                          ? { transform: `translateY(${shift}px)` }
                          : undefined
                    }
                  >
                    <TableCell className="text-center font-medium text-ink">
                      {account.username || account.label || "未命名"}
                      {account.pool_id && poolFilter === POOL_ALL ? (
                        <span className="mt-0.5 block text-xs font-normal text-muted">
                          {poolNames.get(account.pool_id) ?? ""}
                        </span>
                      ) : null}
                    </TableCell>
                    <TableCell className="text-center">
                      {plan ? (
                        <Badge
                          variant={plan.toLowerCase() === "free" ? "muted" : "accent"}
                        >
                          {plan}
                        </Badge>
                      ) : (
                        "—"
                      )}
                    </TableCell>
                    <TableCell className="max-w-[120px] truncate text-center text-muted">
                      {account.note || "—"}
                    </TableCell>
                    <TableCell className="truncate text-center font-mono text-xs text-muted">
                      {account.user_id || account.id}
                    </TableCell>
                    <TableCell className="text-center">
                      <span className="inline-flex items-center justify-center gap-1.5">
                        <Hint label={health.detail}>
                          <span className="inline-flex items-center gap-1.5">
                            <span
                              className={cn(
                                "h-1.5 w-1.5 rounded-full",
                                health.tone === "success"
                                  ? "bg-success"
                                  : health.tone === "warning"
                                    ? "bg-warning"
                                    : health.tone === "danger"
                                      ? "bg-danger"
                                      : "bg-muted",
                              )}
                            />
                            {health.label}
                            {account.status !== "disabled" &&
                            account.model_requests_enabled === false ? (
                              <span className="text-muted">·仅签到</span>
                            ) : null}
                          </span>
                        </Hint>
                        {account.detached_models?.length ? (
                          <TooltipProvider delayDuration={100}>
                            <Tooltip>
                              <TooltipTrigger asChild>
                                <button
                                  type="button"
                                  aria-label="模型限流"
                                  className="text-warning transition-colors hover:text-danger"
                                >
                                  <CircleAlert className="h-3.5 w-3.5" />
                                </button>
                              </TooltipTrigger>
                              <TooltipContent
                                side="left"
                                className="rounded-card px-3.5 py-3"
                              >
                                <p className="text-xs font-medium text-ink">
                                  模型限流
                                </p>
                                <ul className="mt-2 flex flex-col gap-1.5 text-xs text-muted">
                                  {(account.detached_models ?? []).map((model) => (
                                    <li key={model}>{model}</li>
                                  ))}
                                </ul>
                              </TooltipContent>
                            </Tooltip>
                          </TooltipProvider>
                        ) : null}
                      </span>
                    </TableCell>
                    <TableCell className="text-center tabular-nums">
                      {credits.has(account.id) ? (
                        <span className="inline-flex items-center justify-center gap-1">
                          {formatNumber(credits.get(account.id))}
                          {expiringCredits.get(account.id)?.length ? (
                            <TooltipProvider delayDuration={100}>
                              <Tooltip>
                                <TooltipTrigger asChild>
                                  <button
                                    type="button"
                                    aria-label="14 天内过期的积分"
                                    className="text-warning transition-colors hover:text-danger"
                                  >
                                    <CircleAlert className="h-3.5 w-3.5" />
                                  </button>
                                </TooltipTrigger>
                                <TooltipContent
                                  side="left"
                                  className="rounded-card px-3.5 py-3"
                                >
                                  <p className="text-xs font-medium text-ink">
                                    临期积分
                                  </p>
                                  <ul className="mt-2 flex flex-col gap-1.5 text-xs text-muted tabular-nums">
                                    {(expiringCredits.get(account.id) ?? []).map((item) => (
                                      <li key={`${item.name}-${item.expire_at}`}>
                                        {describeExpiry(item.expire_at)}·
                                        {formatNumber(item.remaining)}
                                      </li>
                                    ))}
                                  </ul>
                                </TooltipContent>
                              </Tooltip>
                            </TooltipProvider>
                          ) : null}
                        </span>
                      ) : (
                        "—"
                      )}
                    </TableCell>
                    <TableCell>
                      <AccountValidity account={account} />
                    </TableCell>
                    <TableCell>
                      <div className="flex items-center justify-center gap-1">
                        <IconAction
                          label={
                            sortable
                              ? "长按拖动排序"
                              : "清除搜索与筛选后可拖动排序"
                          }
                          className={cn(
                            "touch-none select-none",
                            sortable
                              ? "cursor-grab active:cursor-grabbing"
                              : "cursor-not-allowed opacity-40",
                            dragging && "text-accent",
                          )}
                          onPointerDown={(event) => beginSort(event, account.id)}
                        >
                          <GripVertical className="h-4 w-4" />
                        </IconAction>
                        <IconAction
                          label="详情"
                          onClick={() => setDetail(account)}
                        >
                          <UserRound className="h-4 w-4" />
                        </IconAction>
                        <IconAction
                          label="账号日志"
                          onClick={() => setLogsFor(account)}
                        >
                          <ScrollText className="h-4 w-4" />
                        </IconAction>
                        <IconAction label="编辑备注" onClick={() => setEditing(account)}>
                          <Pencil className="h-4 w-4" />
                        </IconAction>
                        <IconAction label="移动账号池" onClick={() => setMoving(account)}>
                          <FolderOutput className="h-4 w-4" />
                        </IconAction>
                        <IconAction
                          label={powerOff ? "启用账号" : "停用账号"}
                          className={
                            powerOff
                              ? "text-warning hover:text-warning"
                              : undefined
                          }
                          onClick={() => {
                            setModelOnly(true);
                            setPowerFor(account);
                          }}
                        >
                          <Power className="h-4 w-4" />
                        </IconAction>
                        <IconAction
                          label="刷新积分"
                          disabled={
                            refreshAccountCredits.isPending &&
                            refreshAccountCredits.variables?.id === account.id
                          }
                          onClick={() => refreshAccountCredits.mutate(account)}
                        >
                          <Coins className="h-4 w-4" />
                        </IconAction>
                        <IconAction
                          label="刷新令牌"
                          disabled={!account.has_refresh_token || refreshToken.isPending}
                          onClick={() => refreshToken.mutate(account)}
                        >
                          <RefreshCw className="h-4 w-4" />
                        </IconAction>
                        <IconAction
                          label="删除账号"
                          className="text-danger hover:text-danger"
                          onClick={() => setDeleting(account)}
                        >
                          <Trash2 className="h-4 w-4" />
                        </IconAction>
                      </div>
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </div>
      )}

      <DeviceRegisterDialog
        open={deviceOpen}
        onOpenChange={setDeviceOpen}
      />

      <AddAccountDialog
        open={addOpen}
        onOpenChange={setAddOpen}
        accounts={accounts}
        poolId={selectedPoolId}
        poolName={poolNames.get(selectedPoolId) ?? ""}
        onAdded={() => {
          queryClient.invalidateQueries({ queryKey: ["admin", "accounts"] });
          queryClient.invalidateQueries({ queryKey: ["admin", "pools"] });
          setAddOpen(false);
        }}
        onExport={() => setExportOpen(true)}
        exportOpen={exportOpen}
      />

      <ExportAccountsDialog
        open={exportOpen}
        onOpenChange={setExportOpen}
        accounts={accounts}
        pools={pools}
        onExported={(result) => {
          queryClient.invalidateQueries({ queryKey: ["admin", "accounts"] });
          queryClient.invalidateQueries({ queryKey: ["admin", "pools"] });
          if (result.disabled > 0) {
            queryClient.invalidateQueries({ queryKey: ["admin", "credits"] });
          }
        }}
      />

      <PoolDataDialog
        open={poolDataOpen}
        onOpenChange={setPoolDataOpen}
        accounts={accounts}
        pools={pools}
        credits={(creditsQuery.data?.accounts ?? []) as CreditRow[]}
      />

      <NewPoolDialog
        open={newPoolOpen}
        onOpenChange={setNewPoolOpen}
        onCreated={(poolId: string) => {
          setPoolFilter(poolId);
          queryClient.invalidateQueries({ queryKey: ["admin", "pools"] });
        }}
      />

      <MovePoolDialog
        account={moving}
        pools={pools}
        onClose={() => setMoving(null)}
        onSaved={() => {
          setMoving(null);
          queryClient.invalidateQueries({ queryKey: ["admin", "accounts"] });
          queryClient.invalidateQueries({ queryKey: ["admin", "pools"] });
        }}
      />

      <Dialog open={Boolean(detail)} onOpenChange={(open) => !open && setDetail(null)}>
        <SheetContent>
          {detail ? (
            <>
              <DialogHeader>
                <DialogTitle>{detail.username || detail.label || "账号详情"}</DialogTitle>
                <DialogDescription>
                  仅展示公开字段；token 与设备私钥不下发到前端
                </DialogDescription>
              </DialogHeader>
              <dl className="mt-6 divide-y divide-border/70 text-13">
                {[
                  ["ID", detail.id],
                  ["名称", detail.username || "—"],
                  ["备注", detail.note || "—"],
                  ["UID", detail.user_id || "—"],
                  ["版本", detail.edition || "—"],
                  ["Host", detail.host || "—"],
                  ["Plan", detail.plan || "—"],
                  ["状态", accountHealth(detail).label],
                  ["状态原因", describeAccountReason(detail.status_reason) || "—"],
                  ["并发限制", String(detail.concurrency_limit)],
                  ["token 有效期", formatTime(detail.token_expires_at)],
                  ["refresh 有效期", formatTime(detail.refresh_expires_at)],
                  ["最近使用", formatTime(detail.last_used_at)],
                  ["最近刷新", formatTime(detail.last_refreshed_at)],
                  ["refresh token", detail.has_refresh_token ? "已保存" : "缺失"],
                  ["最近错误", describeAccountReason(detail.last_error) || "—"],
                ].map(([label, value]) => (
                  <div key={String(label)} className="flex items-start justify-between gap-4 py-2.5">
                    <dt className="shrink-0 text-muted">{label}</dt>
                    <dd className="break-all text-right text-ink">{value}</dd>
                  </div>
                ))}
              </dl>
              <div className="mt-6 border-t border-border pt-4">
                <h3 className="text-13 font-medium text-ink">模拟设备信息</h3>
                <dl className="mt-2 divide-y divide-border/70 text-13">
                  {[
                    ["设备名称", deviceInfo.device_name || "—"],
                    ["设备型号", deviceInfo.device_model || "—"],
                    ["设备厂商", deviceInfo.device_manufacturer || "—"],
                    ["设备 ID", deviceInfo.device_id || "—"],
                    ["Machine ID", deviceInfo.machine_id || "—"],
                    ["设备类型", deviceInfo.device_type || "—"],
                    ["平台", deviceInfo.platform || "—"],
                    ["平台码", deviceInfo.platform_code || "—"],
                    ["操作系统", deviceInfo.os_name || "—"],
                    ["OS 版本", deviceInfo.os_version || "—"],
                    ["内核", deviceInfo.os_kernel || "—"],
                    ["CPU", cpuText],
                    ["CPU 核心", String(deviceInfo.cpu_count || "—")],
                    [
                      "内存",
                      memoryMb ? `${(memoryMb / 1024).toFixed(0)} GB` : "—",
                    ],
                    [
                      "屏幕",
                      deviceInfo.screen_width && deviceInfo.screen_height
                        ? `${deviceInfo.screen_width} x ${deviceInfo.screen_height}`
                        : "—",
                    ],
                    ["语言", deviceInfo.language || "—"],
                    ["应用版本", deviceInfo.app_version || "—"],
                    ["设备公钥", deviceInfo.public_key ? "已生成" : "缺失"],
                  ].map(([label, value]) => (
                    <div
                      key={String(label)}
                      className="flex items-start justify-between gap-4 py-2.5"
                    >
                      <dt className="shrink-0 text-muted">{String(label)}</dt>
                      <dd className="break-all text-right text-ink">{String(value)}</dd>
                    </div>
                  ))}
                </dl>
              </div>
            </>
          ) : null}
        </SheetContent>
      </Dialog>

      <EditAccountDialog
        account={editing}
        onClose={() => setEditing(null)}
        onSaved={() => {
          setEditing(null);
          queryClient.invalidateQueries({ queryKey: ["admin", "accounts"] });
        }}
      />

      <Dialog open={Boolean(deleting)} onOpenChange={(open) => !open && setDeleting(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>删除账号</DialogTitle>
            <DialogDescription>
              确认删除「{deleting?.username || deleting?.label || deleting?.id}」？
              该操作不可撤销，账号的 token 与设备信息会一并移除。
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDeleting(null)}>
              取消
            </Button>
            <Button
              variant="danger"
              disabled={deleteAccount.isPending}
              onClick={() => deleting && deleteAccount.mutate(deleting)}
            >
              确认删除
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={Boolean(powerFor)} onOpenChange={(open) => !open && setPowerFor(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{powerDisabled ? "启用账号" : "停用账号"}</DialogTitle>
            <DialogDescription>
              {powerDisabled
                ? `启用「${powerFor?.username || powerFor?.label || powerFor?.id || ""}」后恢复参与模型请求，签到与令牌刷新照常。`
                : `停用「${powerFor?.username || powerFor?.label || powerFor?.id || ""}」后不再参与模型请求。`}
            </DialogDescription>
          </DialogHeader>
          {powerDisabled ? null : (
            <div className="flex items-start justify-between gap-4 rounded-tile border border-border bg-canvas px-3 py-2.5">
              <div className="min-w-0">
                <p className="text-13 text-ink">仅停用账号模型请求</p>
                <p className="mt-0.5 text-xs text-muted">
                  开启后只停模型请求，签到、令牌刷新与积分照常；关闭则账号完全停用。
                </p>
              </div>
              <Switch
                checked={modelOnly}
                onCheckedChange={setModelOnly}
                aria-label="仅停用账号模型请求"
              />
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setPowerFor(null)}>
              取消
            </Button>
            <Button
              variant={powerDisabled ? "default" : "danger"}
              disabled={toggleStatus.isPending}
              onClick={() =>
                powerFor &&
                toggleStatus.mutate({
                  account: powerFor,
                  disable: !powerDisabled,
                  modelOnly,
                })
              }
            >
              {powerDisabled ? "启用" : "停用"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AccountLogsDialog account={logsFor} onClose={() => setLogsFor(null)} />

      <CheckinDialog
        open={checkinOpen}
        onOpenChange={setCheckinOpen}
        accounts={accounts}
        pools={pools}
      />
    </>
  );
}

type AccountEvent = {
  id: number;
  event: string;
  detail: string;
  created_at: number;
};

type AccountEventPage = {
  ok: boolean;
  events: AccountEvent[];
  counts: Record<string, number>;
  has_more: boolean;
};

const LOG_PAGE_SIZE = 50;
const LOG_POLL_MS = 15_000;

const LOG_CATEGORIES = [
  { value: "", label: "全部" },
  { value: "checkin", label: "签到" },
  { value: "token", label: "续期" },
  { value: "credit", label: "积分" },
  { value: "maintenance", label: "维护" },
  { value: "status", label: "状态" },
  { value: "account", label: "账号" },
  { value: "other", label: "其他" },
];

type LogTone = "default" | "muted" | "success" | "warning" | "danger" | "accent" | "pending";

// 事件名由后端按前缀写出，这里只负责展示文案与颜色
const LOG_EVENT_META: Record<string, { label: string; tone: LogTone }> = {
  checkin_ok: { label: "签到成功", tone: "success" },
  checkin_already: { label: "今日已签", tone: "pending" },
  checkin_rate_limited: { label: "签到限流", tone: "warning" },
  checkin_failed: { label: "签到失败", tone: "danger" },
  token_refresh_ok: { label: "续期成功", tone: "success" },
  token_refreshed: { label: "令牌更新", tone: "success" },
  token_refresh_failed: { label: "续期失败", tone: "danger" },
  token_refresh_skipped: { label: "续期延后", tone: "warning" },
  credit_refresh_ok: { label: "积分刷新", tone: "success" },
  credit_refresh_failed: { label: "积分失败", tone: "danger" },
  credit_exhausted: { label: "积分耗尽", tone: "danger" },
  keepalive_ok: { label: "保活成功", tone: "success" },
  keepalive_failed: { label: "保活失败", tone: "danger" },
  catalog_refresh_ok: { label: "目录刷新", tone: "success" },
  catalog_refresh_failed: { label: "目录失败", tone: "danger" },
  account_imported: { label: "导入账号", tone: "accent" },
  account_reimported: { label: "重新导入", tone: "accent" },
  account_deleted: { label: "删除账号", tone: "muted" },
  status_active: { label: "恢复正常", tone: "success" },
  status_cooldown: { label: "异常", tone: "warning" },
  status_relogin_required: { label: "失效", tone: "danger" },
  status_disabled: { label: "停用", tone: "pending" },
  status_invalid: { label: "失效", tone: "danger" },
};

function logEventMeta(event: string): { label: string; tone: LogTone } {
  const meta = LOG_EVENT_META[event];
  if (meta) return meta;
  if (event.endsWith("_failed")) return { label: event, tone: "danger" };
  if (event.endsWith("_ok") || event.endsWith("_refreshed")) {
    return { label: event, tone: "success" };
  }
  return { label: event, tone: "muted" };
}

function AccountLogsDialog({
  account,
  onClose,
}: {
  account: Account | null;
  onClose: () => void;
}) {
  const accountId = account?.id ?? "";
  const [category, setCategory] = useState("all");
  const [events, setEvents] = useState<AccountEvent[]>([]);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState("");
  const [tick, setTick] = useState(0);
  // 轮询时按已加载的条数取回，避免把翻过的历史顶掉；上限交给后端截断
  const loadedRef = useRef(LOG_PAGE_SIZE);
  const hasLoadedRef = useRef(false);

  const categoryParam = category === "all" ? "" : category;

  useEffect(() => {
    setCategory("all");
    setEvents([]);
    setCounts({});
    setHasMore(false);
    setError("");
  }, [accountId]);

  useEffect(() => {
    loadedRef.current = LOG_PAGE_SIZE;
    hasLoadedRef.current = false;
  }, [accountId, category]);

  useEffect(() => {
    if (!accountId) return;
    let cancelled = false;
    setLoading(!hasLoadedRef.current);
    apiGet<AccountEventPage>(
      `/accounts/${accountId}/events${queryString({
        category: categoryParam,
        limit: loadedRef.current,
      })}`,
      { silent: true },
    )
      .then((data) => {
        if (cancelled) return;
        const rows = data.events ?? [];
        setEvents(rows);
        setCounts(data.counts ?? {});
        setHasMore(Boolean(data.has_more));
        setError("");
        loadedRef.current = Math.max(LOG_PAGE_SIZE, rows.length);
        hasLoadedRef.current = true;
      })
      .catch((err) => {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "日志读取失败");
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [accountId, categoryParam, tick]);

  // 弹窗开着时定时刷新，方便盯着签到与续期的结果
  useEffect(() => {
    if (!accountId) return;
    const timer = window.setInterval(() => setTick((value) => value + 1), LOG_POLL_MS);
    return () => window.clearInterval(timer);
  }, [accountId]);

  async function loadMore() {
    if (!accountId || !events.length || loadingMore) return;
    setLoadingMore(true);
    try {
      const data = await apiGet<AccountEventPage>(
        `/accounts/${accountId}/events${queryString({
          category: categoryParam,
          limit: LOG_PAGE_SIZE,
          before: events[events.length - 1].id,
        })}`,
        { silent: true },
      );
      setEvents((current) => {
        const seen = new Set(current.map((item) => item.id));
        const merged = [
          ...current,
          ...(data.events ?? []).filter((item) => !seen.has(item.id)),
        ];
        loadedRef.current = merged.length;
        return merged;
      });
      setCounts(data.counts ?? {});
      setHasMore(Boolean(data.has_more));
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "日志读取失败");
    } finally {
      setLoadingMore(false);
    }
  }

  const total = Object.values(counts).reduce((sum, value) => sum + value, 0);

  return (
    <Dialog open={Boolean(account)} onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="max-w-3xl">
        <DialogHeader>
          <DialogTitle>账号日志</DialogTitle>
          <DialogDescription>
            {account?.username || account?.label || account?.id || ""} · 每个账号保留最近
            1000 条，签到、续期、积分与状态的每次结果都会记一条
          </DialogDescription>
        </DialogHeader>
        <div className="flex flex-wrap gap-1.5">
          {LOG_CATEGORIES.filter(
            (item) => item.value !== "other" || (counts.other ?? 0) > 0,
          ).map((item) => {
            const count = item.value
              ? counts[item.value] ?? 0
              : total;
            const active = category === item.value;
            return (
              <button
                key={item.value}
                type="button"
                onClick={() => setCategory(item.value)}
                className={cn(
                  "inline-flex items-center gap-1.5 rounded-chip border px-2.5 py-1 text-xs transition-colors",
                  active
                    ? "border-accent/40 bg-accent/10 text-accent"
                    : "border-border bg-card text-muted hover:text-ink",
                )}
              >
                {item.label}
                <span className="tabular-nums opacity-70">{count}</span>
              </button>
            );
          })}
        </div>
        <div className="max-h-[52vh] min-h-[220px] overflow-y-auto overscroll-contain rounded-tile border border-border bg-canvas/40">
          {loading ? (
            <p className="flex items-center justify-center gap-2 py-12 text-13 text-muted">
              <LoaderCircle className="h-4 w-4 animate-spin" />
              正在读取日志…
            </p>
          ) : error ? (
            <p className="py-12 text-center text-13 text-danger">{error}</p>
          ) : events.length === 0 ? (
            <p className="py-12 text-center text-13 text-muted">还没有日志</p>
          ) : (
            <div className="divide-y divide-border/70">
              {events.map((item) => {
                const meta = logEventMeta(item.event);
                return (
                  <div key={item.id} className="flex flex-col gap-1 px-3 py-2.5">
                    <div className="flex items-center gap-2">
                      <StatusBadge label={meta.label} tone={meta.tone} />
                      <span className="tabular-nums text-xs text-muted">
                        {formatTime(item.created_at)}
                      </span>
                    </div>
                    {item.detail ? (
                      <p className="break-all text-13 text-ink">{item.detail}</p>
                    ) : null}
                  </div>
                );
              })}
            </div>
          )}
        </div>
        {hasMore ? (
          <Button
            variant="outline"
            disabled={loadingMore}
            onClick={() => void loadMore()}
          >
            {loadingMore ? "加载中…" : "加载更多"}
          </Button>
        ) : null}
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>
            关闭
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

type PoolDataRow = {
  id: string;
  name: string;
  accounts: number;
  active: number;
  keys: string[];
  balance: number;
  // 池里一个余额都没查到时显示「—」，不能当成 0
  balanceKnown: boolean;
  usedToday: number;
  expiring: number;
  expiring7: number;
  expiring3: number;
};

// 合计行的 id；不会和真实的池 id（pool_ 开头）撞上
const POOL_TOTAL = "__all";

function PoolDataDialog({
  open,
  onOpenChange,
  accounts,
  pools,
  credits,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  accounts: Account[];
  pools: AccountPool[];
  credits: CreditRow[];
}) {
  const keysQuery = useQuery({
    queryKey: ["admin", "keys"],
    queryFn: () => apiGet<KeyList>("/keys"),
    enabled: open,
  });

  const rows = useMemo<PoolDataRow[]>(() => {
    const creditOf = new Map(credits.map((item) => [item.account_id, item]));
    const keys = keysQuery.data?.keys ?? [];
    const sum = (values: (number | undefined)[]) =>
      values.reduce<number>(
        (total, value) => total + (typeof value === "number" ? value : 0),
        0,
      );
    const now = Date.now() / 1000;
    const build = (id: string, name: string, members: Account[]): PoolDataRow => {
      const own = members.map((account) => creditOf.get(account.id));
      const expiringWithin = (days: number) =>
        sum(
          own.flatMap((item) =>
            (item?.expiring ?? [])
              .filter(
                (pack) =>
                  pack.expire_at > now &&
                  pack.expire_at <= now + days * 86400,
              )
              .map((pack) => pack.remaining),
          ),
        );
      // 合计行数的是所有选了池的密钥
      const bound =
        id === POOL_TOTAL
          ? keys.filter((key) => key.pool_id)
          : keys.filter((key) => key.pool_id === id);
      return {
        id,
        name,
        accounts: members.length,
        active: members.filter((account) => account.status === "active").length,
        keys: bound.map((key) => key.name || "未命名"),
        balance: sum(own.map((item) => item?.balance ?? undefined)),
        balanceKnown: own.some((item) => typeof item?.balance === "number"),
        usedToday: sum(own.map((item) => item?.used_today)),
        expiring: expiringWithin(14),
        expiring7: expiringWithin(7),
        expiring3: expiringWithin(3),
      };
    };
    const list = pools.map((pool) =>
      build(
        pool.id,
        pool.name,
        accounts.filter((account) => account.pool_id === pool.id),
      ),
    );
    // 未分组有账号时单列一行，这样各行加起来等于合计
    const loose = accounts.filter((account) => !account.pool_id);
    if (loose.length) list.push(build("", "未分组", loose));
    list.push(build(POOL_TOTAL, "合计", accounts));
    return list;
  }, [accounts, pools, credits, keysQuery.data]);

  const columns: { label: string; width: string }[] = [
    { label: "账号池", width: "16%" },
    { label: "账号（正常 / 全部）", width: "14%" },
    { label: "绑定密钥", width: "11%" },
    { label: "积分合计", width: "13%" },
    { label: "今日消耗", width: "11%" },
    { label: "14 天内过期", width: "12%" },
    { label: "7 天内过期", width: "11%" },
    { label: "3 天内过期", width: "12%" },
  ];

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-4xl">
        <DialogHeader>
          <DialogTitle>池子数据</DialogTitle>
          <DialogDescription>
            各账号池的账号、密钥与积分汇总；未分组的账号单列一行。仪表盘仍统计全部账号。
          </DialogDescription>
        </DialogHeader>
        <div className="overflow-x-auto rounded-card border border-border">
          <Table className="table-fixed">
            <TableHeader>
              <TableRow>
                {columns.map((column) => (
                  <TableHead
                    key={column.label}
                    className="text-center"
                    style={{ width: column.width }}
                  >
                    {column.label}
                  </TableHead>
                ))}
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row) => {
                const total = row.id === POOL_TOTAL;
                return (
                  <TableRow
                    key={row.id}
                    className={cn(total && "bg-canvas font-medium text-ink")}
                  >
                    <TableCell className="text-center text-ink">{row.name}</TableCell>
                    <TableCell className="text-center tabular-nums">
                      {row.active} / {row.accounts}
                    </TableCell>
                    <TableCell className="text-center">
                      {row.keys.length ? `${row.keys.length} 个` : "—"}
                    </TableCell>
                    <TableCell className="text-center tabular-nums">
                      {row.balanceKnown ? formatNumber(row.balance) : "—"}
                    </TableCell>
                    <TableCell className="text-center tabular-nums">
                      {row.usedToday ? formatNumber(row.usedToday) : "—"}
                    </TableCell>
                    {([row.expiring, row.expiring7, row.expiring3] as const).map(
                      (value, index) => (
                        <TableCell
                          key={index}
                          className={cn(
                            "text-center tabular-nums",
                            value > 0 && "text-warning",
                          )}
                        >
                          {value > 0 ? formatNumber(value) : "—"}
                        </TableCell>
                      ),
                    )}
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            关闭
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function NewPoolDialog({
  open,
  onOpenChange,
  onCreated,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCreated: (poolId: string) => void;
}) {
  const [name, setName] = useState("");
  const [pending, setPending] = useState(false);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (!name.trim()) {
      toast.error("请输入账号池名称");
      return;
    }
    setPending(true);
    try {
      const data = await apiPost<{ ok: boolean; pool: AccountPool }>("/pools", {
        name: name.trim(),
      });
      toast.success(`账号池「${data.pool.name}」已创建`);
      setName("");
      onOpenChange(false);
      onCreated(data.pool.id);
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "创建失败");
    } finally {
      setPending(false);
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>新增池子</DialogTitle>
          <DialogDescription>
            账号池是一组账号。密钥选定池后只用这个池的账号，各池互不影响。
          </DialogDescription>
        </DialogHeader>
        <form onSubmit={submit} className="flex flex-col gap-4">
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="pool-name">名称</Label>
            <Input
              id="pool-name"
              maxLength={40}
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder="如：主力池"
            />
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
              取消
            </Button>
            <Button type="submit" disabled={pending}>
              {pending ? "创建中…" : "创建"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function MovePoolDialog({
  account,
  pools,
  onClose,
  onSaved,
}: {
  account: Account | null;
  pools: AccountPool[];
  onClose: () => void;
  onSaved: () => void;
}) {
  // 空字符串表示未分组
  const [target, setTarget] = useState("");
  const [pending, setPending] = useState(false);

  useEffect(() => {
    setTarget(account?.pool_id ?? "");
  }, [account]);

  async function save() {
    if (!account) return;
    setPending(true);
    try {
      await apiPatch(`/accounts/${account.id}`, { pool_id: target });
      toast.success(
        target
          ? `已移动到「${pools.find((pool) => pool.id === target)?.name ?? ""}」`
          : "已移到未分组",
      );
      onSaved();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "移动失败");
    } finally {
      setPending(false);
    }
  }

  return (
    <Dialog open={Boolean(account)} onOpenChange={(open) => !open && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>移动账号池</DialogTitle>
          <DialogDescription>
            把「{account?.username || account?.label || account?.id || ""}」移到另一个账号池。
            正在用它的密钥会按新池重新判断可用账号。
          </DialogDescription>
        </DialogHeader>
        <div className="flex flex-col gap-1.5">
          <Label htmlFor="account-pool">账号池</Label>
          <Select value={target || POOL_NONE} onValueChange={(value) => setTarget(value === POOL_NONE ? "" : value)}>
            <SelectTrigger id="account-pool" aria-label="账号池">
              <SelectValue placeholder="选择账号池" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={POOL_NONE}>未分组</SelectItem>
              {pools.map((pool) => (
                <SelectItem key={pool.id} value={pool.id}>
                  {pool.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>
            取消
          </Button>
          <Button disabled={pending || target === (account?.pool_id ?? "")} onClick={save}>
            {pending ? "移动中…" : "移动"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function EditAccountDialog({
  account,
  onClose,
  onSaved,
}: {
  account: Account | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [note, setNote] = useState("");
  const [pending, setPending] = useState(false);

  useEffect(() => {
    setNote(account?.note ?? "");
  }, [account]);

  async function save(event: React.FormEvent) {
    event.preventDefault();
    if (!account) return;
    setPending(true);
    try {
      await apiPatch(`/accounts/${account.id}`, {
        note: note.trim(),
      });
      toast.success("账号设置已保存");
      onSaved();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "保存失败");
    } finally {
      setPending(false);
    }
  }

  return (
    <Dialog open={Boolean(account)} onOpenChange={(open) => !open && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>编辑备注</DialogTitle>
          <DialogDescription>
            名称来自平台用户名，不可在此修改；备注仅保存在本地。
          </DialogDescription>
        </DialogHeader>
        <form onSubmit={save} className="flex flex-col gap-4">
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="account-note">备注</Label>
            <Input
              id="account-note"
              maxLength={80}
              value={note}
              onChange={(event) => setNote(event.target.value)}
              placeholder="仅本地保存"
            />
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose}>
              取消
            </Button>
            <Button type="submit" disabled={pending}>
              {pending ? "保存中…" : "保存"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function AddAccountDialog({
  open,
  onOpenChange,
  accounts,
  poolId,
  poolName,
  onAdded,
  onExport,
  exportOpen,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  accounts: Account[];
  // 账号页当前选中的池：新账号进这个池；空表示未分组
  poolId: string;
  poolName: string;
  onAdded: () => void;
  onExport: () => void;
  exportOpen: boolean;
}) {
  const [mode, setMode] = useState<"assistant" | "manual" | "local" | "json">("assistant");
  const [assistantNonce, setAssistantNonce] = useState(0);

  function startAssistant() {
    setMode("assistant");
    setAssistantNonce((value) => value + 1);
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        className="max-h-[85vh] max-w-xl overflow-y-auto"
        onPointerDownOutside={(event) => {
          if (exportOpen) event.preventDefault();
        }}
        onEscapeKeyDown={(event) => {
          if (exportOpen) event.preventDefault();
        }}
      >
        <DialogHeader>
          <DialogTitle>账号出入</DialogTitle>
          <DialogDescription>
            登录助手、手动输入、本机导入或 JSON 导入账号，也可以导出账号。
          </DialogDescription>
        </DialogHeader>
        <div className="flex flex-wrap gap-2">
          <Button onClick={startAssistant}>
            <Download className="h-4 w-4" />
            登录助手
          </Button>
          <Button variant="outline" onClick={() => setMode("manual")}>
            <Keyboard className="h-4 w-4" />
            手动输入
          </Button>
          <Button variant="outline" onClick={() => setMode("local")}>
            <FolderInput className="h-4 w-4" />
            本机导入
          </Button>
          <Button variant="outline" onClick={() => setMode("json")}>
            <FileJson className="h-4 w-4" />
            JSON 导入
          </Button>
          <Button variant="outline" onClick={onExport}>
            <FolderOutput className="h-4 w-4" />
            账号导出
          </Button>
        </div>
        {poolId ? (
          <p className="rounded-tile border border-border bg-canvas px-3 py-2 text-xs text-ink">
            新账号将加入账号池「{poolName || poolId}」
          </p>
        ) : null}
        {mode === "assistant" ? (
          <TicketPanel
            accounts={accounts}
            startNonce={assistantNonce}
            poolId={poolId}
            onDone={() => {
              onAdded();
              onOpenChange(false);
            }}
          />
        ) : mode === "manual" ? (
          <ManualPanel
            poolId={poolId}
            onDone={() => {
              onAdded();
              onOpenChange(false);
            }}
          />
        ) : mode === "local" ? (
          <LocalPanel
            poolId={poolId}
            onDone={() => {
              onAdded();
              onOpenChange(false);
            }}
          />
        ) : (
          <JsonPanel
            poolId={poolId}
            onDone={() => {
              onAdded();
              onOpenChange(false);
            }}
          />
        )}
      </DialogContent>
    </Dialog>
  );
}

type ExportAccountsResult = {
  ok: boolean;
  filename: string;
  accounts: unknown[];
  exported: number;
  disabled: number;
};

function ExportAccountsDialog({
  open,
  onOpenChange,
  accounts,
  pools,
  onExported,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  accounts: Account[];
  pools: AccountPool[];
  onExported: (result: ExportAccountsResult) => void;
}) {
  const [poolFilter, setPoolFilter] = useState(POOL_ALL);
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [disableAfter, setDisableAfter] = useState(false);
  const [pending, setPending] = useState(false);

  useEffect(() => {
    if (!open) return;
    setPoolFilter(POOL_ALL);
    setSelected(new Set());
    setDisableAfter(false);
  }, [open]);

  const poolNames = useMemo(
    () => new Map(pools.map((pool) => [pool.id, pool.name])),
    [pools],
  );
  const visible = useMemo(
    () =>
      accounts.filter((account) => {
        if (poolFilter === POOL_ALL) return true;
        if (poolFilter === POOL_NONE) return !account.pool_id;
        return account.pool_id === poolFilter;
      }),
    [accounts, poolFilter],
  );
  const allSelected =
    visible.length > 0 && visible.every((account) => selected.has(account.id));

  function toggleAccount(accountId: string) {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(accountId)) next.delete(accountId);
      else next.add(accountId);
      return next;
    });
  }

  function toggleAll() {
    setSelected((current) => {
      const next = new Set(current);
      for (const account of visible) {
        if (allSelected) next.delete(account.id);
        else next.add(account.id);
      }
      return next;
    });
  }

  async function submit() {
    const accountIds = Array.from(selected);
    if (accountIds.length === 0) {
      toast.error("请先选择要导出的账号");
      return;
    }
    setPending(true);
    try {
      const data = await apiPost<ExportAccountsResult>("/accounts/export", {
        account_ids: accountIds,
        disable: disableAfter,
      });
      const blob = new Blob(
        [JSON.stringify({ accounts: data.accounts }, null, 2)],
        { type: "application/json" },
      );
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = data.filename || "trae-mouth-accounts.json";
      link.style.display = "none";
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      toast.success(
        data.disabled > 0
          ? `已导出 ${data.exported} 个账号，并停用 ${data.disabled} 个`
          : `已导出 ${data.exported} 个账号`,
      );
      onExported(data);
      onOpenChange(false);
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "导出失败");
    } finally {
      setPending(false);
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>账号导出</DialogTitle>
          <DialogDescription>
            选择要导出的账号；导出文件与 JSON 导入格式一致，可直接重新导入。
          </DialogDescription>
        </DialogHeader>
        <div className="flex flex-wrap items-center gap-2">
          <Select value={poolFilter} onValueChange={setPoolFilter}>
            <SelectTrigger className="w-40" aria-label="按账号池筛选">
              <SelectValue placeholder="账号池" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={POOL_ALL}>全部账号</SelectItem>
              <SelectItem value={POOL_NONE}>未分组</SelectItem>
              {pools.map((pool) => (
                <SelectItem key={pool.id} value={pool.id}>
                  {pool.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Button
            type="button"
            variant="outline"
            disabled={visible.length === 0}
            onClick={toggleAll}
          >
            {allSelected ? "取消全选" : "全选"}
          </Button>
          <span className="ml-auto text-13 text-muted">
            已选 {selected.size} 个
          </span>
        </div>
        <div className="max-h-72 overflow-y-auto rounded-card border border-border">
          {visible.length ? (
            visible.map((account) => {
              const checked = selected.has(account.id);
              return (
                <label
                  key={account.id}
                  className="flex cursor-pointer items-center gap-3 border-b border-border px-3 py-2 text-13 last:border-b-0 hover:bg-canvas"
                >
                  <input
                    type="checkbox"
                    className="h-4 w-4 shrink-0 accent-[var(--accent)]"
                    checked={checked}
                    onChange={() => toggleAccount(account.id)}
                  />
                  <span className="min-w-0 flex-1 truncate text-ink">
                    {account.username || account.label || account.id}
                  </span>
                  <span className="hidden shrink-0 text-xs text-muted sm:inline">
                    {account.user_id}
                  </span>
                  <span className="shrink-0 rounded-chip border border-border px-1.5 py-0.5 text-[10px] text-muted">
                    {account.pool_id
                      ? poolNames.get(account.pool_id) ?? account.pool_id
                      : "未分组"}
                  </span>
                </label>
              );
            })
          ) : (
            <p className="p-4 text-center text-13 text-muted">该账号池下没有账号</p>
          )}
        </div>
        <div className="flex items-center justify-between gap-3 rounded-tile border border-border bg-canvas px-3 py-2">
          <div>
            <p className="text-13 text-ink">导出后停用所选账号</p>
            <p className="text-xs text-muted">
              开启后导出完成会完全停用这些账号：不再接收模型请求，签到、令牌刷新和积分任务也会停止。
            </p>
          </div>
          <Switch
            checked={disableAfter}
            onCheckedChange={setDisableAfter}
            aria-label="导出后停用所选账号"
          />
        </div>
        <DialogFooter>
          <Button
            type="button"
            variant="outline"
            onClick={() => onOpenChange(false)}
          >
            取消
          </Button>
          <Button
            type="button"
            onClick={submit}
            disabled={pending || selected.size === 0}
          >
            {pending ? (
              <>
                <LoaderCircle className="h-4 w-4 animate-spin" />
                导出中…
              </>
            ) : disableAfter ? (
              "导出并停用"
            ) : (
              "导出"
            )}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function TicketPanel({
  accounts,
  startNonce,
  poolId,
  onDone,
}: {
  accounts: Account[];
  startNonce: number;
  poolId: string;
  onDone: () => void;
}) {
  const [ticket, setTicket] = useState<ImportCode | null>(null);
  const [pending, setPending] = useState(false);
  const [watching, setWatching] = useState(false);
  const baseline = useRef<Set<string>>(new Set());
  const lastStarted = useRef(0);
  const queryClient = useQueryClient();

  useEffect(() => {
    if (!watching) return;
    const timer = window.setInterval(async () => {
      try {
        const data = await apiGet<AccountList>("/accounts", { silent: true });
        const added = data.accounts.find((account) => !baseline.current.has(account.id));
        if (added) {
          setWatching(false);
          toast.success(`账号已添加：${added.username || added.label || added.id}`);
          queryClient.invalidateQueries({ queryKey: ["admin", "accounts"] });
          onDone();
        }
      } catch {
        // keep waiting; surface errors only on explicit actions
      }
    }, 3000);
    return () => window.clearInterval(timer);
  }, [watching, onDone, queryClient]);

  async function createTicket() {
    setPending(true);
    setWatching(false);
    setTicket(null);
    try {
      baseline.current = new Set(accounts.map((account) => account.id));
      // 池记在登录码上：助手回传的账号直接进这个池
      const data = await apiPost<ImportCode>("/accounts/import/code", {
        pool_id: poolId || undefined,
      });
      setTicket(data);
      setWatching(true);
      const link = document.createElement("a");
      link.href = data.oneclick_url;
      link.download = "trae-mouth-login.bat";
      link.style.display = "none";
      document.body.appendChild(link);
      link.click();
      link.remove();
      toast.success("专属登录助手已下载，旧登录助手已作废");
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "生成登录助手失败");
    } finally {
      setPending(false);
    }
  }

  useEffect(() => {
    if (!startNonce || lastStarted.current === startNonce) return;
    lastStarted.current = startNonce;
    void createTicket();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [startNonce]);

  return (
    <div className="flex flex-col gap-4">
      {pending ? (
        <p className="flex items-center gap-1.5 text-xs text-muted">
          <LoaderCircle className="h-3.5 w-3.5 animate-spin" />
          正在生成专属登录助手…
        </p>
      ) : ticket ? (
        <>
          <p className="text-xs text-muted">
            已下载专属登录助手；再次点击「登录助手」会生成新的 bat，并立即作废当前这个。
          </p>
          <div className="flex items-center gap-2">
            <code className="min-w-0 flex-1 truncate rounded-field border border-border bg-card px-2 py-1.5 text-xs">
              {ticket.code}
            </code>
            <CopyButton
              value={ticket.code}
              tooltip="复制登录码"
              successMessage="已复制"
            />
          </div>
          <p className="text-xs text-muted">
            有效期至 {formatTime(ticket.expires_at)}，一次性使用。
          </p>
          {watching ? (
            <p className="flex items-center gap-1.5 text-xs text-muted">
              <LoaderCircle className="h-3.5 w-3.5 animate-spin" />
              等待登录助手回传账号…（完成后自动关闭）
            </p>
          ) : null}
        </>
      ) : (
        <p className="text-xs text-muted">
          点击「登录助手」会自动下载专属 bat，双击运行后完成登录。
        </p>
      )}
    </div>
  );
}

function ManualPanel({
  poolId,
  onDone,
}: {
  poolId: string;
  onDone: () => void;
}) {
  const [form, setForm] = useState({
    user_id: "",
    token: "",
    refresh_token: "",
    host: "",
  });
  const [pending, setPending] = useState(false);

  function update(key: keyof typeof form, value: string) {
    setForm((current) => ({ ...current, [key]: value }));
  }

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (!form.user_id.trim() || !form.token.trim()) {
      toast.error("UID 和 access_token 为必填项");
      return;
    }
    setPending(true);
    try {
      await apiPost("/accounts/import/manual", {
        user_id: form.user_id.trim(),
        token: form.token.trim(),
        refresh_token: form.refresh_token.trim() || undefined,
        host: form.host.trim() || undefined,
        pool_id: poolId || undefined,
      });
      toast.success("账号已导入");
      onDone();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "导入失败");
    } finally {
      setPending(false);
    }
  }

  return (
    <form className="flex flex-col gap-4" onSubmit={submit}>
      <div className="flex flex-col gap-1.5">
        <Label htmlFor="manual-user-id">UID user_id</Label>
        <Input
          id="manual-user-id"
          value={form.user_id}
          onChange={(event) => update("user_id", event.target.value)}
          placeholder="Trae 用户 ID"
        />
      </div>
      <div className="flex flex-col gap-1.5">
        <Label htmlFor="manual-token">access_token</Label>
        <Input
          id="manual-token"
          type="password"
          value={form.token}
          onChange={(event) => update("token", event.target.value)}
          placeholder="Cloud-IDE-JWT"
        />
      </div>
      <div className="flex flex-col gap-1.5">
        <Label htmlFor="manual-refresh">refresh_token（可选）</Label>
        <Input
          id="manual-refresh"
          type="password"
          value={form.refresh_token}
          onChange={(event) => update("refresh_token", event.target.value)}
          placeholder="用于自动续期"
        />
      </div>
      <details className="rounded-tile border border-border bg-canvas px-3 py-2 text-13">
        <summary className="cursor-pointer text-muted">设备信息（可选）</summary>
        <div className="mt-3 flex flex-col gap-1.5">
          <Label htmlFor="manual-host">Host</Label>
          <Input
            id="manual-host"
            value={form.host}
            onChange={(event) => update("host", event.target.value)}
            placeholder="https://api.trae.cn"
          />
        </div>
      </details>
      <Button type="submit" disabled={pending}>
        {pending ? (
          <>
            <LoaderCircle className="h-4 w-4 animate-spin" />
            导入中…
          </>
        ) : (
          "导入账号"
        )}
      </Button>
      <p className="text-xs text-muted">
        密钥与 token 仅用于本次提交，不会写入本地存储或日志。
      </p>
    </form>
  );
}

function LocalPanel({
  poolId,
  onDone,
}: {
  poolId: string;
  onDone: () => void;
}) {
  const [path, setPath] = useState("");
  const [pending, setPending] = useState(false);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    setPending(true);
    try {
      const data = await apiPost<{ created: number; updated: number }>(
        "/accounts/import/local",
        { path: path.trim(), pool_id: poolId || undefined },
      );
      toast.success(
        `已导入：新增 ${data.created} 个，更新 ${data.updated} 个`,
      );
      onDone();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "导入失败");
    } finally {
      setPending(false);
    }
  }

  return (
    <form className="flex flex-col gap-4" onSubmit={submit}>
      <p className="text-xs text-muted">
        读取本机 Trae CN 已登录账号的 storage.json；服务与 Trae 不在同一台机器时不可用，请改用登录助手。
      </p>
      <div className="flex flex-col gap-1.5">
        <Label htmlFor="local-path">Trae 用户目录（可选）</Label>
        <Input
          id="local-path"
          value={path}
          onChange={(event) => setPath(event.target.value)}
          placeholder="留空自动探测，例如 %APPDATA%\\Trae CN"
        />
      </div>
      <Button type="submit" disabled={pending}>
        {pending ? (
          <>
            <LoaderCircle className="h-4 w-4 animate-spin" />
            导入中…
          </>
        ) : (
          "读取本机账号"
        )}
      </Button>
    </form>
  );
}

function JsonPanel({
  poolId,
  onDone,
}: {
  poolId: string;
  onDone: () => void;
}) {
  const [accounts, setAccounts] = useState<unknown[] | null>(null);
  const [fileName, setFileName] = useState("");
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);

  async function pickFile(event: React.ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    event.target.value = "";
    setAccounts(null);
    setFileName("");
    setError("");
    if (!file) return;
    try {
      const parsed = JSON.parse(await file.text());
      const list = Array.isArray(parsed)
        ? parsed
        : parsed && typeof parsed === "object" && Array.isArray((parsed as { accounts?: unknown }).accounts)
          ? (parsed as { accounts: unknown[] }).accounts
          : null;
      if (!list) {
        setError("JSON 格式不正确：需要 accounts 数组");
        return;
      }
      if (list.length === 0) {
        setError("JSON 中没有账号");
        return;
      }
      setAccounts(list);
      setFileName(file.name);
    } catch (err) {
      setError(
        "JSON 解析失败：" + (err instanceof Error ? err.message : "格式错误"),
      );
    }
  }

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (!accounts) {
      toast.error("请先选择 JSON 文件");
      return;
    }
    setPending(true);
    try {
      const data = await apiPost<{
        created: number;
        updated: number;
        failed: { index: number; error: string }[];
      }>("/accounts/import/json", {
        accounts,
        pool_id: poolId || undefined,
      });
      const failed = data.failed ?? [];
      if (failed.length) {
        toast.warning(
          `新增 ${data.created} 个，更新 ${data.updated} 个，失败 ${failed.length} 个：第 ${failed[0].index} 条 ${failed[0].error}`,
        );
      } else {
        toast.success(`已导入：新增 ${data.created} 个，更新 ${data.updated} 个`);
      }
      if (data.created + data.updated > 0) {
        onDone();
      } else {
        setError(`导入失败：${failed[0]?.error ?? "未知错误"}`);
      }
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "导入失败");
    } finally {
      setPending(false);
    }
  }

  return (
    <form className="flex flex-col gap-4" onSubmit={submit}>
      <p className="text-xs text-muted">
        选择 trae-cn-import-flat 导出的 JSON 文件，可一次导入多个账号，并保留原设备信息。
      </p>
      <div className="flex flex-col gap-1.5">
        <Label>JSON 文件</Label>
        <input
          ref={fileInputRef}
          id="json-import-file"
          type="file"
          accept=".json,application/json"
          className="hidden"
          onChange={pickFile}
        />
        <Button
          type="button"
          variant="outline"
          onClick={() => fileInputRef.current?.click()}
        >
          <FolderInput className="h-4 w-4" />
          {accounts ? "重新选择 JSON 文件" : "选择 JSON 文件"}
        </Button>
      </div>
      {accounts ? (
        <p className="text-xs text-muted">
          已选择 {fileName}：共 {accounts.length} 个账号
        </p>
      ) : null}
      {error ? <p className="text-xs text-danger">{error}</p> : null}
      <Button type="submit" disabled={pending || !accounts}>
        {pending ? (
          <>
            <LoaderCircle className="h-4 w-4 animate-spin" />
            导入中…
          </>
        ) : (
          "导入 JSON"
        )}
      </Button>
    </form>
  );
}

type DeviceStatus = "registered" | "unregistered" | "unknown";

type DeviceStatusRow = {
  account_id: string;
  label: string;
  username: string;
  account_status: string;
  device_status: DeviceStatus;
  device_id: string;
  device_name: string;
  device_model: string;
};

type DeviceStatusResponse = {
  ok: boolean;
  summary: {
    total: number;
    registered: number;
    unregistered: number;
    unknown: number;
  };
  accounts: DeviceStatusRow[];
};

type DeviceRegisterResult = {
  account_id: string;
  label?: string;
  username?: string;
  ok: boolean;
  skipped?: boolean;
  device_status: string;
  device_id: string;
  error: string;
};

type DeviceRegisterResponse = {
  ok: boolean;
  results: DeviceRegisterResult[];
  summary: { total: number; ok: number; failed: number };
};

function deviceStatusLabel(status: DeviceStatus | string): string {
  if (status === "registered") return "已注册";
  if (status === "unregistered") return "未注册";
  return "未确认";
}

function deviceStatusClass(status: DeviceStatus | string): string {
  if (status === "registered") return "text-success";
  if (status === "unregistered") return "text-danger";
  return "text-warning";
}

function DeviceRegisterDialog({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const queryClient = useQueryClient();
  const [results, setResults] = useState<Record<string, DeviceRegisterResult>>({});
  const [running, setRunning] = useState(false);
  const [summary, setSummary] = useState("");
  const statusQuery = useQuery({
    queryKey: ["admin", "device-status"],
    queryFn: () => apiGet<DeviceStatusResponse>("/accounts/device-status"),
    enabled: open,
    refetchOnMount: "always",
  });

  useEffect(() => {
    if (!open) {
      setResults({});
      setSummary("");
    }
  }, [open]);

  const rows = statusQuery.data?.accounts ?? [];
  const summaryData = statusQuery.data?.summary;
  const pendingRows = rows.filter((row) => row.device_status !== "registered");

  async function register(ids: string[]) {
    if (!ids.length || running) return;
    setRunning(true);
    setSummary("");
    try {
      const data = await apiPost<DeviceRegisterResponse>(
        "/accounts/register-devices",
        { account_ids: ids },
      );
      const next: Record<string, DeviceRegisterResult> = {};
      for (const item of data.results ?? []) {
        next[item.account_id] = item;
      }
      setResults((current) => ({ ...current, ...next }));
      const ok = data.summary?.ok ?? 0;
      const failed = data.summary?.failed ?? 0;
      setSummary(
        `设备注册完成：成功 ${ok} / ${ids.length}${failed ? `，失败 ${failed}` : ""}`,
      );
      if (failed) {
        toast.error(`有 ${failed} 个账号设备注册失败`);
      } else {
        toast.success(`设备注册完成：${ok} 个账号`);
      }
      queryClient.invalidateQueries({ queryKey: ["admin", "device-status"] });
      queryClient.invalidateQueries({ queryKey: ["admin", "accounts"] });
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "设备注册失败");
    } finally {
      setRunning(false);
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-xl">
        <DialogHeader>
          <DialogTitle>设备注册</DialogTitle>
          <DialogDescription>
            检查账号的模拟设备注册状态；未注册账号可能触发上游 4011，点「补注册」重新换取设备号。
          </DialogDescription>
        </DialogHeader>
        <div className="flex flex-wrap items-center gap-2 text-13">
          {statusQuery.isLoading ? (
            <span className="text-muted">检查中…</span>
          ) : summaryData ? (
            <>
              <span className="text-muted">共 {summaryData.total} 个账号</span>
              <Badge variant="success">已注册 {summaryData.registered}</Badge>
              <Badge variant="danger">未注册 {summaryData.unregistered}</Badge>
              <Badge variant="warning">未确认 {summaryData.unknown}</Badge>
            </>
          ) : null}
          {statusQuery.error ? (
            <span className="text-danger">
              {statusQuery.error instanceof Error
                ? statusQuery.error.message
                : "检查失败"}
            </span>
          ) : null}
        </div>
        <div className="max-h-[320px] overflow-y-auto overscroll-contain rounded-tile border border-border bg-canvas/40">
          {rows.length === 0 && !statusQuery.isLoading ? (
            <p className="p-3 text-xs text-muted">暂无账号</p>
          ) : (
            <div className="divide-y divide-border/70">
              {rows.map((row) => {
                const result = results[row.account_id];
                const ok = Boolean(result?.ok);
                const status = ok ? "registered" : row.device_status;
                return (
                  <div
                    key={row.account_id}
                    className="flex items-center justify-between gap-3 px-3 py-2.5"
                  >
                    <div className="min-w-0">
                      <p className="truncate text-13 text-ink">
                        {row.label || row.username || row.account_id}
                      </p>
                      <p className="truncate text-xs text-muted">
                        UID {row.username || "-"} · {row.device_name || "无设备档案"}
                        {row.device_id ? ` · ${row.device_id}` : ""}
                      </p>
                      {result && !result.ok && result.error ? (
                        <p className="mt-0.5 truncate text-xs text-danger">
                          {result.error}
                        </p>
                      ) : null}
                    </div>
                    <div className="flex shrink-0 items-center gap-2">
                      <span className={cn("text-13", deviceStatusClass(status))}>
                        {deviceStatusLabel(status)}
                      </span>
                      {status !== "registered" ? (
                        <Button
                          variant="outline"
                          className="h-7 px-2 text-12"
                          disabled={running}
                          onClick={() => register([row.account_id])}
                        >
                          {running ? "注册中…" : "补注册"}
                        </Button>
                      ) : null}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
        {summary ? <p className="text-13 text-muted">{summary}</p> : null}
        <DialogFooter>
          <Button
            variant="outline"
            disabled={statusQuery.isFetching || running}
            onClick={() => statusQuery.refetch()}
          >
            {statusQuery.isFetching ? "检查中…" : "重新检查"}
          </Button>
          <Button
            disabled={running || pendingRows.length === 0}
            onClick={() => register(pendingRows.map((row) => row.account_id))}
          >
            {running ? "注册中…" : `补注册 ${pendingRows.length} 个`}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

type CheckinResult = {
  status: string;
  detail?: string;
};

type CheckinResponse = {
  ok: boolean;
  already?: boolean;
  claimed?: boolean;
  risk?: boolean;
  code?: number | null;
  message?: string;
  rate_limited?: boolean;
  retry_in?: number;
};

function classifyCheckin(data: CheckinResponse): CheckinResult {
  if (data.already) {
    return { status: "今日已签" };
  }
  if (data.ok && data.claimed) {
    return { status: "签到成功" };
  }
  if (data.rate_limited || data.code === 9074) {
    return {
      status: "限流中",
      detail: `签到设备号被上游限流，${data.retry_in ?? 15} 分钟后可再试，届时会自动更换设备号`,
    };
  }
  return {
    status: "签到异常",
    detail: data.message || "签到失败",
  };
}

function checkinStatusClass(status: string): string {
  if (status === "签到成功") return "text-accent";
  if (status === "限流中" || status === "稍后重试") return "text-amber-600";
  if (status === "签到异常") return "text-red-600";
  if (status === "今日已签") return "text-[#B45309]";
  return "text-muted";
}

// 今天已有签到记录的账号：账号页据此显示已签，不再向上游查询
type CheckinToday = { ok: boolean; signed: string[] };

function CheckinDialog({
  open,
  onOpenChange,
  accounts,
  pools,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  accounts: Account[];
  pools: AccountPool[];
}) {
  const queryClient = useQueryClient();
  const [state, setState] = useState<Record<string, CheckinResult>>({});
  const [running, setRunning] = useState(false);
  const [summary, setSummary] = useState("");
  const [signedToday, setSignedToday] = useState<string[]>([]);
  // 手动签到的范围：只列出并签到所选账号池里的账号，默认全部账号。
  // 它只影响左侧列表和「开始签到」，自动签到的范围由右侧各池开关决定
  const [scope, setScope] = useState(POOL_ALL);

  // 自动签到设置都收在这个弹窗里
  const [autoEnabled, setAutoEnabled] = useState(false);
  const [autoTime, setAutoTime] = useState("09:00");
  // 上次保存成功的时刻，输入到一半失焦时恢复成它
  const [savedAutoTime, setSavedAutoTime] = useState("09:00");
  const [ungroupedEnabled, setUngroupedEnabled] = useState(true);
  const [poolEnabled, setPoolEnabled] = useState<Record<string, boolean>>({});
  const [poolBusy, setPoolBusy] = useState<Record<string, boolean>>({});
  const [poolDialogOpen, setPoolDialogOpen] = useState(false);
  const [autoStatus, setAutoStatus] = useState<CheckinAutoStatus | null>(null);
  const [autoMessage, setAutoMessage] = useState("");

  // 号池列表刷新后（新建、改名、切换开关）以最新数据为准
  useEffect(() => {
    setPoolEnabled((current) => {
      const next = Object.fromEntries(
        pools.map((pool) => [pool.id, pool.checkin_enabled]),
      );
      const keys = Object.keys(next);
      const unchanged =
        keys.length === Object.keys(current).length &&
        keys.every((key) => current[key] === next[key]);
      return unchanged ? current : next;
    });
  }, [pools]);

  const refreshAutoStatus = () =>
    apiGet<CheckinAutoStatus>("/checkin/auto", { silent: true })
      .then(setAutoStatus)
      .catch(() => undefined);

  // 弹窗打开时读一次自动签到设置、今天已签的账号和自动签到状态
  useEffect(() => {
    setPoolDialogOpen(false);
    if (!open) return;
    let cancelled = false;
    setState({});
    setSummary("");
    setAutoMessage("");
    void queryClient.invalidateQueries({ queryKey: ["admin", "pools"] });
    apiGet<{ settings?: AutoCheckinSettings }>("/settings", { silent: true })
      .then((data) => {
        if (cancelled) return;
        setAutoEnabled(Boolean(data.settings?.checkin_auto));
        const value = data.settings?.checkin_auto_time || "09:00";
        setAutoTime(value);
        setSavedAutoTime(value);
        setUngroupedEnabled(data.settings?.checkin_ungrouped !== false);
      })
      .catch(() => undefined);
    apiGet<CheckinToday>("/checkin/today", { silent: true })
      .then((data) => {
        if (cancelled) return;
        setSignedToday(data.signed);
        setState(
          Object.fromEntries(
            data.signed.map((id) => [id, { status: "今日已签" }]),
          ),
        );
      })
      .catch(() => undefined);
    void refreshAutoStatus();
    const poll = window.setInterval(() => void refreshAutoStatus(), 30_000);
    return () => {
      cancelled = true;
      window.clearInterval(poll);
    };
  }, [open]);

  const scopedAccounts =
    scope === POOL_ALL
      ? accounts
      : scope === POOL_NONE
        ? accounts.filter((account) => !account.pool_id)
        : accounts.filter((account) => account.pool_id === scope);
  const signedSet = new Set(signedToday);
  const signedHere = scopedAccounts.filter((account) => signedSet.has(account.id));
  const allSigned =
    scopedAccounts.length > 0 && signedHere.length === scopedAccounts.length;
  // 自动签到参与范围：未分组算一个分组，加上各个账号池
  const excludedPoolNames = [
    ...(ungroupedEnabled ? [] : ["未分组"]),
    ...pools
      .filter((pool) => !(poolEnabled[pool.id] ?? pool.checkin_enabled))
      .map((pool) => pool.name),
  ];
  const totalPoolGroups = pools.length + 1;
  const enabledPoolGroups = totalPoolGroups - excludedPoolNames.length;

  function reportAutoFailure(error: unknown) {
    setAutoMessage(error instanceof Error ? error.message : "保存失败");
  }

  async function toggleAuto(next: boolean) {
    const previous = autoEnabled;
    setAutoEnabled(next);
    try {
      await apiPatch("/settings", { values: { checkin_auto: next } });
      setAutoMessage("");
      await refreshAutoStatus();
    } catch (error) {
      setAutoEnabled(previous);
      reportAutoFailure(error);
    }
  }

  // 时刻输入过程中会有不完整的值，填完整了才保存
  async function changeAutoTime(value: string) {
    setAutoTime(value);
    if (!CHECKIN_TIME_PATTERN.test(value)) return;
    try {
      await apiPatch("/settings", { values: { checkin_auto_time: value } });
      setSavedAutoTime(value);
      setAutoMessage("");
      await refreshAutoStatus();
    } catch (error) {
      reportAutoFailure(error);
    }
  }

  async function toggleUngrouped(next: boolean) {
    const previous = ungroupedEnabled;
    setUngroupedEnabled(next);
    setPoolBusy((current) => ({ ...current, [POOL_NONE]: true }));
    try {
      await apiPatch("/settings", { values: { checkin_ungrouped: next } });
      setAutoMessage("");
      await refreshAutoStatus();
    } catch (error) {
      setUngroupedEnabled(previous);
      reportAutoFailure(error);
    } finally {
      setPoolBusy((current) => {
        const copy = { ...current };
        delete copy[POOL_NONE];
        return copy;
      });
    }
  }

  async function togglePool(poolId: string, next: boolean) {
    const previous = poolEnabled[poolId] ?? true;
    setPoolEnabled((current) => ({ ...current, [poolId]: next }));
    setPoolBusy((current) => ({ ...current, [poolId]: true }));
    try {
      await apiPatch(`/pools/${poolId}`, { checkin_enabled: next });
      setAutoMessage("");
      await refreshAutoStatus();
      void queryClient.invalidateQueries({ queryKey: ["admin", "pools"] });
    } catch (error) {
      setPoolEnabled((current) => ({ ...current, [poolId]: previous }));
      reportAutoFailure(error);
    } finally {
      setPoolBusy((current) => {
        const copy = { ...current };
        delete copy[poolId];
        return copy;
      });
    }
  }

  async function start() {
    // 今天已有记录的账号不再询问上游，直接计入已签
    const pending = scopedAccounts.filter((account) => !signedSet.has(account.id));
    if (pending.length === 0) return;
    setRunning(true);
    setSummary("");
    const next: Record<string, CheckinResult> = Object.fromEntries(
      signedHere.map((account) => [account.id, { status: "今日已签" }]),
    );
    for (const account of pending) {
      setState((current) => ({
        ...current,
        [account.id]: { status: "签到中…" },
      }));
      try {
        const data = await apiPost<CheckinResponse>(
          "/activity/checkin/account",
          { account_id: account.id },
          { silent: true },
        );
        next[account.id] = classifyCheckin(data);
      } catch (error) {
        next[account.id] = {
          status: "签到异常",
          detail: error instanceof Error ? error.message : "签到失败",
        };
      }
      setState((current) => ({
        ...current,
        [account.id]: next[account.id],
      }));
    }
    setRunning(false);
    setSignedToday((current) =>
      Array.from(
        new Set([
          ...current,
          ...pending
            .filter((account) => next[account.id].status === "签到成功")
            .map((account) => account.id),
        ]),
      ),
    );
    const success = Object.values(next).filter(
      (item) => item.status === "签到成功" || item.status === "今日已签",
    ).length;
    setSummary(`签到成功 ${success} / ${scopedAccounts.length} 个账号`);
    void refreshAutoStatus();
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="flex h-[min(85vh,680px)] max-w-4xl flex-col overflow-y-hidden">
        <DialogHeader>
          {/* （已签数/总数）已签：已签数标绿，其余沿用标题的黑色 */}
          <DialogTitle>
            每日签到
            <span className="ml-2 text-13 font-normal text-ink">
              （<span className="text-accent">{signedHere.length}</span>/{scopedAccounts.length}）{signedHere.length > 0 ? "已签" : "未签"}
            </span>
          </DialogTitle>
          <DialogDescription>
            左侧按账号逐个查询状态并手动补签；右侧设置每日自动签到与签到时刻，账号池参与范围在「参与自动签到的账号池」里调整。
          </DialogDescription>
        </DialogHeader>
        <div className="grid min-h-0 flex-1 gap-4 max-md:overflow-y-auto md:grid-cols-[minmax(0,1fr)_350px]">
          <section className="flex min-h-0 min-w-0 flex-col gap-3 rounded-tile border border-border bg-canvas/40 p-3">
            <div className="flex items-center justify-between gap-2">
              <p className="text-13 font-medium text-ink">手动签到</p>
              {/* 手动签到的范围；自动签到由右侧各账号池开关决定 */}
              <Select value={scope} onValueChange={setScope}>
                <SelectTrigger className="w-36 shrink-0" aria-label="签到账号池">
                  <SelectValue placeholder="账号池" />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value={POOL_ALL}>全部账号</SelectItem>
                  <SelectItem value={POOL_NONE}>未分组</SelectItem>
                  {pools.map((pool) => (
                    <SelectItem key={pool.id} value={pool.id}>
                      {pool.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain rounded-tile border border-border bg-card">
              {scopedAccounts.length === 0 ? (
                <p className="px-3 py-6 text-center text-13 text-muted">这个账号池里没有账号</p>
              ) : null}
              <div className="divide-y divide-border/70">
                {scopedAccounts.map((account) => {
                  const result = state[account.id];
                  return (
                    <div
                      key={account.id}
                      className="flex items-start justify-between gap-3 px-3 py-2.5"
                    >
                      <div className="min-w-0">
                        <p className="truncate text-13 text-ink">
                          {account.username || account.label || account.id}
                        </p>
                        {result?.detail ? (
                          <Hint label={result.detail}>
                            <p className="mt-0.5 truncate text-xs text-muted">
                              {result.detail}
                            </p>
                          </Hint>
                        ) : null}
                      </div>
                      <span
                        className={cn(
                          "shrink-0 text-13",
                          checkinStatusClass(result?.status || "待签到"),
                        )}
                      >
                        {result?.status || "待签到"}
                      </span>
                    </div>
                  );
                })}
              </div>
            </div>
          </section>
          <section className="flex min-h-0 min-w-0 flex-col gap-3 overflow-y-auto overscroll-contain rounded-tile border border-border bg-canvas/40 p-3">
            <div>
              <p className="text-13 font-medium text-ink">自动签到</p>
              <p className="mt-0.5 text-xs text-muted">
                每天在设定时刻给参与的启用账号签到，当天没签成的每 30 分钟补签一次，至 23:30。
              </p>
            </div>
            <div className="flex items-center justify-between gap-3 rounded-tile border border-border bg-card px-3 py-2.5">
              <div>
                <p className="text-13 text-ink">每日自动签到</p>
                <p className="mt-0.5 text-xs text-muted">
                  被上游限流的账号会冷却 15 分钟并自动更换设备号
                </p>
              </div>
              <Switch
                checked={autoEnabled}
                onCheckedChange={(next) => void toggleAuto(next)}
              />
            </div>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor="checkin-auto-time">每日签到时刻</Label>
              <Input
                id="checkin-auto-time"
                type="time"
                value={autoTime}
                onChange={(event) => void changeAutoTime(event.target.value)}
                onBlur={() => {
                  if (!CHECKIN_TIME_PATTERN.test(autoTime)) setAutoTime(savedAutoTime);
                }}
              />
            </div>
            <div className="flex flex-col gap-1.5">
              <Button
                variant="outline"
                className="w-full justify-between"
                onClick={() => setPoolDialogOpen(true)}
              >
                <span>参与自动签到的账号池</span>
                <span className="text-xs text-muted">
                  {enabledPoolGroups}/{totalPoolGroups} 已启用
                </span>
              </Button>
              {excludedPoolNames.length > 0 ? (
                <p className="text-xs text-muted">
                  已排除：{excludedPoolNames.join("、")}
                </p>
              ) : (
                <p className="text-xs text-muted">
                  未分组与全部账号池均参与自动签到。
                </p>
              )}
            </div>
            {autoMessage ? <p className="text-xs text-danger">{autoMessage}</p> : null}
            <AutoCheckinStatusLines status={autoStatus} />
          </section>
        </div>
        <DialogFooter>
          {summary ? (
            <p className="mr-auto self-center text-13 text-muted">{summary}</p>
          ) : null}
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            关闭
          </Button>
          <Button
            onClick={start}
            disabled={running || scopedAccounts.length === 0 || allSigned}
          >
            {running ? "签到中…" : allSigned ? "今日已签" : "开始签到"}
          </Button>
        </DialogFooter>
        {/* 嵌套弹窗要渲染在父弹窗内容里面，否则父弹窗会把焦点移动当成点到外面而关闭 */}
        <PoolScopeDialog
          open={poolDialogOpen}
          onOpenChange={setPoolDialogOpen}
          accounts={accounts}
          pools={pools}
          signedToday={signedToday}
          poolEnabled={poolEnabled}
          ungroupedEnabled={ungroupedEnabled}
          poolBusy={poolBusy}
          onTogglePool={(poolId, next) => void togglePool(poolId, next)}
          onToggleUngrouped={(next) => void toggleUngrouped(next)}
        />
      </DialogContent>
    </Dialog>
  );
}

type AutoCheckinSettings = {
  checkin_auto?: boolean;
  checkin_auto_time?: string;
  checkin_ungrouped?: boolean;
};

const CHECKIN_TIME_PATTERN = /^([01]\d|2[0-3]):[0-5]\d$/;

function describeClock(epoch: number): string {
  const date = new Date(epoch * 1000);
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getMonth() + 1}/${date.getDate()} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function PoolCheckinRow({
  label,
  total,
  signed,
  checked,
  disabled,
  onCheckedChange,
}: {
  label: string;
  total: number;
  signed: number;
  checked: boolean;
  disabled?: boolean;
  onCheckedChange: (checked: boolean) => void;
}) {
  return (
    <div className="flex items-center justify-between gap-3 px-3 py-2">
      <div className="min-w-0">
        <p className="truncate text-13 text-ink">{label}</p>
        <p className="mt-0.5 text-xs text-muted">
          {total} 个账号 · 今日已签 {signed}
        </p>
      </div>
      <Switch
        checked={checked}
        disabled={disabled}
        onCheckedChange={onCheckedChange}
        aria-label={`${label}参与自动签到`}
      />
    </div>
  );
}

function PoolScopeDialog({
  open,
  onOpenChange,
  accounts,
  pools,
  signedToday,
  poolEnabled,
  ungroupedEnabled,
  poolBusy,
  onTogglePool,
  onToggleUngrouped,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  accounts: Account[];
  pools: AccountPool[];
  signedToday: string[];
  poolEnabled: Record<string, boolean>;
  ungroupedEnabled: boolean;
  poolBusy: Record<string, boolean>;
  onTogglePool: (poolId: string, next: boolean) => void;
  onToggleUngrouped: (next: boolean) => void;
}) {
  const signedSet = new Set(signedToday);
  const ungroupedAccounts = accounts.filter((account) => !account.pool_id);
  const ungroupedSigned = ungroupedAccounts.filter((account) =>
    signedSet.has(account.id),
  ).length;
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>参与自动签到的账号池</DialogTitle>
          <DialogDescription>
            关闭后该池账号不参与自动签到，手动签到不受影响。
          </DialogDescription>
        </DialogHeader>
        <div className="max-h-[320px] overflow-y-auto overscroll-contain rounded-tile border border-border bg-canvas/40">
          <div className="divide-y divide-border/70">
            <PoolCheckinRow
              label="未分组"
              total={ungroupedAccounts.length}
              signed={ungroupedSigned}
              checked={ungroupedEnabled}
              disabled={Boolean(poolBusy[POOL_NONE])}
              onCheckedChange={onToggleUngrouped}
            />
            {pools.map((pool) => {
              const members = accounts.filter(
                (account) => account.pool_id === pool.id,
              );
              const signed = members.filter((account) =>
                signedSet.has(account.id),
              ).length;
              return (
                <PoolCheckinRow
                  key={pool.id}
                  label={pool.name}
                  total={members.length}
                  signed={signed}
                  checked={poolEnabled[pool.id] ?? pool.checkin_enabled}
                  disabled={Boolean(poolBusy[pool.id])}
                  onCheckedChange={(next) => onTogglePool(pool.id, next)}
                />
              );
            })}
          </div>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            关闭
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function AutoCheckinStatusLines({ status }: { status: CheckinAutoStatus | null }) {
  if (!status) {
    return <p className="text-xs text-muted">正在读取自动签到状态…</p>;
  }
  const last = status.last;
  return (
    <div className="space-y-1 text-xs text-muted">
      {!status.time_valid ? (
        <p className="text-danger">签到时刻格式无效，自动签到没有运行，请改成 HH:MM。</p>
      ) : null}
      {status.enabled && status.next_run ? (
        <p>
          {status.running ? "正在签到…" : `下次签到：${describeClock(status.next_run)}`}
        </p>
      ) : (
        <p>自动签到未开启，可在上方打开。</p>
      )}
      {typeof status.skipped === "number" && status.skipped > 0 ? (
        <p>当前有 {status.skipped} 个启用账号因所在账号池关闭而不参与自动签到。</p>
      ) : null}
      {last ? (
        <p>
          上次（{describeClock(last.at)}）：已签 {last.signed} · 限流 {last.rate_limited} · 失败{" "}
          {last.failed} · 共 {last.total}
          {last.skipped ? ` · 排除 ${last.skipped}` : ""}
        </p>
      ) : (
        <p>还没有运行过。</p>
      )}
      {status.enabled && status.pending.length > 0 && !status.running ? (
        <p>还有 {status.pending.length} 个账号没签成，冷却期满后自动补签。</p>
      ) : null}
    </div>
  );
}
