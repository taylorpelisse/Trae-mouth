import type { ReactNode } from "react";
import { LoaderCircle } from "lucide-react";
import { Badge } from "./badge";

export type StatusTone =
  | "default"
  | "muted"
  | "success"
  | "warning"
  | "danger"
  | "accent"
  | "pending";

export function StatusBadge({
  label,
  tone = "muted",
  busy = false,
}: {
  label: ReactNode;
  tone?: StatusTone;
  busy?: boolean;
}) {
  return (
    <Badge variant={tone}>
      {busy ? <LoaderCircle className="mr-1 h-3 w-3 animate-spin" /> : null}
      {label}
    </Badge>
  );
}
