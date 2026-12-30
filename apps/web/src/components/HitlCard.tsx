import { useEffect, useState } from "react";
import type { PlanTask, SseEvent } from "../types";
import { PlanConfirmation } from "./PlanConfirmation";

interface Props {
  event: SseEvent;
  loading: boolean;
  onSubmit: (decision: Record<string, unknown>) => void;
}

export function HitlCard({ event, loading, onSubmit }: Props) {
  const payload = event.payload;
  const [selected, setSelected] = useState<Record<string, string>>({});
  const [planTasks, setPlanTasks] = useState<PlanTask[]>([]);
  const [planValid, setPlanValid] = useState(true);
  const [action, setAction] = useState("continue");
  const [correction, setCorrection] = useState("");
  const [retryPrompt, setRetryPrompt] = useState("");

  useEffect(() => {
    if (payload?.type === "plan_confirmation") {
      setSelected(
        Object.fromEntries(
          (payload.ambiguous_terms ?? []).map((term) => [term.term, term.candidates[0] ?? ""]),
        ),
      );
      const nextPlan = (payload.plan ?? []) as PlanTask[];
      setPlanTasks(nextPlan);
      setPlanValid(true);
      setAction("continue");
    } else if (payload?.type === "high_cost_sql") {
      setAction("continue");
      setCorrection(payload.sql ?? "");
    } else {
      setAction(payload?.tool_type === "sandbox" ? "modify_code" : "modify_sql");
      setCorrection("");
      setRetryPrompt("");
    }
  }, [payload]);

  if (!payload) return null;

  const submit = () => {
    if (payload.type === "plan_confirmation") {
      if (!planValid || !planTasks.length || planTasks.some(t => !t.description.trim())) return;
      onSubmit({ action: "continue", selected_terms: selected, plan: planTasks });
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
          <p className="text-xs font-semibold uppercase tracking-[0.16em] text-amber-700">等待确认</p>
          <h3 className="font-semibold text-amber-950">
            {payload.type === "plan_confirmation"
              ? "请确认指标口径与执行计划"
              : payload.type === "high_cost_sql"
                ? "高成本 SQL 需要你的授权"
                : payload.tool_type === "sandbox"
                  ? "可视化图表生成遇到异常，已暂停自动重试"
                  : payload.tool_type === "sql"
                    ? "数据查询遇到异常，已暂停自动重试"
                    : "文档检索遇到异常，已暂停自动重试"}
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
            <PlanConfirmation
              plan={planTasks}
              onChange={setPlanTasks}
              onValidityChange={setPlanValid}
            />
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
          <div className="space-y-4">
            <div className="rounded-xl border border-amber-200 bg-white p-4 text-sm leading-6 text-slate-600">
              {payload.tool_type === "sandbox"
                ? "图表生成任务已暂停。已完成的 SQL 取数与数据结果会保留，你可以跳过图表直接生成文字与数据报告，或补充调整建议后重试。"
                : payload.tool_type === "sql"
                  ? "数据查询任务已暂停。你可以跳过该分支继续生成报告，或补充调整建议后重试。"
                  : "文档检索任务已暂停。你可以跳过该分支继续生成报告。"}
            </div>

            <button
              type="button"
              disabled={loading}
              onClick={() => onSubmit({ action: "skip" })}
              className="w-full rounded-xl bg-teal-600 px-4 py-3 text-sm font-semibold text-white transition hover:bg-teal-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {payload.tool_type === "sandbox"
                ? "跳过图表，直接生成报告"
                : "跳过当前任务，直接生成报告"}
            </button>

            {payload.tool_type !== "doc" && (
              <div className="rounded-xl border border-slate-200 bg-white p-4">
                <label className="text-sm font-semibold text-ink" htmlFor="retry-prompt">
                  补充自然语言提示重试
                </label>
                <p className="mt-1 text-xs text-slate-500">
                  无需编写代码，例如：改用简单柱状图展示前 5 个区域。
                </p>
                <textarea
                  id="retry-prompt"
                  className="mt-3 h-24 w-full resize-none rounded-lg border border-slate-200 p-3 text-sm"
                  placeholder="输入调整建议，如：改用简单柱状图展示前 5 个区域"
                  value={retryPrompt}
                  onChange={(event) => setRetryPrompt(event.target.value)}
                />
                <button
                  type="button"
                  disabled={loading || !retryPrompt.trim()}
                  onClick={() =>
                    onSubmit({
                      action: "retry_with_prompt",
                      prompt: retryPrompt.trim(),
                    })
                  }
                  className="mt-3 w-full rounded-lg border border-teal-200 bg-teal-50 px-4 py-2.5 text-sm font-semibold text-teal-800 transition hover:bg-teal-100 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  按提示重新执行
                </button>
              </div>
            )}

            <details className="rounded-xl border border-slate-200 bg-white p-4">
              <summary className="cursor-pointer text-sm font-semibold text-slate-700">
                高级调试：查看错误日志 / 手动输入代码
              </summary>
              <div className="mt-4 space-y-3">
                <pre className="max-h-56 overflow-auto rounded-lg bg-slate-900 p-4 text-xs leading-5 text-slate-100">
                  {payload.error}
                </pre>
                <p className="break-all font-mono text-[11px] text-amber-700">
                  {payload.error_fingerprint}
                </p>
                {payload.tool_type !== "doc" && (
                  <>
                    <textarea
                      className="h-40 w-full rounded-lg border border-slate-200 p-3 font-mono text-xs"
                      placeholder={
                        payload.tool_type === "sandbox"
                          ? "输入修正后的 Python 代码"
                          : "输入修正后的 SQL"
                      }
                      value={correction}
                      onChange={(event) => setCorrection(event.target.value)}
                    />
                    <button
                      type="button"
                      disabled={loading || !correction.trim()}
                      onClick={() =>
                        onSubmit({
                          action: payload.tool_type === "sandbox" ? "modify_code" : "modify_sql",
                          ...(payload.tool_type === "sandbox"
                            ? { code: correction }
                            : { sql: correction }),
                        })
                      }
                      className="w-full rounded-lg bg-slate-800 px-4 py-2.5 text-sm font-semibold text-white transition hover:bg-slate-700 disabled:cursor-not-allowed disabled:opacity-50"
                    >
                      应用手动修正并重试
                    </button>
                  </>
                )}
              </div>
            </details>
          </div>
        )}

        {payload.type === "plan_confirmation" && (
          <button type="button" className="nav-link" disabled={loading}
            onClick={() => onSubmit({ action: "cancel" })}>
            取消计划并返回编辑
          </button>
        )}
        {payload.type !== "manual_recovery" && (
          <button
            type="button"
            disabled={loading || (payload.type === "plan_confirmation" &&
              (!planValid || !planTasks.length || planTasks.some(t => !t.description.trim())))}
            onClick={submit}
            className="w-full rounded-xl bg-ink px-4 py-3 text-sm font-semibold text-white transition hover:bg-slate-700 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {loading ? "正在提交…" : "确认并继续"}
          </button>
        )}
      </div>
    </div>
  );
}
