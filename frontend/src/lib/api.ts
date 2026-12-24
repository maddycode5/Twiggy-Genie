import type {
  AuthResponse,
  CartResponse,
  ConversationDetail,
  ConversationSummary,
  DietType,
  MeResponse,
  OrderHistoryResponse,
  OrderPreviewResponse,
  OrderTrackingResponse,
  RestaurantMenuResponse,
  RestaurantSearchResponse,
  TimeOfDayRecommendations,
  UserPreferencesSummary,
  UserProfile,
} from "../types/api";

export const API_BASE_URL = (
  import.meta.env.VITE_API_BASE_URL || "http://localhost:8000"
).replace(/\/$/, "");

export class ApiError extends Error {
  status: number;
  code?: string;
  payload?: unknown;

  constructor(message: string, status: number, code?: string, payload?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.payload = payload;
  }
}

async function request<T>(
  path: string,
  token: string | null,
  init: RequestInit = {}
): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }

  const res = await fetch(`${API_BASE_URL}${path}`, {
    ...init,
    headers,
  });

  if (res.status === 204) {
    return undefined as T;
  }

  let data: Record<string, unknown> | null = null;
  try {
    data = (await res.json()) as Record<string, unknown>;
  } catch {
    data = null;
  }

  if (!res.ok) {
    const detail =
      (typeof data?.detail === "string" && data.detail) ||
      (typeof data?.message === "string" && data.message) ||
      `Request failed (HTTP ${res.status})`;
    const code = typeof data?.code === "string" ? data.code : undefined;
    throw new ApiError(detail, res.status, code, data);
  }

  return data as T;
}

export interface SSEEventFrame {
  id: number | null;
  event: string;
  data: Record<string, unknown>;
}

async function consumeSSEStream(
  response: Response,
  onEvent: (frame: SSEEventFrame) => void
): Promise<void> {
  const reader = response.body?.getReader();
  if (!reader) {
    throw new Error("Streaming response body is unavailable.");
  }
  const decoder = new TextDecoder();
  let buffer = "";

  const flushBlock = (block: string) => {
    const trimmed = block.trim();
    if (!trimmed) return;
    let id: number | null = null;
    let eventName = "message";
    const dataLines: string[] = [];
    for (const line of trimmed.split(/\r?\n/)) {
      if (line.startsWith(":")) continue;
      if (line.startsWith("id:")) {
        const parsed = Number(line.slice(3).trim());
        id = Number.isFinite(parsed) ? parsed : null;
      } else if (line.startsWith("event:")) {
        eventName = line.slice(6).trim();
      } else if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).trim());
      }
    }
    if (dataLines.length > 0) {
      try {
        const parsed = JSON.parse(dataLines.join("\n")) as Record<string, unknown>;
        onEvent({ id, event: eventName, data: parsed });
      } catch {
        onEvent({ id, event: eventName, data: { raw: dataLines.join("\n") } });
      }
    }
  };

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const parts = buffer.split(/\r?\n\r?\n/);
    buffer = parts.pop() || "";
    for (const part of parts) {
      flushBlock(part);
    }
  }
  if (buffer.trim()) {
    flushBlock(buffer);
  }
}

