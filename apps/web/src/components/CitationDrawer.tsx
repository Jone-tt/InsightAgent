import { useEffect, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { formatDocCitation } from "../citations";

const API_BASE = import.meta.env.VITE_API_BASE_URL ?? "";

interface Props {
  citation: string | null;
  threadId: string | null;
  onClose: () => void;
}

interface DocPage {
  doc_id: string;
  page_no: number;
  doc_title: string;
  chunks: Array<{ content_raw: string; has_table: boolean; section_title: string }>;
}

export function CitationDrawer({ citation, threadId, onClose }: Props) {
  const [loading, setLoading] = useState(false);
  const [doc, setDoc] = useState<DocPage | null>(null);
  const [metric, setMetric] = useState<Record<string, unknown> | null>(null);
  const [sql, setSql] = useState<Array<Record<string, unknown>>>([]);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!citation) return;
    const controller = new AbortController();
    setLoading(true);
    setDoc(null);
    setMetric(null);
    setSql([]);
    setError("");

    const load = async () => {
      try {
        if (citation.startsWith("Doc#")) {
          const match = citation.match(/^Doc#(.+)-P(\d+)$/);
          if (!match) throw new Error("无效的文档引用");
          const response = await fetch(
            `${API_BASE}/api/docs/${encodeURIComponent(match[1])}/page/${match[2]}`,
            { signal: controller.signal },
          );
          if (!response.ok) throw new Error(`原文加载失败：${response.status}`);
          setDoc((await response.json()) as DocPage);
        } else if (citation.startsWith("M")) {
          if (!threadId) throw new Error("缺少 thread_id");
          const response = await fetch(`${API_BASE}/api/threads/${threadId}/trace`, {
            signal: controller.signal,
          });
          if (!response.ok) throw new Error(`轨迹加载失败：${response.status}`);
          const trace = (await response.json()) as {
            metrics: Array<Record<string, unknown>>;
            sql: Array<Record<string, unknown>>;
          };
          setMetric(trace.metrics.find((item) => item.id === citation) ?? null);
          setSql(trace.sql);
        }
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
  }, [citation, threadId]);

  if (!citation) return null;

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-slate-950/30" onClick={onClose}>
      <aside
        className="h-full w-full max-w-xl overflow-y-auto bg-white shadow-2xl"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="sticky top-0 z-10 flex items-center justify-between border-b border-slate-200 bg-white/95 px-6 py-4 backdrop-blur">
          <div>
            <p className="text-xs font-semibold uppercase tracking-[0.18em] text-teal-700">Citation</p>
            <h2 className="mt-1 text-lg font-semibold text-ink">
              {citation.startsWith("Doc#")
                ? formatDocCitation(
                    citation,
                    doc ? { [doc.doc_id]: doc.doc_title } : {},
                  )
                : citation}
            </h2>
            <p className="mt-1 break-all font-mono text-[11px] text-slate-400">{citation}</p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="flex h-9 w-9 items-center justify-center rounded-full bg-slate-100 text-slate-500 hover:bg-slate-200"
            aria-label="关闭溯源抽屉"
          >
            ×
          </button>
        </div>

        <div className="space-y-5 p-6">
          {loading && <p className="text-sm text-slate-500">正在加载溯源证据…</p>}
          {error && <p className="rounded-lg bg-red-50 p-3 text-sm text-red-700">{error}</p>}

          {doc && (
            <>
              <div className="rounded-xl bg-slate-50 p-4">
                <p className="font-semibold text-ink">{doc.doc_title}</p>
                <p className="mt-1 text-xs text-slate-500">PDF 第 {doc.page_no} 页</p>
                <p className="mt-2 break-all font-mono text-[11px] text-slate-400">
                  doc_id: {doc.doc_id}
                </p>
              </div>
              {doc.chunks.map((chunk, index) => (
                <div key={`${chunk.section_title}-${index}`} className="rounded-xl border border-slate-200 p-4">
                  <p className="mb-2 text-xs font-semibold text-teal-700">
                    {chunk.section_title} {chunk.has_table ? "· Markdown 表格" : ""}
                  </p>
                  <div className="report-markdown text-sm">
                    <ReactMarkdown remarkPlugins={[remarkGfm]}>{chunk.content_raw}</ReactMarkdown>
                  </div>
                </div>
              ))}
            </>
          )}

          {metric && (
            <div className="rounded-xl border border-emerald-200 bg-emerald-50 p-4">
              <p className="text-xs font-semibold uppercase tracking-[0.16em] text-emerald-700">Ground truth</p>
              <pre className="mt-3 overflow-x-auto text-xs text-emerald-950">
                {JSON.stringify(metric, null, 2)}
              </pre>
            </div>
          )}

          {citation.startsWith("M") && !metric && !loading && !error && (
            <p className="rounded-lg bg-amber-50 p-3 text-sm text-amber-800">
              未在指标账本中找到 {citation}。
            </p>
          )}

          {sql.length > 0 && (
            <div>
              <h3 className="mb-2 text-sm font-semibold text-ink">底层 SQL</h3>
              {sql.map((item) => (
                <pre
                  key={String(item.task_id)}
                  className="mb-3 overflow-x-auto rounded-lg bg-slate-900 p-4 text-xs text-slate-100"
                >
                  {String(item.sql)}
                </pre>
              ))}
            </div>
          )}
        </div>
      </aside>
    </div>
  );
}
