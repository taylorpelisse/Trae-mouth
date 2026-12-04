import * as React from "react";
import { useLocation } from "react-router-dom";
import * as TooltipPrimitive from "@radix-ui/react-tooltip";
import { cn } from "../../lib/cn";

export const TooltipProvider = TooltipPrimitive.Provider;
export const TooltipTrigger = TooltipPrimitive.Trigger;

/**
 * 提示框：路由切换、窗口失焦、切到其它标签页时强制收起。
 *
 * Radix 原生只在「指针离开触发器后继续移动」或「点击别处」时关闭，
 * 切页时指针往往没有真正离开触发器，提示会一直挂着；这里补上主动收口。
 */
export function Tooltip({
  open,
  onOpenChange,
  ...props
}: React.ComponentPropsWithoutRef<typeof TooltipPrimitive.Root>) {
  const [innerOpen, setInnerOpen] = React.useState(false);
  const controlled = open !== undefined;
  const pathname = useLocation().pathname;

  const handleOpenChange = React.useCallback(
    (next: boolean) => {
      if (!controlled) setInnerOpen(next);
      onOpenChange?.(next);
    },
    [controlled, onOpenChange],
  );

  const close = React.useCallback(() => {
    if (!controlled) setInnerOpen(false);
    onOpenChange?.(false);
  }, [controlled, onOpenChange]);

  // 换页面立即收起；首次挂载不触发，避免对受控用法多报一次关闭
  const mounted = React.useRef(false);
  React.useEffect(() => {
    if (!mounted.current) {
      mounted.current = true;
      return;
    }
    close();
  }, [pathname, close]);

  React.useEffect(() => {
    const onHide = () => close();
    const onVisibility = () => {
      if (document.visibilityState === "hidden") onHide();
    };
    window.addEventListener("blur", onHide);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      window.removeEventListener("blur", onHide);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [close]);

  return (
    <TooltipPrimitive.Root
      {...props}
      open={controlled ? open : innerOpen}
      onOpenChange={handleOpenChange}
    />
  );
}

export const TooltipContent = React.forwardRef<
  React.ElementRef<typeof TooltipPrimitive.Content>,
  React.ComponentPropsWithoutRef<typeof TooltipPrimitive.Content>
>(({ className, sideOffset = 6, ...props }, ref) => (
  <TooltipPrimitive.Portal>
    <TooltipPrimitive.Content
      ref={ref}
      sideOffset={sideOffset}
      className={cn(
        "z-[70] rounded-card border border-border bg-card px-3.5 py-2.5 text-xs text-ink shadow-dock",
        className,
      )}
      {...props}
    />
  </TooltipPrimitive.Portal>
));
TooltipContent.displayName = "TooltipContent";
