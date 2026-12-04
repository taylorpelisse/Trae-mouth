import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { cn } from "../../lib/cn";

export type SegmentOption<T extends string = string> = {
  value: T;
  label: string;
  disabled?: boolean;
};

/** 滑块滑动时长，与页面切换的 200ms 分开，分段控件略快一点更跟手 */
const DURATION = 175;
const EASE = "cubic-bezier(0.22, 1, 0.36, 1)";

type Thumb = { left: number; width: number };

export function SegmentedControl<T extends string>({
  value,
  onChange,
  options,
  ariaLabel,
  className,
  size = "default",
}: {
  value: T;
  onChange: (value: T) => void;
  options: readonly SegmentOption<T>[];
  ariaLabel?: string;
  className?: string;
  size?: "default" | "sm";
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const buttonRefs = useRef<(HTMLButtonElement | null)[]>([]);
  const [thumb, setThumb] = useState<Thumb | null>(null);
  // 首次测量完成后才开启补间，避免挂载时从左侧滑进来
  const [ready, setReady] = useState(false);
  const enabled = options.filter((option) => !option.disabled);

  function move(direction: number) {
    const index = enabled.findIndex((option) => option.value === value);
    if (index < 0) return;
    const next = enabled[(index + direction + enabled.length) % enabled.length];
    if (next) onChange(next.value);
  }

  const measure = useCallback(() => {
    const index = options.findIndex((option) => option.value === value);
    const node = index >= 0 ? buttonRefs.current[index] : null;
    if (!node) {
      setThumb(null);
      return;
    }
    const width = node.offsetWidth;
    const left = node.offsetLeft;
    // 挂在隐藏容器里量不到尺寸：退回「按钮自己换底色」的老行为
    if (width < 1) {
      setThumb(null);
      return;
    }
    setThumb((prev) =>
      prev && prev.left === left && prev.width === width ? prev : { left, width },
    );
  }, [options, value]);

  useLayoutEffect(() => {
    measure();
  }, [measure]);

  useEffect(() => {
    if (!thumb || ready) return undefined;
    const frame = requestAnimationFrame(() => setReady(true));
    return () => cancelAnimationFrame(frame);
  }, [thumb, ready]);

  useEffect(() => {
    const container = containerRef.current;
    if (!container || typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(() => measure());
    observer.observe(container);
    return () => observer.disconnect();
  }, [measure]);

  return (
    <div
      ref={containerRef}
      role="tablist"
      aria-label={ariaLabel}
      onKeyDown={(event) => {
        if (event.key === "ArrowLeft") {
          event.preventDefault();
          move(-1);
        }
        if (event.key === "ArrowRight") {
          event.preventDefault();
          move(1);
        }
      }}
      className={cn(
        "relative inline-flex items-center rounded-field border border-border bg-card p-1",
        className,
      )}
    >
      {thumb ? (
        <span
          aria-hidden
          className="pointer-events-none absolute bottom-1 left-0 top-1 z-0 rounded-tile bg-ink"
          style={{
            width: thumb.width,
            transform: `translateX(${thumb.left}px)`,
            transition: ready
              ? `transform ${DURATION}ms ${EASE}, width ${DURATION}ms ${EASE}`
              : undefined,
          }}
        />
      ) : null}
      {options.map((option, index) => {
        const active = option.value === value;
        return (
          <button
            key={option.value}
            ref={(node) => {
              buttonRefs.current[index] = node;
            }}
            type="button"
            role="tab"
            aria-selected={active}
            disabled={option.disabled}
            onClick={() => onChange(option.value)}
            className={cn(
              "relative z-10 rounded-tile px-3 font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-40",
              size === "sm" ? "h-7 text-xs" : "h-8 text-13",
              active
                ? thumb
                  ? "text-white"
                  : "bg-ink text-white"
                : "text-muted",
            )}
          >
            {option.label}
          </button>
        );
      })}
    </div>
  );
}
