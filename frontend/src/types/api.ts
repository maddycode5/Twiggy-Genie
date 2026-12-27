export type DietType = "veg" | "jain" | "eggetarian" | "nonveg";
export type VegType = "veg" | "egg" | "nonveg";

export interface UserInfo {
  id: string;
  email: string | null;
  display_name: string | null;
  auth_provider: string;
  is_eval_user: boolean;
}

export interface UserProfile {
  id: string;
  user_id: string;
  diet: DietType;
  allergens: string[];
  city: string;
  address_line: string | null;
  lat: number | null;
  lng: number | null;
  default_budget: number | null;
}

export interface AuthResponse {
  access_token: string | null;
  refresh_token: string | null;
  token_type: "bearer";
  expires_in: number | null;
  requires_email_confirmation: boolean;
  message?: string | null;
  user: UserInfo | null;
  profile: UserProfile | null;
}

export interface MeResponse {
  user: UserInfo;
  profile: UserProfile | null;
  auth_method: "eval_token" | "supabase_jwt";
}

export interface RestaurantSummary {
  id: string;
  name: string;
  city: string;
  cuisine: string;
  lat: number;
  lng: number;
  rating: number;
  open_hours: string;
  is_open: boolean;
  price_band: number;
  distance_km?: number | null;
}

export type DisplayMode =
  | "SEARCH"
  | "RECOMMENDATION"
  | "ADD_TO_CART"
  | "UPDATE_QUANTITY"
  | "VIEW_CART"
  | "PREVIEW_ORDER"
  | "TRACK_ORDER"
  | "GUARDRAIL_VIOLATION"
  | "NONE";

export interface DishItem {
  id: string;
  dish_id?: string;
  restaurant_id: string;
  restaurant_name?: string;
  name: string;
  dish_name?: string;
  display_order?: number;
  veg_type: VegType;
  jain_friendly: boolean;
  spice_level: number;
  allergens: string[];
  price: number;
  prep_minutes: number;
  rating: number;
  is_available: boolean;
  distance_km?: number | null;
  travel_minutes?: number | null;
  eta_minutes?: number | null;
  restaurant?: RestaurantSummary;
}

export interface RestaurantWithDishes extends RestaurantSummary {
  matching_dishes: DishItem[];
}

export interface RestaurantSearchResponse {
  total_dishes: number;
  total_restaurants: number;
  delivery_speed_kmh: number;
  dishes: DishItem[];
  restaurants: RestaurantWithDishes[];
}

export interface RestaurantMenuResponse {
  restaurant: RestaurantSummary;
  total_dishes: number;
  dishes: DishItem[];
}

export interface GuardrailViolation {
  code: string;
  severity: "block" | "require_confirmation";
  message: string;
  dish_id?: string | null;
  restaurant_id?: string | null;
  details?: Record<string, unknown>;
}

export interface CartItem {
  id: string;
  dish_id: string;
  restaurant_id: string;
  dish_name: string;
  veg_type: VegType;
  jain_friendly: boolean;
  spice_level: number;
  allergens: string[];
  unit_price: number;
  quantity: number;
  line_total: number;
  prep_minutes: number;
  eta_minutes: number | null;
  is_available: boolean;
}

export interface CartResponse {
  id: string;
  user_id: string;
  version: number;
  restaurant: RestaurantSummary | null;
  items: CartItem[];
  item_count: number;
  subtotal: number;
  delivery_fee: number;
  total_amount: number;
  estimated_eta_minutes: number | null;
  requires_high_value_approval: boolean;
  requires_default_budget_approval: boolean;
  invalidated_confirmations_count: number;
  warnings: GuardrailViolation[];
}

export interface OrderPreviewItem {
  dish_id: string;
  dish_name: string;
  veg_type: VegType;
  jain_friendly: boolean;
  allergens: string[];
  unit_price: number;
  quantity: number;
  line_total: number;
  prep_minutes: number;
  eta_minutes: number | null;
}

export interface OrderPreviewResponse {
  confirmation_id: string;
  restaurant: RestaurantSummary;
  items: OrderPreviewItem[];
  item_count: number;
  subtotal: number;
  delivery_fee: number;
  total_amount: number;
  estimated_eta_minutes: number;
  cart_version: number;
  expires_at: string;
  requires_high_value_approval: boolean;
  requires_default_budget_approval: boolean;
  requires_additional_confirmation: boolean;
  confirmations_required: GuardrailViolation[];
}

