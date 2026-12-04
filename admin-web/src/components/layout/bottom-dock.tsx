import { useCallback, useEffect, useLayoutEffect, useRef } from "react";
import { Link, useLocation } from "react-router-dom";
import type { LucideIcon } from "lucide-react";
import { cn } from "../../lib/cn";

export type DockNavItem = {
  path: string;
  label: string;
  icon: LucideIcon;
};

const SCALE = 1.32;
const REACH = 150;
const STIFFNESS = 240;
const DAMPING = 26;
const EPSILON = 0.0015;
const PIN_TAU = 0.06;

type Metric = { w: number; h: number; cx: number };

const clamp01 = (value: number) => (value < 0 ? 0 : value > 1 ? 1 : value);
const smooth = (t: number) => t * t * (3 - 2 * t);

const reduceMotion = () =>
  typeof window !== "undefined" &&
  (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false);

/**
 * 底栏导航：磁吸放大。
 *
 * 放大改的是布局宽度，所以背景栏会跟着变宽。整条栏的位移是「相对指针位置」的：
 * 钉边比例随指针横向位置连续变化 —— 靠左钉左边缘向右长、靠右钉右边缘向左长、
 * 正中间对称生长，不再按半边硬切换，所以在中间附近左右移动不会有大幅度位移。
 *
 * 宽度和位移每帧由同一份弹簧状态算出，不依赖 CSS 补间，两者不会互相错位。
 */
