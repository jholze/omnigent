// Micro-interactions for CI runs, adapted from interior.dev's `progress-bar`,
// `status-tag` and `value-flash` (MIT, https://github.com/ddoemonn/interior).
// Rebuilt with CSS keyframes and theme tokens instead of `motion`; every
// animation stops under `prefers-reduced-motion` (see `.ci-motion` in index.css).

import { useEffect, useId, useRef, useState } from "react";
import { cn } from "@/lib/utils";

export type CiTone = "neutral" | "info" | "success" | "destructive" | "warning";
export type CiTagKind = "busy" | "done" | "failed" | "idle";

const TAG_TINT: Record<CiTone, string> = {
  neutral: "bg-foreground/[0.07] text-foreground/80",
  info: "bg-info/12 text-info",
  success: "bg-success/12 text-success",
  destructive: "bg-destructive/12 text-destructive",
  warning: "bg-warning/15 text-warning",
};

const FILL_TINT: Record<CiTone, string> = {
  neutral: "bg-foreground/50",
  info: "bg-info",
  success: "bg-success",
  destructive: "bg-destructive",
  warning: "bg-warning",
};

function TagGlyph({ kind }: { kind: CiTagKind }) {
  if (kind === "busy") {
    return (
      <svg viewBox="0 0 16 16" fill="none" aria-hidden className="size-3">
        <circle cx="8" cy="8" r="6" stroke="currentColor" strokeOpacity="0.25" strokeWidth="2" />
        <path
          d="M8 2a6 6 0 0 1 6 6"
          stroke="currentColor"
          strokeWidth="2"
          strokeLinecap="round"
          className="origin-center animate-spin [animation-duration:0.8s]"
        />
      </svg>
    );
  }
  if (kind === "done" || kind === "failed") {
    return (
      <svg viewBox="0 0 16 16" fill="none" aria-hidden className="size-3">
        <path
          d={kind === "done" ? "M3 8.4l3.2 3.1L13 4.8" : "M4 4l8 8M12 4l-8 8"}
          pathLength={1}
          stroke="currentColor"
          strokeWidth="2.2"
          strokeLinecap="round"
          strokeLinejoin="round"
          className="ci-draw"
        />
      </svg>
    );
  }
  return <span aria-hidden className="block size-1.5 rounded-[2px] bg-current" />;
}

/** A pill whose label changes tense in place: a spinner and sheen while busy, a drawn check or cross when done. */
export function CiStatusTag({
  label,
  tone,
  kind,
  className,
}: {
  label: string;
  tone: CiTone;
  kind: CiTagKind;
  className?: string;
}) {
  const settled = kind === "done" || kind === "failed";
  return (
    <span
      data-testid="ci-status-tag"
      data-kind={kind}
      className={cn(
        "ci-motion relative inline-flex h-6 shrink-0 items-center gap-1.5 overflow-hidden rounded-full px-2.5 font-medium text-[12.5px] transition-colors duration-200",
        TAG_TINT[tone],
        settled && "ci-pop",
        className,
      )}
      // Re-run the pop and draw when the tag settles.
      key={settled ? `settled-${kind}` : "live"}
    >
      {kind === "busy" && (
        <span
          aria-hidden
          className="ci-sheen pointer-events-none absolute inset-y-0 left-0 w-1/3 bg-[linear-gradient(100deg,transparent,currentColor,transparent)] opacity-20"
        />
      )}
      <span className="-ml-0.5 grid size-3 place-items-center">
        <TagGlyph kind={kind} />
      </span>
      <span key={label} className="ci-roll-in whitespace-nowrap">
        {label}
      </span>
    </span>
  );
}

/**
 * Determinate fill that springs to its value, or an indeterminate sliding
 * segment while the value is unknown.
 */
