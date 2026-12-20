import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ClipboardCopy,
  KeyRound,
  Layers,
  Pencil,
  Plus,
  Power,
  TerminalSquare,
  Trash2,
} from "lucide-react";
import { toast } from "sonner";
import { apiDelete, apiGet, apiPatch, apiPost } from "../lib/api";
import type { AccountPool, ApiKey } from "../lib/types";
import {
  copyText,
  formatDateTimeInput,
  formatRelative,
  formatTime,
  fromDateTimeInput,
} from "../lib/format";
import { Button } from "../components/ui/button";
import { CopyButton, CopyLine } from "../components/ui/copy-button";
import { FormDialog } from "../components/ui/form-dialog";
import { FormField } from "../components/ui/form-field";
import { StatusBadge } from "../components/ui/status-badge";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "../components/ui/dialog";
import { EmptyState, PageHeader } from "../components/ui/feedback";
import { DateTimePicker } from "../components/ui/date-time-picker";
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

type KeyList = { ok: boolean; keys: ApiKey[] };
type PoolList = { ok: boolean; pools: AccountPool[] };
type CreatedKey = { ok: boolean; key: ApiKey; token: string };

// 「全部账号」不是一个池，只是不限定；Radix Select 不接受空字符串作选项值
const POOL_ANY = "any";

