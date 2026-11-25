import { useEffect, useState } from "react";
import type { SseEvent } from "../types";

interface Props {
  event: SseEvent;
  loading: boolean;
  onSubmit: (decision: Record<string, unknown>) => void;
}

export function HitlCard({ event, loading, onSubmit }: Props) {
  const payload = event.payload;
  const [selected, setSelected] = useState<Record<string, string>>({});
  const [planText, setPlanText] = useState("");
  const [action, setAction] = useState("continue");
  const [correction, setCorrection] = useState("");

  useEffect(() => {
    if (payload?.type === "plan_confirmation") {
      setSelected(
        Object.fromEntries(
          (payload.ambiguous_terms ?? []).map((term) => [term.term, term.candidates[0] ?? ""]),
        ),
      );
      setPlanText(JSON.stringify(payload.plan ?? [], null, 2));
      setAction("continue");
    } else if (payload?.type === "high_cost_sql") {
      setAction("continue");
      setCorrection(payload.sql ?? "");
    } else {
      setAction(payload?.tool_type === "sandbox" ? "modify_code" : "modify_sql");
      setCorrection("");
    }
  }, [payload]);

  if (!payload) return null;

  const submit = () => {
    if (payload.type === "plan_confirmation") {
      let plan: unknown;
      if (planText.trim()) {
        try {
          plan = JSON.parse(planText);
        } catch {
          window.alert("执行计划不是合法 JSON，请修正后再提交。");
          return;
        }
      }
      onSubmit({ action: "continue", selected_terms: selected, plan });
      return;
    }
    if (payload.type === "high_cost_sql") {
      onSubmit({
        action,
        ...(action === "rewrite" ? { sql: correction } : {}),
      });
      return;
    }
    onSubmit({
      action,
      ...(action === "modify_code" ? { code: correction } : {}),
      ...(action === "modify_sql" ? { sql: correction } : {}),
      ...(action === "retry" ? { instruction: correction } : {}),
    });
  };

  return (
    <div className="my-5 overflow-hidden rounded-2xl border border-amber-300 bg-amber-50 shadow-sm">
      <div className="flex items-center gap-3 border-b border-amber-200 bg-amber-100/60 px-5 py-4">
        <span className="flex h-9 w-9 items-center justify-center rounded-full bg-amber-500 font-bold text-white">
          !
        </span>
        <div>
          <p className="text-xs font-semibold uppercase tracking-[0.16em] text-amber-700">Human in the loop</p>
          <h3 className="font-semibold text-amber-950">
            {payload.type === "plan_confirmation"
              ? "请确认指标口径与执行计划"
              : payload.type === "high_cost_sql"
                ? "高成本 SQL 需要你的授权"
                : "任务自愈已熔断，需要人工决策"}
          </h3>
        </div>
      </div>

      <div className="space-y-4 p-5">
        {payload.type === "plan_confirmation" && (
          <>
            {(payload.ambiguous_terms ?? []).map((term) => (
              <div key={term.term} className="rounded-xl border border-amber-200 bg-white p-4">
                <p className="font-semibold text-ink">{term.term}</p>
                <p className="mt-1 text-xs text-slate-500">{term.reason}</p>
                <div className="mt-3 flex flex-wrap gap-2">
                  {term.candidates.map((candidate) => (
                    <label
                      key={candidate}
                      className={`cursor-pointer rounded-lg border px-3 py-2 text-sm ${
                        selected[term.term] === candidate
                          ? "border-teal-600 bg-teal-50 text-teal-800"
                          : "border-slate-200 bg-white text-slate-600"
                      }`}
                    >
                      <input
                        type="radio"
                        className="mr-2"
                        name={term.term}
                        checked={selected[term.term] === candidate}
                        onChange={() => setSelected((current) => ({ ...current, [term.term]: candidate }))}
                      />
                      {candidate}
                    </label>
                  ))}
                </div>
              </div>
            ))}
            <details className="rounded-xl border border-amber-200 bg-white p-4">
              <summary className="cursor-pointer text-sm font-semibold text-slate-700">查看 / 修改执行计划</summary>
              <textarea
                className="mt-3 h-44 w-full rounded-lg border border-slate-200 p-3 font-mono text-xs"
                value={planText}
                onChange={(event) => setPlanText(event.target.value)}
              />
            </details>
          </>
        )}

        {payload.type === "high_cost_sql" && (
          <>
            <div className="grid grid-cols-2 gap-3">
              <div className="rounded-lg bg-white p-3">
                <p className="text-xs text-slate-400">预估成本</p>
                <p className="font-semibold text-ink">{payload.estimated_cost ?? "—"}</p>
              </div>
              <div className="rounded-lg bg-white p-3">
                <p className="text-xs text-slate-400">预估扫描行</p>
                <p className="font-semibold text-ink">{payload.estimated_rows ?? "—"}</p>
              </div>
            </div>
            <pre className="overflow-x-auto rounded-lg bg-slate-900 p-4 text-xs text-slate-100">
              {payload.sql}
            </pre>
            <div className="flex flex-wrap gap-2">
              {[
                ["continue", "继续执行"],
                ["rewrite", "缩小范围"],
                ["cancel", "取消分支"],
              ].map(([value, label]) => (
                <label key={value} className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm">
                  <input
                    type="radio"
                    className="mr-2"
                    name="cost-action"
                    checked={action === value}
                    onChange={() => setAction(value)}
                  />
                  {label}
                </label>
              ))}
            </div>
            {action === "rewrite" && (
              <textarea
                className="h-40 w-full rounded-lg border border-slate-200 p-3 font-mono text-xs"
                value={correction}
                onChange={(event) => setCorrection(event.target.value)}
              />
            )}
          </>
        )}

        {payload.type === "manual_recovery" && (
          <>
            <pre className="max-h-40 overflow-auto rounded-lg bg-slate-900 p-4 text-xs text-slate-100">
              {payload.error}
            </pre>
            <p className="font-mono text-xs text-amber-800">{payload.error_fingerprint}</p>
            <div className="flex flex-wrap gap-2">
              {payload.tool_type === "sandbox" ? (
                <>
                  <label className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm">
                    <input
                      type="radio"
                      className="mr-2"
                      checked={action === "modify_code"}
                      onChange={() => setAction("modify_code")}
                    />
                    提供修正代码
                  </label>
                  <label className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm">
                    <input
                      type="radio"
                      className="mr-2"
                      checked={action === "skip"}
                      onChange={() => setAction("skip")}
                    />
                    跳过分支
                  </label>
                </>
              ) : (
                <>
                  <label className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm">
                    <input
                      type="radio"
                      className="mr-2"
                      checked={action === "modify_sql"}
                      onChange={() => setAction("modify_sql")}
                    />
                    提供修正 SQL
                  </label>
                  <label className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm">
                    <input
                      type="radio"
                      className="mr-2"
                      checked={action === "skip"}
                      onChange={() => setAction("skip")}
                    />
                    跳过分支
                  </label>
                </>
              )}
            </div>
            {(action === "modify_code" || action === "modify_sql") && (
              <textarea
                className="h-40 w-full rounded-lg border border-slate-200 p-3 font-mono text-xs"
                placeholder={action === "modify_code" ? "输入修正后的 Python 代码" : "输入修正后的 SQL"}
                value={correction}
                onChange={(event) => setCorrection(event.target.value)}
              />
            )}
          </>
        )}

        <button
          type="button"
          disabled={loading}
          onClick={submit}
          className="w-full rounded-xl bg-ink px-4 py-3 text-sm font-semibold text-white transition hover:bg-slate-700 disabled:cursor-not-allowed disabled:opacity-50"
        >
          {loading ? "正在写入 Checkpoint…" : "确认并继续"}
        </button>
      </div>
    </div>
  );
}
