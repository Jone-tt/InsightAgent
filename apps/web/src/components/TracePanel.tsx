import { useEffect, useState } from "react";

interface Props {
  threadId: string | null;
  open: boolean;
  onClose: () => void;
}

interface TraceData {
  sql: Array<{ task_id: string; sql: string }>;
  artifacts: Array<{
    task_id: string;
    path: string;
    row_count: number;
    column_types: Record<string, string>;
    numeric_stats: Record<string, unknown>;
  }>;
  metrics: Array<Record<string, unknown>>;
}

const API_BASE = import.meta.env.VITE_API_BASE_URL ?? "";

export function TracePanel({ threadId, open, onClose }: Props) {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [data, setData] = useState<TraceData | null>(null);
  const [copiedTask, setCopiedTask] = useState("");

  const copySql = async (taskId: string, sql: string) => {
    try {
      if (!navigator.clipboard?.writeText) {
        throw new Error("Clipboard API unavailable");
      }
      await navigator.clipboard.writeText(sql);
    } catch {
      const textarea = document.createElement("textarea");
      textarea.value = sql;
      textarea.style.position = "fixed";
      textarea.style.opacity = "0";
      document.body.appendChild(textarea);
      textarea.select();
      document.execCommand("copy");
      textarea.remove();
    }
    setCopiedTask(taskId);
    window.setTimeout(() => setCopiedTask(""), 1500);
  };

  useEffect(() => {
    if (!open || !threadId) return;
    const controller = new AbortController();
    setLoading(true);
    setError("");
    setData(null);
    const load = async () => {
      try {
        const response = await fetch(`${API_BASE}/api/threads/${threadId}/trace`, {
          signal: controller.signal,
        });
        if (!response.ok) throw new Error(`Trace 加载失败：${response.status}`);
        setData((await response.json()) as TraceData);
      } catch (cause) {
        if (!controller.signal.aborted) {
          setError(cause instanceof Error ? cause.message : String(cause));
        }
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    };
    void load();
    return () => controller.abort();
  }, [open, threadId]);

  if (!open) return null;

  return (
    <section className="no-print mb-6 overflow-hidden rounded-2xl border border-slate-200 bg-slate-50">
      <div className="flex items-center justify-between border-b border-slate-200 bg-white px-5 py-3">
        <div>
          <p className="text-xs font-semibold uppercase tracking-[0.16em] text-teal-700">Execution Trace</p>
          <h3 className="mt-1 text-sm font-semibold text-ink">SQL 与核验账本溯源</h3>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="flex h-8 w-8 items-center justify-center rounded-full bg-slate-100 text-slate-500 hover:bg-slate-200"
          aria-label="关闭执行溯源"
        >
          ×
        </button>
      </div>

      <div className="max-h-[520px] space-y-5 overflow-y-auto p-5">
        {loading && <p className="text-sm text-slate-500">正在读取 Checkpoint 与真值账本…</p>}
        {error && <p className="rounded-lg bg-red-50 p-3 text-sm text-red-700">{error}</p>}
        {data && (
          <>
            <div>
              <h4 className="mb-2 text-xs font-semibold uppercase tracking-[0.14em] text-slate-400">
                Read-only SQL
              </h4>
              {data.sql.length === 0 ? (
                <p className="text-sm text-slate-500">本次未执行 SQL。</p>
              ) : (
                data.sql.map((item) => (
                  <div key={item.task_id} className="mb-3 overflow-hidden rounded-xl border border-slate-200 bg-white">
                    <div className="flex items-center justify-between border-b border-slate-100 px-3 py-2 font-mono text-[11px] text-slate-500">
                      <span>{item.task_id}</span>
                      <button
                        type="button"
                        onClick={() => void copySql(item.task_id, item.sql)}
                        className="rounded-md bg-slate-100 px-2 py-1 font-sans text-[10px] text-slate-600 hover:bg-slate-200"
                      >
                        {copiedTask === item.task_id ? "已复制" : "复制 SQL"}
                      </button>
                    </div>
                    <pre className="overflow-x-auto bg-slate-900 p-3 text-xs leading-5 text-slate-100">{item.sql}</pre>
                  </div>
                ))
              )}
            </div>

            <div>
              <h4 className="mb-2 text-xs font-semibold uppercase tracking-[0.14em] text-slate-400">
                Parquet Artifacts
              </h4>
              {data.artifacts.length === 0 ? (
                <p className="text-sm text-slate-500">本次未生成 Parquet。</p>
              ) : (
                <div className="space-y-2">
                  {data.artifacts.map((item) => (
                    <div key={item.task_id} className="rounded-xl border border-slate-200 bg-white p-3 text-xs">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="font-mono font-semibold text-teal-700">{item.task_id}</span>
                        <span className="text-slate-500">{item.row_count.toLocaleString()} 行</span>
                      </div>
                      <p className="mt-1 break-all font-mono text-[11px] text-slate-400">{item.path}</p>
                      <p className="mt-2 text-slate-500">
                        列：{Object.keys(item.column_types).join(" / ") || "—"}
                      </p>
                    </div>
                  ))}
                </div>
              )}
            </div>

            <div>
              <h4 className="mb-2 text-xs font-semibold uppercase tracking-[0.14em] text-slate-400">
                Deterministic Metric Ledger
              </h4>
              {data.metrics.length === 0 ? (
                <p className="text-sm text-slate-500">本次未生成指标账本。</p>
              ) : (
                <div className="overflow-x-auto rounded-xl border border-slate-200 bg-white">
                  <table className="w-full text-left text-xs">
                    <thead className="bg-slate-100 text-slate-500">
                      <tr>
                        <th className="px-3 py-2">ID</th>
                        <th className="px-3 py-2">实体</th>
                        <th className="px-3 py-2">指标</th>
                        <th className="px-3 py-2">数值</th>
                        <th className="px-3 py-2">单位</th>
                      </tr>
                    </thead>
                    <tbody>
                      {data.metrics.slice(0, 60).map((item, index) => (
                        <tr key={`${String(item.id)}-${index}`} className="border-t border-slate-100">
                          <td className="px-3 py-2 font-mono text-teal-700">{String(item.id ?? "—")}</td>
                          <td className="px-3 py-2 text-slate-600">{String(item.entity ?? "—")}</td>
                          <td className="px-3 py-2 text-slate-600">{String(item.metric ?? "—")}</td>
                          <td className="px-3 py-2 font-mono text-slate-700">{String(item.value ?? "—")}</td>
                          <td className="px-3 py-2 text-slate-500">{String(item.unit ?? "—")}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          </>
        )}
      </div>
    </section>
  );
}
