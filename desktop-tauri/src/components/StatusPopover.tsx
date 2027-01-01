import { useEffect, useRef, useState } from "react";
import { Activity } from "lucide-react";
import { api } from "../lib/api";
import type { HealthResponse } from "../types";

interface StatusPopoverProps {
  health: HealthResponse;
  activeModel: string;
  contextSize: string;
  thinkingOn: boolean;
  sessionsCount: number;
  modelsCount: number;
}

/** Discreet runtime/status popover; keeps debug info out of the main top bar. */
export function StatusPopover({
  health,
  activeModel,
  contextSize,
  thinkingOn,
  sessionsCount,
  modelsCount,
}: StatusPopoverProps) {
  const [open, setOpen] = useState(false);
  const [gatewayStatus, setGatewayStatus] = useState<Record<string, unknown> | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) setOpen(false);
    };
    window.addEventListener("mousedown", onDown);
    return () => window.removeEventListener("mousedown", onDown);
  }, [open]);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setStatusError(null);
    api
      .status()
      .then((res) => {
        if (cancelled) return;
        setGatewayStatus(res.ok && res.data && typeof res.data === "object" ? res.data : {});
      })
      .catch((err) => {
        if (cancelled) return;
        setGatewayStatus(null);
        setStatusError(err instanceof Error ? err.message : String(err));
      });
    return () => {
      cancelled = true;
    };
  }, [open]);

  const primitiveEntries = gatewayStatus
    ? Object.entries(gatewayStatus).filter(
        ([, v]) => v === null || ["string", "number", "boolean"].includes(typeof v),
      )
    : [];

  return (
    <div ref={rootRef} className="relative">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        title="Status / Debug"
        aria-label="Status / Debug"
        aria-expanded={open}
        className="hypr-press flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-faint hover:bg-white/[0.05] hover:text-muted"
      >
        <Activity className="h-3.5 w-3.5" strokeWidth={1.75} />
      </button>

      {open && (
        <div
          role="dialog"
          aria-label="Status / Debug"
          className="absolute right-0 top-[calc(100%+8px)] z-40 w-[260px] overflow-hidden rounded-xl border border-white/[0.07] bg-[#0c0c14]/95 p-2 shadow-2xl backdrop-blur-xl"
        >
          <div className="mb-1.5 flex items-center justify-between px-1.5">
            <span className="font-mono text-[10px] uppercase tracking-wider text-faint">
              Status / Debug
            </span>
            <span
              className={`inline-flex items-center gap-1.5 font-mono text-[10.5px] ${
                health.online ? "text-emerald-300" : "text-amber-300"
              }`}
            >
              <span
                className={`h-1.5 w-1.5 rounded-full ${
                  health.online ? "bg-emerald-400" : "bg-amber-400"
                }`}
              />
              {health.online ? "Online" : "Offline"}
            </span>
          </div>
          <dl className="divide-y divide-white/[0.05] font-mono text-[11px]">
            {[
              ["Model", activeModel],
              ["Context", contextSize],
              ["Think", thinkingOn ? "on" : "off"],
              ["Models", String(modelsCount)],
              ["Sessions", String(sessionsCount)],
              ["Version", health.version ?? "—"],
            ].map(([k, v]) => (
              <div key={k} className="flex items-center justify-between gap-3 px-1.5 py-1.5">
                <dt className="text-faint">{k}</dt>
                <dd className="truncate text-muted">{v}</dd>
              </div>
            ))}
            {primitiveEntries.map(([k, v]) => (
              <div key={k} className="flex items-center justify-between gap-3 px-1.5 py-1.5">
                <dt className="truncate text-faint">{k}</dt>
                <dd className="truncate text-muted">{String(v)}</dd>
              </div>
            ))}
          </dl>
          {statusError && (
            <p className="mt-1.5 px-1.5 font-mono text-[10.5px] text-faint/80">{statusError}</p>
          )}
        </div>
      )}
    </div>
  );
}