function PoolSelect({
  id,
  value,
  pools,
  onChange,
  disabled,
}: {
  id?: string;
  // 空字符串表示全部账号
  value: string;
  pools: AccountPool[];
  onChange: (poolId: string) => void;
  disabled?: boolean;
}) {
  return (
    <Select
      value={value || POOL_ANY}
      onValueChange={(next) => onChange(next === POOL_ANY ? "" : next)}
      disabled={disabled}
    >
      <SelectTrigger id={id} aria-label="服务账号池">
        <SelectValue placeholder="全部账号" />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={POOL_ANY}>全部账号</SelectItem>
        {pools.map((pool) => (
          <SelectItem key={pool.id} value={pool.id}>
            {pool.name}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

function keyState(key: ApiKey) {
  // 与账号页「已停用」保持同一套配色：浅黄底 + 琥珀字
  if (key.disabled) return { label: "停用", variant: "pending" as const };
  if (key.expires_at && key.expires_at <= Date.now() / 1000) {
    return { label: "已过期", variant: "warning" as const };
  }
  if (key.quota_requests && key.used_requests >= key.quota_requests) {
    return { label: "请求配额用尽", variant: "warning" as const };
  }
  if (key.quota_tokens && key.used_tokens >= key.quota_tokens) {
    return { label: "Token 配额用尽", variant: "warning" as const };
  }
  return { label: "启用", variant: "success" as const };
}

export function KeysPage() {
  const queryClient = useQueryClient();
  const [createOpen, setCreateOpen] = useState(false);
  const [accessOpen, setAccessOpen] = useState(false);
  const [createdToken, setCreatedToken] = useState<string | null>(null);
  const [editingNote, setEditingNote] = useState<ApiKey | null>(null);
  const [editingExpiry, setEditingExpiry] = useState<ApiKey | null>(null);
  const [editingPool, setEditingPool] = useState<ApiKey | null>(null);
  const [deleting, setDeleting] = useState<ApiKey | null>(null);

  const keysQuery = useQuery({
    queryKey: ["admin", "keys"],
    queryFn: () => apiGet<KeyList>("/keys"),
    refetchInterval: 30_000,
  });
  const poolsQuery = useQuery({
    queryKey: ["admin", "pools"],
    queryFn: () => apiGet<PoolList>("/pools"),
    refetchInterval: 60_000,
  });
  const keys = keysQuery.data?.keys ?? [];
  const pools = poolsQuery.data?.pools ?? [];
  const poolNames = new Map(pools.map((pool) => [pool.id, pool.name]));

  const toggle = useMutation({
    mutationFn: (key: ApiKey) =>
      apiPatch(`/keys/${key.id}`, { disabled: !key.disabled }),
    onSuccess: (_, key) => {
      toast.success(key.disabled ? "密钥已启用" : "密钥已停用");
      queryClient.invalidateQueries({ queryKey: ["admin", "keys"] });
    },
    onError: (error: Error) => toast.error(error.message),
  });
  const remove = useMutation({
    mutationFn: (key: ApiKey) => apiDelete(`/keys/${key.id}`),
    onSuccess: () => {
      toast.success("密钥已删除");
      setDeleting(null);
      queryClient.invalidateQueries({ queryKey: ["admin", "keys"] });
    },
    onError: (error: Error) => toast.error(error.message),
  });

  return (
    <>
      <PageHeader
        title="密钥"
        description="业务 API Key 的创建、停用与有效期管理"
        actions={
          <>
            <Button variant="outline" onClick={() => setAccessOpen(true)}>
              <TerminalSquare className="h-4 w-4" />
              接入入口
            </Button>
            <Button onClick={() => setCreateOpen(true)}>
              <Plus className="h-4 w-4" />
              创建密钥
            </Button>
          </>
        }
      />

      {keysQuery.isLoading ? (
        <TableSkeleton columns={7} />
      ) : keys.length === 0 ? (
        <EmptyState
          icon={<KeyRound className="h-5 w-5" />}
          title="暂无密钥"
          description="创建第一个业务 API Key 以调用 /v1 接口。"
          action={
            <Button onClick={() => setCreateOpen(true)}>
              <Plus className="h-4 w-4" />
              创建密钥
            </Button>
          }
        />
      ) : (
        <div className="overflow-hidden rounded-card border border-border bg-card">
          <Table className="table-fixed">
            <TableHeader>
              <TableRow>
                {["名称", "备注", "密钥", "状态", "有效期", "最近使用", "操作"].map(
                  (label) => (
                    <TableHead key={label} className="text-center">
                      {label}
                    </TableHead>
                  ),
                )}
              </TableRow>
            </TableHeader>
            <TableBody>
              {keys.map((key) => {
                const state = keyState(key);
                return (
                  <TableRow key={key.id}>
                    <TableCell className="text-center font-medium text-ink">
                      {key.name || "未命名"}
                      {key.pool_id ? (
                        <span className="mt-0.5 block text-xs font-normal text-muted">
                          账号池：{poolNames.get(key.pool_id) ?? key.pool_id}
                        </span>
                      ) : null}
                    </TableCell>
                    <TableCell className="max-w-[120px] truncate text-center text-muted">
                      {key.note || "—"}
                    </TableCell>
                    <TableCell className="text-center">
                      <button
                        type="button"
                        className="inline-flex items-center gap-1 font-mono text-xs text-muted hover:text-ink"
                        title={key.secret ? "复制完整密钥" : "旧版本创建的密钥无法查看完整值，点击复制前缀"}
                        onClick={() => {
                          if (key.secret) {
                            void copyText(key.secret).then(() =>
                              toast.success("已复制完整密钥"),
                            );
                          } else {
                            void copyText(key.prefix).then(() =>
                              toast.success("已复制密钥前缀"),
                            );
                          }
                        }}
                      >
                        {key.prefix}…
                        <ClipboardCopy className="h-3 w-3" />
                      </button>
                    </TableCell>
                    <TableCell className="text-center">
                      <StatusBadge label={state.label} tone={state.variant} />
                    </TableCell>
                    <TableCell className="text-center">
                      {key.expires_at ? (
                        <span className={key.expires_at <= Date.now() / 1000 ? "text-danger" : ""}>
                          {formatTime(key.expires_at)}
                        </span>
                      ) : (
                        "永久"
                      )}
                    </TableCell>
                    <TableCell className="text-center text-muted">
                      {key.last_used_at ? formatRelative(key.last_used_at) : "—"}
                    </TableCell>
                    <TableCell>
                      <div className="flex items-center justify-center gap-1">
                        <IconAction label="编辑备注" onClick={() => setEditingNote(key)}>
                          <Pencil className="h-4 w-4" />
                        </IconAction>
                        <IconAction label="服务账号池" onClick={() => setEditingPool(key)}>
                          <Layers className="h-4 w-4" />
                        </IconAction>
                        <IconAction label="设置有效期" onClick={() => setEditingExpiry(key)}>
                          <KeyRound className="h-4 w-4" />
                        </IconAction>
                        <IconAction
                          label={key.disabled ? "启用密钥" : "停用密钥"}
                          className={key.disabled ? "text-warning hover:text-warning" : undefined}
                          onClick={() => toggle.mutate(key)}
                        >
                          <Power className="h-4 w-4" />
                        </IconAction>
                        <IconAction
                          label="删除密钥"
                          className="text-danger hover:text-danger"
                          onClick={() => setDeleting(key)}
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

      <CreateKeyDialog
        open={createOpen}
        onOpenChange={setCreateOpen}
        pools={pools}
        onCreated={(token) => {
          setCreateOpen(false);
          setCreatedToken(token);
          queryClient.invalidateQueries({ queryKey: ["admin", "keys"] });
          queryClient.invalidateQueries({ queryKey: ["admin", "pools"] });
        }}
      />

      <KeyPoolDialog
        keyRecord={editingPool}
        pools={pools}
        onClose={() => setEditingPool(null)}
        onSaved={() => {
          setEditingPool(null);
          queryClient.invalidateQueries({ queryKey: ["admin", "keys"] });
          queryClient.invalidateQueries({ queryKey: ["admin", "pools"] });
        }}
      />

      <Dialog open={Boolean(createdToken)} onOpenChange={(open) => !open && setCreatedToken(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>完整密钥</DialogTitle>
            <DialogDescription>请妥善保存；之后也可以在密钥列表中再次复制。</DialogDescription>
          </DialogHeader>
          <div className="flex items-center gap-2">
            <code className="min-w-0 flex-1 break-all rounded-field border border-border bg-canvas px-3 py-2 font-mono text-xs">
              {createdToken}
            </code>
            <CopyButton
              value={createdToken || ""}
              tooltip="复制密钥"
              successMessage="已复制"
            />
          </div>
          <DialogFooter>
            <Button onClick={() => setCreatedToken(null)}>我已保存</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <NoteDialog
        keyRecord={editingNote}
        onClose={() => setEditingNote(null)}
        onSaved={() => {
          setEditingNote(null);
          queryClient.invalidateQueries({ queryKey: ["admin", "keys"] });
        }}
      />
      <ExpiryDialog
        keyRecord={editingExpiry}
        onClose={() => setEditingExpiry(null)}
        onSaved={() => {
          setEditingExpiry(null);
          queryClient.invalidateQueries({ queryKey: ["admin", "keys"] });
        }}
      />

      <Dialog open={Boolean(deleting)} onOpenChange={(open) => !open && setDeleting(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>删除密钥</DialogTitle>
            <DialogDescription>
              确认删除「{deleting?.name}」（{deleting?.prefix}…）？
              使用该密钥的客户端将立即无法调用，且无法恢复。
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDeleting(null)}>
              取消
            </Button>
            <Button
              variant="danger"
              disabled={remove.isPending}
              onClick={() => deleting && remove.mutate(deleting)}
            >
              确认删除
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AccessDialog open={accessOpen} onOpenChange={setAccessOpen} />
    </>
  );
}

function CreateKeyDialog({
  open,
  onOpenChange,
  pools,
  onCreated,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  pools: AccountPool[];
  onCreated: (token: string) => void;
}) {
  const [name, setName] = useState("");
  const [customKey, setCustomKey] = useState("");
  const [scopes, setScopes] = useState("chat,models");
  const [allowedIps, setAllowedIps] = useState("");
  const [poolId, setPoolId] = useState("");
  const [quotaRequests, setQuotaRequests] = useState("0");
  const [quotaTokens, setQuotaTokens] = useState("0");
  const [pending, setPending] = useState(false);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (!name.trim()) {
      toast.error("请输入密钥名称");
      return;
    }
    const keyValue = customKey.trim();
    if (keyValue && keyValue.length <= 8) {
      toast.error("自定义密钥需大于 8 位");
      return;
    }
    if (keyValue.length > 128) {
      toast.error("自定义密钥最多 128 位");
      return;
    }
    if (/[\s\x00-\x1f\x7f]/.test(keyValue)) {
      toast.error("自定义密钥不能包含空白或控制字符");
      return;
    }
    setPending(true);
    try {
      const data = await apiPost<CreatedKey>("/keys", {
        name: name.trim(),
        key: keyValue,
        scopes: scopes.trim() || "chat,models",
        allowed_ips: allowedIps.trim(),
        pool_id: poolId,
        quota_requests: Math.max(0, Number(quotaRequests) || 0),
        quota_tokens: Math.max(0, Number(quotaTokens) || 0),
      });
      toast.success("密钥已创建");
      setName("");
      setCustomKey("");
      setAllowedIps("");
      setPoolId("");
      setQuotaRequests("0");
      setQuotaTokens("0");
      onCreated(data.token);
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
          <DialogTitle>创建密钥</DialogTitle>
          <DialogDescription>创建后可在密钥列表中多次复制完整密钥。</DialogDescription>
        </DialogHeader>
        <form onSubmit={submit} className="flex flex-col gap-4">
          <FormField label="名称" htmlFor="key-name">
            <Input
              id="key-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder="如：本地开发"
            />
          </FormField>
          <FormField
            label="密钥"
            htmlFor="key-value"
            hint="需大于 8 位，不能包含空白或控制字符；留空则随机生成"
          >
            <Input
              id="key-value"
              value={customKey}
              onChange={(event) => setCustomKey(event.target.value)}
              placeholder="留空随机生成"
              autoComplete="off"
              className="font-mono"
            />
          </FormField>
          <FormField
            label="服务账号池"
            htmlFor="key-pool"
            hint="选定后这个密钥只用该池的账号，池里账号全部不可用时直接报错，不借用其他池"
          >
            <PoolSelect id="key-pool" value={poolId} pools={pools} onChange={setPoolId} />
          </FormField>

          <details className="rounded-tile border border-border bg-canvas px-3 py-2 text-13">
            <summary className="cursor-pointer text-muted">高级设置</summary>
            <div className="mt-3 grid gap-3">
              <FormField label="Scopes" htmlFor="key-scopes">
                <Input
                  id="key-scopes"
                  value={scopes}
                  onChange={(event) => setScopes(event.target.value)}
                  placeholder="chat,models"
                />
              </FormField>
              <FormField label="IP 白名单" htmlFor="key-ips">
                <Input
                  id="key-ips"
                  value={allowedIps}
                  onChange={(event) => setAllowedIps(event.target.value)}
                  placeholder="逗号分隔 IP 或 CIDR，留空不限制"
                />
              </FormField>
              <div className="grid grid-cols-2 gap-3">
                <FormField label="请求配额" htmlFor="key-quota-requests">
                  <Input
                    id="key-quota-requests"
                    inputMode="numeric"
                    value={quotaRequests}
                    onChange={(event) => setQuotaRequests(event.target.value)}
                  />
                </FormField>
                <FormField label="Token 配额" htmlFor="key-quota-tokens">
                  <Input
                    id="key-quota-tokens"
                    inputMode="numeric"
                    value={quotaTokens}
                    onChange={(event) => setQuotaTokens(event.target.value)}
                  />
                </FormField>
              </div>

              <p className="text-xs text-muted">配额填 0 表示不限制。</p>
            </div>
          </details>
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

function NoteDialog({
  keyRecord,
  onClose,
  onSaved,
}: {
  keyRecord: ApiKey | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [note, setNote] = useState("");
  const [pending, setPending] = useState(false);
  useEffect(() => setNote(keyRecord?.note ?? ""), [keyRecord]);
  async function save(event: React.FormEvent) {
    event.preventDefault();
    if (!keyRecord) return;
    setPending(true);
    try {
      await apiPatch(`/keys/${keyRecord.id}`, { note: note.trim() });
      toast.success("备注已保存");
      onSaved();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "保存失败");
    } finally {
      setPending(false);
    }
  }
  return (
    <Dialog open={Boolean(keyRecord)} onOpenChange={(open) => !open && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>编辑备注</DialogTitle>
          <DialogDescription>备注只保存在本地，用于标识密钥用途。</DialogDescription>
        </DialogHeader>
        <form onSubmit={save} className="flex flex-col gap-4">
          <Input
            maxLength={120}
            value={note}
            onChange={(event) => setNote(event.target.value)}
            placeholder="如 本地脚本 / 某客户端"
          />
          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose}>
              取消
            </Button>
            <Button type="submit" disabled={pending}>
              保存
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function ExpiryDialog({
  keyRecord,
  onClose,
  onSaved,
}: {
  keyRecord: ApiKey | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [value, setValue] = useState("");
  const [pending, setPending] = useState(false);
  useEffect(() => setValue(formatDateTimeInput(keyRecord?.expires_at)), [keyRecord]);

  async function save(expiresAt: number | null) {
    if (!keyRecord) return;
    setPending(true);
    try {
      await apiPatch(`/keys/${keyRecord.id}`, { expires_at: expiresAt });
      toast.success(expiresAt ? "有效期已更新" : "有效期已设为永久");
      onSaved();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "保存失败");
    } finally {
      setPending(false);
    }
  }

  return (
    <Dialog open={Boolean(keyRecord)} onOpenChange={(open) => !open && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>设置有效期</DialogTitle>
          <DialogDescription>
            到期后密钥自动失效；留空或选择“设为永久”表示长期有效。
          </DialogDescription>
        </DialogHeader>
        <div className="flex flex-col gap-3">
          <DateTimePicker
            value={value}
            onChange={setValue}
            placeholder="选择到期时间"
          />
          <div className="flex flex-wrap justify-end gap-2">
            <Button
              variant="outline"
              disabled={pending}
              onClick={() => save(null)}
            >
              设为永久
            </Button>
            <Button variant="outline" onClick={onClose}>
              取消
            </Button>
            <Button
              disabled={pending}
              onClick={() => save(fromDateTimeInput(value))}
            >
              保存
            </Button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}

function KeyPoolDialog({
  keyRecord,
  pools,
  onClose,
  onSaved,
}: {
  keyRecord: ApiKey | null;
  pools: AccountPool[];
  onClose: () => void;
  onSaved: () => void;
}) {
  // 空字符串表示全部账号
  const [poolId, setPoolId] = useState("");
  const [pending, setPending] = useState(false);

  useEffect(() => {
    setPoolId(keyRecord?.pool_id ?? "");
  }, [keyRecord]);

  async function save() {
    if (!keyRecord) return;
    setPending(true);
    try {
      await apiPatch(`/keys/${keyRecord.id}`, { pool_id: poolId });
      toast.success(
        poolId
          ? `已改为由「${pools.find((pool) => pool.id === poolId)?.name ?? ""}」服务`
          : "已改为使用全部账号",
      );
      onSaved();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "保存失败");
    } finally {
      setPending(false);
    }
  }

  return (
    <Dialog open={Boolean(keyRecord)} onOpenChange={(open) => !open && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>服务账号池</DialogTitle>
          <DialogDescription>
            「{keyRecord?.name || "未命名"}」只用所选池里的账号；池里账号全部不可用时直接报错，不借用其他池。
          </DialogDescription>
        </DialogHeader>
        <PoolSelect value={poolId} pools={pools} onChange={setPoolId} />
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>
            取消
          </Button>
          <Button
            disabled={pending || poolId === (keyRecord?.pool_id ?? "")}
            onClick={save}
          >
            {pending ? "保存中…" : "保存"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function AccessDialog({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const origin = window.location.origin;
  return (
    <FormDialog
      open={open}
      onOpenChange={onOpenChange}
      title="接入入口"
      description="业务 API Key 在「密钥」页创建；以下地址使用同源服务。"
      className="max-w-2xl"
      footer={
        <Button variant="outline" onClick={() => onOpenChange(false)}>
          关闭
        </Button>
      }
    >
      <div className="flex flex-col gap-2">
        <CopyLine label="服务地址" value={origin} />
        <CopyLine label="鉴权" value="Authorization: Bearer <业务 API Key>" />
        <p className="text-xs text-muted">也支持 x-api-key 头。</p>

        <p className="mt-2 text-xs font-medium text-foreground">OpenAI 兼容</p>
        <CopyLine label="Base URL" value={`${origin}/v1`} />
        <CopyLine label="Chat Completions" value={`${origin}/v1/chat/completions`} />
        <CopyLine label="Responses" value={`${origin}/v1/responses`} />
        <CopyLine label="Models" value={`${origin}/v1/models`} />
        <CopyLine label="OPENAI_BASE_URL" value={`${origin}/v1`} />
        <CopyLine label="OPENAI_API_KEY" value="<业务 API Key>" />

        <p className="mt-2 text-xs font-medium text-foreground">Anthropic 兼容</p>
        <CopyLine label="Messages" value={`${origin}/v1/messages`} />
        <CopyLine label="Count Tokens" value={`${origin}/v1/messages/count_tokens`} />
        <CopyLine label="ANTHROPIC_BASE_URL" value={origin} />
        <CopyLine label="ANTHROPIC_AUTH_TOKEN" value="<业务 API Key>" />
      </div>
      <p className="text-xs text-muted">
        支持流式、工具调用与多轮会话；模型列表以 /v1/models 返回为准，模型名需与列表一致。
      </p>
    </FormDialog>
  );
}
