import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowRightLeft, Plus, Save, Trash2, Users, Wand2 } from "lucide-react";
import { toast } from "sonner";
import { apiGet, apiPatch, apiPost } from "../lib/api";
import type { Account, AdminModel, ApiKey, ModelAlias } from "../lib/types";
import { cn } from "../lib/cn";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "../components/ui/dialog";
import { EmptyState, PageHeader } from "../components/ui/feedback";
import { IconAction } from "../components/ui/icon-action";
import { Input } from "../components/ui/input";
import { TableSkeleton } from "../components/ui/skeleton";
import { Switch } from "../components/ui/switch";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "../components/ui/table";

const FEATURES = [
  { id: "model-aliases", label: "模型映射", icon: ArrowRightLeft },
  { id: "key-bindings", label: "Key 账号绑定", icon: Users },
] as const;

function aliasError(item: ModelAlias): string {
  const alias = item.alias.trim();
  if (!alias) return "别名不能为空";
  if (/\s/.test(alias)) return "别名不能包含空白";
  if (alias.includes("/")) return "别名不能包含斜杠（会与通道前缀冲突）";
  if (!item.target.trim()) return "目标模型不能为空";
  return "";
}

export function FeaturesPage() {
  const queryClient = useQueryClient();
  const [active, setActive] = useState<string>(FEATURES[0].id);
  const [items, setItems] = useState<ModelAlias[]>([]);
  const [dirty, setDirty] = useState(false);

  const aliasesQuery = useQuery({
    queryKey: ["admin", "feature", "model-aliases"],
    queryFn: () => apiGet<{ items: ModelAlias[] }>("/features/model-aliases"),
    staleTime: 30_000,
  });
  const modelsQuery = useQuery({
    queryKey: ["admin", "models"],
    queryFn: () => apiGet<{ models: AdminModel[] }>("/models"),
    staleTime: 60_000,
  });

  useEffect(() => {
    if (aliasesQuery.data && !dirty) {
      setItems(aliasesQuery.data.items ?? []);
    }
  }, [aliasesQuery.data, dirty]);

  const targetIds = useMemo(
    () => new Set((modelsQuery.data?.models ?? []).map((item) => item.id.toLowerCase())),
    [modelsQuery.data],
  );

  const save = useMutation({
    mutationFn: () => {
      for (const item of items) {
        const error = aliasError(item);
        if (error) throw new Error(error);
      }
      const seen = new Set<string>();
      for (const item of items) {
        const key = item.alias.trim().toLowerCase();
        if (seen.has(key)) throw new Error(`别名 ${item.alias.trim()} 重复`);
        seen.add(key);
      }
      return apiPost<{ items: ModelAlias[] }>("/features/model-aliases", {
        items: items.map((item) => ({
          alias: item.alias.trim(),
          target: item.target.trim(),
          note: item.note.trim(),
        })),
      });
    },
    onSuccess: (data) => {
      setItems(data.items ?? []);
      setDirty(false);
      toast.success("模型映射已保存");
      queryClient.invalidateQueries({ queryKey: ["admin", "feature", "model-aliases"] });
    },
    onError: (error: Error) => toast.error(error.message),
  });

  function update(index: number, patch: Partial<ModelAlias>) {
    setItems((current) =>
      current.map((item, position) =>
        position === index ? { ...item, ...patch } : item,
      ),
    );
    setDirty(true);
  }

  const verifiedCount = items.filter((item) =>
    targetIds.has(item.target.trim().toLowerCase()),
  ).length;

  return (
    <>
      <PageHeader
        title="功能"
        description="网关的附加能力配置，按需开启或调整"
        actions={
          active === "model-aliases" ? (
            <Button
              variant="outline"
              onClick={() =>
                queryClient.invalidateQueries({ queryKey: ["admin", "models"] })
              }
            >
              刷新模型列表
            </Button>
          ) : undefined
        }
      />
      <div className="grid gap-4 lg:grid-cols-[220px_minmax(0,1fr)]">
        <aside className="h-fit overflow-hidden rounded-card border border-border bg-card">
          <p className="px-4 pt-3 text-xs font-medium text-muted">功能列表</p>
          <div className="mt-2 flex flex-col p-1.5">
            {FEATURES.map((feature) => {
              const Icon = feature.icon;
              return (
                <button
                  key={feature.id}
                  type="button"
                  onClick={() => setActive(feature.id)}
                  className={cn(
                    "flex items-center gap-2 rounded-field px-3 py-2 text-left text-13 font-medium transition-colors",
                    active === feature.id
                      ? "bg-accent text-white"
                      : "text-muted hover:bg-canvas hover:text-ink",
                  )}
                >
                  <Icon className="h-4 w-4" aria-hidden />
                  {feature.label}
                </button>
              );
            })}
          </div>
        </aside>

        {active === "model-aliases" ? (
          <section className="overflow-hidden rounded-card border border-border bg-card">
          <div className="flex flex-wrap items-start justify-between gap-3 border-b border-border px-[18px] py-3.5">
            <div>
              <h2 className="flex items-center gap-2 text-base font-medium text-ink">
                <Wand2 className="h-4 w-4 text-accent" aria-hidden />
                模型映射
              </h2>
              <p className="mt-1 text-13 text-muted">
                给客户端用一个好记的名字，实际请求转发到目录里的真实模型。真实模型名优先，别名仅在找不到同名模型时生效；别名不会出现在 /v1/models 列表里。
              </p>
              <p className="mt-1 text-xs text-muted">
                共 {items.length} 条，其中 {verifiedCount} 条的目标模型在当前目录中已验证。
              </p>
            </div>
            <div className="flex items-center gap-2">
              <Button
                variant="outline"
                onClick={() => {
                  setItems((current) => [...current, { alias: "", target: "", note: "" }]);
                  setDirty(true);
                }}
              >
                <Plus className="h-4 w-4" />
                新增映射
              </Button>
              <Button onClick={() => save.mutate()} disabled={!dirty || save.isPending}>
                <Save className="h-4 w-4" />
                {save.isPending ? "保存中…" : "保存"}
              </Button>
            </div>
          </div>

          {aliasesQuery.isLoading ? (
            <div className="p-[18px]">
              <TableSkeleton columns={4} />
            </div>
          ) : items.length === 0 ? (
            <div className="p-[18px]">
              <EmptyState
                icon={<ArrowRightLeft className="h-5 w-5" />}
                title="暂无模型映射"
                description="新增一条映射后，客户端就可以用别名请求模型，例如把 claude-sonnet-4-5 指向目录里的真实模型。"
                action={
                  <Button
                    onClick={() => {
                      setItems([{ alias: "", target: "", note: "" }]);
                      setDirty(true);
                    }}
                  >
                    <Plus className="h-4 w-4" />
                    新增映射
                  </Button>
                }
              />
            </div>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  {["别名", "目标模型", "备注", "状态", "操作"].map((label) => (
                    <TableHead key={label} className="text-center">
                      {label}
                    </TableHead>
                  ))}
                </TableRow>
              </TableHeader>
              <TableBody>
                <datalist id="model-alias-targets">
                  {(modelsQuery.data?.models ?? []).map((model) => (
                    <option key={model.id} value={model.id}>
                      {model.name}
                    </option>
                  ))}
                </datalist>
                {items.map((item, index) => {
                  const target = item.target.trim().toLowerCase();
                  const verified = target ? targetIds.has(target) : false;
                  return (
                    <TableRow key={index}>
                      <TableCell>
                        <Input
                          value={item.alias}
                          placeholder="例如 claude-sonnet-4-5"
                          onChange={(event) => update(index, { alias: event.target.value })}
                        />
                      </TableCell>
                      <TableCell>
                        <Input
                          value={item.target}
                          list="model-alias-targets"
                          placeholder="真实模型 ID，可从列表选择"
                          onChange={(event) => update(index, { target: event.target.value })}
                        />
                      </TableCell>
                      <TableCell>
                        <Input
                          value={item.note}
                          placeholder="用途备注（可选）"
                          onChange={(event) => update(index, { note: event.target.value })}
                        />
                      </TableCell>
                      <TableCell className="text-center">
                        {verified ? (
                          <Badge variant="success">已验证</Badge>
                        ) : (
                          <Badge variant="warning">未验证</Badge>
                        )}
                      </TableCell>
                      <TableCell>
                        <div className="flex items-center justify-center">
                          <IconAction
                            label="删除该映射"
                            onClick={() => {
                              setItems((current) => current.filter((_, position) => position !== index));
                              setDirty(true);
                            }}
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
          )}
          </section>
        ) : (
          <KeyBindingsPanel />
        )}
      </div>
    </>
  );
}

function accountName(account: Account): string {
  return account.label || account.username || account.id;
}

function boundAccountsLabel(key: ApiKey, byId: Map<string, Account>): string {
  if (!key.allowed_accounts.length) return "全部账号";
  return key.allowed_accounts
    .map((id) => {
      const account = byId.get(id);
      return account ? accountName(account) : `${id}（已删除）`;
    })
    .join("、");
}

function KeyBindingsPanel() {
  const queryClient = useQueryClient();
  const [bindingFor, setBindingFor] = useState<ApiKey | null>(null);

  const keysQuery = useQuery({
    queryKey: ["admin", "keys"],
    queryFn: () => apiGet<{ ok: boolean; keys: ApiKey[] }>("/keys"),
    refetchInterval: 30_000,
  });
  const accountsQuery = useQuery({
    queryKey: ["admin", "accounts"],
    queryFn: () => apiGet<{ ok: boolean; accounts: Account[] }>("/accounts"),
    refetchInterval: 30_000,
  });

  const keys = keysQuery.data?.keys ?? [];
  const accounts = accountsQuery.data?.accounts ?? [];
  const byId = useMemo(
    () => new Map(accounts.map((account) => [account.id, account])),
    [accounts],
  );

  return (
    <section className="overflow-hidden rounded-card border border-border bg-card">
      <div className="border-b border-border px-[18px] py-3.5">
        <h2 className="flex items-center gap-2 text-base font-medium text-ink">
          <Users className="h-4 w-4 text-accent" aria-hidden />
          Key 账号绑定
        </h2>
        <p className="mt-1 text-13 text-muted">
          限定某个密钥只能使用哪些账号。留空表示全部账号；绑定后选号、模型列表与原生工具续轮都只在这些账号内进行，全部不可用时直接返回 503，不会回落到其他账号。
        </p>
        <p className="mt-1 text-xs text-muted">共 {keys.length} 个密钥。</p>
      </div>

      {keysQuery.isLoading ? (
        <div className="p-[18px]">
          <TableSkeleton columns={4} />
        </div>
      ) : keys.length === 0 ? (
        <div className="p-[18px]">
          <EmptyState
            icon={<Users className="h-5 w-5" />}
            title="暂无密钥"
            description="先在「密钥」页创建业务 API Key，再回到这里绑定账号。"
          />
        </div>
      ) : (
        <Table>
          <TableHeader>
            <TableRow>
              {["名称", "密钥", "绑定账号", "操作"].map((label) => (
                <TableHead key={label} className="text-center">
                  {label}
                </TableHead>
              ))}
            </TableRow>
          </TableHeader>
          <TableBody>
            {keys.map((key) => (
              <TableRow key={key.id}>
                <TableCell className="text-center font-medium text-ink">
                  {key.name || "未命名"}
                </TableCell>
                <TableCell className="text-center font-mono text-xs text-muted">
                  {key.prefix}…
                </TableCell>
                <TableCell className="max-w-[320px] truncate text-center text-muted">
                  {boundAccountsLabel(key, byId)}
                </TableCell>
                <TableCell>
                  <div className="flex items-center justify-center">
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => setBindingFor(key)}
                    >
                      选择账号
                    </Button>
                  </div>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}

      <BindingDialog
        keyRecord={bindingFor}
        accounts={accounts}
        onClose={() => setBindingFor(null)}
        onSaved={() => {
          setBindingFor(null);
          queryClient.invalidateQueries({ queryKey: ["admin", "keys"] });
        }}
      />
    </section>
  );
}

function BindingDialog({
  keyRecord,
  accounts,
  onClose,
  onSaved,
}: {
  keyRecord: ApiKey | null;
  accounts: Account[];
  onClose: () => void;
  onSaved: () => void;
}) {
  const [allAccounts, setAllAccounts] = useState(true);
  const [selected, setSelected] = useState<string[]>([]);
  const [pending, setPending] = useState(false);

  useEffect(() => {
    const bound = keyRecord?.allowed_accounts ?? [];
    setAllAccounts(bound.length === 0);
    setSelected(bound);
  }, [keyRecord]);

  function toggle(id: string) {
    setSelected((current) =>
      current.includes(id)
        ? current.filter((item) => item !== id)
        : [...current, id],
    );
  }

  async function save() {
    if (!keyRecord) return;
    if (!allAccounts && selected.length === 0) {
      toast.error("至少选择一个账号，或选择全部账号");
      return;
    }
    setPending(true);
    try {
      await apiPatch(`/keys/${keyRecord.id}`, {
        allowed_accounts: allAccounts ? [] : selected,
      });
      toast.success("账号绑定已保存");
      onSaved();
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "保存失败");
    } finally {
      setPending(false);
    }
  }

  return (
    <Dialog open={Boolean(keyRecord)} onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="max-w-xl">
        <DialogHeader>
          <DialogTitle>账号绑定</DialogTitle>
          <DialogDescription>
            绑定「{keyRecord?.name || keyRecord?.prefix || ""}」可使用的账号。绑定的
            账号全部不可用时直接返回 503，不会回落到其他账号。
          </DialogDescription>
        </DialogHeader>
        <div className="flex flex-col gap-3">
          <div className="flex items-start justify-between gap-4 rounded-tile border border-border bg-canvas px-3 py-2.5">
            <div className="min-w-0">
              <p className="text-13 text-ink">全部账号</p>
              <p className="mt-0.5 text-xs text-muted">
                开启后不限制，按原有轮转规则挑号。
              </p>
            </div>
            <Switch
              checked={allAccounts}
              onCheckedChange={setAllAccounts}
              aria-label="全部账号"
            />
          </div>
          {allAccounts ? null : (
            <>
              <div className="max-h-72 overflow-auto rounded-tile border border-border">
                {accounts.length === 0 ? (
                  <p className="px-3 py-3 text-xs text-muted">暂无账号</p>
                ) : (
                  accounts.map((account) => {
                    const checked = selected.includes(account.id);
                    return (
                      <label
                        key={account.id}
                        className="flex cursor-pointer items-center justify-between gap-3 border-b border-border px-3 py-2 last:border-b-0 hover:bg-canvas"
                      >
                        <span className="min-w-0">
                          <span className="block truncate text-13 text-ink">
                            {accountName(account)}
                          </span>
                          <span className="block truncate text-xs text-muted">
                            {account.id}
                          </span>
                        </span>
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => toggle(account.id)}
                          className="h-4 w-4 shrink-0 accent-[#15803D]"
                        />
                      </label>
                    );
                  })
                )}
              </div>
              <p className="text-xs text-muted">已选 {selected.length} 个账号。</p>
            </>
          )}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>
            取消
          </Button>
          <Button onClick={save} disabled={pending}>
            {pending ? "保存中…" : "保存"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
