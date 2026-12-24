import { AnimatePresence, motion } from "framer-motion";
import { RotateCcw, Sparkles, X } from "lucide-react";
import { type FormEvent, useEffect, useState } from "react";
import { api } from "../lib/api";
import { ALLERGENS_CATALOG, DIET_OPTIONS, formatINR, SUPPORTED_CITIES } from "../lib/utils";
import type { DietType, UserPreferencesSummary, UserProfile } from "../types/api";
import { Button } from "./ui/button";
import { Input } from "./ui/input";

export function ProfileOnboardingModal({
  open,
  token,
  profile,
  preferences,
  onResetPreferences,
  onClose,
  onSaved,
}: {
  open: boolean;
  token: string;
  profile: UserProfile | null;
  preferences?: UserPreferencesSummary | null;
  onResetPreferences?: () => Promise<void>;
  onClose: () => void;
  onSaved: (profile: UserProfile) => void;
}) {
  const [diet, setDiet] = useState<DietType>(profile?.diet ?? "veg");
  const [city, setCity] = useState<string>(profile?.city ?? "Bengaluru");
  const [allergens, setAllergens] = useState<string[]>(profile?.allergens ?? []);
  const [address, setAddress] = useState(profile?.address_line ?? "");
  const [budget, setBudget] = useState(profile?.default_budget ? String(profile.default_budget) : "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (open) {
      setDiet(profile?.diet ?? "veg");
      setCity(profile?.city ?? "Bengaluru");
      setAllergens(profile?.allergens ?? []);
      setAddress(profile?.address_line ?? "");
      setBudget(profile?.default_budget ? String(profile.default_budget) : "");
      setError(null);
    }
  }, [open, profile]);

  const toggleAllergen = (a: string) => {
    setAllergens((prev) => (prev.includes(a) ? prev.filter((x) => x !== a) : [...prev, a]));
  };

  const handleSave = async (e: FormEvent) => {
    e.preventDefault();
    setSaving(true);
    setError(null);
    try {
      const saved = await api.updateProfile(token, {
        diet,
        allergens,
        city,
        address_line: address.trim() || null,
        default_budget: budget.trim() ? Number(budget) : null,
      });
      onSaved(saved);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save profile.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <AnimatePresence>
      {open && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            className="absolute inset-0 bg-[#1c1917]/50 backdrop-blur-xs"
            onClick={profile ? onClose : undefined}
          />
          <motion.div
            initial={{ opacity: 0, scale: 0.96, y: 8 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.96, y: 8 }}
            role="dialog"
            aria-modal="true"
            aria-label={profile ? "Dietary Profile & Address" : "Complete Your Profile"}
            className="relative z-10 w-full max-w-lg rounded-3xl border border-[#eadccb] bg-white p-6 shadow-2xl"
          >
            <div className="mb-5 flex items-center justify-between">
              <div>
                <h2 className="text-lg font-extrabold text-[#1c1917]">
                  {profile ? "Dietary Profile & Address" : "Complete Your Profile"}
                </h2>
                <p className="text-xs text-[#57534e]">
                  Enforced server-side on every recommendation, cart edit, and order.
                </p>
              </div>
              {profile && (
                <Button
                  variant="ghost"
                  size="icon"
                  onClick={onClose}
                  aria-label="Close profile settings"
                >
                  <X className="h-4 w-4" />
                </Button>
              )}
            </div>

            {error && (
              <div className="mb-4 rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
                {error}
              </div>
            )}

            <form onSubmit={handleSave} className="space-y-4">
              <fieldset>
                <legend className="mb-1.5 block text-xs font-semibold text-[#57534e]">
                  Diet
                </legend>
                <div className="grid grid-cols-2 gap-2">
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
                      <p className="text-[11px] opacity-80">{opt.desc}</p>
                    </button>
                  ))}
                </div>
              </fieldset>

              <fieldset>
                <legend className="mb-1.5 block text-xs font-semibold text-[#57534e]">
                  Allergens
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

              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label htmlFor="profile-city" className="mb-1 block text-xs font-semibold text-[#57534e]">
                    City
                  </label>
                  <select
                    id="profile-city"
                    name="city"
                    value={city}
                    onChange={(e) => setCity(e.target.value)}
                    className="select-chevron h-10 w-full rounded-xl border border-[#eadccb] bg-white pl-3 text-sm text-[#1c1917] focus:border-[#ea580c] focus:outline-none"
                  >
                    {SUPPORTED_CITIES.map((c) => (
                      <option key={c} value={c}>
                        {c}
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label htmlFor="profile-budget" className="mb-1 block text-xs font-semibold text-[#57534e]">
                    Default budget (₹)
                  </label>
                  <Input
                    id="profile-budget"
                    name="default_budget"
                    type="number"
                    min={1}
                    value={budget}
                    onChange={(e) => setBudget(e.target.value)}
                    placeholder="500"
                  />
                </div>
              </div>

              <div>
                <label htmlFor="profile-address" className="mb-1 block text-xs font-semibold text-[#57534e]">
                  Delivery address
                </label>
                <Input
                  id="profile-address"
                  name="address_line"
                  autoComplete="street-address"
                  value={address}
                  onChange={(e) => setAddress(e.target.value)}
                  placeholder="Apartment, street, landmark"
                />
              </div>

              {preferences && preferences.total_orders > 0 && (
                <div className="rounded-2xl border border-orange-200 bg-[#fffaf5] p-3 space-y-1.5">
                  <div className="flex items-center justify-between gap-2">
                    <span className="inline-flex items-center gap-1.5 text-[11px] font-bold text-[#9a3412]">
                      <Sparkles className="h-3.5 w-3.5 text-[#ea580c]" />
                      Learned from {preferences.total_orders} past order
                      {preferences.total_orders === 1 ? "" : "s"}
                    </span>
                    {onResetPreferences && (
                      <button
                        type="button"
                        onClick={() => void onResetPreferences()}
                        className="inline-flex items-center gap-1 text-[10px] font-semibold text-[#78716c] hover:text-rose-700 cursor-pointer"
                      >
                        <RotateCcw className="h-3 w-3" />
                        Reset memory
                      </button>
                    )}
                  </div>
                  <p className="text-[11px] text-[#57534e]">
                    {preferences.favorite_cuisines.length > 0
                      ? `Cuisines: ${preferences.favorite_cuisines.join(", ")}`
                      : "Cuisines learning…"}
                    {typeof preferences.avg_spice === "number"
                      ? ` · Avg spice ${preferences.avg_spice.toFixed(1)}/5`
                      : ""}
                    {typeof preferences.avg_order_total === "number"
                      ? ` · Avg order ${formatINR(Math.round(preferences.avg_order_total))}`
                      : ""}
                  </p>
                  {preferences.favorite_dishes.length > 0 && (
                    <p className="text-[10px] text-[#78716c]">
                      Top dish: {preferences.favorite_dishes[0].name} (
                      {preferences.favorite_dishes[0].count}×)
                    </p>
                  )}
                </div>
              )}

              <div className="flex justify-end gap-2 pt-2">
                {profile && (
                  <Button type="button" variant="outline" onClick={onClose}>
                    Cancel
                  </Button>
                )}
                <Button type="submit" disabled={saving}>
                  {saving ? "Saving…" : "Save Profile"}
                </Button>
              </div>
            </form>
          </motion.div>
        </div>
      )}
    </AnimatePresence>
  );
}
