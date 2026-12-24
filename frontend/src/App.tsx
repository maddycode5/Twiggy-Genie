import { AnimatePresence, motion } from "framer-motion";
import { AlertCircle, CheckCircle2, X } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { AuthScreen } from "./components/AuthScreen";
import { CartPanel } from "./components/CartPanel";
import { ChatWorkspace } from "./components/ChatWorkspace";
import { ConversationSidebar } from "./components/ConversationSidebar";
import { ExploreMenuModal } from "./components/ExploreMenuModal";
import { ProfileOnboardingModal } from "./components/ProfileOnboardingModal";
import { api, ApiError } from "./lib/api";
import type {
  CartResponse,
  ChatBubble,
  ConfirmationPromptData,
  ConversationSummary,
  DishItem,
  DisplayMode,
  OrderPreviewResponse,
  OrderTrackingResponse,
  PersistedMessage,
  RestaurantWithDishes,
  ToolTraceItem,
  UserInfo,
  UserPreferencesSummary,
  UserProfile,
} from "./types/api";

const TOKEN_STORAGE_KEY = "twiggy_genie_token";

interface ToastState {
  kind: "success" | "error" | "info";
  message: string;
}

function mapPersistedMessages(persisted: PersistedMessage[]): ChatBubble[] {
  return persisted
    .filter((m): m is PersistedMessage & { role: "user" | "assistant" } => {
      return m.role === "user" || m.role === "assistant";
    })
    .map((m) => ({
      id: m.id,
      role: m.role,
      content: m.content,
      created_at: m.created_at,
      traces: Array.isArray(m.tool_calls_json) ? m.tool_calls_json : undefined,
    }));
}

