import { type ClassValue, clsx } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

export function formatINR(amount: number): string {
  return `₹${amount.toLocaleString("en-IN")}`;
}

export function formatRelativeTime(iso: string): string {
  const normalized =
    iso && !/[zZ]|[+-]\d{2}:\d{2}$/.test(iso) ? `${iso}Z` : iso;
  const date = new Date(normalized);
  if (Number.isNaN(date.getTime())) return "";
  const diffSec = Math.max(0, Math.round((Date.now() - date.getTime()) / 1000));
  if (diffSec < 60) return "Just now";
  const diffMin = Math.round(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHr = Math.round(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h ago`;
  return date.toLocaleDateString("en-IN", { day: "numeric", month: "short" });
}

export function formatCurrencyMentions(text: string): string {
  return text.replace(/₹(\d{4,})/g, (_, digits: string) =>
    formatINR(Number(digits))
  );
}

export const ALLERGENS_CATALOG = [
  "peanut",
  "tree_nut",
  "gluten",
  "dairy",
  "egg",
  "soy",
  "shellfish",
] as const;

export const SUPPORTED_CITIES = [
  "Bengaluru",
  "Mumbai",
  "Delhi",
  "Hyderabad",
  "Chennai",
  "Pune",
] as const;

export const DIET_OPTIONS = [
  { value: "veg", label: "Vegetarian", desc: "Plant-based & dairy" },
  { value: "jain", label: "Jain", desc: "Strict Jain-friendly veg" },
  { value: "eggetarian", label: "Eggetarian", desc: "Veg + egg dishes" },
  { value: "nonveg", label: "Non-Veg", desc: "All cuisines & proteins" },
] as const;
