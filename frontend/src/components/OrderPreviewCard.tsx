import { motion } from "framer-motion";
import { AlertTriangle, CheckCircle2, Clock, ShieldCheck, X } from "lucide-react";
import { formatINR } from "../lib/utils";
import type { OrderPreviewResponse } from "../types/api";
import { DietaryBadge } from "./DietaryBadge";
import { Badge } from "./ui/badge";
import { Button } from "./ui/button";

export function OrderPreviewCard({
  preview,
  loading,
  awaitingHighValueStep,
  onConfirm,
  onCancel,
}: {
  preview: OrderPreviewResponse;
  loading?: boolean;
  awaitingHighValueStep?: boolean;
  onConfirm: (opts: {
    confirmationId: string;
    highValueApproved: boolean;
    defaultBudgetApproved: boolean;
  }) => void;
  onCancel?: () => void;
}) {
  const needsHV = preview.requires_high_value_approval;
  const needsDB = preview.requires_default_budget_approval;

  return (
    <motion.div
      initial={{ opacity: 0, y: 8 }}
      animate={{ opacity: 1, y: 0 }}
      className="mt-3 overflow-hidden rounded-2xl border border-orange-200 bg-white shadow-sm"
    >
      <div className="flex items-center justify-between gap-2 bg-[#1c1917] px-4 py-2.5 text-[#fff7ed]">
        <div className="flex items-center gap-2">
          <ShieldCheck className="h-4 w-4 text-orange-400" />
          <span className="text-xs font-bold tracking-wide uppercase">Order Preview</span>
        </div>
        <span className="inline-flex items-center gap-1 text-[11px] text-orange-200 tabular-nums">
          <Clock className="h-3 w-3" />
          ETA {preview.estimated_eta_minutes} min
        </span>
      </div>

      <div className="p-4 space-y-3">
        <div className="flex items-center justify-between text-xs text-[#57534e]">
          <span className="font-semibold text-[#1c1917]">{preview.restaurant.name}</span>
          <span className="font-mono text-[10px]">cart v{preview.cart_version}</span>
        </div>

        <ul className="divide-y divide-[#f3e4d0] rounded-xl border border-[#f3e4d0] bg-[#fffaf5]">
          {preview.items.map((item) => (
            <li
              key={item.dish_id}
              className="flex items-center justify-between gap-2 px-3 py-2 text-xs"
            >
              <div className="flex items-center gap-2 min-w-0">
                <DietaryBadge vegType={item.veg_type} jainFriendly={item.jain_friendly} />
                <span className="truncate font-medium text-[#1c1917]">
                  {item.quantity}× {item.dish_name}
                </span>
              </div>
              <span className="shrink-0 font-semibold text-[#1c1917] tabular-nums">
                {formatINR(item.line_total)}
              </span>
            </li>
          ))}
        </ul>

        <div className="flex items-center justify-between border-t border-[#f3e4d0] pt-2.5">
          <span className="text-sm font-semibold text-[#57534e]">Total</span>
          <span className="text-lg font-extrabold text-[#1c1917] tabular-nums">
            {formatINR(preview.total_amount)}
          </span>
        </div>

        {(needsHV || needsDB) && (
          <div className="rounded-xl border border-amber-300 bg-amber-50 p-3 text-xs text-amber-900">
            <div className="flex items-start gap-2">
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
              <div className="space-y-1">
                {needsHV && (
                  <p className="font-semibold">
                    High-value order (above ₹2,000): requires a separate explicit approval.
                  </p>
                )}
                {needsDB && (
                  <p>
                    Exceeds your default profile budget. Confirming explicitly approves this total.
                  </p>
                )}
              </div>
            </div>
          </div>
        )}

        <div className="flex flex-wrap items-center gap-2 pt-1">
          <Button
            className="flex-1"
            variant={awaitingHighValueStep ? "charcoal" : "default"}
            disabled={loading}
            onClick={() =>
              onConfirm({
                confirmationId: preview.confirmation_id,
                highValueApproved: needsHV && Boolean(awaitingHighValueStep),
                defaultBudgetApproved: needsDB,
              })
            }
          >
            <CheckCircle2 className="h-4 w-4" />
            {loading
              ? "Placing…"
              : awaitingHighValueStep
                ? `Approve ${formatINR(preview.total_amount)} Order`
                : needsHV
                  ? "Confirm Preview (Step 1 of 2)"
                  : `Place Order · ${formatINR(preview.total_amount)}`}
          </Button>
          {onCancel && (
            <Button variant="outline" size="icon" onClick={onCancel} title="Cancel confirmation">
              <X className="h-4 w-4" />
            </Button>
          )}
        </div>

        <div className="flex items-center justify-between text-[10px] text-[#a8a29e]">
          <span>Confirmation expires at {new Date(preview.expires_at).toLocaleTimeString()}</span>
          <Badge variant="default" className="font-mono text-[10px]">
            {preview.confirmation_id.slice(0, 14)}…
          </Badge>
        </div>
      </div>
    </motion.div>
  );
}
