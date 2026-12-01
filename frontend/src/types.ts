export type Complexity = "routine" | "standard" | "hard";

export interface Routing {
  model: string;
  thinking: boolean;
  reasoning_effort: string | null;
  reason: string;
}

export interface Usage {
  prompt_tokens: number;
  completion_tokens: number;
  cache_hit_tokens: number;
  cache_miss_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
}

export interface BudgetStatus {
  month: string;
  day: string;
  month_spend_bnd: number;
  day_spend_bnd: number;
  reserved_bnd: number;
  preferred_bnd: number;
  hard_cap_bnd: number;
  daily_target_bnd: number;
  remaining_preferred_bnd: number;
  remaining_hard_cap_bnd: number;
}

export interface StreamEvent {
  type: "routing" | "delta" | "reasoning" | "usage" | "done" | "error";
  text?: string;
  reply?: string;
  conversation_id?: string;
  model?: string;
  routing?: Routing;
  usage?: Usage;
  cost_bnd?: number;
  finish_reason?: string | null;
  error?: string;
  detail?: string;
}

export interface AgentState {
  name: string;
  paused: boolean;
  reason: string | null;
  changed_by: string | null;
  changed_at: string | null;
}

export interface SystemStatus {
  emergency_stop: {
    active: boolean;
    reason: string | null;
    changed_by: string | null;
    changed_at: string | null;
  };
  agents: AgentState[];
  audit_rows: number;
  paid_calls_allowed: boolean;
  key_present: boolean;
}
