import type { ReactNode } from "react";
import { cn } from "../../lib/cn";

export type KeyValueItem = [label: ReactNode, value: ReactNode];

export function KeyValueList({
  items,
  className,
}: {
  items: KeyValueItem[];
  className?: string;
}) {
  return (
    <dl className={cn("divide-y divide-border/70 text-13", className)}>
      {items.map(([label, value], index) => (
        <div
          key={index}
          className="flex items-start justify-between gap-4 py-2.5"
        >
          <dt className="shrink-0 text-muted">{label}</dt>
          <dd className="break-all text-right text-ink">{value}</dd>
        </div>
      ))}
    </dl>
  );
}
