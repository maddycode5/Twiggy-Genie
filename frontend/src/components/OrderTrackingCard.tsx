import { motion } from "framer-motion";
import {
  Ban,
  Bike,
  Check,
  ChefHat,
  Clock,
  PackageCheck,
  Receipt,
  Sparkles,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { api } from "../lib/api";
import { formatINR } from "../lib/utils";
import type { OrderTrackingResponse } from "../types/api";
import { Badge } from "./ui/badge";
import { Button } from "./ui/button";

const STEPS = [
  { key: "PLACED", label: "Placed", icon: Receipt },
  { key: "ACCEPTED", label: "Accepted", icon: Sparkles },
  { key: "PREPARING", label: "Preparing", icon: ChefHat },
  { key: "OUT_FOR_DELIVERY", label: "On the way", icon: Bike },
  { key: "DELIVERED", label: "Delivered", icon: PackageCheck },
] as const;

export function OrderTrackingCard({
  token,
  initialOrder,
  onOrderUpdated,
  liveManaged = false,
}: {
  token: string;
  initialOrder: OrderTrackingResponse;
  onOrderUpdated?: (order: OrderTrackingResponse) => void;
  liveManaged?: boolean;
}) {
  const [order, setOrder] = useState<OrderTrackingResponse>(initialOrder);
  const [cancelling, setCancelling] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const onOrderUpdatedRef = useRef(onOrderUpdated);

  useEffect(() => {
    onOrderUpdatedRef.current = onOrderUpdated;
  }, [onOrderUpdated]);

  useEffect(() => {
    setOrder(initialOrder);
  }, [initialOrder]);

  useEffect(() => {
    if (liveManaged || order.is_terminal) return;
    const controller = new AbortController();
    let stopped = false;
    let pollTimer: number | null = null;
    let retryTimer: number | null = null;

    const applyUpdate = (updated: OrderTrackingResponse) => {
      if (stopped) return;
      setOrder(updated);
      onOrderUpdatedRef.current?.(updated);
      if (updated.is_terminal) {
        stopped = true;
      }
    };

    const startPollingFallback = () => {
      if (stopped) return;
      pollTimer = window.setInterval(() => {
        if (stopped) return;
        api
          .trackOrder(token, order.id)
          .then((updated) => {
            applyUpdate(updated);
            if (updated.is_terminal && pollTimer) {
              window.clearInterval(pollTimer);
            }
          })
          .catch(() => {
            // Keep polling quietly until terminal or unmounted.
          });
      }, 2000);
    };

    const connectSSE = (attempt: number) => {
      if (stopped) return;
      api
        .streamOrderEvents(token, order.id, applyUpdate, controller.signal)
        .then(() => {
          if (!stopped && !controller.signal.aborted) {
            if (attempt < 2) {
              retryTimer = window.setTimeout(() => connectSSE(attempt + 1), 1000 * (attempt + 1));
            } else {
              startPollingFallback();
            }
          }
        })
        .catch(() => {
          if (stopped || controller.signal.aborted) return;
          if (attempt < 2) {
            retryTimer = window.setTimeout(() => connectSSE(attempt + 1), 1000 * (attempt + 1));
          } else {
            startPollingFallback();
          }
        });
    };

    connectSSE(0);

    return () => {
      stopped = true;
      controller.abort();
      if (pollTimer) window.clearInterval(pollTimer);
      if (retryTimer) window.clearTimeout(retryTimer);
    };
  }, [liveManaged, token, order.id, order.is_terminal]);

  const handleCancel = async () => {
    setCancelling(true);
    setError(null);
    try {
      const updated = await api.cancelOrder(token, order.id, "Cancelled by user");
      setOrder(updated);
      onOrderUpdated?.(updated);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not cancel order.");
    } finally {
      setCancelling(false);
    }
  };

  const activeIdx = STEPS.findIndex((s) => s.key === order.status);
  const isCancelled = order.status === "CANCELLED";
  const isTerminal =
    typeof order.is_terminal === "boolean"
      ? order.is_terminal
      : isCancelled || order.status === "DELIVERED";
  const isCancellable =
    typeof order.cancellable === "boolean"
      ? order.cancellable
      : order.status === "PLACED" || order.status === "ACCEPTED";

  return (
    <motion.div
      initial={{ opacity: 0, y: 8 }}
      animate={{ opacity: 1, y: 0 }}
      className="overflow-hidden rounded-2xl border border-[#eadccb] bg-white shadow-sm"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#f3e4d0] bg-[#fffaf5] px-4 py-3">
        <div>
          <div className="flex items-center gap-2">
            <span className="font-mono text-xs font-bold text-[#1c1917]">
              {order.order_number}
            </span>
            <Badge
              variant={
                isCancelled ? "nonveg" : order.status === "DELIVERED" ? "veg" : "orange"
              }
            >
              {order.status.replaceAll("_", " ")}
            </Badge>
          </div>
          <p className="mt-0.5 text-xs text-[#57534e]">
            {order.restaurant.name} ·{" "}
            <span className="font-semibold text-[#1c1917] tabular-nums">
              {formatINR(order.total_amount)}
            </span>
          </p>
        </div>

        {!isTerminal && (
          <span className="inline-flex items-center gap-1 rounded-full bg-[#ffedd5] px-2.5 py-1 text-xs font-semibold text-[#c2410c] tabular-nums">
            <Clock className="h-3.5 w-3.5" />
            {typeof order.remaining_eta_minutes === "number"
              ? `${order.remaining_eta_minutes} min left`
              : "Updating ETA…"}
          </span>
        )}
      </div>

      <div className="p-4 space-y-4">
        {isCancelled ? (
          <div className="flex items-center gap-2 rounded-xl border border-rose-200 bg-rose-50 px-3 py-2.5 text-xs text-rose-800">
            <Ban className="h-4 w-4 shrink-0" />
            <span>
              Order cancelled{order.cancellation_reason ? `: ${order.cancellation_reason}` : "."}
            </span>
          </div>
        ) : (
          <div className="grid grid-cols-5 gap-1">
            {STEPS.map((step, idx) => {
              const Icon = step.icon;
              const done = activeIdx > idx || order.status === "DELIVERED";
              const current = activeIdx === idx && order.status !== "DELIVERED";
              return (
                <div key={step.key} className="flex flex-col items-center text-center gap-1">
                  <div
                    className={`flex h-8 w-8 items-center justify-center rounded-full border transition-colors ${
                      done
                        ? "border-emerald-600 bg-emerald-600 text-white"
                        : current
                          ? "border-[#ea580c] bg-[#ffedd5] text-[#c2410c] ring-4 ring-orange-100"
                          : "border-[#eadccb] bg-[#fffaf5] text-[#a8a29e]"
                    }`}
                  >
                    {done ? <Check className="h-4 w-4" /> : <Icon className="h-3.5 w-3.5" />}
                  </div>
                  <span
                    className={`text-[10px] leading-tight font-semibold ${
                      done || current ? "text-[#1c1917]" : "text-[#a8a29e]"
                    }`}
                  >
                    {step.label}
                  </span>
                </div>
              );
            })}
          </div>
        )}

        {error && (
          <p className="rounded-lg bg-rose-50 px-3 py-1.5 text-xs text-rose-700">{error}</p>
        )}

        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[#f3e4d0] pt-3">
          <p className="text-[11px] text-[#78716c]">
            {order.items.map((it) => `${it.quantity}× ${it.dish_name}`).join(", ")}
          </p>
          {isCancellable && (
            <Button
              variant="outline"
              size="sm"
              className="text-rose-700 hover:bg-rose-50 border-rose-200"
              disabled={cancelling}
              onClick={handleCancel}
            >
              {cancelling ? "Cancelling…" : "Cancel order"}
            </Button>
          )}
        </div>
      </div>
    </motion.div>
  );
}