export interface OrderEventEntry {
  from_status: string | null;
  to_status: string;
  message: string;
  occurred_at: string;
}

export interface OrderItemSnapshot {
  dish_id: string;
  dish_name: string;
  veg_type: VegType;
  jain_friendly: boolean;
  allergens_snapshot: string[];
  unit_price: number;
  quantity: number;
  line_total: number;
}

export interface OrderTrackingResponse {
  id: string;
  order_number: string;
  user_id: string;
  restaurant: RestaurantSummary;
  status:
    | "PLACED"
    | "ACCEPTED"
    | "PREPARING"
    | "OUT_FOR_DELIVERY"
    | "DELIVERED"
    | "CANCELLED";
  subtotal: number;
  delivery_fee: number;
  total_amount: number;
  estimated_eta_minutes: number;
  delivery_address: string | null;
  delivery_city: string;
  placed_at: string;
  accepted_at: string | null;
  preparing_at: string | null;
  out_for_delivery_at: string | null;
  delivered_at: string | null;
  cancelled_at: string | null;
  cancellation_reason: string | null;
  remaining_eta_minutes: number;
  cancellable: boolean;
  is_terminal: boolean;
  next_status: string | null;
  next_status_at: string | null;
  step_seconds: number;
  cancellation_policy: string;
  items: OrderItemSnapshot[];
  events: OrderEventEntry[];
}

export interface OrderHistoryResponse {
  total: number;
  limit: number;
  offset: number;
  orders: OrderTrackingResponse[];
}

export interface ConversationSummary {
  id: string;
  user_id: string;
  title: string;
  state_json: Record<string, unknown>;
  is_archived: boolean;
  created_at: string;
  updated_at: string;
}

export interface ToolTraceItem {
  tool_name: string;
  status: "running" | "ok" | "rejected" | "blocked" | "error";
  summary: string;
  latency_ms?: number;
  error_code?: string | null;
  arguments?: Record<string, unknown>;
}

export interface PersistedMessage {
  id: string;
  conversation_id: string;
  role: "user" | "assistant" | "system" | "tool";
  content: string;
  tool_calls_json: ToolTraceItem[] | null;
  metadata_json: Record<string, unknown>;
  sequence_number: number;
  created_at: string;
}

export interface ConversationDetail extends ConversationSummary {
  messages: PersistedMessage[];
}

export interface ConfirmationPromptData {
  confirmation_status: string;
  confirmation_id?: string | null;
  expected_total?: number | null;
  requires_high_value_approval: boolean;
  requires_default_budget_approval: boolean;
  dish_id?: string | null;
  dish_name?: string | null;
  quantity?: number | null;
  cart_version?: number | null;
  active_restaurant_name?: string | null;
  new_restaurant_name?: string | null;
  old_cart_summary?: string | null;
  expires_at?: string | null;
  message: string;
}

export interface ChatBubble {
  id: string;
  role: "user" | "assistant";
  content: string;
  created_at: string;
  streaming?: boolean;
  displayMode?: DisplayMode;
  traces?: ToolTraceItem[];
  dishes?: DishItem[];
  restaurants?: RestaurantWithDishes[];
  preview?: OrderPreviewResponse;
  confirmation?: ConfirmationPromptData;
  order?: OrderTrackingResponse;
  error?: { code: string; message: string };
}

export interface FavoriteItemCount {
  id: string;
  name: string;
  count: number;
}

export interface UserPreferencesSummary {
  favorite_cuisines: string[];
  cuisine_counts: Record<string, number>;
  favorite_restaurants: FavoriteItemCount[];
  favorite_dishes: FavoriteItemCount[];
  avg_spice: number | null;
  avg_order_total: number | null;
  total_orders: number;
  last_order_number: string | null;
}

export interface TimeOfDayRecommendations {
  meal_slot: string;
  label: string;
  suggested_cuisines: string[];
  learned_favorite_cuisines: string[];
  total_dishes: number;
  total_restaurants: number;
  dishes: DishItem[];
  restaurants: RestaurantWithDishes[];
}
