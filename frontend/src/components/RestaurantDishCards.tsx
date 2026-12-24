import { motion } from "framer-motion";
import { Clock, MapPin, Plus, ShieldCheck, Star, Store } from "lucide-react";
import { useState } from "react";
import { formatINR } from "../lib/utils";
import type { DishItem, DisplayMode, RestaurantWithDishes } from "../types/api";
import { AllergenChips, DietaryBadge, SpiceIndicator } from "./DietaryBadge";
import { Badge } from "./ui/badge";
import { Button } from "./ui/button";

export function RestaurantDishCards({
  dishes,
  restaurants,
  displayMode,
  onAddDish,
  onViewMenu,
}: {
  dishes?: DishItem[];
  restaurants?: RestaurantWithDishes[];
  displayMode?: DisplayMode;
  onAddDish: (dishId: string) => Promise<void>;
  onViewMenu?: (restaurantId: string) => void;
}) {
  const [addingId, setAddingId] = useState<string | null>(null);

  const handleAdd = async (dishId: string) => {
    setAddingId(dishId);
    try {
      await onAddDish(dishId);
    } finally {
      setAddingId(null);
    }
  };

  // Preserve canonical ranking order for RECOMMENDATION and GUARDRAIL_VIOLATION views
  // (never silently regroup ranked dishes by restaurant).
  const hasExplicitOrder =
    Boolean(dishes && dishes.some((d) => typeof d.display_order === "number"));
  const preferFlatOrdered =
    displayMode === "RECOMMENDATION" ||
    displayMode === "GUARDRAIL_VIOLATION" ||
    !restaurants ||
    restaurants.length === 0 ||
    hasExplicitOrder;

  if (!preferFlatOrdered && restaurants && restaurants.length > 0) {
    return (
      <div className="mt-3 space-y-3">
        {restaurants.slice(0, 4).map((rest) => (
          <motion.div
            key={rest.id}
            initial={{ opacity: 0, y: 6 }}
            animate={{ opacity: 1, y: 0 }}
            className="overflow-hidden rounded-2xl border border-[#eadccb] bg-white"
          >
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#f3e4d0] bg-[#fffaf5] px-4 py-2.5">
              <div className="min-w-0">
                <div className="flex items-center gap-2">
                  <Store className="h-4 w-4 shrink-0 text-[#ea580c]" />
                  <h4 className="truncate text-sm font-bold text-[#1c1917]">{rest.name}</h4>
                  <Badge variant={rest.is_open ? "veg" : "nonveg"}>
                    {rest.is_open ? "Open" : "Closed"}
                  </Badge>
                </div>
                <div className="mt-0.5 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[11px] text-[#57534e]">
                  <span>{rest.cuisine}</span>
                  <span className="inline-flex items-center gap-0.5 font-semibold text-[#1c1917] tabular-nums">
                    <Star className="h-3 w-3 fill-amber-400 text-amber-500" />
                    {rest.rating.toFixed(1)}
                  </span>
                  <span className="inline-flex items-center gap-0.5">
                    <MapPin className="h-3 w-3 text-[#ea580c]" />
                    {rest.city}
                    {typeof rest.distance_km === "number" ? ` · ${rest.distance_km} km` : ""}
                  </span>
                </div>
              </div>
              {onViewMenu && (
                <Button variant="outline" size="sm" onClick={() => onViewMenu(rest.id)}>
                  View menu
                </Button>
              )}
            </div>
            <div className="divide-y divide-[#f3e4d0]">
              {rest.matching_dishes.slice(0, 4).map((dish) => (
                <DishRow
                  key={dish.id}
                  dish={dish}
                  disabled={!rest.is_open || !dish.is_available}
                  loading={addingId === dish.id}
                  onAdd={() => handleAdd(dish.id)}
                />
              ))}
            </div>
          </motion.div>
        ))}
      </div>
    );
  }

  if (!dishes || dishes.length === 0) return null;

  // Sort strictly by display_order when supplied, otherwise preserve backend order verbatim.
  const orderedDishes = hasExplicitOrder
    ? [...dishes].sort((a, b) => (a.display_order ?? 9999) - (b.display_order ?? 9999))
    : dishes;

  return (
    <div className="mt-3 overflow-hidden rounded-2xl border border-[#eadccb] bg-white">
      {displayMode === "GUARDRAIL_VIOLATION" && (
        <div className="flex items-center gap-1.5 border-b border-[#f3e4d0] bg-emerald-50/70 px-4 py-2 text-[11px] font-bold text-emerald-800">
          <ShieldCheck className="h-3.5 w-3.5 text-emerald-600" />
          Permitted safe alternatives
        </div>
      )}
      <div className="divide-y divide-[#f3e4d0]">
        {orderedDishes.slice(0, 8).map((dish, idx) => {
          const restId = dish.restaurant_id || dish.restaurant?.id;
          const restName = dish.restaurant_name || dish.restaurant?.name;
          const rank = dish.display_order ?? (displayMode === "RECOMMENDATION" ? idx + 1 : undefined);
          return (
            <DishRow
              key={`${dish.id}-${idx}`}
              dish={dish}
              rank={rank}
              restaurantName={restName}
              onViewMenu={restId && onViewMenu ? () => onViewMenu(restId) : undefined}
              disabled={dish.restaurant?.is_open === false || !dish.is_available}
              loading={addingId === dish.id}
              onAdd={() => handleAdd(dish.id)}
            />
          );
        })}
      </div>
    </div>
  );
}

