import { useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, Ellipsis, RefreshCw, Trash2, X } from "lucide-react";
import { toast } from "sonner";
import { apiDelete, apiGet } from "../lib/api";
import type { AdminLog, ApiKey } from "../lib/types";
import { cn } from "../lib/cn";
import {
  formatContext,
  formatDuration,
  formatNumber,
  formatTokenCount,
} from "../lib/format";
import { Button } from "../components/ui/button";
import { ConfirmDialog } from "../components/ui/confirm-dialog";
import { KeyValueList } from "../components/ui/key-value-list";
import {
  Dialog,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  SheetContent,
} from "../components/ui/dialog";
import { EmptyState, PageHeader } from "../components/ui/feedback";
import { IconAction } from "../components/ui/icon-action";
import { Input } from "../components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "../components/ui/select";
import { TableSkeleton } from "../components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "../components/ui/table";

type LogResponse = { items: AdminLog[]; total: number; limit: number; offset: number };
type KeyList = { ok: boolean; keys: ApiKey[] };
const PAGE_SIZES = [10, 20, 50, 100, 200] as const;

const BILLING_LABELS: Record<string, string> = {
  bill: "真实账单",
  estimated: "估算",
  observed: "观测扣费",
  unmetered: "未计费",
  unknown: "未知",
};

const CHARGE_LABELS: Record<string, string> = {
  text: "文本扣费",
  image: "图片扣费",
  video: "视频扣费",
};

function billingLabel(value: string): string {
  return BILLING_LABELS[value] || "未知";
}

function chargeLabel(value: string): string {
  return CHARGE_LABELS[value] || "文本扣费";
}

function logTime(seconds: number): string {
  if (!seconds) return "—";
  const date = new Date(seconds * 1000);
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}年${pad(date.getMonth() + 1)}月${pad(date.getDate())}日 ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

