import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { artifactUrl } from "../api";

interface Props {
  report: string;
  chartPaths: Array<{ task_id: string; path: string }>;
  onCitation: (citation: string) => void;
}

export function ReportView({ report, chartPaths, onCitation }: Props) {
  const linkedReport = report.replace(
    /\[(M\d+|Doc#[^\]]+-P\d+)\]/g,
    (_match, citation: string) => `[[${citation}]](#cite-${encodeURIComponent(citation)})`,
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
        <div className="mt-6 grid gap-4">
          {chartPaths.map((chart) => (
            <figure key={chart.path} className="overflow-hidden rounded-xl border border-slate-200 bg-white">
              <img
                src={artifactUrl(chart.path)}
                alt={`分析图表 ${chart.task_id}`}
                className="w-full"
              />
              <figcaption className="border-t border-slate-100 px-4 py-2 text-xs text-slate-400">
                {chart.task_id} · 沙箱生成图表
              </figcaption>
            </figure>
          ))}
        </div>
      )}
    </article>
  );
}