export function CiProgressBar({
  value,
  tone,
  label,
  className,
}: {
  value: number | null;
  tone: CiTone;
  label: string;
  className?: string;
}) {
  const fraction = value === null ? 0 : Math.min(1, Math.max(0, value / 100));
  const labelId = useId();
  return (
    <div className={cn("ci-motion w-full", className)}>
      <span id={labelId} className="sr-only">
        {label}
      </span>
      <div
        role="progressbar"
        aria-labelledby={labelId}
        aria-valuemin={0}
        aria-valuemax={100}
        {...(value === null
          ? {}
          : { "aria-valuenow": Math.round(value), "aria-valuetext": `${Math.round(value)}%` })}
        className="rounded-[4px] bg-foreground/[0.08] p-[2px]"
      >
        <div className="relative h-1.5 overflow-hidden rounded-[2px]">
          <span
            aria-hidden
            data-testid="ci-progress-fill"
            className={cn(
              "absolute inset-0 block origin-left rounded-[2px] transition-[transform,background-color] duration-700 ease-[cubic-bezier(0.22,1,0.36,1)]",
              FILL_TINT[tone],
            )}
            style={{ transform: `scaleX(${fraction})` }}
          />
          {value === null && (
            <span
              aria-hidden
              className={cn(
                "ci-indeterminate absolute inset-y-0 left-0 block w-2/5 rounded-[2px]",
                FILL_TINT[tone],
              )}
            />
          )}
        </div>
      </div>
    </div>
  );
}

/**
 * A count that rolls in and briefly tints its background when it changes,
 * so a new failure is noticed without reading every number.
 */
export function CiCount({
  value,
  label,
  tone,
  className,
}: {
  value: number;
  label: string;
  tone: CiTone;
  className?: string;
}) {
  const previous = useRef(value);
  const [flash, setFlash] = useState(0);
  useEffect(() => {
    if (previous.current !== value) {
      previous.current = value;
      setFlash((count) => count + 1);
    }
  }, [value]);
  return (
    <span
      data-testid={`ci-count-${label}`}
      className={cn(
        "ci-motion inline-flex items-center gap-1.5 whitespace-nowrap rounded-md px-1",
        className,
      )}
    >
      <span aria-hidden className={cn("size-1.5 shrink-0 rounded-full", FILL_TINT[tone])} />
      <span
        key={flash}
        className={cn(
          "inline-block overflow-hidden rounded-[3px] px-0.5 font-medium text-foreground tabular-nums",
          flash > 0 && "ci-roll-in ci-flash",
          flash > 0 && TAG_TINT[tone].split(" ")[0],
        )}
      >
        {value.toLocaleString()}
      </span>
      <span className="text-muted-foreground">{label}</span>
    </span>
  );
}

/** A small dial that fills with progress; spins while progress is unknown. */
export function CiRing({
  value,
  tone,
  spinning,
  className,
}: {
  value: number | null;
  tone: CiTone;
  spinning: boolean;
  className?: string;
}) {
  const radius = 6;
  const circumference = 2 * Math.PI * radius;
  const fraction = value === null ? 0.28 : Math.min(1, Math.max(0, value / 100));
  return (
    <svg
      viewBox="0 0 16 16"
      aria-hidden
      data-testid="ci-ring"
      className={cn("ci-motion size-3.5 shrink-0 -rotate-90", RING_TINT[tone], className)}
    >
      <circle
        cx="8"
        cy="8"
        r={radius}
        fill="none"
        stroke="currentColor"
        strokeOpacity="0.22"
        strokeWidth="2.5"
      />
      <circle
        cx="8"
        cy="8"
        r={radius}
        fill="none"
        stroke="currentColor"
        strokeWidth="2.5"
        strokeLinecap="round"
        strokeDasharray={circumference}
        strokeDashoffset={circumference * (1 - fraction)}
        className={cn(
          "origin-center transition-[stroke-dashoffset] duration-700 ease-[cubic-bezier(0.22,1,0.36,1)]",
          spinning && value === null && "animate-spin [animation-duration:0.9s]",
        )}
      />
    </svg>
  );
}

const RING_TINT: Record<CiTone, string> = {
  neutral: "text-muted-foreground",
  info: "text-info",
  success: "text-success",
  destructive: "text-destructive",
  warning: "text-warning",
};
