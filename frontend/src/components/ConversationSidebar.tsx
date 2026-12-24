import { motion } from "framer-motion";
import {
  ChefHat,
  LogOut,
  MessageSquare,
  Package,
  Plus,
  Settings,
  Trash2,
  X,
} from "lucide-react";
import { useState } from "react";
import { formatINR, formatRelativeTime } from "../lib/utils";
import type {
  ConversationSummary,
  OrderTrackingResponse,
  UserInfo,
  UserProfile,
} from "../types/api";
import { Badge } from "./ui/badge";
import { Button } from "./ui/button";

export function ConversationSidebar({
  user,
  profile,
  conversations,
  activeConversationId,
  orders,
  activeOrderId,
  loadingConversations,
  loadingOrders,
  onNewChat,
  onSelectConversation,
  onDeleteConversation,
  onSelectOrder,
  onEditProfile,
  onSignOut,
  onCloseMobile,
}: {
  user: UserInfo;
  profile: UserProfile | null;
  conversations: ConversationSummary[];
  activeConversationId: string | null;
  orders: OrderTrackingResponse[];
  activeOrderId: string | null;
  loadingConversations: boolean;
  loadingOrders: boolean;
  onNewChat: () => void;
  onSelectConversation: (id: string) => void;
  onDeleteConversation: (id: string) => void;
  onSelectOrder: (order: OrderTrackingResponse) => void;
  onEditProfile: () => void;
  onSignOut: () => void;
  onCloseMobile?: () => void;
}) {
  const [tab, setTab] = useState<"chats" | "orders">("chats");

  return (
    <aside className="flex h-full w-full flex-col bg-[#1c1917] text-[#fff7ed]">
      {/* Brand header */}
      <div className="flex items-center justify-between border-b border-stone-800 px-4 py-4">
        <div className="flex items-center gap-2.5 min-w-0">
          <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[#ea580c] text-white shadow-md shadow-orange-600/30">
            <ChefHat className="h-5 w-5" />
          </div>
          <div className="min-w-0">
            <h1 className="truncate text-sm font-extrabold tracking-tight text-white">
              Twiggy Genie
            </h1>
            <p className="truncate text-[10px] font-semibold uppercase tracking-wider text-orange-400">
              {user.is_eval_user ? "Isolated Session" : "Verified Account"}
            </p>
          </div>
        </div>
        {onCloseMobile && (
          <button
            type="button"
            onClick={onCloseMobile}
            className="rounded-lg p-1.5 text-stone-400 hover:bg-stone-800 hover:text-white lg:hidden cursor-pointer"
            aria-label="Close sidebar"
          >
            <X className="h-4 w-4" />
          </button>
        )}
      </div>

      {/* New chat button */}
      <div className="p-3">
        <Button
          onClick={() => {
            onNewChat();
            onCloseMobile?.();
          }}
          className="w-full justify-start"
          size="default"
        >
          <Plus className="h-4 w-4" />
          New chat
        </Button>
      </div>

      {/* Tabs */}
      <div className="mx-3 mb-2 grid grid-cols-2 gap-1 rounded-xl bg-stone-900 p-1">
        <button
          type="button"
          onClick={() => setTab("chats")}
          className={`flex items-center justify-center gap-1.5 rounded-lg px-2 py-1.5 text-xs font-semibold transition-colors cursor-pointer ${
            tab === "chats"
              ? "bg-stone-700 text-white"
              : "text-stone-400 hover:text-stone-200"
          }`}
        >
          <MessageSquare className="h-3.5 w-3.5" />
          Chats ({conversations.length})
        </button>
        <button
          type="button"
          onClick={() => setTab("orders")}
          className={`flex items-center justify-center gap-1.5 rounded-lg px-2 py-1.5 text-xs font-semibold transition-colors cursor-pointer ${
            tab === "orders"
              ? "bg-stone-700 text-white"
              : "text-stone-400 hover:text-stone-200"
          }`}
        >
          <Package className="h-3.5 w-3.5" />
          Orders ({orders.length})
        </button>
      </div>

      {/* Scrollable list */}
      <div className="flex-1 overflow-y-auto px-3 pb-3 space-y-1">
        {tab === "chats" ? (
          loadingConversations ? (
            <div className="space-y-2 py-4">
              {[1, 2, 3].map((i) => (
                <div key={i} className="h-12 animate-pulse rounded-xl bg-stone-800/70" />
              ))}
            </div>
          ) : conversations.length === 0 ? (
            <div className="rounded-xl border border-dashed border-stone-700 p-4 text-center text-xs text-stone-400">
              No conversations yet. Start a chat with Genie to browse and order.
            </div>
          ) : (
            conversations.map((conv) => {
              const active = conv.id === activeConversationId;
              return (
                <motion.div
                  key={conv.id}
                  layout
                  initial={{ opacity: 0 }}
                  animate={{ opacity: 1 }}
                  className={`group flex items-center gap-2 rounded-xl px-3 py-2.5 transition-colors cursor-pointer ${
                    active
                      ? "bg-[#ea580c]/20 text-white ring-1 ring-orange-500/40"
                      : "text-stone-300 hover:bg-stone-800/80"
                  }`}
                  onClick={() => {
                    onSelectConversation(conv.id);
                    onCloseMobile?.();
                  }}
                >
                  <MessageSquare
                    className={`h-3.5 w-3.5 shrink-0 ${
                      active ? "text-orange-400" : "text-stone-500"
                    }`}
                  />
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-xs font-semibold">{conv.title}</p>
                    <p className="text-[10px] text-stone-500">
                      {formatRelativeTime(conv.updated_at)}
                    </p>
                  </div>
                  <button
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      onDeleteConversation(conv.id);
                    }}
                    className="rounded-md p-1 text-stone-500 opacity-0 transition-opacity hover:bg-stone-700 hover:text-rose-400 group-hover:opacity-100 focus:opacity-100 cursor-pointer"
                    title="Delete conversation"
                    aria-label={`Delete ${conv.title}`}
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </motion.div>
              );
            })
          )
        ) : loadingOrders ? (
          <div className="space-y-2 py-4">
            {[1, 2].map((i) => (
              <div key={i} className="h-16 animate-pulse rounded-xl bg-stone-800/70" />
            ))}
          </div>
        ) : orders.length === 0 ? (
          <div className="rounded-xl border border-dashed border-stone-700 p-4 text-center text-xs text-stone-400">
            No orders placed yet. Confirmed orders appear here with live tracking.
          </div>
        ) : (
          orders.map((ord) => {
            const active = ord.id === activeOrderId;
            return (
              <button
                key={ord.id}
                type="button"
                onClick={() => {
                  onSelectOrder(ord);
                  onCloseMobile?.();
                }}
                className={`w-full rounded-xl border p-3 text-left transition-colors cursor-pointer ${
                  active
                    ? "border-orange-500/50 bg-[#ea580c]/15"
                    : "border-stone-800 bg-stone-900/60 hover:bg-stone-800/80"
                }`}
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-mono text-[11px] font-bold text-white">
                    {ord.order_number}
                  </span>
                  <Badge
                    variant={
                      ord.status === "CANCELLED"
                        ? "nonveg"
                        : ord.status === "DELIVERED"
                          ? "veg"
                          : "orange"
                    }
                    className="text-[9px] py-0"
                  >
                    {ord.status.replaceAll("_", " ")}
                  </Badge>
                </div>
                <p className="mt-1 truncate text-xs text-stone-300">{ord.restaurant.name}</p>
                <div className="mt-1 flex items-center justify-between text-[10px] text-stone-500">
                  <span className="font-semibold text-stone-200 tabular-nums">
                    {formatINR(ord.total_amount)}
                  </span>
                  <span>{formatRelativeTime(ord.placed_at)}</span>
                </div>
              </button>
            );
          })
        )}
      </div>

      {/* Bottom profile & sign out */}
      <div className="border-t border-stone-800 p-3 space-y-2">
        <button
          type="button"
          onClick={() => {
            onEditProfile();
            onCloseMobile?.();
          }}
          className="flex w-full items-center justify-between gap-2 rounded-xl bg-stone-900 px-3 py-2.5 text-left transition-colors hover:bg-stone-800 cursor-pointer"
        >
          <div className="min-w-0">
            <p className="truncate text-xs font-bold text-white">
              {user.display_name || user.email || "Genie User"}
            </p>
            {profile ? (
              <p className="truncate text-[10px] text-stone-400">
                {profile.diet.toUpperCase()} · {profile.city}
                {profile.allergens.length > 0 ? ` · ${profile.allergens.length} allergen` : ""}
                {profile.allergens.length > 1 ? "s" : ""}
                {profile.default_budget ? ` · ₹${profile.default_budget}` : ""}
              </p>
            ) : (
              <p className="text-[10px] text-orange-400">Complete dietary profile</p>
            )}
          </div>
          <Settings className="h-4 w-4 shrink-0 text-stone-400" />
        </button>

        <button
          type="button"
          onClick={onSignOut}
          className="flex w-full items-center justify-center gap-1.5 rounded-xl border border-stone-800 px-3 py-2 text-xs font-semibold text-stone-400 transition-colors hover:border-stone-700 hover:bg-stone-800 hover:text-white cursor-pointer"
        >
          <LogOut className="h-3.5 w-3.5" />
          Sign out
        </button>
      </div>
    </aside>
  );
}
