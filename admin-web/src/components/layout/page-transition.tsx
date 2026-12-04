import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { useLocation, useOutlet } from "react-router-dom";

/** 淡出 + 淡入，各 100ms，合计 200ms */
const HALF = 100;

type Layer = { path: string; node: ReactNode };

/**
 * 页面切换过渡：先 100ms 淡出旧页面，再换内容 100ms 淡入新页面。
 *
 * 不比较元素身份：useOutlet() 每次渲染都会新建元素，拿它当依赖会触发
 * 渲染期 setState 死循环（Too many re-renders），整棵 React 树会被卸载。
 * 这里只在 pathname 变化时用一个定时器换内容，旧页面在淡出期间保持挂载不重挂。
 */
export function PageTransition() {
  const outlet = useOutlet();
  const path = useLocation().pathname;
  const latest = useRef<Layer>({ path, node: outlet });
  latest.current = { path, node: outlet };

  const [shown, setShown] = useState<Layer>({ path, node: outlet });
  const shownRef = useRef<Layer>(shown);
  shownRef.current = shown;

  useEffect(() => {
    if (shownRef.current.path === path) return undefined;
    // 淡出到 0 后换成新页面，再淡入；淡出期间旧页面原地保持挂载
    const timer = window.setTimeout(() => setShown(latest.current), HALF);
    return () => window.clearTimeout(timer);
  }, [path]);

  const leaving = shown.path !== path;

  return (
    <div
      className="transition-opacity ease-out"
      style={{
        opacity: leaving ? 0 : 1,
        transitionDuration: `${HALF}ms`,
        pointerEvents: leaving ? "none" : undefined,
      }}
    >
      {shown.node}
    </div>
  );
}