export default function App() {
  const [token, setToken] = useState<string | null>(() => {
    try {
      return localStorage.getItem(TOKEN_STORAGE_KEY);
    } catch {
      return null;
    }
  });
  const [user, setUser] = useState<UserInfo | null>(null);
  const [profile, setProfile] = useState<UserProfile | null>(null);
  const [preferences, setPreferences] = useState<UserPreferencesSummary | null>(null);
  const [restoringSession, setRestoringSession] = useState<boolean>(Boolean(token));
  const [backendStatus, setBackendStatus] = useState<"online" | "offline" | "checking">(
    "checking"
  );

  // Domain state
  const [conversations, setConversations] = useState<ConversationSummary[]>([]);
  const [activeConversationId, setActiveConversationId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatBubble[]>([]);
  const [cart, setCart] = useState<CartResponse | null>(null);
  const [orders, setOrders] = useState<OrderTrackingResponse[]>([]);
  const [activeOrder, setActiveOrder] = useState<OrderTrackingResponse | null>(null);
  const [activePreview, setActivePreview] = useState<OrderPreviewResponse | null>(null);
  const [awaitingHighValueStep, setAwaitingHighValueStep] = useState(false);

  // Loading & UI state
  const [loadingConversations, setLoadingConversations] = useState(false);
  const [loadingCart, setLoadingCart] = useState(false);
  const [loadingOrders, setLoadingOrders] = useState(false);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [placingOrder, setPlacingOrder] = useState(false);
  const [draft, setDraft] = useState("");
  const [isStreaming, setIsStreaming] = useState(false);
  const [toast, setToast] = useState<ToastState | null>(null);

  // Modals & mobile drawers
  const [profileModalOpen, setProfileModalOpen] = useState(false);
  const [exploreOpen, setExploreOpen] = useState(false);
  const [exploreRestaurantId, setExploreRestaurantId] = useState<string | null>(null);
  const [sidebarOpenMobile, setSidebarOpenMobile] = useState(false);
  const [cartOpenMobile, setCartOpenMobile] = useState(false);
  const [pendingSwitch, setPendingSwitch] = useState<{
    dishId: string;
    quantity: number;
    message: string;
  } | null>(null);

  const streamAbortRef = useRef<AbortController | null>(null);
  const activeStreamIdRef = useRef<string | null>(null);
  const toastTimerRef = useRef<number | null>(null);

  const showToast = useCallback((kind: ToastState["kind"], message: string) => {
    setToast({ kind, message });
    if (toastTimerRef.current) window.clearTimeout(toastTimerRef.current);
    toastTimerRef.current = window.setTimeout(() => {
      setToast(null);
    }, 4500);
  }, []);

  const signOut = useCallback(
    (reason?: string) => {
      streamAbortRef.current?.abort();
      streamAbortRef.current = null;
      activeStreamIdRef.current = null;
      setIsStreaming(false);
      try {
        localStorage.removeItem(TOKEN_STORAGE_KEY);
      } catch {
        // ignore storage errors
      }
      setToken(null);
      setUser(null);
      setProfile(null);
      setPreferences(null);
      setConversations([]);
      setActiveConversationId(null);
      setMessages([]);
      setCart(null);
      setOrders([]);
      setActiveOrder(null);
      setActivePreview(null);
      setAwaitingHighValueStep(false);
      setPendingSwitch(null);
      setProfileModalOpen(false);
      setExploreOpen(false);
      if (reason) showToast("info", reason);
    },
    [showToast]
  );

  const handleApiError = useCallback(
    (err: unknown, fallback: string) => {
      if (err instanceof ApiError && err.status === 401) {
        signOut("Your session expired. Please sign in again.");
        return;
      }
      const message = err instanceof Error ? err.message : fallback;
      showToast("error", message);
    },
    [showToast, signOut]
  );

  // Check backend health once on mount
  useEffect(() => {
    api
      .health()
      .then(() => setBackendStatus("online"))
      .catch(() => setBackendStatus("offline"));
  }, []);

  const loadWorkspaceData = useCallback(
    async (authToken: string) => {
      setLoadingConversations(true);
      setLoadingCart(true);
      setLoadingOrders(true);
      try {
        const [convList, cartData, orderHistory, prefData] = await Promise.all([
          api.listConversations(authToken),
          api.getCart(authToken),
          api.listOrders(authToken),
          api.getPreferences(authToken).catch(() => null),
        ]);
        setConversations(convList);
        setCart(cartData);
        setOrders(orderHistory.orders);
        if (prefData) setPreferences(prefData);
        if (orderHistory.orders.length > 0 && !orderHistory.orders[0].is_terminal) {
          setActiveOrder(orderHistory.orders[0]);
        }
      } catch (err) {
        handleApiError(err, "Could not load workspace data.");
      } finally {
        setLoadingConversations(false);
        setLoadingCart(false);
        setLoadingOrders(false);
      }
    },
    [handleApiError]
  );

  // Restore saved session on mount
  useEffect(() => {
    if (!token || user) {
      setRestoringSession(false);
      return;
    }
    let cancelled = false;
    setRestoringSession(true);
    api
      .me(token)
      .then((me) => {
        if (cancelled) return;
        setUser(me.user);
        setProfile(me.profile);
        if (!me.profile) setProfileModalOpen(true);
        void loadWorkspaceData(token);
      })
      .catch(() => {
        if (cancelled) return;
        signOut();
      })
      .finally(() => {
        if (!cancelled) setRestoringSession(false);
      });
    return () => {
      cancelled = true;
    };
  }, [token, user, loadWorkspaceData, signOut]);

  const handleAuthenticated = ({
    token: nextToken,
    user: nextUser,
    profile: nextProfile,
    needsOnboarding,
  }: {
    token: string;
    user: UserInfo;
    profile: UserProfile | null;
    needsOnboarding: boolean;
  }) => {
    try {
      localStorage.setItem(TOKEN_STORAGE_KEY, nextToken);
    } catch {
      // ignore storage errors
    }
    setToken(nextToken);
    setUser(nextUser);
    setProfile(nextProfile);
    setProfileModalOpen(needsOnboarding);
    setBackendStatus("online");
    void loadWorkspaceData(nextToken);
  };

  const refreshConversations = useCallback(async () => {
    if (!token) return;
    try {
      const list = await api.listConversations(token);
      setConversations(list);
    } catch (err) {
      handleApiError(err, "Could not refresh conversations.");
    }
  }, [token, handleApiError]);

  const refreshOrders = useCallback(async () => {
    if (!token) return;
    try {
      const [history, prefData] = await Promise.all([
        api.listOrders(token),
        api.getPreferences(token).catch(() => null),
      ]);
      setOrders(history.orders);
      if (prefData) setPreferences(prefData);
    } catch (err) {
      handleApiError(err, "Could not refresh orders.");
    }
  }, [token, handleApiError]);

  const handleResetPreferences = async () => {
    if (!token) return;
    try {
      await api.clearPreferences(token);
      setPreferences({
        favorite_cuisines: [],
        cuisine_counts: {},
        favorite_restaurants: [],
        favorite_dishes: [],
        avg_spice: null,
        avg_order_total: null,
        total_orders: 0,
        last_order_number: null,
      });
      showToast("info", "Learned preference memory cleared.");
    } catch (err) {
      handleApiError(err, "Could not clear preference memory.");
    }
  };

  const handleNewChat = () => {
    streamAbortRef.current?.abort();
    setIsStreaming(false);
    setActiveConversationId(null);
    setMessages([]);
    setDraft("");
  };

  const handleSelectConversation = async (id: string) => {
    if (!token) return;
    streamAbortRef.current?.abort();
    setIsStreaming(false);
    try {
      const detail = await api.getConversation(token, id);
      setActiveConversationId(detail.id);
      setMessages(mapPersistedMessages(detail.messages));
    } catch (err) {
      handleApiError(err, "Could not load conversation.");
    }
  };

  const handleDeleteConversation = async (id: string) => {
    if (!token) return;
    try {
      await api.deleteConversation(token, id);
      setConversations((prev) => prev.filter((c) => c.id !== id));
      if (activeConversationId === id) {
        setActiveConversationId(null);
        setMessages([]);
      }
      showToast("info", "Conversation deleted.");
    } catch (err) {
      handleApiError(err, "Could not delete conversation.");
    }
  };

  const handleOrderUpdated = useCallback((updated: OrderTrackingResponse) => {
    setOrders((prev) => {
      const exists = prev.some((o) => o.id === updated.id);
      if (!exists) return [updated, ...prev];
      return prev.map((o) => (o.id === updated.id ? updated : o));
    });
    setActiveOrder((prev) => (prev && prev.id === updated.id ? updated : prev));
    setMessages((prev) => {
      let changed = false;
      const next = prev.map((m) => {
        if (m.order && m.order.id === updated.id) {
          changed = true;
          return { ...m, order: updated };
        }
        return m;
      });
      return changed ? next : prev;
    });
  }, []);

  // Single centralized SSE stream for the active non-terminal order (zero duplicates / skew).
  const activeOrderId = activeOrder?.id ?? null;
  const activeOrderTerminal = activeOrder
    ? typeof activeOrder.is_terminal === "boolean"
      ? activeOrder.is_terminal
      : activeOrder.status === "CANCELLED" || activeOrder.status === "DELIVERED"
    : true;

  useEffect(() => {
    if (!token || !activeOrderId || activeOrderTerminal) return;
    const controller = new AbortController();
    let stopped = false;
    let pollTimer: number | null = null;
    let retryTimer: number | null = null;

    const applyUpdate = (updated: OrderTrackingResponse) => {
      if (stopped) return;
      handleOrderUpdated(updated);
      if (updated.is_terminal) {
        stopped = true;
      }
    };

    const startPollingFallback = () => {
      if (stopped) return;
      pollTimer = window.setInterval(() => {
        if (stopped) return;
        api
          .trackOrder(token, activeOrderId)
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
        .streamOrderEvents(token, activeOrderId, applyUpdate, controller.signal)
        .then(() => {
          if (!stopped && !controller.signal.aborted) {
            if (attempt < 2) {
              retryTimer = window.setTimeout(
                () => connectSSE(attempt + 1),
                1000 * (attempt + 1)
              );
            } else {
              startPollingFallback();
            }
          }
        })
        .catch(() => {
          if (stopped || controller.signal.aborted) return;
          if (attempt < 2) {
            retryTimer = window.setTimeout(
              () => connectSSE(attempt + 1),
              1000 * (attempt + 1)
            );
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
  }, [token, activeOrderId, activeOrderTerminal, handleOrderUpdated]);

  const handleChatOrderUpdated = useCallback(
    (bubbleId: string, updated: OrderTrackingResponse) => {
      handleOrderUpdated(updated);
      setMessages((prev) =>
        prev.map((m) => (m.id === bubbleId ? { ...m, order: updated } : m))
      );
    },
    [handleOrderUpdated]
  );

  const invalidatePreviewsForVersion = useCallback((version: number | null) => {
    setActivePreview((prev) => {
      if (prev && (version === null || prev.cart_version !== version)) {
        setAwaitingHighValueStep(false);
        return null;
      }
      return prev;
    });
    setMessages((prev) => {
      let changed = false;
      const next = prev.map((m) => {
        if (m.preview && (version === null || m.preview.cart_version !== version)) {
          changed = true;
          return { ...m, preview: undefined, confirmation: undefined };
        }
        return m;
      });
      return changed ? next : prev;
    });
  }, []);

  // Cart mutations
  const handleAddDish = async (dishId: string, quantity = 1, confirmSwitch = false) => {
    if (!token) return;
    try {
      const updated = await api.addToCart(token, {
        dish_id: dishId,
        quantity,
        confirm_switch_restaurant: confirmSwitch,
      });
      setCart(updated);
      setPendingSwitch(null);
      invalidatePreviewsForVersion(updated.version);
      showToast("success", `Added ${dishId} to cart.`);
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        const body = err.payload as Record<string, unknown> | undefined;
        if (
          err.code === "RESTAURANT_MISMATCH" ||
          Boolean(body?.requires_restaurant_switch_approval)
        ) {
          setPendingSwitch({
            dishId,
            quantity,
            message: err.message,
          });
          showToast("info", "Confirm switching restaurants to add this dish.");
          if (!exploreOpen) {
            setCartOpenMobile(true);
          }
          return;
        }
      }
      handleApiError(err, "Could not add dish to cart.");
    }
  };

  const handleConfirmSwitchRestaurant = async () => {
    if (!pendingSwitch) return;
    await handleAddDish(pendingSwitch.dishId, pendingSwitch.quantity, true);
  };

  const handleUpdateQty = async (dishId: string, quantity: number) => {
    if (!token) return;
    try {
      const updated = await api.updateCartItem(token, dishId, {
        quantity,
        expected_version: cart?.version,
      });
      setCart(updated);
      invalidatePreviewsForVersion(updated.version);
    } catch (err) {
      handleApiError(err, "Could not update quantity.");
      try {
        setCart(await api.getCart(token));
      } catch {
        // ignore secondary sync failure
      }
    }
  };

  const handleRemoveItem = async (dishId: string) => {
    if (!token) return;
    try {
      const updated = await api.removeCartItem(token, dishId);
      setCart(updated);
      invalidatePreviewsForVersion(updated.version);
    } catch (err) {
      handleApiError(err, "Could not remove item.");
    }
  };

  const handleClearCart = async () => {
    if (!token) return;
    try {
      const updated = await api.clearCart(token);
      setCart(updated);
      invalidatePreviewsForVersion(updated.version);
      showToast("info", "Cart cleared.");
    } catch (err) {
      handleApiError(err, "Could not clear cart.");
    }
  };

  const handlePreviewOrder = async () => {
    if (!token) return;
    setPreviewLoading(true);
    try {
      const preview = await api.previewOrder(token);
      setActivePreview(preview);
      setAwaitingHighValueStep(false);
    } catch (err) {
      handleApiError(err, "Could not preview order.");
    } finally {
      setPreviewLoading(false);
    }
  };

  const handleConfirmOrder = async (opts: {
    confirmationId: string;
    highValueApproved: boolean;
    defaultBudgetApproved: boolean;
  }) => {
    if (!token) return;
    // Enforce explicit two-step high-value approval UI when preview > Rs 2,000.
    const matchingPreview =
      activePreview?.confirmation_id === opts.confirmationId
        ? activePreview
        : messages.find((m) => m.preview?.confirmation_id === opts.confirmationId)?.preview;

    if (
      matchingPreview?.requires_high_value_approval &&
      !opts.highValueApproved
    ) {
      setAwaitingHighValueStep(true);
      setMessages((prev) =>
        prev.map((m) =>
          m.preview?.confirmation_id === opts.confirmationId
            ? {
                ...m,
                confirmation: {
                  confirmation_status: "awaiting_high_value_approval",
                  confirmation_id: opts.confirmationId,
                  expected_total: matchingPreview.total_amount,
                  requires_high_value_approval: true,
                  requires_default_budget_approval:
                    matchingPreview.requires_default_budget_approval,
                  message:
                    "High-value order above ₹2,000: click Approve to complete step 2 of 2.",
                },
              }
            : m
        )
      );
      showToast(
        "info",
        "High-value order above ₹2,000: please complete the second approval step."
      );
      return;
    }

    setPlacingOrder(true);
    try {
      const placed = await api.placeOrder(token, {
        confirmation_id: opts.confirmationId,
        high_value_approved: opts.highValueApproved,
        default_budget_approved: opts.defaultBudgetApproved,
      });
      setActiveOrder(placed);
      setActivePreview(null);
      setAwaitingHighValueStep(false);
      handleOrderUpdated(placed);
      setCart(await api.getCart(token));
      api
        .getPreferences(token)
        .then((p) => setPreferences(p))
        .catch(() => {
          // ignore secondary preference refresh error
        });
      setMessages((prev) =>
        prev.map((m) =>
          m.preview?.confirmation_id === opts.confirmationId
            ? { ...m, preview: undefined, confirmation: undefined, order: placed }
            : m
        )
      );
      showToast("success", `Order ${placed.order_number} placed!`);
      setCartOpenMobile(true);
    } catch (err) {
      if (
        err instanceof ApiError &&
        err.status === 409 &&
        err.code &&
        [
          "CONFIRMATION_INVALIDATED",
          "CONFIRMATION_EXPIRED",
          "CONFIRMATION_STALE",
          "PROFILE_CHANGED",
          "AMOUNT_CHANGED",
          "CONFIRMATION_ALREADY_USED",
        ].includes(err.code)
      ) {
        invalidatePreviewsForVersion(null);
        api
          .getCart(token)
          .then((fresh) => setCart(fresh))
          .catch(() => {
            // ignore secondary refresh failure
          });
      }
      handleApiError(err, "Could not place order.");
    } finally {
      setPlacingOrder(false);
    }
  };

  const handleCancelPreview = () => {
    setActivePreview(null);
    setAwaitingHighValueStep(false);
    setMessages((prev) =>
      prev.map((m) =>
        m.preview ? { ...m, preview: undefined, confirmation: undefined } : m
      )
    );
  };

  // Streaming AI chat
  const handleSend = async (overrideText?: string) => {
    if (!token || isStreaming) return;
    const text = (overrideText ?? draft).trim();
    if (!text) return;

    setDraft("");
    const nowIso = new Date().toISOString();
    const userBubbleId = `usr_${Date.now()}`;
    const assistantBubbleId = `ast_${Date.now()}`;

    setMessages((prev) => [
      ...prev.map((m) =>
        m.confirmation?.confirmation_status === "awaiting_restaurant_switch"
          ? { ...m, confirmation: { ...m.confirmation, confirmation_status: "resolved" } }
          : m
      ),
      { id: userBubbleId, role: "user", content: text, created_at: nowIso },
      {
        id: assistantBubbleId,
        role: "assistant",
        content: "",
        created_at: nowIso,
        streaming: true,
        traces: [],
      },
    ]);

    const controller = new AbortController();
    streamAbortRef.current = controller;
    setIsStreaming(true);

    let lastEventId = 0;
    let streamId: string | null = null;
    let terminalReceived = false;
    let cancelledByUser = false;

    const updateAssistant = (updater: (b: ChatBubble) => ChatBubble) => {
      setMessages((prev) =>
        prev.map((m) => (m.id === assistantBubbleId ? updater(m) : m))
      );
    };

    const processFrame = (frame: {
      id: number | null;
      event: string;
      data: Record<string, unknown>;
    }) => {
      if (frame.id !== null) {
        if (frame.id <= lastEventId) return;
        lastEventId = frame.id;
      }
      const data = frame.data;
      switch (frame.event) {
        case "meta": {
          if (typeof data.stream_id === "string") {
            streamId = data.stream_id;
            activeStreamIdRef.current = data.stream_id;
          }
          if (typeof data.conversation_id === "string") {
            setActiveConversationId(data.conversation_id);
          }
          void refreshConversations();
          break;
        }
        case "tool_start": {
          const trace: ToolTraceItem = {
            tool_name: String(data.tool_name || "tool"),
            status: "running",
            summary: String(data.summary || "Running…"),
            arguments: data.arguments as Record<string, unknown> | undefined,
          };
          updateAssistant((b) => ({
            ...b,
            traces: [...(b.traces ?? []), trace],
          }));
          break;
        }
        case "tool_result": {
          const toolName = String(data.tool_name || "tool");
          const status = String(data.status || "ok") as ToolTraceItem["status"];
          updateAssistant((b) => {
            const traces = [...(b.traces ?? [])];
            const idx = [...traces]
              .reverse()
              .findIndex((t) => t.tool_name === toolName && t.status === "running");
            const updatedTrace: ToolTraceItem = {
              tool_name: toolName,
              status,
              summary: String(data.summary || "Done"),
              latency_ms:
                typeof data.latency_ms === "number" ? data.latency_ms : undefined,
              error_code:
                typeof data.error_code === "string" ? data.error_code : null,
            };
            if (idx >= 0) {
              traces[traces.length - 1 - idx] = updatedTrace;
            } else {
              traces.push(updatedTrace);
            }
            return { ...b, traces };
          });
          break;
        }
        case "recommendations": {
          const mode =
            typeof data.display_mode === "string"
              ? (data.display_mode as DisplayMode)
              : "SEARCH";
          const dishes = Array.isArray(data.dishes)
            ? (data.dishes as DishItem[])
            : undefined;
          const restaurants =
            mode === "RECOMMENDATION" || mode === "GUARDRAIL_VIOLATION"
              ? undefined
              : Array.isArray(data.restaurants)
                ? (data.restaurants as RestaurantWithDishes[])
                : undefined;
          updateAssistant((b) => ({ ...b, displayMode: mode, dishes, restaurants }));
          break;
        }
        case "cart_updated": {
          if (data.cart && typeof data.cart === "object") {
            const nextCart = data.cart as CartResponse;
            setCart(nextCart);
            invalidatePreviewsForVersion(nextCart.version);
          }
          break;
        }
        case "order_preview": {
          if (data.preview && typeof data.preview === "object") {
            const preview = data.preview as OrderPreviewResponse;
            setActivePreview(preview);
            setAwaitingHighValueStep(false);
            updateAssistant((b) => ({ ...b, preview }));
          }
          break;
        }
        case "confirmation_required": {
          const conf = data as unknown as ConfirmationPromptData;
          if (conf.confirmation_status === "awaiting_high_value_approval") {
            setAwaitingHighValueStep(true);
          }
          updateAssistant((b) => ({ ...b, confirmation: conf }));
          break;
        }
        case "order_status": {
          if (data.order && typeof data.order === "object") {
            const order = data.order as OrderTrackingResponse;
            setActiveOrder(order);
            handleOrderUpdated(order);
            updateAssistant((b) => ({ ...b, order }));
            if (order.status === "PLACED") {
              invalidatePreviewsForVersion(null);
              api
                .getCart(token)
                .then((fresh) => setCart(fresh))
                .catch(() => {
                  // ignore secondary sync failure
                });
            }
            if (typeof order.cancellable !== "boolean") {
              api
                .trackOrder(token, order.id)
                .then((full) => {
                  setActiveOrder(full);
                  handleOrderUpdated(full);
                  updateAssistant((b) => ({ ...b, order: full }));
                })
                .catch(() => {
                  // SSE fallback inside OrderTrackingCard will keep syncing.
                });
            }
          }
          break;
        }
        case "assistant_text": {
          const done = Boolean(data.done);
          if (done && typeof data.text === "string") {
            updateAssistant((b) => ({ ...b, content: data.text as string }));
          } else if (typeof data.delta === "string") {
            updateAssistant((b) => ({
              ...b,
              content: `${b.content}${data.delta as string}`,
            }));
          }
          break;
        }
        case "error": {
          updateAssistant((b) => ({
            ...b,
            error: {
              code: String(data.code || "ERROR"),
              message: String(data.message || "Request failed."),
            },
          }));
          break;
        }
        case "cancelled": {
          terminalReceived = true;
          cancelledByUser = true;
          updateAssistant((b) => ({
            ...b,
            streaming: false,
            content: b.content || "Generation stopped.",
          }));
          break;
        }
        case "done": {
          terminalReceived = true;
          const pendingAction = data.pending_action as Record<string, unknown> | null;
          if (pendingAction?.action_type === "confirm_high_value") {
            setAwaitingHighValueStep(true);
          }
          const finalMode =
            typeof data.display_mode === "string"
              ? (data.display_mode as DisplayMode)
              : undefined;
          const hideCards =
            finalMode !== undefined &&
            finalMode !== "SEARCH" &&
            finalMode !== "RECOMMENDATION" &&
            finalMode !== "GUARDRAIL_VIOLATION";
          updateAssistant((b) => ({
            ...b,
            streaming: false,
            displayMode: finalMode ?? b.displayMode,
            dishes: hideCards ? undefined : b.dishes,
            restaurants: hideCards ? undefined : b.restaurants,
          }));
          break;
        }
      }
    };

    try {
      await api.streamChat(
        token,
        {
          message: text,
          conversation_id: activeConversationId,
        },
        processFrame,
        controller.signal,
        (headers) => {
          if (headers.streamId) {
            streamId = headers.streamId;
            activeStreamIdRef.current = headers.streamId;
          }
          if (headers.conversationId) {
            setActiveConversationId(headers.conversationId);
          }
        }
      );
      if (!terminalReceived && !cancelledByUser && streamId && !controller.signal.aborted) {
        for (let attempt = 0; attempt < 3 && !terminalReceived; attempt++) {
          await new Promise((resolve) => window.setTimeout(resolve, 400 * (attempt + 1)));
          if (controller.signal.aborted) break;
          try {
            await api.reconnectChatStream(
              token,
              streamId,
              lastEventId,
              processFrame,
              controller.signal
            );
          } catch (recErr) {
            if (recErr instanceof ApiError && recErr.status === 401) throw recErr;
          }
        }
      }
      void refreshConversations();
      void refreshOrders();
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") {
        cancelledByUser = true;
        updateAssistant((b) => ({
          ...b,
          streaming: false,
          content: b.content || "Generation stopped.",
        }));
      } else if (err instanceof ApiError && err.status === 401) {
        signOut("Your session expired. Please sign in again.");
      } else if (streamId && !terminalReceived && !cancelledByUser) {
        // Attempt Last-Event-ID reconnection after transient stream disconnect.
        let recovered = false;
        for (let attempt = 0; attempt < 3 && !terminalReceived; attempt++) {
          await new Promise((resolve) => window.setTimeout(resolve, 500 * (attempt + 1)));
          if (controller.signal.aborted) break;
          try {
            await api.reconnectChatStream(
              token,
              streamId,
              lastEventId,
              processFrame,
              controller.signal
            );
            recovered = terminalReceived;
          } catch (recErr) {
            if (recErr instanceof ApiError && recErr.status === 401) {
              signOut("Your session expired. Please sign in again.");
              return;
            }
          }
        }
        if (recovered) {
          void refreshConversations();
          void refreshOrders();
        } else {
          const message =
            err instanceof Error ? err.message : "Could not connect to Genie stream.";
          updateAssistant((b) => ({
            ...b,
            streaming: false,
            error: { code: "STREAM_ERROR", message },
          }));
        }
      } else {
        const message =
          err instanceof Error ? err.message : "Could not connect to Genie stream.";
        updateAssistant((b) => ({
          ...b,
          streaming: false,
          error: { code: "STREAM_ERROR", message },
        }));
      }
    } finally {
      updateAssistant((b) => ({ ...b, streaming: false }));
      setIsStreaming(false);
      streamAbortRef.current = null;
      activeStreamIdRef.current = null;
    }
  };

  const handleStopStream = () => {
    const streamId = activeStreamIdRef.current;
    if (token && streamId) {
      api.cancelChatStream(token, streamId).catch(() => {
        // ignore cancel race
      });
    }
    streamAbortRef.current?.abort();
  };

  if (restoringSession) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[#fff7ed]">
        <div className="space-y-3 text-center">
          <div className="mx-auto h-10 w-10 animate-spin rounded-full border-4 border-[#ffedd5] border-t-[#ea580c]" />
          <p className="text-xs font-semibold text-[#57534e]">Restoring Twiggy Genie session…</p>
        </div>
      </div>
    );
  }

  if (!token || !user) {
    return <AuthScreen onAuthenticated={handleAuthenticated} />;
  }

  return (
    <div className="relative flex h-dvh w-full overflow-hidden bg-[#fff7ed]">
      {/* Desktop Left Sidebar */}
      <div className="hidden h-full w-[272px] shrink-0 lg:block">
        <ConversationSidebar
          user={user}
          profile={profile}
          conversations={conversations}
          activeConversationId={activeConversationId}
          orders={orders}
          activeOrderId={activeOrder?.id ?? null}
          loadingConversations={loadingConversations}
          loadingOrders={loadingOrders}
          onNewChat={handleNewChat}
          onSelectConversation={(id) => void handleSelectConversation(id)}
          onDeleteConversation={(id) => void handleDeleteConversation(id)}
          onSelectOrder={(ord) => {
            setActiveOrder(ord);
            setCartOpenMobile(true);
          }}
          onEditProfile={() => setProfileModalOpen(true)}
          onSignOut={() => signOut("Signed out.")}
        />
      </div>

      {/* Central Streaming Chat */}
      <div className="flex-1 min-w-0 h-full">
        <ChatWorkspace
          token={token}
          profile={profile}
          messages={messages}
          draft={draft}
          isStreaming={isStreaming}
          backendStatus={backendStatus}
          cartCount={cart?.item_count ?? 0}
          onDraftChange={setDraft}
          onSend={(text) => void handleSend(text)}
          onStop={handleStopStream}
          onAddDish={(dishId) => handleAddDish(dishId)}
          onViewMenu={(restId) => {
            setExploreRestaurantId(restId);
            setExploreOpen(true);
          }}
          onConfirmOrder={handleConfirmOrder}
          onCancelConfirmation={handleCancelPreview}
          onOrderUpdated={handleChatOrderUpdated}
          onOpenSidebarMobile={() => setSidebarOpenMobile(true)}
          onOpenCartMobile={() => setCartOpenMobile(true)}
          onBrowseMenu={() => {
            setExploreRestaurantId(null);
            setExploreOpen(true);
          }}
          onEditProfile={() => setProfileModalOpen(true)}
        />
      </div>

      {/* Desktop Right Live Cart */}
      <div className="hidden h-full w-[360px] shrink-0 lg:block">
        <CartPanel
          token={token}
          cart={cart}
          loadingCart={loadingCart}
          activePreview={activePreview}
          awaitingHighValueStep={awaitingHighValueStep}
          previewLoading={previewLoading}
          placingOrder={placingOrder}
          activeOrder={activeOrder}
          pendingSwitch={pendingSwitch}
          onUpdateQty={handleUpdateQty}
          onRemoveItem={handleRemoveItem}
          onClearCart={handleClearCart}
          onPreviewOrder={handlePreviewOrder}
          onConfirmOrder={handleConfirmOrder}
          onCancelPreview={handleCancelPreview}
          onOrderUpdated={handleOrderUpdated}
          onDismissOrder={() => setActiveOrder(null)}
          onConfirmSwitchRestaurant={handleConfirmSwitchRestaurant}
          onDismissSwitch={() => setPendingSwitch(null)}
          onBrowseMenu={() => {
            setExploreRestaurantId(null);
            setExploreOpen(true);
          }}
        />
      </div>

      {/* Mobile Left Drawer */}
      <AnimatePresence>
        {sidebarOpenMobile && (
          <div className="fixed inset-0 z-40 flex lg:hidden">
            <motion.div
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              className="absolute inset-0 bg-[#1c1917]/50"
              onClick={() => setSidebarOpenMobile(false)}
            />
            <motion.div
              role="dialog"
              aria-modal="true"
              aria-label="Conversations and orders"
              initial={{ x: "-100%" }}
              animate={{ x: 0 }}
              exit={{ x: "-100%" }}
              transition={{ type: "spring", damping: 28, stiffness: 320 }}
              className="relative z-10 h-full w-[280px] max-w-[85vw]"
            >
              <ConversationSidebar
                user={user}
                profile={profile}
                conversations={conversations}
                activeConversationId={activeConversationId}
                orders={orders}
                activeOrderId={activeOrder?.id ?? null}
                loadingConversations={loadingConversations}
                loadingOrders={loadingOrders}
                onNewChat={handleNewChat}
                onSelectConversation={(id) => void handleSelectConversation(id)}
                onDeleteConversation={(id) => void handleDeleteConversation(id)}
                onSelectOrder={(ord) => {
                  setActiveOrder(ord);
                  setCartOpenMobile(true);
                }}
                onEditProfile={() => setProfileModalOpen(true)}
                onSignOut={() => signOut("Signed out.")}
                onCloseMobile={() => setSidebarOpenMobile(false)}
              />
            </motion.div>
          </div>
        )}
      </AnimatePresence>

      {/* Mobile Right Cart Drawer */}
      <AnimatePresence>
        {cartOpenMobile && (
          <div className="fixed inset-0 z-40 flex justify-end lg:hidden">
            <motion.div
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              className="absolute inset-0 bg-[#1c1917]/50"
              onClick={() => setCartOpenMobile(false)}
            />
            <motion.div
              role="dialog"
              aria-modal="true"
              aria-label="Live cart and order status"
              initial={{ x: "100%" }}
              animate={{ x: 0 }}
              exit={{ x: "100%" }}
              transition={{ type: "spring", damping: 28, stiffness: 320 }}
              className="relative z-10 h-full w-[360px] max-w-[92vw]"
            >
              <CartPanel
                token={token}
                cart={cart}
                loadingCart={loadingCart}
                activePreview={activePreview}
                awaitingHighValueStep={awaitingHighValueStep}
                previewLoading={previewLoading}
                placingOrder={placingOrder}
                activeOrder={activeOrder}
                pendingSwitch={pendingSwitch}
                onUpdateQty={handleUpdateQty}
                onRemoveItem={handleRemoveItem}
                onClearCart={handleClearCart}
                onPreviewOrder={handlePreviewOrder}
                onConfirmOrder={handleConfirmOrder}
                onCancelPreview={handleCancelPreview}
                onOrderUpdated={handleOrderUpdated}
                onDismissOrder={() => setActiveOrder(null)}
                onConfirmSwitchRestaurant={handleConfirmSwitchRestaurant}
                onDismissSwitch={() => setPendingSwitch(null)}
                onBrowseMenu={() => {
                  setCartOpenMobile(false);
                  setExploreRestaurantId(null);
                  setExploreOpen(true);
                }}
                onCloseMobile={() => setCartOpenMobile(false)}
              />
            </motion.div>
          </div>
        )}
      </AnimatePresence>

      {/* Profile onboarding / settings modal */}
      <ProfileOnboardingModal
        open={profileModalOpen}
        token={token}
        profile={profile}
        preferences={preferences}
        onResetPreferences={handleResetPreferences}
        onClose={() => setProfileModalOpen(false)}
        onSaved={(saved) => {
          setProfile(saved);
          invalidatePreviewsForVersion(null);
          api
            .getCart(token)
            .then((fresh) => setCart(fresh))
            .catch(() => {
              // ignore secondary refresh failure
            });
          showToast("success", "Dietary profile saved.");
        }}
      />

      {/* Live catalog explorer */}
      <ExploreMenuModal
        open={exploreOpen}
        token={token}
        profile={profile}
        initialRestaurantId={exploreRestaurantId}
        pendingSwitch={pendingSwitch}
        onConfirmSwitchRestaurant={handleConfirmSwitchRestaurant}
        onDismissSwitch={() => setPendingSwitch(null)}
        onClose={() => setExploreOpen(false)}
        onAddDish={(dishId) => handleAddDish(dishId)}
      />

      {/* Floating toast notification */}
      <AnimatePresence>
        {toast && (
          <motion.div
            role={toast.kind === "error" ? "alert" : "status"}
            aria-live={toast.kind === "error" ? "assertive" : "polite"}
            initial={{ opacity: 0, y: 16 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: 16 }}
            className="fixed bottom-5 right-5 z-50 flex max-w-sm items-center gap-2.5 rounded-2xl border border-[#eadccb] bg-[#1c1917] px-4 py-3 text-xs font-semibold text-[#fff7ed] shadow-xl"
          >
            {toast.kind === "success" ? (
              <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-400" />
            ) : toast.kind === "error" ? (
              <AlertCircle className="h-4 w-4 shrink-0 text-rose-400" />
            ) : (
              <CheckCircle2 className="h-4 w-4 shrink-0 text-orange-400" />
            )}
            <span className="leading-snug">{toast.message}</span>
            <button
              type="button"
              onClick={() => setToast(null)}
              className="ml-1 rounded p-0.5 text-stone-400 hover:text-white cursor-pointer"
              aria-label="Dismiss notification"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}
