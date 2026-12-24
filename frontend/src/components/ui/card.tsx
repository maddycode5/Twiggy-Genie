import { type HTMLAttributes } from "react";
import { cn } from "../../lib/utils";

export function Card({ className, ...props }: HTMLAttributes<HTMLDivElement>) {
  return (
    <div
      className={cn(
        "rounded-2xl border border-[#eadccb] bg-white text-[#1c1917] shadow-[0_2px_12px_rgba(28,25,23,0.04)]",
        className
      )}
      {...props}
    />
  );
}
