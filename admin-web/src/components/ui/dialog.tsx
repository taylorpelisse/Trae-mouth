import * as React from "react";
import * as DialogPrimitive from "@radix-ui/react-dialog";
import { X } from "lucide-react";
import { cn } from "../../lib/cn";

/** 退出动画最长 180ms，留余量再卸载 */
const EXIT_MS = 220;

const DialogClosingContext = React.createContext(false);

/**
 * 关闭只有一个入口：外部 open 变 false。
 * × / 点外部 / Esc 走 onOpenChange；页脚「取消/关闭」直接 setState 也一样落在这里。
 *
 * 进出场统一用 transition（不用 keyframes）：同一组属性、同一条过渡，
 * 不会出现「淡出后动画重播一帧」的闪烁。
 */
export function Dialog({
  modal = false,
  open,
  defaultOpen,
  onOpenChange,
  ...props
}: React.ComponentProps<typeof DialogPrimitive.Root>) {
  const controlled = open !== undefined;
  const [innerOpen, setInnerOpen] = React.useState(defaultOpen ?? false);
  const [renderedOpen, setRenderedOpen] = React.useState(
    controlled ? Boolean(open) : (defaultOpen ?? false),
  );
  const [closing, setClosing] = React.useState(false);
  const timerRef = React.useRef(0);

  const externalOpen = controlled ? Boolean(open) : innerOpen;

  const [prevExternal, setPrevExternal] = React.useState(externalOpen);
  if (externalOpen !== prevExternal) {
    setPrevExternal(externalOpen);
    if (externalOpen) {
      window.clearTimeout(timerRef.current);
      setClosing(false);
      setRenderedOpen(true);
    } else if (renderedOpen) {
      setClosing(true);
    }
  }

  React.useEffect(() => {
    if (!closing) return undefined;
    timerRef.current = window.setTimeout(() => {
      // 只卸载，不在这里清 closing：清掉会让组件在卸载前又渲染成「打开」的样子
      setRenderedOpen(false);
      setClosing(false);
    }, EXIT_MS);
    return () => window.clearTimeout(timerRef.current);
  }, [closing]);

  React.useEffect(() => () => window.clearTimeout(timerRef.current), []);

  const handleOpenChange = React.useCallback(
    (next: boolean) => {
      if (!controlled) setInnerOpen(next);
      onOpenChange?.(next);
    },
    [controlled, onOpenChange],
  );

  return (
    <DialogClosingContext.Provider value={closing}>
      <DialogPrimitive.Root
        modal={modal}
        open={renderedOpen}
        onOpenChange={handleOpenChange}
        {...props}
      />
    </DialogClosingContext.Provider>
  );
}

/** 与右上角 × 同一条关闭路径，页脚按钮可以直接用 */
export const DialogClose = DialogPrimitive.Close;

/**
 * 入场时序要绑在「面板真正挂到 DOM」这一刻，而不是组件挂载那一刻：
 * DialogContent / SheetContent 的函数体在页面加载时就会执行（Radix 内部不渲染而已），
 * 用 useEffect 起跑的话，等用户真正打开弹窗时 entered 早就是 true 了，动画不会播。
 *
 * attach(node) 在 ref 回调里调用：先画一帧起始态，第二帧再切到最终态。
 */
function useEnterOnMount() {
  const [entered, setEntered] = React.useState(false);
  const frames = React.useRef<number[]>([]);

  const attach = React.useCallback((node: HTMLElement | null) => {
    frames.current.forEach((id) => cancelAnimationFrame(id));
    frames.current = [];
    if (!node) {
      setEntered(false);
      return;
    }
    setEntered(false);
    const first = requestAnimationFrame(() => {
      const second = requestAnimationFrame(() => setEntered(true));
      frames.current.push(second);
    });
    frames.current.push(first);
  }, []);

  React.useEffect(
    () => () => frames.current.forEach((id) => cancelAnimationFrame(id)),
    [],
  );

  return [entered, attach] as const;
}

export const DialogContent = React.forwardRef<
  React.ElementRef<typeof DialogPrimitive.Content>,
  React.ComponentPropsWithoutRef<typeof DialogPrimitive.Content>
