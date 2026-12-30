import { useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { artifactUrl } from "../api";
import { formatDocCitation } from "../citations";

interface Props {
  report: string;
  chartPaths: Array<{ task_id: string; path: string }>;
  citations?: Array<Record<string, unknown>>;
  onCitation: (citation: string) => void;
}

export function ReportView({ report, chartPaths, citations = [], onCitation }: Props) {
  const [preview, setPreview] = useState<{ src: string; alt: string } | null>(null);
  const docTitles = Object.fromEntries(
    citations
      .filter((item) => item.type === "doc" && item.doc_id)
      .map((item) => [String(item.doc_id), String(item.doc_title ?? "")]),
  );
  const linkedReport = report.replace(
    /\[(M\d+|Doc#[^\]]+-P\d+)\]/g,
    (_match, citation: string) => {
      const label = citation.startsWith("Doc#")
        ? formatDocCitation(citation, docTitles).slice(1, -1)
        : citation;
      return `[${label}](#cite-${encodeURIComponent(citation)})`;
    },
  );

  return (
    <article className="report-markdown">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          a: ({ href, children }) => {
            if (href?.startsWith("#cite-")) {
              const citation = decodeURIComponent(href.slice(6));
              return (
                <button
                  type="button"
                  className="citation-link"
                  title={citation}
                  onClick={() => onCitation(citation)}
                >
                  {children}
                </button>
              );
            }
            return (
              <a href={href} target="_blank" rel="noreferrer">
                {children}
              </a>
            );
          },
        }}
      >
        {linkedReport}
      </ReactMarkdown>

      {chartPaths.length > 0 && (
        <section className="mt-8 border-t border-slate-100 pt-6">
          <div className="mb-4 flex items-center justify-between">
            <h3 className="text-base font-semibold text-ink">分析图表</h3>
            <span className="text-xs text-slate-400">{chartPaths.length} 张 · 点击放大</span>
          </div>
          <div className={`grid gap-5 ${chartPaths.length > 1 ? "md:grid-cols-2" : "grid-cols-1"}`}>
            {chartPaths.map((chart) => {
              const src = artifactUrl(chart.path);
              return (
                <figure
                  key={chart.path}
                  className={`chart-card overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm ${
                    chartPaths.length === 1 ? "mx-auto w-full max-w-[680px]" : ""
                  }`}
                >
                  <button
                    type="button"
                    className="block w-full cursor-zoom-in bg-slate-50 p-2"
                    onClick={() => setPreview({ src, alt: `分析图表 ${chart.task_id}` })}
                    aria-label="放大分析图表"
                  >
                    <img
                      src={src}
                      alt={`分析图表 ${chart.task_id}`}
                      className="max-h-[340px] w-full object-contain"
                    />
                  </button>
                  <figcaption className="flex items-center justify-between border-t border-slate-100 px-4 py-3 text-xs text-slate-500">
                    <span className="font-medium text-slate-600">{chart.task_id}</span>
                    <span>沙箱生成 · 点击预览</span>
                  </figcaption>
                </figure>
              );
            })}
          </div>
        </section>
      )}

      {preview && (
        <div
          className="fixed inset-0 z-[60] flex items-center justify-center bg-slate-950/70 p-6"
          onClick={() => setPreview(null)}
        >
          <button
            type="button"
            className="absolute right-6 top-6 flex h-11 w-11 items-center justify-center rounded-full bg-white/90 text-2xl text-slate-700 shadow-lg"
            onClick={() => setPreview(null)}
            aria-label="关闭图表预览"
          >
            ×
          </button>
          <img
            src={preview.src}
            alt={preview.alt}
            className="max-h-[88vh] max-w-[94vw] rounded-xl bg-white object-contain shadow-2xl"
            onClick={(event) => event.stopPropagation()}
          />
        </div>
      )}
    </article>
  );
}
