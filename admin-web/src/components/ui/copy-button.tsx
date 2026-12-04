import { ClipboardCopy } from "lucide-react";
import { toast } from "sonner";
import { copyText } from "../../lib/format";
import type { ButtonProps } from "./button";
import { IconAction } from "./icon-action";

export function CopyButton({
  value,
  tooltip = "复制",
  successMessage = "已复制",
  ...props
}: {
  value: string;
  tooltip?: string;
  successMessage?: string;
} & Omit<ButtonProps, "onClick">) {
  return (
    <IconAction
      label={tooltip}
      onClick={() => {
        void copyText(value).then(() => toast.success(successMessage));
      }}
      {...props}
    >
      <ClipboardCopy className="h-4 w-4" />
    </IconAction>
  );
}

export function CopyLine({
  label,
  value,
  mono = true,
}: {
  label: string;
  value: string;
  mono?: boolean;
}) {
  return (
    <div className="flex items-center gap-2 rounded-tile border border-border bg-canvas px-3 py-2">
      <span className="w-40 shrink-0 text-xs text-muted">{label}</span>
      <code className={`min-w-0 flex-1 truncate text-xs ${mono ? "font-mono" : ""}`}>
        {value}
      </code>
      <CopyButton
        value={value}
        tooltip={`复制${label}`}
        className="h-8 w-8"
      />
    </div>
  );
}
