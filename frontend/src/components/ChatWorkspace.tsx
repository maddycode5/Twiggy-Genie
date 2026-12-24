import { motion } from "framer-motion";
import {
  AlertCircle,
  ChefHat,
  Clock,
  Menu,
  Mic,
  MicOff,
  Send,
  ShoppingBag,
  Sparkles,
  Square,
  Store,
  User,
  Volume2,
  VolumeX,
} from "lucide-react";
import { type FormEvent, useEffect, useMemo, useRef } from "react";
import { useVoice } from "../hooks/useVoice";
import type { ChatBubble, UserProfile } from "../types/api";
import { MarkdownMessage } from "./MarkdownMessage";
import { OrderPreviewCard } from "./OrderPreviewCard";
import { OrderTrackingCard } from "./OrderTrackingCard";
import { RestaurantDishCards } from "./RestaurantDishCards";
import { ToolTraceAccordion } from "./ToolTraceAccordion";
import { Badge } from "./ui/badge";
import { Button } from "./ui/button";

function getLocalMealSlot(): { slot: string; label: string; prompt: string } {
  const hour = new Date().getHours();
  if (hour >= 5 && hour <= 10) {
    return {
      slot: "breakfast",
      label: "Breakfast",
      prompt: "Suggest breakfast options for right now",
    };
  }
  if (hour >= 11 && hour <= 15) {
    return { slot: "lunch", label: "Lunch", prompt: "Suggest lunch options for right now" };
  }
  if (hour >= 16 && hour <= 18) {
    return {
      slot: "evening_snacks",
      label: "Evening Snacks",
      prompt: "Suggest evening snacks for right now",
    };
  }
  if (hour >= 19 && hour <= 22) {
    return { slot: "dinner", label: "Dinner", prompt: "Suggest dinner options for right now" };
  }
  return {
    slot: "late_night",
    label: "Late Night",
    prompt: "Suggest late night options for right now",
  };
}

const GENERIC_STARTER_INTENTS = [
  "Show open restaurants in my city",
  "Bhai 300 ke andar kuch spicy veg mangwa do, peanut nahi hona chahiye.",
  "What is currently in my cart?",
  "Track my latest order",
];

