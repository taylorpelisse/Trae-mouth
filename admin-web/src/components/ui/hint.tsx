import * as React from "react";
import { Tooltip, TooltipContent, TooltipTrigger } from "./tooltip";

/**
 * 统一的悬停提示。
 *
 * 全站的说明文字、状态详情、以及被截断的完整内容都走这一个组件，页面里不要再
 * 给元素写原生 title，否则鼠标提示会一半是卡片、一半是浏览器的小方块。全局
 * TooltipProvider 已挂在 main.tsx，延迟与收合行为在这里统一。
 */
export function Hint({
  label,
  children,
  side = "top",
  align = "center",
}: {
  label: React.ReactNode;
  children: React.ReactElement;
  side?: "top" | "right" | "bottom" | "left";
  align?: "start" | "center" | "end";
}) {
  // 没有可说的内容时直接渲染子元素，不包一层空提示
  if (label === null || label === undefined || label === "" || label === false) {
    return children;
  }
  return (
    <Tooltip>
      <TooltipTrigger asChild>{children}</TooltipTrigger>
      <TooltipContent side={side} align={align}>
        {label}
      </TooltipContent>
    </Tooltip>
  );
}
