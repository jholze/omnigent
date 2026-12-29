import { authenticatedFetch } from "./identity";

// ── Wire types (snake_case from server) ─────────────────────────

interface DailyCostWire {
  day: string;
  cost_usd: number;
}

interface SessionUsageWire {
  id: string;
  created_at: number;
  updated_at: number;
  title: string | null;
  cost_usd: number;
  models: Record<string, number>;
  harness: string | null;
  other_harnesses: string[] | null;
  llm_model: string | null;
  agent_name: string | null;
}

export interface ProviderHealth {
  provider: string;
  connection: string;
  model: string;
  /** Models of one provider/connection that share credit and usage limits. */
  quota_pool?: string | null;
  state: string;
  reason: string | null;
  open_until: number | null;
  /** Epoch seconds until which the quota is nearly used up; not a breaker state. */
  low_until?: number | null;
  last_success: number | null;
  last_failure: number | null;
  last_probe: number | null;
}

interface UsageReportWire {
  provider_health?: ProviderHealth[];
  cost_today: number;
  cost_last_7d: number;
  cost_last_30d: number;
  total_cost_usd: number;
  daily_costs: DailyCostWire[];
  sessions: SessionUsageWire[];
}

// ── App types (camelCase) ───────────────────────────────────────

export interface DailyCost {
  day: string;
  costUsd: number;
}

export interface SessionUsage {
  id: string;
  createdAt: number;
  updatedAt: number;
  title: string | null;
  costUsd: number;
  models: Record<string, number>;
  harness: string | null;
  otherHarnesses: string[] | null;
  llmModel: string | null;
  agentName: string | null;
}

export interface UsageReport {
  providerHealth?: ProviderHealth[];
  costToday: number;
  costLast7d: number;
  costLast30d: number;
  totalCostUsd: number;
  dailyCosts: DailyCost[];
  sessions: SessionUsage[];
}

// ── Fetch ───────────────────────────────────────────────────────

export async function fetchUsageReport(): Promise<UsageReport> {
  const res = await authenticatedFetch("/v1/usage");
  if (!res.ok) throw new Error(`Usage fetch failed: ${res.status}`);
  const wire: UsageReportWire = await res.json();
  return {
    providerHealth: wire.provider_health,
    costToday: wire.cost_today,
    costLast7d: wire.cost_last_7d,
    costLast30d: wire.cost_last_30d,
    totalCostUsd: wire.total_cost_usd,
    dailyCosts: (wire.daily_costs ?? []).map((d) => ({ day: d.day, costUsd: d.cost_usd })),
    sessions: (wire.sessions ?? []).map((s) => ({
      id: s.id,
      createdAt: s.created_at,
      updatedAt: s.updated_at,
      title: s.title,
      costUsd: s.cost_usd,
      models: s.models ?? {},
      harness: s.harness ?? null,
      otherHarnesses: s.other_harnesses ?? null,
      llmModel: s.llm_model ?? null,
      agentName: s.agent_name ?? null,
    })),
  };
}

export async function resetProviderHealth({ provider, model }: ProviderHealth): Promise<void> {
  const params = new URLSearchParams({ provider, model });
  const response = await authenticatedFetch(`/v1/model-availability/reset?${params}`, {
    method: "POST",
    retryRateLimited: true,
    replaces: `provider-health:${provider}/${model}:reset`,
  });
  if (!response.ok || (await response.json()) !== true) throw new Error("Reset failed");
}

/** Provider health times are shown in the operator's zone, Europe/Berlin (FR-017). */
export const PROVIDER_HEALTH_TIME_ZONE = "Europe/Berlin";

const providerHealthTime = new Intl.DateTimeFormat(undefined, {
  timeZone: PROVIDER_HEALTH_TIME_ZONE,
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
  timeZoneName: "short",
});

/** Format an epoch-seconds provider health time, e.g. ``15.12.2026, 22:15:00 CET``. */
export function formatProviderHealthTime(epochSeconds: number): string {
  return providerHealthTime.format(new Date(epochSeconds * 1000));
}