export function ChatWorkspace({
  token,
  profile,
  messages,
  draft,
  isStreaming,
  backendStatus,
  cartCount,
  onDraftChange,
  onSend,
  onStop,
  onAddDish,
  onViewMenu,
  onConfirmOrder,
  onCancelConfirmation,
  onOrderUpdated,
  onOpenSidebarMobile,
  onOpenCartMobile,
  onBrowseMenu,
  onEditProfile,
}: {
  token: string;
  profile: UserProfile | null;
  messages: ChatBubble[];
  draft: string;
  isStreaming: boolean;
  backendStatus: "online" | "offline" | "checking";
  cartCount: number;
  onDraftChange: (value: string) => void;
  onSend: (text?: string) => void;
  onStop: () => void;
  onAddDish: (dishId: string) => Promise<void>;
  onViewMenu: (restaurantId: string) => void;
  onConfirmOrder: (opts: {
    confirmationId: string;
    highValueApproved: boolean;
    defaultBudgetApproved: boolean;
  }) => Promise<void>;
  onCancelConfirmation: () => void;
  onOrderUpdated: (orderId: string, updated: NonNullable<ChatBubble["order"]>) => void;
  onOpenSidebarMobile: () => void;
  onOpenCartMobile: () => void;
  onBrowseMenu: () => void;
  onEditProfile: () => void;
}) {
  const bottomRef = useRef<HTMLDivElement | null>(null);
  const lastSpokenIdRef = useRef<string | null>(null);
  const mealInfo = useMemo(() => getLocalMealSlot(), []);

  const voice = useVoice({
    onTranscript: (text, isFinal) => {
      onDraftChange(text);
      if (isFinal) {
        // Keep transcript ready in input so user can verify/send (safe human-in-the-loop).
        onDraftChange(text);
      }
    },
  });

  // Auto-speak completed assistant replies when enabled.
  useEffect(() => {
    if (!voice.autoSpeak || !voice.ttsSupported || isStreaming) return;
    const latest = [...messages].reverse().find((m) => m.role === "assistant" && m.content);
    if (!latest || latest.streaming || lastSpokenIdRef.current === latest.id) return;
    lastSpokenIdRef.current = latest.id;
    voice.speak(latest.content, latest.id);
  }, [messages, isStreaming, voice]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, isStreaming]);

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!draft.trim() || isStreaming) return;
    onSend();
  };

  return (
    <main className="flex h-full min-w-0 flex-col bg-[#fff7ed]">
      {/* Sticky top bar */}
      <header className="flex items-center justify-between gap-2 border-b border-[#eadccb] bg-white/95 px-4 py-3 backdrop-blur-xs">
        <div className="flex items-center gap-2 min-w-0">
          <button
            type="button"
            onClick={onOpenSidebarMobile}
            className="rounded-xl border border-[#eadccb] p-2 text-[#57534e] hover:bg-[#fbf1e4] lg:hidden cursor-pointer"
            aria-label="Open conversations"
          >
            <Menu className="h-4 w-4" />
          </button>

          <div className="flex flex-wrap items-center gap-2 min-w-0">
            <h2 className="text-sm font-extrabold text-[#1c1917]">Genie Assistant</h2>
            <span
              className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-semibold ${
                backendStatus === "online"
                  ? "bg-emerald-50 text-emerald-700"
                  : backendStatus === "offline"
                    ? "bg-rose-50 text-rose-700"
                    : "bg-[#fbf1e4] text-[#78716c]"
              }`}
            >
              <span
                className={`h-1.5 w-1.5 rounded-full ${
                  backendStatus === "online"
                    ? "bg-emerald-500"
                    : backendStatus === "offline"
                      ? "bg-rose-500"
                      : "bg-stone-400"
                }`}
              />
              {backendStatus === "online"
                ? "API Ready"
                : backendStatus === "offline"
                  ? "API Offline"
                  : "Checking"}
            </span>
          </div>
        </div>

        <div className="flex items-center gap-2">
          {profile && (
            <button
              type="button"
              onClick={onEditProfile}
              className="hidden sm:inline-flex items-center gap-1.5 cursor-pointer"
              title="Edit dietary profile"
            >
              <Badge variant={profile.diet === "jain" ? "jain" : profile.diet === "veg" ? "veg" : "default"}>
                {profile.diet.toUpperCase()}
              </Badge>
              <Badge variant="default">{profile.city}</Badge>
            </button>
          )}

          <Button
            variant="outline"
            size="sm"
            onClick={onBrowseMenu}
            aria-label="Browse live menu"
          >
            <Store className="h-3.5 w-3.5" />
            <span className="hidden sm:inline">Browse Menu</span>
          </Button>

          <button
            type="button"
            onClick={() => {
              if (!voice.ttsSupported) return;
              if (voice.autoSpeak) voice.stopSpeaking();
              voice.setAutoSpeak(!voice.autoSpeak);
            }}
            disabled={!voice.ttsSupported}
            aria-label={
              !voice.ttsSupported
                ? "Spoken replies unavailable in this browser"
                : voice.autoSpeak
                  ? "Mute spoken replies"
                  : "Enable spoken replies"
            }
            aria-pressed={voice.autoSpeak}
            title={
              !voice.ttsSupported
                ? "Spoken replies unavailable in this browser"
                : voice.autoSpeak
                  ? "Spoken replies ON (click to mute)"
                  : "Spoken replies OFF (click to enable)"
            }
            className={`rounded-xl border p-2 transition-colors cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed ${
              voice.autoSpeak
                ? "border-[#ea580c] bg-[#ffedd5] text-[#c2410c]"
                : "border-[#eadccb] bg-white text-[#57534e] hover:bg-[#fbf1e4]"
            }`}
          >
            {voice.autoSpeak ? (
              <Volume2 className="h-4 w-4" />
            ) : (
              <VolumeX className="h-4 w-4" />
            )}
          </button>

          <button
            type="button"
            onClick={onOpenCartMobile}
            className="relative rounded-xl border border-[#eadccb] bg-white p-2 text-[#1c1917] hover:bg-[#fbf1e4] lg:hidden cursor-pointer"
            aria-label="Open cart"
          >
            <ShoppingBag className="h-4 w-4" />
            {cartCount > 0 && (
              <span className="absolute -right-1 -top-1 flex h-4 min-w-[1rem] items-center justify-center rounded-full bg-[#ea580c] px-1 text-[10px] font-bold text-white tabular-nums">
                {cartCount}
              </span>
            )}
          </button>
        </div>
      </header>

      {/* Messages area */}
      <div className="flex-1 overflow-y-auto px-4 py-6">
        <div className="mx-auto max-w-3xl space-y-5">
          {messages.length === 0 ? (
            <motion.div
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              className="rounded-3xl border border-[#eadccb] bg-white p-6 sm:p-8 text-center shadow-sm space-y-5"
            >
              <div className="mx-auto flex h-14 w-14 items-center justify-center rounded-2xl bg-[#ea580c] text-white shadow-lg shadow-orange-500/20">
                <ChefHat className="h-7 w-7" />
              </div>
              <div className="space-y-1.5">
                <h3 className="text-xl font-extrabold tracking-tight text-[#1c1917]">
                  What are you craving today?
                </h3>
                <p className="mx-auto max-w-md text-xs leading-relaxed text-[#57534e]">
                  Ask Genie in plain language. Every search, cart edit, and order goes
                  through the remote MCP server with your dietary and budget guardrails
                  enforced automatically.
                </p>
              </div>

              <div className="flex flex-wrap justify-center gap-2">
                <button
                  type="button"
                  onClick={() => onSend(mealInfo.prompt)}
                  className="inline-flex items-center gap-1.5 rounded-full border border-orange-200 bg-[#ffedd5] px-3.5 py-2 text-xs font-bold text-[#9a3412] transition-all hover:bg-[#fed7aa] cursor-pointer"
                >
                  <Clock className="h-3 w-3 text-[#ea580c]" />
                  {mealInfo.label} picks right now
                </button>
                {GENERIC_STARTER_INTENTS.map((prompt) => (
                  <button
                    key={prompt}
                    type="button"
                    onClick={() => onSend(prompt)}
                    className="inline-flex items-center gap-1.5 rounded-full border border-[#eadccb] bg-[#fffaf5] px-3.5 py-2 text-xs font-semibold text-[#57534e] transition-all hover:border-[#ea580c] hover:bg-[#ffedd5] hover:text-[#9a3412] cursor-pointer"
                  >
                    <Sparkles className="h-3 w-3 text-[#ea580c]" />
                    {prompt}
                  </button>
                ))}
              </div>
            </motion.div>
          ) : (
            messages.map((msg) => {
              const isUser = msg.role === "user";
              return (
                <motion.div
                  key={msg.id}
                  initial={{ opacity: 0, y: 8 }}
                  animate={{ opacity: 1, y: 0 }}
                  className={`flex gap-3 ${isUser ? "justify-end" : "justify-start"}`}
                >
                  {!isUser && (
                    <div className="mt-1 flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-[#ea580c] text-white shadow-sm">
                      <ChefHat className="h-4 w-4" />
                    </div>
                  )}

                  <div
                    className={`min-w-0 ${
                      isUser
                        ? "max-w-[82%] rounded-2xl rounded-tr-sm bg-[#1c1917] px-4 py-2.5 text-sm text-[#fff7ed]"
                        : "flex-1 rounded-2xl rounded-tl-sm border border-[#eadccb] bg-white px-4 py-3 text-sm text-[#1c1917] shadow-xs"
                    }`}
                  >
                    {!isUser && msg.traces && msg.traces.length > 0 && (
                      <ToolTraceAccordion traces={msg.traces} />
                    )}

                    {msg.content ? (
                      <div className="space-y-1.5">
                        {isUser ? (
                          <p className="whitespace-pre-wrap leading-relaxed">{msg.content}</p>
                        ) : (
                          <MarkdownMessage content={msg.content} />
                        )}
                        {!isUser && !msg.streaming && voice.ttsSupported && (
                          <button
                            type="button"
                            onClick={() => {
                              if (voice.speakingMessageId === msg.id) {
                                voice.stopSpeaking();
                              } else {
                                voice.speak(msg.content, msg.id);
                              }
                            }}
                            aria-label={
                              voice.speakingMessageId === msg.id
                                ? "Stop speaking reply"
                                : "Read reply aloud"
                            }
                            className="inline-flex items-center gap-1 rounded-full border border-[#eadccb] bg-[#fffaf5] px-2 py-0.5 text-[10px] font-semibold text-[#78716c] hover:border-[#ea580c] hover:text-[#c2410c] cursor-pointer"
                          >
                            {voice.speakingMessageId === msg.id ? (
                              <>
                                <Square className="h-2.5 w-2.5 fill-current" />
                                Stop audio
                              </>
                            ) : (
                              <>
                                <Volume2 className="h-2.5 w-2.5" />
                                Listen
                              </>
                            )}
                          </button>
                        )}
                      </div>
                    ) : msg.streaming ? (
                      <div className="flex items-center gap-1.5 py-1 text-xs text-[#78716c]">
                        <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-[#ea580c]" />
                        <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-[#ea580c] [animation-delay:0.15s]" />
                        <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-[#ea580c] [animation-delay:0.3s]" />
                        <span className="ml-1">Thinking with Genie tools…</span>
                      </div>
                    ) : null}

                    {!isUser && msg.error && (
                      <div className="mt-3 flex items-start gap-2 rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-800">
                        <AlertCircle className="mt-0.5 h-4 w-4 shrink-0 text-rose-600" />
                        <span>
                          <strong className="font-mono">{msg.error.code}:</strong>{" "}
                          {msg.error.message}
                        </span>
                      </div>
                    )}

                    {!isUser &&
                      msg.confirmation?.confirmation_status === "awaiting_restaurant_switch" &&
                      !msg.streaming && (
                        <div
                          role="alert"
                          className="mt-3 flex flex-wrap items-center gap-2 rounded-2xl border border-amber-300 bg-amber-50 p-3"
                        >
                          <span className="w-full text-xs font-semibold text-amber-900">
                            Replace your existing cart with{" "}
                            {msg.confirmation.dish_name || "the new dish"}
                            {msg.confirmation.new_restaurant_name
                              ? ` from ${msg.confirmation.new_restaurant_name}`
                              : ""}
                            ?
                          </span>
                          <Button
                            size="sm"
                            variant="charcoal"
                            disabled={isStreaming}
                            onClick={() => onSend("Replace cart")}
                          >
                            Replace Cart
                          </Button>
                          <Button
                            size="sm"
                            variant="outline"
                            disabled={isStreaming}
                            onClick={() => onSend("Keep existing cart")}
                          >
                            Keep Existing Cart
                          </Button>
                        </div>
                      )}

                    {!isUser &&
                      (!msg.displayMode ||
                        msg.displayMode === "SEARCH" ||
                        msg.displayMode === "RECOMMENDATION" ||
                        msg.displayMode === "GUARDRAIL_VIOLATION") &&
                      ((msg.restaurants && msg.restaurants.length > 0) ||
                        (msg.dishes && msg.dishes.length > 0)) && (
                        <RestaurantDishCards
                          restaurants={msg.restaurants}
                          dishes={msg.dishes}
                          displayMode={msg.displayMode}
                          onAddDish={onAddDish}
                          onViewMenu={onViewMenu}
                        />
                      )}

                    {!isUser && msg.preview && (
                      <OrderPreviewCard
                        preview={msg.preview}
                        awaitingHighValueStep={
                          msg.confirmation?.confirmation_status ===
                          "awaiting_high_value_approval"
                        }
                        onConfirm={onConfirmOrder}
                        onCancel={onCancelConfirmation}
                      />
                    )}

                    {!isUser && msg.order && (
                      <div className="mt-3">
                        <OrderTrackingCard
                          token={token}
                          initialOrder={msg.order}
                          onOrderUpdated={(updated) => onOrderUpdated(msg.id, updated)}
                          liveManaged
                        />
                      </div>
                    )}
                  </div>

                  {isUser && (
                    <div className="mt-1 flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-[#fbf1e4] border border-[#eadccb] text-[#57534e]">
                      <User className="h-4 w-4" />
                    </div>
                  )}
                </motion.div>
              );
            })
          )}
          <div ref={bottomRef} />
        </div>
      </div>

      {/* Composer */}
      <div className="border-t border-[#eadccb] bg-white px-4 py-3">
        {voice.voiceError && (
          <div className="mx-auto mb-2 flex max-w-3xl items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50 px-3 py-1.5 text-[11px] text-amber-900">
            <span>{voice.voiceError}</span>
            <button
              type="button"
              onClick={voice.clearVoiceError}
              className="font-bold underline cursor-pointer"
            >
              Dismiss
            </button>
          </div>
        )}
        <form onSubmit={handleSubmit} className="mx-auto flex max-w-3xl items-center gap-2">
          <button
            type="button"
            onClick={() => {
              if (voice.isListening) {
                voice.stopListening();
              } else {
                voice.startListening();
              }
            }}
            disabled={isStreaming}
            aria-label={
              !voice.sttSupported
                ? "Voice input unavailable in this browser"
                : voice.isListening
                  ? "Stop voice input"
                  : "Start voice input"
            }
            aria-pressed={voice.isListening}
            title={
              !voice.sttSupported
                ? "Voice input unsupported here — click for details"
                : voice.isListening
                  ? "Listening (en-IN / Hinglish)… click to stop"
                  : "Speak your order (English / Hinglish)"
            }
            className={`flex h-11 w-11 shrink-0 items-center justify-center rounded-2xl border transition-all cursor-pointer disabled:opacity-50 ${
              voice.isListening
                ? "border-[#ea580c] bg-[#ea580c] text-white animate-pulse shadow-md shadow-orange-500/30"
                : !voice.sttSupported
                  ? "border-[#eadccb] bg-[#fbf1e4] text-[#a8a29e]"
                  : "border-[#eadccb] bg-[#fffaf5] text-[#57534e] hover:border-[#ea580c] hover:text-[#c2410c]"
            }`}
          >
            {voice.isListening ? (
              <MicOff className="h-4 w-4" />
            ) : (
              <Mic className="h-4 w-4" />
            )}
          </button>
          <input
            id="chat-composer-input"
            name="message"
            aria-label="Message Genie Assistant"
            value={draft}
            onChange={(e) => onDraftChange(e.target.value)}
            placeholder={
              voice.isListening
                ? "Listening… speak in English or Hinglish"
                : "Ask Genie (English or Hinglish)…"
            }
            disabled={isStreaming}
            className="flex-1 rounded-2xl border border-[#eadccb] bg-[#fffaf5] px-4 py-3 text-sm text-[#1c1917] placeholder:text-[#a8a29e] focus:border-[#ea580c] focus:bg-white focus:outline-none focus:ring-2 focus:ring-orange-500/20 disabled:opacity-60"
          />
          {isStreaming ? (
            <Button
              type="button"
              variant="destructive"
              size="lg"
              onClick={onStop}
              title="Stop streaming"
            >
              <Square className="h-4 w-4 fill-current" />
              Stop
            </Button>
          ) : (
            <Button type="submit" size="lg" disabled={!draft.trim()}>
              <Send className="h-4 w-4" />
              Send
            </Button>
          )}
        </form>
        <p className="mx-auto mt-1.5 max-w-3xl text-center text-[10px] text-[#a8a29e]">
          Orders always require explicit preview confirmation. Totals above ₹2,000 require a
          second high-value approval step.
        </p>
      </div>
    </main>
  );
}
