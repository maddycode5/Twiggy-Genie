import { AnimatePresence, motion } from "framer-motion";
import {
  AlertTriangle,
  Clock,
  Minus,
  Plus,
  ShoppingBag,
  Store,
  Trash2,
  X,
} from "lucide-react";
import { useState } from "react";
import { formatCurrencyMentions, formatINR } from "../lib/utils";
import type {
  CartResponse,
  OrderPreviewResponse,
  OrderTrackingResponse,
} from "../types/api";
import { AllergenChips, DietaryBadge } from "./DietaryBadge";
import { OrderPreviewCard } from "./OrderPreviewCard";
import { OrderTrackingCard } from "./OrderTrackingCard";
import { Badge } from "./ui/badge";
import { Button } from "./ui/button";

export function CartPanel({
  token,
  cart,
  loadingCart,
  activePreview,
  awaitingHighValueStep,
  previewLoading,
  placingOrder,
  activeOrder,
  pendingSwitch,
  onUpdateQty,
  onRemoveItem,
  onClearCart,
  onPreviewOrder,
  onConfirmOrder,
  onCancelPreview,
  onOrderUpdated,
  onDismissOrder,
  onConfirmSwitchRestaurant,
  onDismissSwitch,
  onBrowseMenu,
  onCloseMobile,
}: {
  token: string;
  cart: CartResponse | null;
  loadingCart: boolean;
  activePreview: OrderPreviewResponse | null;
  awaitingHighValueStep: boolean;
  previewLoading: boolean;
  placingOrder: boolean;
  activeOrder: OrderTrackingResponse | null;
  pendingSwitch: { dishId: string; quantity: number; message: string } | null;
  onUpdateQty: (dishId: string, quantity: number) => Promise<void>;
  onRemoveItem: (dishId: string) => Promise<void>;
  onClearCart: () => Promise<void>;
  onPreviewOrder: () => Promise<void>;
  onConfirmOrder: (opts: {
    confirmationId: string;
    highValueApproved: boolean;
    defaultBudgetApproved: boolean;
  }) => Promise<void>;
  onCancelPreview: () => void;
  onOrderUpdated: (order: OrderTrackingResponse) => void;
  onDismissOrder: () => void;
  onConfirmSwitchRestaurant: () => Promise<void>;
  onDismissSwitch: () => void;
  onBrowseMenu: () => void;
  onCloseMobile?: () => void;
}) {
  const [busyDishId, setBusyDishId] = useState<string | null>(null);
  const [clearing, setClearing] = useState(false);

  const handleQty = async (dishId: string, nextQty: number) => {
    setBusyDishId(dishId);
    try {
      if (nextQty <= 0) {
        await onRemoveItem(dishId);
      } else {
        await onUpdateQty(dishId, nextQty);
      }
    } finally {
      setBusyDishId(null);
    }
  };

  const handleClear = async () => {
    setClearing(true);
    try {
      await onClearCart();
    } finally {
      setClearing(false);
    }
  };

  const hasItems = Boolean(cart && cart.items.length > 0);

  return (
    <aside className="flex h-full w-full flex-col border-l border-[#eadccb] bg-[#fffaf5]">
      {/* Header */}
      <div className="flex items-center justify-between border-b border-[#eadccb] bg-white px-4 py-3.5">
        <div className="flex items-center gap-2">
          <div className="flex h-8 w-8 items-center justify-center rounded-xl bg-[#ffedd5] text-[#c2410c]">
            <ShoppingBag className="h-4 w-4" />
          </div>
          <div>
            <h2 className="text-sm font-extrabold text-[#1c1917]">Live Cart</h2>
            <p className="text-[11px] text-[#78716c]">
              {cart ? `${cart.item_count} item${cart.item_count === 1 ? "" : "s"} · v${cart.version}` : "Synced with DB"}
            </p>
          </div>
        </div>
        <div className="flex items-center gap-1">
          {hasItems && (
            <Button
              variant="ghost"
              size="sm"
              className="text-rose-600 hover:bg-rose-50 hover:text-rose-700"
              disabled={clearing}
              onClick={handleClear}
            >
              Clear
            </Button>
          )}
          {onCloseMobile && (
            <button
              type="button"
              onClick={onCloseMobile}
              className="rounded-lg p-1.5 text-[#78716c] hover:bg-[#fbf1e4] lg:hidden cursor-pointer"
              aria-label="Close cart"
            >
              <X className="h-4 w-4" />
            </button>
          )}
        </div>
      </div>

      {/* Scrollable body */}
      <div className="flex-1 overflow-y-auto p-4 space-y-4">
        {/* Restaurant switch approval prompt */}
        <AnimatePresence>
          {pendingSwitch && (
            <motion.div
              initial={{ opacity: 0, y: -6 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -6 }}
              className="rounded-2xl border border-amber-300 bg-amber-50 p-3.5 space-y-2.5"
            >
              <div className="flex items-start gap-2 text-xs text-amber-900">
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
                <p className="leading-relaxed">
                  <strong>Switch restaurant?</strong> {pendingSwitch.message}
                </p>
              </div>
              <div className="flex items-center gap-2">
                <Button size="sm" variant="charcoal" onClick={onConfirmSwitchRestaurant}>
                  Replace Cart
                </Button>
                <Button size="sm" variant="outline" onClick={onDismissSwitch}>
                  Keep Current
                </Button>
              </div>
            </motion.div>
          )}
        </AnimatePresence>

        {/* Pinned live order tracker */}
        {activeOrder && (
          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <span className="text-[11px] font-bold uppercase tracking-wider text-[#c2410c]">
                Live Order Status
              </span>
              <button
                type="button"
                onClick={onDismissOrder}
                className="text-[11px] font-medium text-[#78716c] hover:text-[#1c1917] cursor-pointer"
              >
                Hide
              </button>
            </div>
            <OrderTrackingCard
              token={token}
              initialOrder={activeOrder}
              onOrderUpdated={onOrderUpdated}
              liveManaged
            />
          </div>
        )}

        {/* Active cart */}
        {loadingCart ? (
          <div className="space-y-3">
            {[1, 2].map((i) => (
              <div key={i} className="h-20 animate-pulse rounded-2xl bg-[#fbf1e4]" />
            ))}
          </div>
        ) : !hasItems ? (
          <div className="rounded-2xl border border-dashed border-[#eadccb] bg-white px-5 py-8 text-center space-y-3">
            <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-2xl bg-[#fbf1e4] text-[#c2410c]">
              <ShoppingBag className="h-6 w-6" />
            </div>
            <div>
              <p className="text-sm font-bold text-[#1c1917]">Your cart is empty</p>
              <p className="mt-1 text-xs text-[#78716c]">
                Ask Genie for dishes matching your diet or browse the live restaurant catalog.
              </p>
            </div>
            <Button variant="subtle" size="sm" onClick={onBrowseMenu}>
              Browse Live Menu
            </Button>
          </div>
        ) : (
          cart && (
            <div className="space-y-3">
              {/* Restaurant banner */}
              {cart.restaurant && (
                <div className="flex items-center justify-between gap-2 rounded-2xl border border-[#eadccb] bg-white px-3.5 py-2.5">
                  <div className="flex items-center gap-2 min-w-0">
                    <Store className="h-4 w-4 shrink-0 text-[#ea580c]" />
                    <div className="min-w-0">
                      <p className="truncate text-xs font-bold text-[#1c1917]">
                        {cart.restaurant.name}
                      </p>
                      <p className="text-[10px] text-[#78716c]">
                        {cart.restaurant.cuisine} · {cart.restaurant.city}
                      </p>
                    </div>
                  </div>
                  {cart.estimated_eta_minutes !== null && (
                    <Badge variant="orange" className="tabular-nums">
                      <Clock className="h-3 w-3" />
                      {cart.estimated_eta_minutes}m
                    </Badge>
                  )}
                </div>
              )}

              {/* Cart items */}
              <div className="divide-y divide-[#f3e4d0] overflow-hidden rounded-2xl border border-[#eadccb] bg-white">
                {cart.items.map((item) => {
                  const busy = busyDishId === item.dish_id;
                  return (
                    <div key={item.id} className="p-3 space-y-2">
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0 space-y-1">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <DietaryBadge
                              vegType={item.veg_type}
                              jainFriendly={item.jain_friendly}
                            />
                            <span className="text-xs font-bold text-[#1c1917]">
                              {item.dish_name}
                            </span>
                          </div>
                          <AllergenChips allergens={item.allergens} />
                        </div>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => handleQty(item.dish_id, 0)}
                          className="rounded-lg p-1 text-[#a8a29e] hover:bg-rose-50 hover:text-rose-600 cursor-pointer"
                          title="Remove item"
                          aria-label={`Remove ${item.dish_name}`}
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>

                      <div className="flex items-center justify-between gap-2">
                        <div className="inline-flex items-center gap-1 rounded-xl border border-[#eadccb] bg-[#fffaf5] p-0.5">
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => handleQty(item.dish_id, item.quantity - 1)}
                            className="flex h-6 w-6 items-center justify-center rounded-lg text-[#57534e] hover:bg-white hover:text-[#1c1917] cursor-pointer disabled:opacity-40"
                            aria-label="Decrease quantity"
                          >
                            <Minus className="h-3 w-3" />
                          </button>
                          <span className="min-w-[1.5rem] text-center text-xs font-bold text-[#1c1917] tabular-nums">
                            {item.quantity}
                          </span>
                          <button
                            type="button"
                            disabled={busy || item.quantity >= 50}
                            onClick={() => handleQty(item.dish_id, item.quantity + 1)}
                            className="flex h-6 w-6 items-center justify-center rounded-lg text-[#57534e] hover:bg-white hover:text-[#1c1917] cursor-pointer disabled:opacity-40"
                            aria-label="Increase quantity"
                          >
                            <Plus className="h-3 w-3" />
                          </button>
                        </div>

                        <div className="text-right">
                          <p className="text-xs font-extrabold text-[#1c1917] tabular-nums">
                            {formatINR(item.line_total)}
                          </p>
                          <p className="text-[10px] text-[#a8a29e] tabular-nums">
                            {formatINR(item.unit_price)} each
                          </p>
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>

              {/* Guardrail warnings */}
              {cart.warnings && cart.warnings.length > 0 && (
                <div className="space-y-2">
                  {cart.warnings.map((w, idx) => (
                    <div
                      key={`${w.code}-${idx}`}
                      className="flex items-start gap-2 rounded-xl border border-amber-300 bg-amber-50 px-3 py-2 text-[11px] text-amber-900"
                    >
                      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600" />
                      <span>{formatCurrencyMentions(w.message)}</span>
                    </div>
                  ))}
                </div>
              )}

              {/* Totals */}
              <div className="rounded-2xl border border-[#eadccb] bg-white p-3.5 space-y-1.5 text-xs">
                <div className="flex justify-between text-[#57534e]">
                  <span>Subtotal</span>
                  <span className="font-semibold text-[#1c1917] tabular-nums">
                    {formatINR(cart.subtotal)}
                  </span>
                </div>
                <div className="flex justify-between text-[#57534e]">
                  <span>Delivery fee</span>
                  <span className="font-semibold text-[#1c1917] tabular-nums">
                    {formatINR(cart.delivery_fee)}
                  </span>
                </div>
                <div className="flex justify-between border-t border-[#f3e4d0] pt-2 text-sm font-extrabold text-[#1c1917]">
                  <span>Total</span>
                  <span className="tabular-nums">{formatINR(cart.total_amount)}</span>
                </div>
              </div>

              {/* Inline preview card or preview button */}
              {activePreview && activePreview.cart_version === cart.version ? (
                <OrderPreviewCard
                  preview={activePreview}
                  loading={placingOrder}
                  awaitingHighValueStep={awaitingHighValueStep}
                  onConfirm={onConfirmOrder}
                  onCancel={onCancelPreview}
                />
              ) : (
                <Button
                  className="w-full"
                  size="lg"
                  disabled={previewLoading}
                  onClick={onPreviewOrder}
                >
                  {previewLoading ? "Validating cart…" : "Preview Order"}
                </Button>
              )}
            </div>
          )
        )}
      </div>
    </aside>
  );
}
