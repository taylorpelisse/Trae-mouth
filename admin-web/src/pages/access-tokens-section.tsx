import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus, Power, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { apiDelete, apiGet, apiPatch, apiPost } from "../lib/api";
import { formatTime } from "../lib/format";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { ConfirmDialog } from "../components/ui/confirm-dialog";
import { CopyButton } from "../components/ui/copy-button";
import { SectionCard } from "../components/ui/card";
import { FormField, SelectField } from "../components/ui/form-field";
import { Input } from "../components/ui/input";

type AccessToken = {
  id: number;
  name: string;
  prefix: string;
  scope: "readonly" | "admin";
  enabled: boolean;
  expires_at: number | null;
  created_at: number;
  last_used_at: number | null;
  last_used_ip: string;
};

const EXPIRY_OPTIONS = [
  ["0", "永不过期"],
  ["7", "7 天"],
  ["30", "30 天"],
  ["90", "90 天"],
] as const;

function expiryValue(days: string): number | null {
  const value = Number(days);
  if (!value) return null;
  return Math.floor(Date.now() / 1000) + value * 86400;
}

export function AccessTokensSection() {
  const queryClient = useQueryClient();
  const [name, setName] = useState("");
  const [scope, setScope] = useState("readonly");
  const [expiry, setExpiry] = useState("0");
  const [created, setCreated] = useState<string>("");
  const [deleteTarget, setDeleteTarget] = useState<AccessToken | null>(null);

  const query = useQuery({
    queryKey: ["admin", "access-tokens"],
    queryFn: () =>
      apiGet<{ ok: boolean; items: AccessToken[] }>("/access-tokens"),
  });
  const items = query.data?.items ?? [];

  const createMutation = useMutation({
    mutationFn: () =>
      apiPost<{ ok: boolean; token: string }>("/access-tokens", {
        name: name.trim(),
        scope,
        expires_at: expiryValue(expiry),
      }),
    onSuccess: (data) => {
      setCreated(data.token);
      setName("");
      toast.success("访问令牌已创建");
      queryClient.invalidateQueries({ queryKey: ["admin", "access-tokens"] });
    },
    onError: (error: Error) => toast.error(error.message),
  });
  const updateMutation = useMutation({
    mutationFn: ({ id, enabled }: { id: number; enabled: boolean }) =>
      apiPatch(`/access-tokens/${id}`, { enabled }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin", "access-tokens"] });
    },
    onError: (error: Error) => toast.error(error.message),
  });
  const deleteMutation = useMutation({
    mutationFn: (id: number) => apiDelete(`/access-tokens/${id}`),
    onSuccess: () => {
      toast.success("访问令牌已删除");
      queryClient.invalidateQueries({ queryKey: ["admin", "access-tokens"] });
    },
    onError: (error: Error) => toast.error(error.message),
  });

  return (
    <>
      <SectionCard
      title="访问令牌"
      description="给脚本、CI 或外部面板调用管理接口；明文只在创建时显示一次，令牌管理只允许浏览器会话操作"
    >
      <div className="grid gap-3">
        <div className="grid gap-3 md:grid-cols-[1fr_160px_160px_auto] md:items-end">
          <FormField label="名称" htmlFor="token-name">
            <Input
              id="token-name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder="例如：Tangerine 个人 Key"
            />
          </FormField>
          <SelectField
            label="权限"
            value={scope}
            onValueChange={setScope}
            ariaLabel="令牌权限"
            options={[
              { value: "readonly", label: "只读（仅查看）" },
              { value: "admin", label: "管理员（可调用一般写接口）" },
            ]}
          />
          <SelectField
            label="有效期"
            value={expiry}
            onValueChange={setExpiry}
            ariaLabel="令牌有效期"
            options={EXPIRY_OPTIONS.map(([value, label]) => ({
              value,
              label,
            }))}
          />
          <Button
            onClick={() => createMutation.mutate()}
            disabled={!name.trim() || createMutation.isPending}
          >
            <Plus className="h-4 w-4" />
            创建
          </Button>
        </div>

        {created ? (
          <div className="rounded-tile border border-success/30 bg-success/10 p-3">
            <p className="text-xs text-muted">
              令牌明文仅显示一次，请立即复制保存：
            </p>
            <div className="mt-2 flex items-center gap-2">
              <code className="min-w-0 flex-1 break-all rounded-field border border-border bg-canvas px-3 py-2 font-mono text-xs">
                {created}
              </code>
              <CopyButton
                value={created}
                tooltip="复制访问令牌"
                successMessage="已复制访问令牌"
                className="h-8 w-8"
              />
            </div>
            <Button
              variant="ghost"
              size="sm"
              className="mt-2"
              onClick={() => setCreated("")}
            >
              关闭
            </Button>
          </div>
        ) : null}

        {items.length === 0 ? (
          <p className="rounded-tile border border-dashed border-border p-4 text-xs text-muted">
            暂无访问令牌。创建后可用于脚本或外部面板调用管理接口。
          </p>
        ) : (
          <div className="overflow-x-auto rounded-tile border border-border">
            <table className="w-full text-left text-xs">
              <thead className="bg-canvas text-muted">
                <tr>
                  <th className="px-3 py-2 font-medium">名称</th>
                  <th className="px-3 py-2 font-medium">前缀</th>
                  <th className="px-3 py-2 font-medium">权限</th>
                  <th className="px-3 py-2 font-medium">有效期</th>
                  <th className="px-3 py-2 font-medium">最后使用</th>
                  <th className="px-3 py-2 text-right font-medium">操作</th>
                </tr>
              </thead>
              <tbody>
                {items.map((item) => (
                  <tr key={item.id} className="border-t border-border">
                    <td className="px-3 py-2 text-ink">{item.name}</td>
                    <td className="px-3 py-2 font-mono text-muted">
                      {item.prefix}…
                    </td>
                    <td className="px-3 py-2">
                      <Badge variant={item.scope === "admin" ? "accent" : "muted"}>
                        {item.scope === "admin" ? "管理员" : "只读"}
                      </Badge>
                    </td>
                    <td className="px-3 py-2 text-muted">
                      {item.expires_at ? formatTime(item.expires_at) : "永不过期"}
                    </td>
                    <td className="px-3 py-2 text-muted">
                      {item.last_used_at
                        ? `${formatTime(item.last_used_at)}${
                            item.last_used_ip
                              ? ` · ${item.last_used_ip}`
                              : ""
                          }`
                        : "从未"}
                    </td>
                    <td className="px-3 py-2">
                      <div className="flex items-center justify-end gap-1">
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() =>
                            updateMutation.mutate({
                              id: item.id,
                              enabled: !item.enabled,
                            })
                          }
                        >
                          <Power className="h-3.5 w-3.5" />
                          {item.enabled ? "停用" : "启用"}
                        </Button>
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() => setDeleteTarget(item)}
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </Button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </SectionCard>
      <ConfirmDialog
        open={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open) setDeleteTarget(null);
        }}
        title="删除访问令牌"
        description={`删除「${deleteTarget?.name || ""}」后令牌立即失效，确定？`}
        confirmLabel="删除"
        danger
        pending={deleteMutation.isPending}
        onConfirm={() => {
          if (!deleteTarget) return;
          deleteMutation.mutate(deleteTarget.id, {
            onSettled: () => setDeleteTarget(null),
          });
        }}
      />
    </>
  );
}
