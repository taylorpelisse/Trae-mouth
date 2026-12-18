import * as React from "react";
import * as SelectPrimitive from "@radix-ui/react-select";
import { Check, ChevronDown } from "lucide-react";
import { cn } from "../../lib/cn";

/** 关闭时先播放 110ms 退出动画，再真正把 open 置 false */
const CLOSE_MS = 110;

const SelectClosingContext = React.createContext(false);

export function Select({
  open,
  defaultOpen,
  onOpenChange,
  ...props
}: React.ComponentProps<typeof SelectPrimitive.Root>) {
  const [innerOpen, setInnerOpen] = React.useState(defaultOpen ?? false);
  const [closing, setClosing] = React.useState(false);
  const timerRef = React.useRef(0);
  const isOpen = open ?? innerOpen;

  React.useEffect(() => () => window.clearTimeout(timerRef.current), []);

  const handleOpenChange = React.useCallback(
    (next: boolean) => {
      if (next) {
        window.clearTimeout(timerRef.current);
        setClosing(false);
        if (open === undefined) setInnerOpen(true);
        onOpenChange?.(true);
        return;
      }
      // 已经在收尾就忽略重复的关闭请求
      if (closing) return;
      setClosing(true);
      window.clearTimeout(timerRef.current);
      timerRef.current = window.setTimeout(() => {
        setClosing(false);
        if (open === undefined) setInnerOpen(false);
        onOpenChange?.(false);
      }, CLOSE_MS);
    },
    [closing, onOpenChange, open],
  );

  return (
    <SelectClosingContext.Provider value={closing}>
      <SelectPrimitive.Root open={isOpen} onOpenChange={handleOpenChange} {...props} />
    </SelectClosingContext.Provider>
  );
}

export const SelectValue = React.forwardRef<
  React.ElementRef<typeof SelectPrimitive.Value>,
  React.ComponentPropsWithoutRef<typeof SelectPrimitive.Value>
>(({ className, ...props }, ref) => (
  // Radix 1.2.6 的 SelectValue 会把 className/style 丢掉（内部固定 style），
  // 所以截断必须放在外层 span 上，否则长文本仍会撑出触发框。
  <span
    className={cn(
      "block min-w-0 flex-1 overflow-hidden text-ellipsis whitespace-nowrap text-left",
      className,
    )}
  >
    <SelectPrimitive.Value ref={ref} {...props} />
  </span>
));
SelectValue.displayName = "SelectValue";

export const SelectTrigger = React.forwardRef<
  React.ElementRef<typeof SelectPrimitive.Trigger>,
  React.ComponentPropsWithoutRef<typeof SelectPrimitive.Trigger>
>(({ className, children, ...props }, ref) => (
  <SelectPrimitive.Trigger
    ref={ref}
    className={cn(
      "group flex h-9 w-full items-center justify-between gap-2 whitespace-nowrap rounded-field border border-border bg-card px-3 text-13 text-ink transition-shadow focus:outline-none focus-visible:outline-none data-[state=open]:ring-2 data-[state=open]:ring-accent/40 disabled:cursor-not-allowed disabled:opacity-50",
      className,
    )}
    {...props}
  >
    {children}
      <SelectPrimitive.Icon asChild>
        <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted transition-transform duration-150 group-data-[state=open]:rotate-180" />
    </SelectPrimitive.Icon>
  </SelectPrimitive.Trigger>
));
SelectTrigger.displayName = "SelectTrigger";

export const SelectContent = React.forwardRef<
  React.ElementRef<typeof SelectPrimitive.Content>,
  React.ComponentPropsWithoutRef<typeof SelectPrimitive.Content>
>(({ className, children, position = "popper", sideOffset = 6, ...props }, ref) => {
  const closing = React.useContext(SelectClosingContext);
  return (
    <SelectPrimitive.Portal>
      <SelectPrimitive.Content
        ref={ref}
        position={position}
        sideOffset={sideOffset}
        data-closing={closing ? "" : undefined}
        className={cn(
          "select-content z-[60] max-h-72 min-w-[8rem] overflow-y-auto rounded-tile border border-border bg-card p-1 text-13 text-ink shadow-dock",
          className,
        )}
        {...props}
      >
        <SelectPrimitive.Viewport className="select-viewport p-0">
          {children}
        </SelectPrimitive.Viewport>
      </SelectPrimitive.Content>
    </SelectPrimitive.Portal>
  );
});
SelectContent.displayName = "SelectContent";

export const SelectItem = React.forwardRef<
  React.ElementRef<typeof SelectPrimitive.Item>,
  React.ComponentPropsWithoutRef<typeof SelectPrimitive.Item>
>(({ className, children, ...props }, ref) => (
  <SelectPrimitive.Item
    ref={ref}
    className={cn(
      "relative flex cursor-pointer select-none items-center rounded-chip py-1.5 pl-7 pr-2 outline-none data-[highlighted]:bg-canvas data-[disabled]:pointer-events-none data-[disabled]:opacity-50",
      className,
    )}
    {...props}
  >
    <span className="absolute left-2 flex h-3.5 w-3.5 items-center justify-center">
      <SelectPrimitive.ItemIndicator>
        <Check className="h-3.5 w-3.5 text-accent" />
      </SelectPrimitive.ItemIndicator>
    </span>
    <SelectPrimitive.ItemText>{children}</SelectPrimitive.ItemText>
  </SelectPrimitive.Item>
));
SelectItem.displayName = "SelectItem";
