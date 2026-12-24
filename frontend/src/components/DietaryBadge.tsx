import { Flame, ShieldAlert } from "lucide-react";
import type { VegType } from "../types/api";
import { Badge } from "./ui/badge";

export function DietaryBadge({
  vegType,
  jainFriendly,
}: {
  vegType: VegType;
  jainFriendly?: boolean;
}) {
  if (jainFriendly && vegType === "veg") {
    return (
      <Badge variant="jain">
        <span className="h-1.5 w-1.5 rounded-full bg-teal-600" />
        Jain Veg
      </Badge>
    );
  }
  if (vegType === "veg") {
    return (
      <Badge variant="veg">
        <span className="h-1.5 w-1.5 rounded-full bg-emerald-600" />
        Veg
      </Badge>
    );
  }
  if (vegType === "egg") {
    return (
      <Badge variant="egg">
        <span className="h-1.5 w-1.5 rounded-full bg-amber-600" />
        Egg
      </Badge>
    );
  }
  return (
    <Badge variant="nonveg">
      <span className="h-1.5 w-1.5 rounded-full bg-rose-600" />
      Non-Veg
    </Badge>
  );
}

export function SpiceIndicator({ level }: { level: number }) {
  const safeLevel = Math.max(0, Math.min(5, level));
  return (
    <span
      className="inline-flex items-center gap-0.5 text-[11px] font-medium text-[#78716c]"
      title={`Spice level ${safeLevel}/5`}
    >
      <Flame
        className={`h-3 w-3 ${safeLevel >= 3 ? "text-[#ea580c] fill-[#ea580c]/20" : "text-stone-400"}`}
      />
      <span className="tabular-nums">{safeLevel}/5</span>
    </span>
  );
}

export function AllergenChips({ allergens }: { allergens: string[] }) {
  if (!allergens || allergens.length === 0) {
    return (
      <span className="text-[11px] font-medium text-emerald-700/80">
        No listed allergens
      </span>
    );
  }
  return (
    <div className="flex flex-wrap items-center gap-1">
      {allergens.map((allergen) => (
        <Badge key={allergen} variant="allergen" className="py-0 text-[10px]">
          <ShieldAlert className="h-2.5 w-2.5" />
          {allergen.replace("_", " ")}
        </Badge>
      ))}
    </div>
  );
}
