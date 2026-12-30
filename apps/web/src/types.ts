export type RouteType = "rag_only" | "sql_only" | "hybrid_analysis" | "refusal";

export interface PlanTask {
  id: string;
  description: string;
  tool_type: "doc" | "sql" | "sandbox";
  deps: string[];
  corpus_scope?: string;
  doc_type?: string | null;
  fiscal_period?: string | null;
}

export interface AmbiguousTerm {
  term: string;
  candidates: string[];
  reason: string;
}

export interface SseEvent {
  type: string;
  node?: string;
  task_id?: string;
  route_type?: RouteType;
  reason?: string;
  plan?: PlanTask[];
  ambiguous_terms?: AmbiguousTerm[];
  plan_repaired?: boolean;
  content?: string;
  passed?: boolean;
  mismatches?: Array<Record<string, unknown>>;
  resume_token?: string;
  payload?: {
    type: "plan_confirmation" | "high_cost_sql" | "manual_recovery";
    ambiguous_terms?: AmbiguousTerm[];
    plan?: PlanTask[];
    sql?: string;
    estimated_cost?: number;
    estimated_rows?: number;
    tool_type?: "doc" | "sql" | "sandbox";
    error?: string;
    error_fingerprint?: string;
    task_id?: string;
  };
  report?: string;
  citations?: Array<Record<string, unknown>>;
  chart_paths?: Array<{ task_id: string; path: string }>;
  verification_mismatches?: Array<Record<string, unknown>>;
  calc_results_json?: Array<Record<string, unknown>>;
  task_status?: Record<string, string>;
  retry_counts?: Record<string, number>;
  current_node?: string;
  output?: Record<string, unknown>;
  error?: string;
  message?: string;
}

export interface ResumeResponse {
  thread_id: string;
  final_report: string;
  verification_mismatches: Array<Record<string, unknown>>;
  chart_paths: Array<{ task_id: string; path: string }>;
  citations: Array<Record<string, unknown>>;
  calc_results_json: Array<Record<string, unknown>>;
  pending_interrupt?: {
    resume_token: string;
    payload: SseEvent["payload"];
  } | null;
  task_status: Record<string, string>;
  retry_counts: Record<string, number>;
}
