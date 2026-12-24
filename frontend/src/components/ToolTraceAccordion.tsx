import { AnimatePresence, motion } from "framer-motion";
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  Loader2,
  Wrench,
  XCircle,
} from "lucide-react";
import { useState } from "react";
import type { ToolTraceItem } from "../types/api";

export function ToolTraceAccordion({ traces }: { traces: ToolTraceItem[] }) {
  const [open, setOpen] = useState(false);
  if (!traces || traces.length === 0) return null;

  const hasError = traces.some(
    (t) => t.status === "rejected" || t.status === "blocked" || t.status === "error"
  );
  const running = traces.some((t) => t.status === "running");

  return (
    <div className="mb-3 overflow-hidden rounded-xl border border-[#eadccb] bg-[#fbf1e4]/70">
      <button
        type="button"
        onClick={() => setOpen((prev) => !prev)}
        className="flex w-full items-center justify-between gap-2 px-3 py-2 text-left text-xs font-semibold text-[#57534e] transition-colors hover:bg-[#fbf1e4] cursor-pointer"
      >
        <span className="flex items-center gap-2">
          {running ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin text-[#ea580c]" />
          ) : hasError ? (
            <AlertTriangle className="h-3.5 w-3.5 text-amber-600" />
          ) : (
            <Wrench className="h-3.5 w-3.5 text-[#ea580c]" />
          )}
          <span>
            {running
              ? "Running Genie tools…"
              : `${traces.length} tool call${traces.length > 1 ? "s" : ""}`}
          </span>
        </span>
        <ChevronDown
          className={`h-3.5 w-3.5 transition-transform duration-200 ${open ? "rotate-180" : ""}`}
        />
      </button>

      <AnimatePresence initial={false}>
        {open && (
          <motion.div
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: "auto", opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={{ duration: 0.18 }}
            className="border-t border-[#eadccb] bg-white/80"
          >
            <ul className="divide-y divide-[#f3e4d0]">
              {traces.map((trace, idx) => (
                <li
                  key={`${trace.tool_name}-${idx}`}
                  className="flex items-start justify-between gap-3 px-3 py-2 text-xs"
                >
                  <div className="flex items-start gap-2 min-w-0">
                    {trace.status === "running" ? (
                      <Loader2 className="mt-0.5 h-3.5 w-3.5 shrink-0 animate-spin text-[#ea580c]" />
                    ) : trace.status === "ok" ? (
                      <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-600" />
                    ) : (
                      <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-rose-600" />
                    )}
                    <div className="min-w-0">
                      <p className="font-mono text-[11px] font-semibold text-[#1c1917]">
                        {trace.tool_name}
                        {trace.error_code ? (
                          <span className="ml-1.5 rounded bg-rose-50 px-1 py-0.5 text-[10px] text-rose-700">
                            {trace.error_code}
                          </span>
                        ) : null}
                      </p>
                      <p className="text-[11px] text-[#57534e]">{trace.summary}</p>
                    </div>
                  </div>
                  {typeof trace.latency_ms === "number" && (
                    <span className="shrink-0 font-mono text-[10px] text-[#a8a29e] tabular-nums">
                      {trace.latency_ms}ms
                    </span>
                  )}
                </li>
              ))}
            </ul>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}