>(({ className, children, style, ...props }, ref) => {
  const closing = React.useContext(DialogClosingContext);
  const [entered, attach] = useEnterOnMount();
  const outerRef = React.useRef(ref);
  outerRef.current = ref;
  const setRef = React.useCallback(
    (node: HTMLDivElement | null) => {
      attach(node);
      const target = outerRef.current;
      if (typeof target === "function") target(node);
      else if (target) (target as React.MutableRefObject<HTMLDivElement | null>).current = node;
    },
    [attach],
  );
  const hidden = closing || !entered;
  return (
    <DialogPrimitive.Portal>
      <div
        aria-hidden
        className="fixed inset-0 z-50 bg-ink/30"
        style={{
          opacity: hidden ? 0 : 1,
          transition: "opacity 160ms cubic-bezier(0.4, 0, 0.2, 1)",
        }}
      />
      <div className="pointer-events-none fixed inset-0 z-50 flex items-center justify-center p-4">
        <DialogPrimitive.Content
          ref={setRef}
          className={cn(
            "pointer-events-auto relative grid max-h-[85vh] w-full max-w-lg gap-4 overflow-y-auto overflow-x-hidden overscroll-contain rounded-panel border border-border bg-card px-5 py-4 shadow-dock focus:outline-none",
            className,
          )}
          style={{
            ...style,
            opacity: hidden ? 0 : 1,
            transform: hidden
              ? `scale(${closing ? 0.98 : 0.96}) translateY(${closing ? 0 : 6}px)`
              : "none",
            transition: closing
              ? "opacity 150ms cubic-bezier(0.4, 0, 0.2, 1), transform 150ms cubic-bezier(0.4, 0, 0.2, 1)"
              : "opacity 200ms cubic-bezier(0.22, 1, 0.36, 1), transform 200ms cubic-bezier(0.22, 1, 0.36, 1)",
            pointerEvents: closing ? "none" : undefined,
          }}
          {...props}
        >
          {children}
          <DialogPrimitive.Close
            className="absolute right-5 top-5 rounded-chip p-1 text-muted opacity-70 transition-opacity hover:opacity-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ink/15"
            aria-label="关闭"
          >
            <X className="h-4 w-4" />
          </DialogPrimitive.Close>
        </DialogPrimitive.Content>
      </div>
    </DialogPrimitive.Portal>
  );
});
DialogContent.displayName = "DialogContent";

export const DialogHeader = ({
  className,
  ...props
}: React.HTMLAttributes<HTMLDivElement>) => (
  <div className={cn("flex flex-col gap-1.5 text-left", className)} {...props} />
);

export const DialogTitle = React.forwardRef<
  React.ElementRef<typeof DialogPrimitive.Title>,
  React.ComponentPropsWithoutRef<typeof DialogPrimitive.Title>
>(({ className, ...props }, ref) => (
  <DialogPrimitive.Title
    ref={ref}
    className={cn("text-lg font-semibold leading-7 text-ink", className)}
    {...props}
  />
));
DialogTitle.displayName = "DialogTitle";

export const DialogDescription = React.forwardRef<
  React.ElementRef<typeof DialogPrimitive.Description>,
  React.ComponentPropsWithoutRef<typeof DialogPrimitive.Description>
>(({ className, ...props }, ref) => (
  <DialogPrimitive.Description
    ref={ref}
    className={cn("text-13 text-muted", className)}
    {...props}
  />
));
DialogDescription.displayName = "DialogDescription";

export const DialogFooter = ({
  className,
  ...props
}: React.HTMLAttributes<HTMLDivElement>) => (
  <div
    className={cn("flex flex-wrap items-center justify-end gap-2", className)}
    {...props}
  />
);

export const SheetContent = React.forwardRef<
  React.ElementRef<typeof DialogPrimitive.Content>,
  React.ComponentPropsWithoutRef<typeof DialogPrimitive.Content>
>(({ className, children, style, ...props }, ref) => {
  const closing = React.useContext(DialogClosingContext);
  const [entered, attach] = useEnterOnMount();
  const hidden = closing || !entered;

  // 面板只在打开时才挂到 DOM，所以宽度测量和入场时序都放在 ref 回调里
  const outerRef = React.useRef(ref);
  outerRef.current = ref;

  const setRef = React.useCallback(
    (node: HTMLDivElement | null) => {
      attach(node);
      if (node) {
        document.body.style.setProperty("--sheet-width", `${node.offsetWidth}px`);
      } else {
        document.body.style.removeProperty("--sheet-width");
        delete document.body.dataset.sheet;
      }
      const target = outerRef.current;
      if (typeof target === "function") target(node);
      else if (target) (target as React.MutableRefObject<HTMLDivElement | null>).current = node;
    },
    [attach],
  );

  // 与面板的入场起点对齐：下一帧才开始推页面，关闭时立刻撤回
  React.useEffect(() => {
    if (entered && !closing) {
      document.body.dataset.sheet = "open";
    } else {
      delete document.body.dataset.sheet;
    }
  }, [entered, closing]);

  React.useEffect(
    () => () => {
      delete document.body.dataset.sheet;
    },
    [],
  );

  return (
    <DialogPrimitive.Portal>
      <DialogPrimitive.Content
        ref={setRef}
        className={cn(
          "fixed inset-y-0 right-0 z-50 w-full max-w-md overflow-y-auto overscroll-contain border-l border-border bg-card p-6 focus:outline-none",
          className,
        )}
        style={{
          ...style,
          transform: hidden ? "translateX(100%)" : "none",
          transition: closing
            ? "transform 180ms cubic-bezier(0.4, 0, 0.2, 1)"
            : "transform 320ms cubic-bezier(0.22, 1, 0.36, 1)",
        }}
        {...props}
      >
        {children}
        <DialogPrimitive.Close
          className="absolute right-5 top-5 rounded-chip p-1 text-muted opacity-70 transition-opacity hover:opacity-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ink/15"
          aria-label="关闭"
        >
          <X className="h-4 w-4" />
        </DialogPrimitive.Close>
      </DialogPrimitive.Content>
    </DialogPrimitive.Portal>
  );
});
SheetContent.displayName = "SheetContent";