function DishRow({
  dish,
  rank,
  restaurantName,
  onViewMenu,
  disabled,
  loading,
  onAdd,
}: {
  dish: DishItem;
  rank?: number;
  restaurantName?: string;
  onViewMenu?: () => void;
  disabled: boolean;
  loading: boolean;
  onAdd: () => void;
}) {
  const displayName = dish.name || dish.dish_name || dish.id;
  return (
    <div
      data-dish-id={dish.id}
      data-display-order={rank}
      className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 hover:bg-[#fffaf5]/70 transition-colors"
    >
      <div className="min-w-0 flex-1 space-y-1.5">
        <div className="flex flex-wrap items-center gap-2">
          {typeof rank === "number" && (
            <span className="inline-flex h-5 min-w-[1.25rem] items-center justify-center rounded-md bg-[#ffedd5] px-1 text-[10px] font-extrabold text-[#c2410c] tabular-nums">
              #{rank}
            </span>
          )}
          <DietaryBadge vegType={dish.veg_type} jainFriendly={dish.jain_friendly} />
          <span className="text-sm font-semibold text-[#1c1917]">{displayName}</span>
          <span className="font-mono text-[10px] text-[#a8a29e]">{dish.id}</span>
        </div>
        {restaurantName && (
          <div className="flex items-center gap-2 text-[11px] text-[#57534e]">
            <span className="inline-flex items-center gap-1 font-medium text-[#44403c]">
              <Store className="h-3 w-3 text-[#ea580c]" />
              {restaurantName}
            </span>
            {onViewMenu && (
              <button
                type="button"
                onClick={onViewMenu}
                className="text-[11px] font-semibold text-[#c2410c] hover:underline cursor-pointer"
              >
                View menu
              </button>
            )}
          </div>
        )}
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-[#57534e]">
          <span className="font-bold text-[#1c1917] tabular-nums">{formatINR(dish.price)}</span>
          <span className="inline-flex items-center gap-1 tabular-nums">
            <Clock className="h-3 w-3 text-[#ea580c]" />
            {dish.eta_minutes ?? dish.prep_minutes} min
          </span>
          <SpiceIndicator level={dish.spice_level} />
          <span className="inline-flex items-center gap-0.5 tabular-nums">
            <Star className="h-3 w-3 fill-amber-400 text-amber-500" />
            {dish.rating.toFixed(1)}
          </span>
        </div>
        <AllergenChips allergens={dish.allergens} />
      </div>

      <Button
        size="sm"
        variant={disabled ? "outline" : "default"}
        disabled={disabled || loading}
        onClick={onAdd}
      >
        <Plus className="h-3.5 w-3.5" />
        {!dish.is_available ? "Unavailable" : disabled ? "Closed" : loading ? "Adding…" : "Add"}
      </Button>
    </div>
  );
}