export const api = {
  health: () => request<{ status: string; version: string }>("/health", null),

  // Auth
  signup: (payload: {
    email: string;
    password: string;
    display_name?: string;
    diet: DietType;
    allergens: string[];
    city: string;
    address_line?: string;
    default_budget?: number | null;
  }) =>
    request<AuthResponse>("/api/auth/signup", null, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  login: (email: string, password: string) =>
    request<AuthResponse>("/api/auth/login", null, {
      method: "POST",
      body: JSON.stringify({ email, password }),
    }),

  createEvalToken: (payload: {
    diet: DietType;
    allergens: string[];
    city: string;
    budget?: number | null;
    address_line?: string;
  }) =>
    request<{ token: string }>("/api/eval/token", null, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  me: (token: string) => request<MeResponse>("/api/auth/me", token),

  // Profile
  getProfile: (token: string) => request<UserProfile>("/api/profile", token),
  getPreferences: (token: string) =>
    request<UserPreferencesSummary>("/api/profile/preferences", token),
  clearPreferences: (token: string) =>
    request<{ cleared: boolean; deleted_count: number }>("/api/profile/preferences", token, {
      method: "DELETE",
    }),
  getTimeOfDayRecommendations: (token: string, localHour?: number) => {
    const qs = new URLSearchParams();
    if (typeof localHour === "number") qs.set("local_hour", String(localHour));
    return request<TimeOfDayRecommendations>(
      `/api/recommendations/time-of-day?${qs.toString()}`,
      token
    );
  },
  updateProfile: (
    token: string,
    payload: {
      diet?: DietType;
      allergens?: string[];
      city?: string;
      address_line?: string | null;
      lat?: number | null;
      lng?: number | null;
      default_budget?: number | null;
    }
  ) =>
    request<UserProfile>("/api/profile", token, {
      method: "PUT",
      body: JSON.stringify(payload),
    }),

  // Catalog (actual backend dataset)
  searchRestaurants: (
    token: string | null,
    params: Record<string, string | number | boolean | undefined | null>
  ) => {
    const qs = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && String(v).trim() !== "") {
        qs.set(k, String(v));
      }
    });
    return request<RestaurantSearchResponse>(`/api/restaurants?${qs.toString()}`, token);
  },

  getMenu: (token: string | null, restaurantId: string) =>
    request<RestaurantMenuResponse>(`/api/restaurants/${encodeURIComponent(restaurantId)}/menu`, token),

  // Cart
  getCart: (token: string) => request<CartResponse>("/api/cart", token),

  addToCart: (
    token: string,
    payload: {
      dish_id: string;
      quantity?: number;
      confirm_switch_restaurant?: boolean;
      expected_version?: number;
    }
  ) =>
    request<CartResponse>("/api/cart/items", token, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  updateCartItem: (
    token: string,
    dishId: string,
    payload: { quantity: number; expected_version?: number }
  ) =>
    request<CartResponse>(`/api/cart/items/${encodeURIComponent(dishId)}`, token, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),

  removeCartItem: (token: string, dishId: string) =>
    request<CartResponse>(`/api/cart/items/${encodeURIComponent(dishId)}`, token, {
      method: "DELETE",
    }),

  clearCart: (token: string) =>
    request<CartResponse>("/api/cart", token, { method: "DELETE" }),

  // Orders & Simulator
  previewOrder: (token: string) =>
    request<OrderPreviewResponse>("/api/orders/preview", token, { method: "POST" }),

  placeOrder: (
    token: string,
    payload: {
      confirmation_id: string;
      high_value_approved?: boolean;
      default_budget_approved?: boolean;
    }
  ) =>
    request<OrderTrackingResponse>("/api/orders", token, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  listOrders: (token: string, limit = 25) =>
    request<OrderHistoryResponse>(`/api/orders?limit=${limit}`, token),

  trackOrder: (token: string, orderRef: string) =>
    request<OrderTrackingResponse>(`/api/orders/${encodeURIComponent(orderRef)}/track`, token),

  cancelOrder: (token: string, orderRef: string, reason?: string) =>
    request<OrderTrackingResponse>(`/api/orders/${encodeURIComponent(orderRef)}/cancel`, token, {
      method: "POST",
      body: JSON.stringify({ reason: reason || "Cancelled by user." }),
    }),

  streamOrderEvents: async (
    token: string,
    orderRef: string,
    onEvent: (order: OrderTrackingResponse) => void,
    signal: AbortSignal
  ): Promise<void> => {
    const res = await fetch(
      `${API_BASE_URL}/api/orders/${encodeURIComponent(orderRef)}/events`,
      {
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: "text/event-stream",
        },
        signal,
      }
    );
    if (!res.ok) {
      throw new ApiError(`Tracking stream failed (HTTP ${res.status})`, res.status);
    }
    await consumeSSEStream(res, (frame) => {
      if (frame.event === "order_status") {
        onEvent(frame.data as unknown as OrderTrackingResponse);
      }
    });
  },

  // Conversations
  listConversations: (token: string) =>
    request<ConversationSummary[]>("/api/conversations", token),

  createConversation: (token: string, title = "New conversation") =>
    request<ConversationSummary>("/api/conversations", token, {
      method: "POST",
      body: JSON.stringify({ title, state_json: {} }),
    }),

  getConversation: (token: string, conversationId: string) =>
    request<ConversationDetail>(`/api/conversations/${encodeURIComponent(conversationId)}`, token),

  deleteConversation: (token: string, conversationId: string) =>
    request<void>(`/api/conversations/${encodeURIComponent(conversationId)}`, token, {
      method: "DELETE",
    }),

  // Streaming Chat SSE
  streamChat: async (
    token: string,
    payload: {
      message: string;
      conversation_id?: string | null;
      explicit_order_confirmation?: boolean;
      stream_id?: string;
    },
    onEvent: (frame: SSEEventFrame) => void,
    signal: AbortSignal,
    onHeaders?: (headers: { streamId: string | null; conversationId: string | null }) => void
  ): Promise<void> => {
    const res = await fetch(`${API_BASE_URL}/api/chat/stream`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        "Content-Type": "application/json",
        Accept: "text/event-stream",
      },
      body: JSON.stringify(payload),
      signal,
    });
    if (!res.ok) {
      let detail = `Chat stream failed (HTTP ${res.status})`;
      try {
        const body = (await res.json()) as Record<string, unknown>;
        if (typeof body.detail === "string") detail = body.detail;
      } catch {
        // ignore JSON parse failure
      }
      throw new ApiError(detail, res.status);
    }
    onHeaders?.({
      streamId: res.headers.get("X-Stream-Id"),
      conversationId: res.headers.get("X-Conversation-Id"),
    });
    await consumeSSEStream(res, onEvent);
  },

  reconnectChatStream: async (
    token: string,
    streamId: string,
    lastEventId: number,
    onEvent: (frame: SSEEventFrame) => void,
    signal: AbortSignal
  ): Promise<void> => {
    const res = await fetch(
      `${API_BASE_URL}/api/chat/streams/${encodeURIComponent(streamId)}/events?last_event_id=${lastEventId}`,
      {
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: "text/event-stream",
          "Last-Event-ID": String(lastEventId),
        },
        signal,
      }
    );
    if (!res.ok) {
      throw new ApiError(`Reconnect failed (HTTP ${res.status})`, res.status);
    }
    await consumeSSEStream(res, onEvent);
  },

  cancelChatStream: (token: string, streamId: string) =>
    request<{ stream_id: string; cancelled: boolean; status: string }>(
      `/api/chat/streams/${encodeURIComponent(streamId)}/cancel`,
      token,
      { method: "POST" }
    ),
};
