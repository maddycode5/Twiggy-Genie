import { motion } from "framer-motion";
import { ChefHat, ShieldCheck, Sparkles, Zap } from "lucide-react";
import { type FormEvent, useState } from "react";
import { api } from "../lib/api";
import { ALLERGENS_CATALOG, DIET_OPTIONS, SUPPORTED_CITIES } from "../lib/utils";
import type { DietType, UserInfo, UserProfile } from "../types/api";
import { Button } from "./ui/button";
import { Card } from "./ui/card";
import { Input } from "./ui/input";

type AuthMode = "eval" | "login" | "signup";

export function AuthScreen({
  onAuthenticated,
}: {
  onAuthenticated: (payload: {
    token: string;
    user: UserInfo;
    profile: UserProfile | null;
    needsOnboarding: boolean;
  }) => void;
}) {
  const [mode, setMode] = useState<AuthMode>("eval");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [diet, setDiet] = useState<DietType>("veg");
  const [city, setCity] = useState<string>("Bengaluru");
  const [allergens, setAllergens] = useState<string[]>([]);
  const [budget, setBudget] = useState<string>("500");
  const [address, setAddress] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [info, setInfo] = useState<string | null>(null);

  const toggleAllergen = (a: string) => {
    setAllergens((prev) => (prev.includes(a) ? prev.filter((x) => x !== a) : [...prev, a]));
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setLoading(true);
    setError(null);
    setInfo(null);
    try {
      const parsedBudget = budget.trim() ? Number(budget) : null;
      if (mode === "eval") {
        const { token } = await api.createEvalToken({
          diet,
          allergens,
          city,
          budget: parsedBudget && parsedBudget > 0 ? parsedBudget : null,
          address_line: address.trim() || undefined,
        });
        const me = await api.me(token);
        onAuthenticated({
          token,
          user: me.user,
          profile: me.profile,
          needsOnboarding: false,
        });
        return;
      }

      if (mode === "login") {
        const res = await api.login(email.trim(), password);
        if (!res.access_token || !res.user) {
          throw new Error("Login did not return an authenticated session.");
        }
        onAuthenticated({
          token: res.access_token,
          user: res.user,
          profile: res.profile,
          needsOnboarding: !res.profile,
        });
        return;
      }

      const res = await api.signup({
        email: email.trim(),
        password,
        display_name: displayName.trim() || undefined,
        diet,
        allergens,
        city,
        address_line: address.trim() || undefined,
        default_budget: parsedBudget && parsedBudget > 0 ? parsedBudget : null,
      });
      if (res.requires_email_confirmation || !res.access_token || !res.user) {
        setInfo(
          res.message ||
            "If this email is available, please check your inbox to confirm your account before signing in."
        );
        setMode("login");
        return;
      }
      onAuthenticated({
        token: res.access_token,
        user: res.user,
        profile: res.profile,
        needsOnboarding: false,
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Authentication failed.");
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="min-h-screen bg-[#fff7ed] flex items-center justify-center p-4 sm:p-8">
      <div className="grid w-full max-w-5xl grid-cols-1 gap-8 lg:grid-cols-12 items-center">
        {/* Brand showcase */}
        <motion.div
          initial={{ opacity: 0, x: -16 }}
          animate={{ opacity: 1, x: 0 }}
          className="lg:col-span-5 space-y-6"
        >
          <div className="inline-flex items-center gap-3">
            <div className="flex h-12 w-12 items-center justify-center rounded-2xl bg-[#ea580c] text-white shadow-lg shadow-orange-500/25">
              <ChefHat className="h-7 w-7" />
            </div>
            <div>
              <h1 className="text-3xl font-extrabold tracking-tight text-[#1c1917]">
                Twiggy Genie
              </h1>
              <p className="text-xs font-semibold tracking-wider uppercase text-[#c2410c]">
                AI-Powered Food Ordering
              </p>
            </div>
          </div>

          <p className="text-base leading-relaxed text-[#57534e]">
            Order naturally with a safety-first AI agent powered by{" "}
            <strong className="text-[#1c1917]">LangGraph</strong> and a remote{" "}
            <strong className="text-[#1c1917]">MCP server</strong>. Every dish is checked
            against your diet, allergies, budget, restaurant hours, and live ETA before
            confirmation.
          </p>

          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-1 gap-3">
            {[
              {
                icon: ShieldCheck,
                title: "Code-enforced guardrails",
                desc: "Strict Veg, Jain, Eggetarian & allergen exclusions enforced server-side.",
              },
              {
                icon: Sparkles,
                title: "Visible tool traces & 2-step approval",
                desc: "Inspect every MCP tool call and approve orders (plus extra confirmation above ₹2,000).",
              },
              {
                icon: Zap,
                title: "Live SSE tracking",
                desc: "Real-time simulated status updates from PLACED to DELIVERED.",
              },
            ].map((item) => {
              const Icon = item.icon;
              return (
                <div
                  key={item.title}
                  className="flex items-start gap-3 rounded-2xl border border-[#eadccb] bg-white/80 p-3.5"
                >
                  <div className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-[#ffedd5] text-[#c2410c]">
                    <Icon className="h-4 w-4" />
                  </div>
                  <div>
                    <p className="text-sm font-bold text-[#1c1917]">{item.title}</p>
                    <p className="text-xs text-[#57534e]">{item.desc}</p>
                  </div>
                </div>
              );
            })}
          </div>
        </motion.div>

        {/* Auth form card */}
        <motion.div
          initial={{ opacity: 0, y: 12 }}
          animate={{ opacity: 1, y: 0 }}
          className="lg:col-span-7"
        >
          <Card className="p-6 sm:p-8 shadow-xl shadow-stone-900/5">
            <div className="mb-6 grid grid-cols-3 gap-1 rounded-xl bg-[#fbf1e4] p-1">
              {(
                [
                  { id: "eval", label: "Quick Start" },
                  { id: "login", label: "Sign In" },
                  { id: "signup", label: "Sign Up" },
                ] as const
              ).map((tab) => (
                <button
                  key={tab.id}
                  type="button"
                  onClick={() => {
                    setMode(tab.id);
                    setError(null);
                    setInfo(null);
                  }}
                  className={`rounded-lg px-3 py-2 text-xs font-bold transition-all cursor-pointer ${
                    mode === tab.id
                      ? "bg-[#1c1917] text-[#fff7ed] shadow-sm"
                      : "text-[#57534e] hover:text-[#1c1917]"
                  }`}
                >
                  {tab.label}
                </button>
              ))}
            </div>

            {info && (
              <div className="mb-4 rounded-xl border border-emerald-200 bg-emerald-50 px-3.5 py-2.5 text-xs font-medium text-emerald-800">
                {info}
              </div>
            )}
            {error && (
              <div className="mb-4 rounded-xl border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-xs font-medium text-rose-800">
                {error}
              </div>
            )}

            <form onSubmit={handleSubmit} className="space-y-4">
              {mode === "eval" && (
                <p className="text-xs text-[#57534e]">
                  Creates a fresh isolated user session via{" "}
                  <code className="rounded bg-[#fbf1e4] px-1 py-0.5 font-mono text-[11px] text-[#c2410c]">
                    POST /api/eval/token
                  </code>{" "}
                  so you can test Twiggy Genie immediately without configuring Supabase Auth.
                </p>
              )}

              {(mode === "login" || mode === "signup") && (
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div className={mode === "login" ? "sm:col-span-2" : ""}>
                    <label htmlFor="auth-email" className="mb-1 block text-xs font-semibold text-[#57534e]">
                      Email
                    </label>
                    <Input
                      id="auth-email"
                      name="email"
                      required
                      type="email"
                      autoComplete="email"
                      value={email}
                      onChange={(e) => setEmail(e.target.value)}
                      placeholder="you@example.com"
                    />
                  </div>
                  {mode === "signup" && (
                    <div>
                      <label htmlFor="auth-name" className="mb-1 block text-xs font-semibold text-[#57534e]">
                        Name
                      </label>
                      <Input
                        id="auth-name"
                        name="display_name"
                        autoComplete="name"
                        value={displayName}
                        onChange={(e) => setDisplayName(e.target.value)}
                        placeholder="Madhav"
                      />
                    </div>
                  )}
                  <div className="sm:col-span-2">
                    <label htmlFor="auth-password" className="mb-1 block text-xs font-semibold text-[#57534e]">
                      Password
                    </label>
                    <Input
                      id="auth-password"
                      name="password"
                      required
                      minLength={mode === "signup" ? 8 : 1}
                      type="password"
                      autoComplete={mode === "signup" ? "new-password" : "current-password"}
                      value={password}
                      onChange={(e) => setPassword(e.target.value)}
                      placeholder={mode === "signup" ? "At least 8 characters" : "••••••••"}
                    />
                  </div>
                </div>
              )}

              {(mode === "eval" || mode === "signup") && (
                <>
                  <fieldset>
                    <legend className="mb-1.5 block text-xs font-semibold text-[#57534e]">
                      Dietary preference
                    </legend>
                    <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
                      {DIET_OPTIONS.map((opt) => (
                        <button
                          key={opt.value}
                          type="button"
                          aria-pressed={diet === opt.value}
                          onClick={() => setDiet(opt.value)}
                          className={`rounded-xl border px-3 py-2 text-left transition-all cursor-pointer ${
                            diet === opt.value
                              ? "border-[#ea580c] bg-[#ffedd5] text-[#9a3412]"
                              : "border-[#eadccb] bg-white text-[#57534e] hover:bg-[#fffaf5]"
                          }`}
                        >
                          <p className="text-xs font-bold">{opt.label}</p>
                        </button>
                      ))}
                    </div>
                  </fieldset>

                  <fieldset>
                    <legend className="mb-1.5 block text-xs font-semibold text-[#57534e]">
                      Allergens to exclude
                    </legend>
                    <div className="flex flex-wrap gap-1.5">
                      {ALLERGENS_CATALOG.map((item) => {
                        const active = allergens.includes(item);
                        return (
                          <button
                            key={item}
                            type="button"
                            aria-pressed={active}
                            onClick={() => toggleAllergen(item)}
                            className={`rounded-full border px-3 py-1 text-xs font-semibold transition-all cursor-pointer ${
                              active
                                ? "border-rose-300 bg-rose-100 text-rose-800"
                                : "border-[#eadccb] bg-white text-[#57534e] hover:bg-[#fbf1e4]"
                            }`}
                          >
                            {item.replace("_", " ")}
                          </button>
                        );
                      })}
                    </div>
                  </fieldset>

                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <div>
                      <label htmlFor="auth-city" className="mb-1 block text-xs font-semibold text-[#57534e]">
                        City
                      </label>
                      <select
                        id="auth-city"
                        name="city"
                        value={city}
                        onChange={(e) => setCity(e.target.value)}
                        className="select-chevron h-10 w-full rounded-xl border border-[#eadccb] bg-white pl-3 text-sm text-[#1c1917] focus:border-[#ea580c] focus:outline-none focus:ring-2 focus:ring-orange-500/20"
                      >
                        {SUPPORTED_CITIES.map((c) => (
                          <option key={c} value={c}>
                            {c}
                          </option>
                        ))}
                      </select>
                    </div>
                    <div>
                      <label htmlFor="auth-budget" className="mb-1 block text-xs font-semibold text-[#57534e]">
                        Default budget (₹)
                      </label>
                      <Input
                        id="auth-budget"
                        name="budget"
                        type="number"
                        min={1}
                        value={budget}
                        onChange={(e) => setBudget(e.target.value)}
                        placeholder="500"
                      />
                    </div>
                  </div>

                  <div>
                    <label htmlFor="auth-address" className="mb-1 block text-xs font-semibold text-[#57534e]">
                      Delivery address (optional)
                    </label>
                    <Input
                      id="auth-address"
                      name="address"
                      autoComplete="street-address"
                      value={address}
                      onChange={(e) => setAddress(e.target.value)}
                      placeholder="Indiranagar, 100 Feet Road"
                    />
                  </div>
                </>
              )}

              <Button type="submit" size="lg" className="w-full" disabled={loading}>
                {loading
                  ? "Connecting…"
                  : mode === "eval"
                    ? "Start Ordering with Genie"
                    : mode === "login"
                      ? "Sign In"
                      : "Create Account"}
              </Button>
            </form>
          </Card>
        </motion.div>
      </div>
    </div>
  );
}
