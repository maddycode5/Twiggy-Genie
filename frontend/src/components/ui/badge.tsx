import { cva, type VariantProps } from "class-variance-authority";
import { type HTMLAttributes } from "react";
import { cn } from "../../lib/utils";

const badgeVariants = cva(
  "inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-semibold tracking-tight whitespace-nowrap",
  {
    variants: {
      variant: {
        default: "border-[#eadccb] bg-[#fbf1e4] text-[#57534e]",
        orange: "border-orange-200 bg-[#ffedd5] text-[#c2410c]",
        veg: "border-emerald-200 bg-emerald-50 text-emerald-800",
        jain: "border-teal-200 bg-teal-50 text-teal-800",
        egg: "border-amber-200 bg-amber-50 text-amber-800",
        nonveg: "border-rose-200 bg-rose-50 text-rose-800",
        allergen: "border-rose-200/80 bg-rose-50/70 text-rose-700",
        charcoal: "border-stone-700 bg-[#1c1917] text-[#fff7ed]",
        warning: "border-amber-300 bg-amber-50 text-amber-900",
      },
    },
    defaultVariants: {
      variant: "default",
    },
  }
);

export interface BadgeProps
  extends HTMLAttributes<HTMLSpanElement>,
    VariantProps<typeof badgeVariants> {}

export function Badge({ className, variant, ...props }: BadgeProps) {
  return <span className={cn(badgeVariants({ variant }), className)} {...props} />;
}