export function BottomDock({ items }: { items: readonly DockNavItem[] }) {
  const location = useLocation();
  const rootRef = useRef<HTMLDivElement>(null);
  const scrollerRef = useRef<HTMLDivElement>(null);
  const itemRefs = useRef<(HTMLAnchorElement | null)[]>([]);
  const metricsRef = useRef<Metric[]>([]);
  const growthRef = useRef<number[]>([]);
  const velocityRef = useRef<number[]>([]);
  const frameRef = useRef(0);
  const lastRef = useRef(0);
  const pointerRef = useRef<number | null>(null);
  const aimRef = useRef<number | null>(null);
  const originRef = useRef(0);
  const restWidthRef = useRef(0);
  const scrollRef = useRef(0);
  // 滚动位移与是否居中都在帧外维护，帧内不再读布局
  const scrollDeltaRef = useRef(0);
  const centeredRef = useRef(true);
  const minShiftRef = useRef(0);
  const shiftRef = useRef(0);
  const pinRef = useRef(0.5);
  const wasActiveRef = useRef(false);
  const dirtyRef = useRef(false);

  /** 按当前弹簧状态写宽度，再按钉边比例写整条栏的位移；帧内不读布局 */
  const render = useCallback(() => {
    const root = rootRef.current;
    const metrics = metricsRef.current;
    if (!root || metrics.length === 0) return;
    const growth = growthRef.current;
    let total = 0;
    for (let index = 0; index < metrics.length; index += 1) {
      const scale = 1 + (SCALE - 1) * growth[index];
      total += metrics[index].w * (SCALE - 1) * growth[index];
      const node = itemRefs.current[index];
      if (!node) continue;
      node.style.width = `${(metrics[index].w * scale).toFixed(2)}px`;
      node.style.setProperty("--dock-s", scale.toFixed(4));
    }
    const scrolled = scrollDeltaRef.current;
    // 居中摆放时宽度涨了 total 会让左边缘左移 total/2，由 mx-auto 重新居中；
    // 窄屏溢出（横向滚动）时左边缘不动。左右两项相减后就只剩这个漂移量。
    // 以前每帧读 getBoundingClientRect：写完宽度再读会强制同步布局，整页重排。
    const drift = centeredRef.current ? total / 2 : 0;
    // pin=0 钉左边缘（向右生长），pin=1 钉右边缘（向左生长），中间连续过渡
    const shift = Math.max(
      drift - total * pinRef.current,
      minShiftRef.current + scrolled,
    );
    shiftRef.current = shift;
    root.style.transform = `translateX(${shift.toFixed(2)}px)`;
  }, []);

  /** 回到静止态量一次自然尺寸，再接管（数值一致，不产生视觉变化） */
  const measure = useCallback(() => {
    const root = rootRef.current;
    const scroller = scrollerRef.current;
    if (!root || !scroller) return;
    const nodes = itemRefs.current;
    if (nodes.length === 0 || nodes.some((node) => !node)) {
      metricsRef.current = [];
      return;
    }
    root.classList.remove("dock-nav--measured");
    root.style.transform = "";
    shiftRef.current = 0;
    for (const node of nodes) {
      node?.style.removeProperty("width");
      node?.style.removeProperty("--dock-s");
    }
    const rootRect = root.getBoundingClientRect();
    const scrollerRect = scroller.getBoundingClientRect();
    const metrics: Metric[] = [];
    for (const node of nodes) {
      const rect = node!.getBoundingClientRect();
      // 布局还没就绪：保持自然流式布局，下次再量
      if (rect.width < 1 || rect.height < 1) {
        metricsRef.current = [];
        return;
      }
      metrics.push({
        w: rect.width,
        h: rect.height,
        cx: rect.left - rootRect.left + rect.width / 2,
      });
    }
    metricsRef.current = metrics;
    growthRef.current = metrics.map(() => 0);
    velocityRef.current = metrics.map(() => 0);
    originRef.current = rootRect.left;
    restWidthRef.current = rootRect.width;
    scrollRef.current = scroller.scrollLeft;
    scrollDeltaRef.current = 0;
    // 内层 px-4 共 32px：还有这么多余量说明 mx-auto 在居中，
    // 不足则是窄屏溢出、左边缘贴着内边距不动
    centeredRef.current = scrollerRect.width - rootRect.width >= 32;
    minShiftRef.current = -(rootRect.left - scrollerRect.left);
    aimRef.current = null;
    pinRef.current = 0.5;
    wasActiveRef.current = false;
    root.classList.add("dock-nav--measured");
    nodes.forEach((node, index) => {
      if (!node) return;
      node.style.setProperty("--dock-w", `${metrics[index].w}px`);
      node.style.setProperty("--dock-h", `${metrics[index].h}px`);
      node.style.width = `${metrics[index].w}px`;
      node.style.setProperty("--dock-s", "1");
    });
    render();
  }, [render]);

  const tick = useCallback(
    (now: number) => {
      frameRef.current = 0;
      const metrics = metricsRef.current;
      const growth = growthRef.current;
      const velocity = velocityRef.current;
      if (metrics.length === 0) return;
      const dt = Math.min(0.032, Math.max(0.001, (now - lastRef.current) / 1000));
      lastRef.current = now;
      const pointer = pointerRef.current;
      const active = pointer !== null;
      const instant = reduceMotion();
      if (active) {
        // 滚动量由 scroll 事件维护，帧内不再读 scrollLeft
        aimRef.current = pointer - originRef.current + scrollDeltaRef.current;
      } else {
        aimRef.current = null;
      }
      const aim = aimRef.current;
      const entering = active && !wasActiveRef.current;
      wasActiveRef.current = active;
      // 钉边比例跟着指针横向位置连续变化，不按半边硬切
      const restWidth = restWidthRef.current;
      const pinTarget =
        aim !== null && restWidth > 0 ? clamp01(aim / restWidth) : pinRef.current;
      pinRef.current =
        instant || entering
          ? pinTarget
          : pinRef.current +
            (pinTarget - pinRef.current) * (1 - Math.exp(-dt / PIN_TAU));
      let moving = Math.abs(pinTarget - pinRef.current) > 0.002;
      if (!moving) pinRef.current = pinTarget;
      const steps = Math.max(1, Math.ceil(dt * 240));
      const step = dt / steps;
      for (let index = 0; index < metrics.length; index += 1) {
        const target =
          aim === null
            ? 0
            : smooth(clamp01(1 - Math.abs(aim - metrics[index].cx) / REACH));
        if (instant) {
          growth[index] = target;
          velocity[index] = 0;
          continue;
        }
        for (let i = 0; i < steps; i += 1) {
          velocity[index] +=
            step * (STIFFNESS * (target - growth[index]) - DAMPING * velocity[index]);
          growth[index] += step * velocity[index];
        }
        if (
          Math.abs(target - growth[index]) < EPSILON &&
          Math.abs(velocity[index]) < EPSILON
        ) {
          growth[index] = target;
          velocity[index] = 0;
        } else {
          moving = true;
        }
      }
      render();
      if (moving) {
        frameRef.current = requestAnimationFrame(tick);
        return;
      }
      // 指针还在栏内时重测会把撑开的宽度当成自然尺寸，等离开再量
      if (dirtyRef.current && !active) {
        dirtyRef.current = false;
        measure();
      }
    },
    [measure, render],
  );

  const schedule = useCallback(() => {
    if (frameRef.current) return;
    lastRef.current = performance.now();
    frameRef.current = requestAnimationFrame(tick);
  }, [tick]);

  const requestMeasure = useCallback(() => {
    // 放大中重测会把撑开的宽度当成自然尺寸，等指针离开再量
    if (pointerRef.current !== null || frameRef.current) {
      dirtyRef.current = true;
      return;
    }
    measure();
  }, [measure]);

  useLayoutEffect(() => {
    measure();
    window.addEventListener("resize", requestMeasure);
    document.fonts?.ready?.then(requestMeasure);
    return () => {
      window.removeEventListener("resize", requestMeasure);
      if (frameRef.current) cancelAnimationFrame(frameRef.current);
    };
  }, [measure, requestMeasure, items]);

  useEffect(() => {
    const scroller = scrollerRef.current;
    if (!scroller) return;
    const onScroll = () => {
      scrollDeltaRef.current = scroller.scrollLeft - scrollRef.current;
      schedule();
    };
    scroller.addEventListener("scroll", onScroll, { passive: true });
    return () => scroller.removeEventListener("scroll", onScroll);
  }, [schedule]);

  useEffect(() => {
    const onBlur = () => {
      pointerRef.current = null;
      schedule();
    };
    window.addEventListener("blur", onBlur);
    return () => window.removeEventListener("blur", onBlur);
  }, [schedule]);

  const onMove = (event: React.PointerEvent<HTMLDivElement>) => {
    if (pointerRef.current === event.clientX) return;
    pointerRef.current = event.clientX;
    schedule();
  };

  const onLeave = () => {
    pointerRef.current = null;
    schedule();
  };

  return (
    <nav
      aria-label="主导航"
      className="app-dock pointer-events-none fixed inset-x-0 bottom-0 z-40"
    >
      {/* 外层只负责窄屏横向滚动，顶部留出放大上扬的空间，避免放大后被裁切 */}
      <div
        ref={scrollerRef}
        className="flex overflow-x-auto px-4 pb-5 pt-8 scrollbar-none"
      >
        <div
          ref={rootRef}
          onPointerMove={onMove}
          onPointerLeave={onLeave}
          onPointerCancel={onLeave}
          className="dock-nav pointer-events-auto relative mx-auto flex shrink-0 items-end gap-1 rounded-card border border-border bg-card/95 p-1.5 shadow-dock backdrop-blur"
        >
          {items.map((item, index) => {
            const active =
              location.pathname === item.path ||
              location.pathname.startsWith(`${item.path}/`);
            const Icon = item.icon;
            return (
              <Link
                key={item.path}
                ref={(node) => {
                  itemRefs.current[index] = node;
                }}
                to={item.path}
                aria-current={active ? "page" : undefined}
                className="dock-item shrink-0"
              >
                <span
                  className={cn(
                    "dock-item-inner flex items-center gap-1.5 rounded-field px-3.5 py-2 text-13 font-medium",
                    active
                      ? "bg-accent text-white"
                      : "text-muted hover:bg-canvas hover:text-ink hover:ring-1 hover:ring-accent",
                  )}
                >
                  <Icon className="h-4 w-4 shrink-0" aria-hidden />
                  <span className="whitespace-nowrap">{item.label}</span>
                </span>
              </Link>
            );
          })}
        </div>
      </div>
    </nav>
  );
}