export function LogsPage() {
  const queryClient = useQueryClient();
  const [range, setRange] = useState("1d");
  const [keyFilter, setKeyFilter] = useState("all");
  const [status, setStatus] = useState("all");
  const [chargeType, setChargeType] = useState("text");
  const [model, setModel] = useState("");
  const [ip, setIp] = useState("");
  const [offset, setOffset] = useState(0);
  const [pageSize, setPageSize] = useState(50);
  const [pendingClear, setPendingClear] = useState(false);
  const [clearOpen, setClearOpen] = useState(false);
  const [manualRefreshing, setManualRefreshing] = useState(false);
  const [selectedLog, setSelectedLog] = useState<AdminLog | null>(null);

  const logsQuery = useQuery({
    queryKey: ["admin", "logs", range, keyFilter, status, chargeType, model, ip, offset, pageSize],
    queryFn: () =>
      apiGet<LogResponse>(
        `/logs?range=${range}&limit=${pageSize}&offset=${offset}${
          keyFilter !== "all" ? `&key=${encodeURIComponent(keyFilter)}` : ""
        }${model ? `&model=${encodeURIComponent(model)}` : ""}${
          ip ? `&ip=${encodeURIComponent(ip)}` : ""
        }${
          status === "error"
            ? "&errors=true"
            : status === "success"
              ? "&success=true"
              : ""
        }${
          `&charge_type=${encodeURIComponent(chargeType)}`
        }`,
      ),
    refetchInterval: 500,
  });
  const keysQuery = useQuery({
    queryKey: ["admin", "keys"],
    queryFn: () => apiGet<KeyList>("/keys"),
    refetchInterval: 30_000,
  });
  const keyNames = useMemo(
    () => new Map((keysQuery.data?.keys ?? []).map((key) => [key.id, key.name])),
    [keysQuery.data?.keys],
  );

  const logs = logsQuery.data?.items ?? [];
  const total = logsQuery.data?.total ?? 0;
  const pageCount = Math.max(1, Math.ceil(total / pageSize));
  const page = Math.floor(offset / pageSize) + 1;

  async function refreshNow() {
    setManualRefreshing(true);
    try {
      await logsQuery.refetch();
    } finally {
      setManualRefreshing(false);
    }
  }

  async function clearLogs() {
    setPendingClear(true);
    try {
      await apiDelete("/logs");
      toast.success("日志已清空");
      queryClient.invalidateQueries({ queryKey: ["admin", "logs"] });
      queryClient.invalidateQueries({ queryKey: ["admin", "metrics"] });
      setClearOpen(false);
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "清空失败");
    } finally {
      setPendingClear(false);
    }
  }

  return (
    <>
      <PageHeader
        title="日志"
        description="业务请求日志，0.5 秒自动刷新"
        actions={
          <>
            <Button
              variant="outline"
              disabled={manualRefreshing}
              onClick={refreshNow}
            >
              <RefreshCw
                className={`h-4 w-4 ${manualRefreshing ? "animate-spin" : ""}`}
              />
              刷新日志
            </Button>
            <Button
              variant="outline"
              disabled={pendingClear}
              onClick={() => setClearOpen(true)}
            >
              <Trash2 className="h-4 w-4" />
              {pendingClear ? "清空中…" : "清空日志"}
            </Button>
          </>
        }
      />

      <div className="mb-4 flex flex-wrap items-center gap-3">
        <Select value={range} onValueChange={(value) => { setRange(value); setOffset(0); }}>
          <SelectTrigger className="w-32" aria-label="时间范围">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="1d">近 1 天</SelectItem>
            <SelectItem value="7d">近 7 天</SelectItem>
            <SelectItem value="30d">近 30 天</SelectItem>
          </SelectContent>
        </Select>
        <Select value={keyFilter} onValueChange={(value) => { setKeyFilter(value); setOffset(0); }}>
          <SelectTrigger className="w-32" aria-label="密钥筛选">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">全部密钥</SelectItem>
            {(keysQuery.data?.keys ?? []).map((key) => (
              <SelectItem key={key.id} value={key.id}>
                {key.name || key.prefix}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select value={status} onValueChange={(value) => { setStatus(value); setOffset(0); }}>
          <SelectTrigger className="w-32" aria-label="状态筛选">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">全部状态</SelectItem>
            <SelectItem value="success">成功</SelectItem>
            <SelectItem value="error">失败</SelectItem>
          </SelectContent>
        </Select>
        <Select
          value={chargeType}
          onValueChange={(value) => {
            setChargeType(value);
            setOffset(0);
          }}
        >
          <SelectTrigger className="w-36" aria-label="扣费类型筛选">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="text">文本扣费</SelectItem>
            <SelectItem value="image">图片扣费</SelectItem>
            <SelectItem value="video">视频扣费</SelectItem>
          </SelectContent>
        </Select>
        <Input
          className="w-44"
          value={model}
          onChange={(event) => { setModel(event.target.value); setOffset(0); }}
          placeholder="模型"
          aria-label="按模型筛选"
        />
        <Input
          className="w-36"
          value={ip}
          onChange={(event) => { setIp(event.target.value); setOffset(0); }}
          placeholder="来源 IP"
          aria-label="按来源 IP 筛选"
        />
        <div className="ml-auto flex items-center gap-2 text-13 text-muted">
          <Select
            value={String(pageSize)}
            onValueChange={(value) => {
              setPageSize(Number(value));
              setOffset(0);
            }}
          >
            <SelectTrigger className="w-28" aria-label="每页条数">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {PAGE_SIZES.map((size) => (
                <SelectItem key={size} value={String(size)}>
                  {size} 条/页
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <span>共 {total} 条</span>
          <Button
            variant="outline"
            disabled={offset === 0}
            onClick={() => setOffset(Math.max(0, offset - pageSize))}
          >
            上一页
          </Button>
          <span>
            第 {page} / {pageCount} 页
          </span>
          <Button
            variant="outline"
            disabled={offset + pageSize >= total}
            onClick={() => setOffset(offset + pageSize)}
          >
            下一页
          </Button>
        </div>
      </div>

      {logsQuery.isLoading ? (
        <TableSkeleton columns={13} rows={8} />
      ) : logs.length === 0 ? (
        <EmptyState title="暂无日志" description="当前筛选条件下没有日志记录。" />
      ) : (
        <div className="overflow-hidden rounded-card border border-border bg-card">
          <Table className="table-fixed [&_td]:py-2">
            <colgroup>
              {["13%", "9%", "6%", "10%", "11%", "8%", "6%", "6%", "6%", "6%", "10%", "5%", "4%"].map(
                (width, index) => (
                  <col key={index} style={{ width }} />
                ),
              )}
            </colgroup>
            <TableHeader>
              <TableRow>
                {[
                  "时间",
                  "密钥",
                  "IP",
                  "账号",
                  "模型",
                  "思考等级",
                  "首字",
                  "耗时",
                  "积分",
                  "缓存",
                  "输入/输出",
                  "原生工具",
                  "更多",
                ].map((label) => (
                  <TableHead key={label} className="text-center">
                    {label}
                  </TableHead>
                ))}
              </TableRow>
            </TableHeader>
            <TableBody>
              {logs.map((log) => (
                <TableRow key={log.id}>
                  <TableCell className="text-center text-xs text-muted">{logTime(log.time)}</TableCell>
                  <TableCell className="truncate text-center text-xs">
                    {keyNames.get(log.key_id) || log.key_id || "本机"}
                  </TableCell>
                  <TableCell className="truncate text-center font-mono text-[11px] text-muted">
                    {log.ip || "—"}
                  </TableCell>
                  <TableCell className="truncate text-center text-xs">
                    {log.account_label || log.account_id || "—"}
                  </TableCell>
                  <TableCell className="truncate text-center text-xs">{log.model || "—"}</TableCell>
                  <TableCell className="text-center text-xs">{log.reasoning_effort || "—"}</TableCell>
                  <TableCell className="text-center text-xs">{formatDuration(log.first_token_ms)}</TableCell>
                  <TableCell className="text-center text-xs">{formatDuration(log.total_ms)}</TableCell>
                  <TableCell className="text-center text-xs">
                    {log.credits === null || log.credits === undefined
                      ? "—"
                      : `${log.billing_type === "estimated" ? "≈ " : ""}${formatNumber(log.credits)}`}
                  </TableCell>
                  <TableCell className="text-center text-xs">
                    {(() => {
                      const estimated = log.billing_type === "estimated";
                      if (!log.cached_tokens || !log.prompt_tokens) {
                        return <span className="text-muted">—</span>;
                      }
                      const rate = (log.cached_tokens / log.prompt_tokens) * 100;
                      return (
                        <span
                          className={
                            rate < 90 ? "text-warning" : "text-muted"
                          }
                        >
                          {estimated ? "≈ " : ""}
                          {rate.toFixed(1)}%
                        </span>
                      );
                    })()}
                  </TableCell>
                  <TableCell className="text-center text-xs">
                    {formatTokenCount(log.prompt_tokens)} /{" "}
                    {formatTokenCount(log.completion_tokens)}
                  </TableCell>
                  <TableCell className="text-center">
                    {(() => {
                      // 绿勾=原生工具已使用；黄叉=声明了工具但回退到文本桥；
                      // 灰叉=本轮没有工具调用。旧日志没有 transport，按原生算。
                      const nativeUsed =
                        log.tool_calls > 0 &&
                        (!log.transport || log.transport === "native");
                      const fellBack =
                        !nativeUsed &&
                        log.tools_used &&
                        (log.transport === "raw" || log.transport === "web");
                      if (nativeUsed) {
                        return (
                          <Check
                            className="mx-auto h-4 w-4 text-success"
                            aria-label="原生工具已使用"
                          />
                        );
                      }
                      return (
                        <X
                          className={cn(
                            "mx-auto h-3.5 w-3.5",
                            fellBack ? "text-warning" : "text-muted/50",
                          )}
                          aria-label={fellBack ? "回退文本通道" : "没有使用工具"}
                        />
                      );
                    })()}
                  </TableCell>
                  <TableCell className="text-center">
                    <IconAction label="更多" onClick={() => setSelectedLog(log)}>
                      <Ellipsis className="h-4 w-4" />
                    </IconAction>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}

      <Dialog
        open={Boolean(selectedLog)}
        onOpenChange={(open) => !open && setSelectedLog(null)}
      >
        <SheetContent>
          {selectedLog ? (
            <>
              <DialogHeader>
                <DialogTitle>请求详情</DialogTitle>
                <DialogDescription>{selectedLog.request_id}</DialogDescription>
              </DialogHeader>
              <KeyValueList
                className="mt-6"
                items={[
                  ["请求 ID", selectedLog.request_id || "—"],
                  ["时间", logTime(selectedLog.time)],
                  ["端点", selectedLog.endpoint || "—"],
                  ["密钥", keyNames.get(selectedLog.key_id) || selectedLog.key_id || "本机"],
                  ["来源 IP", selectedLog.ip || "—"],
                  ["账号", selectedLog.account_label || selectedLog.account_id || "—"],
                  ["模型", selectedLog.model || "—"],
                  [
                    "原生工具",
                    selectedLog.tool_calls > 0 &&
                    (!selectedLog.transport || selectedLog.transport === "native")
                      ? `已使用（${selectedLog.tool_calls} 次调用）`
                      : selectedLog.transport === "raw" ||
                          selectedLog.transport === "web"
                        ? "回退文本通道"
                        : selectedLog.tool_calls > 0
                          ? `已使用（${selectedLog.tool_calls} 次调用）`
                          : "未使用",
                  ],
                  ["状态", String(selectedLog.status || "—")],
                  [
                    "工具参数截断",
                    selectedLog.truncated ? "是（调用已丢弃）" : "否",
                  ],
                  ["扣费类型", chargeLabel(selectedLog.charge_type)],
                  ["计费方式", billingLabel(selectedLog.billing_type)],
                  ["思考等级", selectedLog.reasoning_effort || "—"],
                  [
                    "上下文",
                    selectedLog.context_window
                      ? formatContext(selectedLog.context_window)
                      : "—",
                  ],
                  ["首字", formatDuration(selectedLog.first_token_ms)],
                  ["总耗时", formatDuration(selectedLog.total_ms)],
                  ["输入 Token", formatTokenCount(selectedLog.prompt_tokens)],
                  ["输出 Token", formatTokenCount(selectedLog.completion_tokens)],
                  [
                    "缓存命中率",
                    selectedLog.cached_tokens && selectedLog.prompt_tokens
                      ? `${selectedLog.billing_type === "estimated" ? "≈ " : ""}${(
                          (selectedLog.cached_tokens / selectedLog.prompt_tokens) *
                          100
                        ).toFixed(1)}%`
                      : "—",
                  ],
                  [
                    "真实扣费",
                    selectedLog.credits === null ||
                    selectedLog.credits === undefined
                      ? "—"
                      : `${selectedLog.billing_type === "estimated" ? "≈ " : ""}${formatNumber(selectedLog.credits)}`,
                  ],
                  ["错误", selectedLog.error_code || "—"],
                ]}
              />
            </>
          ) : null}
        </SheetContent>
      </Dialog>
      <ConfirmDialog
        open={clearOpen}
        onOpenChange={setClearOpen}
        title="清空全部日志"
        description="清空全部请求日志？该操作不可撤销。"
        confirmLabel="清空"
        danger
        pending={pendingClear}
        onConfirm={() => {
          void clearLogs();
        }}
      />
    </>
  );
}
