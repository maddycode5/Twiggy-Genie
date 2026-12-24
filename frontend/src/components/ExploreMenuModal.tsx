import { AnimatePresence, motion } from "framer-motion";
import { AlertTriangle, ArrowLeft, Filter, Search, Store, X } from "lucide-react";
import { type FormEvent, useCallback, useEffect, useState } from "react";
import { api } from "../lib/api";
import { SUPPORTED_CITIES } from "../lib/utils";
import type {
  DietType,
  RestaurantMenuResponse,
  RestaurantSearchResponse,
  UserProfile,
} from "../types/api";
import { RestaurantDishCards } from "./RestaurantDishCards";
import { Badge } from "./ui/badge";
import { Button } from "./ui/button";
import { Input } from "./ui/input";

export function ExploreMenuModal({
  open,
  token,
  profile,
  initialRestaurantId,
  pendingSwitch,
  onConfirmSwitchRestaurant,
  onDismissSwitch,
  onClose,
  onAddDish,
}: {
  open: boolean;
  token: string;
  profile: UserProfile | null;
  initialRestaurantId: string | null;
  pendingSwitch?: { dishId: string; quantity: number; message: string } | null;
  onConfirmSwitchRestaurant?: () => Promise<void>;
  onDismissSwitch?: () => void;
  onClose: () => void;
  onAddDish: (dishId: string) => Promise<void>;
}) {
  const [city, setCity] = useState(profile?.city || "Bengaluru");
  const [dishName, setDishName] = useState("");
  const [cuisine, setCuisine] = useState("");
  const [maxPrice, setMaxPrice] = useState("");
  const [maxEta, setMaxEta] = useState("");
  const [diet, setDiet] = useState<DietType | "">(profile?.diet || "");
  const [openOnly, setOpenOnly] = useState(true);

  const [results, setResults] = useState<RestaurantSearchResponse | null>(null);
  const [selectedMenu, setSelectedMenu] = useState<RestaurantMenuResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const runSearch = useCallback(async () => {
    setLoading(true);
    setError(null);
    setSelectedMenu(null);
    try {
      const data = await api.searchRestaurants(token, {
        city: city || undefined,
        dish_name: dishName.trim() || undefined,
        cuisine: cuisine.trim() || undefined,
        diet: diet || undefined,
        jain_only: diet === "jain" ? true : undefined,
        exclude_allergens: profile?.allergens?.length
          ? profile.allergens.join(",")
          : undefined,
        max_price: maxPrice.trim() ? Number(maxPrice) : undefined,
        max_eta_minutes: maxEta.trim() ? Number(maxEta) : undefined,
        open_only: openOnly,
        available_only: true,
        limit: 40,
      });
      setResults(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load restaurants.");
    } finally {
      setLoading(false);
    }
  }, [token, city, dishName, cuisine, diet, profile?.allergens, maxPrice, maxEta, openOnly]);

  const loadMenu = useCallback(
    async (restaurantId: string) => {
      setLoading(true);
      setError(null);
      try {
        const menu = await api.getMenu(token, restaurantId);
        setSelectedMenu(menu);
      } catch (err) {
        setError(err instanceof Error ? err.message : "Failed to load menu.");
      } finally {
        setLoading(false);
      }
    },
    [token]
  );

  useEffect(() => {
    if (!open) return;
    const nextCity = profile?.city || "Bengaluru";
    const nextDiet = profile?.diet || "";
    setCity(nextCity);
    setDiet(nextDiet);
    setDishName("");
    setCuisine("");
    setMaxPrice("");
    setMaxEta("");
    setOpenOnly(true);
    setError(null);
    setSelectedMenu(null);
    if (initialRestaurantId) {
      void loadMenu(initialRestaurantId);
    } else {
      setLoading(true);
      api
        .searchRestaurants(token, {
          city: nextCity || undefined,
          diet: nextDiet || undefined,
          jain_only: nextDiet === "jain" ? true : undefined,
          exclude_allergens: profile?.allergens?.length
            ? profile.allergens.join(",")
            : undefined,
          open_only: true,
          available_only: true,
          limit: 40,
        })
        .then((data) => setResults(data))
        .catch((err) =>
          setError(err instanceof Error ? err.message : "Failed to load restaurants.")
        )
        .finally(() => setLoading(false));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, initialRestaurantId]);

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    void runSearch();
  };

  return (
    <AnimatePresence>
      {open && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-3 sm:p-6">
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            className="absolute inset-0 bg-[#1c1917]/55 backdrop-blur-xs"
            onClick={onClose}
          />
          <motion.div
            initial={{ opacity: 0, scale: 0.97, y: 10 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.97, y: 10 }}
            role="dialog"
            aria-modal="true"
            aria-label={selectedMenu ? selectedMenu.restaurant.name : "Browse Live Catalog"}
            className="relative z-10 flex max-h-[88vh] w-full max-w-4xl flex-col overflow-hidden rounded-3xl border border-[#eadccb] bg-[#fffaf5] shadow-2xl"
          >
            {/* Header */}
            <div className="flex items-center justify-between border-b border-[#eadccb] bg-white px-5 py-4">
              <div className="flex items-center gap-3">
                {selectedMenu && (
                  <Button
                    variant="ghost"
                    size="icon"
                    onClick={() => {
                      setSelectedMenu(null);
                      if (!results) void runSearch();
                    }}
                    title="Back to results"
                    aria-label="Back to search results"
                  >
                    <ArrowLeft className="h-4 w-4" />
                  </Button>
                )}
                <div>
                  <h2 className="text-base font-extrabold text-[#1c1917]">
                    {selectedMenu ? selectedMenu.restaurant.name : "Browse Live Catalog"}
                  </h2>
                  <p className="text-xs text-[#78716c]">
                    {selectedMenu
                      ? `${selectedMenu.restaurant.cuisine} · ${selectedMenu.restaurant.city} · ${selectedMenu.total_dishes} dishes`
                      : "Powered directly by PostgreSQL/REST catalog with live ETA and dietary filtering."}
                  </p>
                </div>
              </div>
              <Button variant="ghost" size="icon" onClick={onClose} aria-label="Close menu browser">
                <X className="h-4 w-4" />
              </Button>
            </div>

            {/* Filter bar */}
            {!selectedMenu && (
              <form
                onSubmit={handleSubmit}
                className="grid grid-cols-2 gap-2 border-b border-[#eadccb] bg-[#fbf1e4]/70 px-5 py-3 sm:grid-cols-6"
              >
                <select
                  id="explore-city"
                  name="city"
                  aria-label="Filter by city"
                  value={city}
                  onChange={(e) => setCity(e.target.value)}
                  className="select-chevron h-9 rounded-xl border border-[#eadccb] bg-white pl-2.5 text-xs font-medium text-[#1c1917] focus:border-[#ea580c] focus:outline-none"
                >
                  <option value="">All cities</option>
                  {SUPPORTED_CITIES.map((c) => (
                    <option key={c} value={c}>
                      {c}
                    </option>
                  ))}
                </select>
                <Input
                  id="explore-dish"
                  name="dish_name"
                  aria-label="Filter by dish name"
                  value={dishName}
                  onChange={(e) => setDishName(e.target.value)}
                  placeholder="Dish name…"
                  className="h-9 text-xs"
                />
                <Input
                  id="explore-cuisine"
                  name="cuisine"
                  aria-label="Filter by cuisine"
                  value={cuisine}
                  onChange={(e) => setCuisine(e.target.value)}
                  placeholder="Cuisine…"
                  className="h-9 text-xs"
                />
                <Input
                  id="explore-max-price"
                  name="max_price"
                  aria-label="Maximum price in rupees"
                  type="number"
                  min={1}
                  value={maxPrice}
                  onChange={(e) => setMaxPrice(e.target.value)}
                  placeholder="Max ₹"
                  className="h-9 text-xs"
                />
                <Input
                  id="explore-max-eta"
                  name="max_eta_minutes"
                  aria-label="Maximum delivery ETA in minutes"
                  type="number"
                  min={5}
                  value={maxEta}
                  onChange={(e) => setMaxEta(e.target.value)}
                  placeholder="Max ETA (m)"
                  className="h-9 text-xs"
                />
                <Button type="submit" size="sm" className="h-9">
                  <Search className="h-3.5 w-3.5" />
                  Search
                </Button>

                <div className="col-span-2 flex flex-wrap items-center gap-2 sm:col-span-6">
                  <Filter className="h-3.5 w-3.5 text-[#78716c]" />
                  <select
                    id="explore-diet"
                    name="diet"
                    aria-label="Filter by dietary preference"
                    value={diet}
                    onChange={(e) => setDiet(e.target.value as DietType | "")}
                    className="select-chevron h-7 rounded-lg border border-[#eadccb] bg-white pl-2 text-[11px] font-semibold text-[#1c1917]"
                  >
                    <option value="">Any diet</option>
                    <option value="veg">Vegetarian</option>
                    <option value="jain">Jain</option>
                    <option value="eggetarian">Eggetarian</option>
                    <option value="nonveg">Non-Veg</option>
                  </select>
                  <label
                    htmlFor="explore-open-only"
                    className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-[#57534e] cursor-pointer"
                  >
                    <input
                      id="explore-open-only"
                      name="open_only"
                      type="checkbox"
                      checked={openOnly}
                      onChange={(e) => setOpenOnly(e.target.checked)}
                      className="rounded border-[#eadccb] accent-[#ea580c]"
                    />
                    Open restaurants only
                  </label>
                  {profile && profile.allergens.length > 0 && (
                    <Badge variant="allergen" className="py-0 text-[10px]">
                      Excluding: {profile.allergens.join(", ")}
                    </Badge>
                  )}
                </div>
              </form>
            )}

            {/* Pinned switch-restaurant approval banner (always visible regardless of scroll) */}
            {pendingSwitch && onConfirmSwitchRestaurant && onDismissSwitch && (
              <div
                role="alert"
                className="flex flex-wrap items-center justify-between gap-3 border-b border-amber-300 bg-amber-50 px-5 py-3"
              >
                <div className="flex items-start gap-2 text-xs text-amber-900 min-w-0 flex-1">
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
              </div>
            )}

            {/* Content */}
            <div className="flex-1 overflow-y-auto px-5 py-4">
              {error && (
                <div className="mb-3 rounded-xl border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-xs text-rose-700">
                  {error}
                </div>
              )}

              {loading ? (
                <div className="space-y-3 py-4">
                  {[1, 2, 3].map((i) => (
                    <div key={i} className="h-24 animate-pulse rounded-2xl bg-[#fbf1e4]" />
                  ))}
                </div>
              ) : selectedMenu ? (
                <div>
                  <div className="mb-3 flex flex-wrap items-center gap-2 text-xs text-[#57534e]">
                    <Store className="h-4 w-4 text-[#ea580c]" />
                    <Badge variant={selectedMenu.restaurant.is_open ? "veg" : "nonveg"}>
                      {selectedMenu.restaurant.is_open ? "Open" : "Closed"}
                    </Badge>
                    <span>Hours: {selectedMenu.restaurant.open_hours}</span>
                    <span>·</span>
                    <span>Rating {selectedMenu.restaurant.rating.toFixed(1)}</span>
                  </div>
                  <RestaurantDishCards
                    dishes={selectedMenu.dishes.map((d) => ({
                      ...d,
                      restaurant: selectedMenu.restaurant,
                    }))}
                    onAddDish={onAddDish}
                  />
                </div>
              ) : results && results.restaurants.length > 0 ? (
                <div className="space-y-2">
                  <p className="text-xs font-medium text-[#78716c]">
                    Showing {results.total_dishes} matching dish
                    {results.total_dishes === 1 ? "" : "es"} across {results.total_restaurants}{" "}
                    restaurant{results.total_restaurants === 1 ? "" : "s"} (delivery speed{" "}
                    {results.delivery_speed_kmh} km/h).
                  </p>
                  <RestaurantDishCards
                    restaurants={results.restaurants}
                    onAddDish={onAddDish}
                    onViewMenu={(restId) => void loadMenu(restId)}
                  />
                </div>
              ) : (
                <div className="rounded-2xl border border-dashed border-[#eadccb] bg-white p-10 text-center text-sm text-[#78716c]">
                  No restaurants or dishes matched your current filters. Try widening price,
                  ETA, or city.
                </div>
              )}
            </div>
          </motion.div>
        </div>
      )}
    </AnimatePresence>
  );
}
