import { useState, type FormEvent } from "react";
import { resumeChat, streamChat } from "./api";
import { CitationDrawer } from "./components/CitationDrawer";
import { DagProgress } from "./components/DagProgress";
import { HitlCard } from "./components/HitlCard";
import { ReportView } from "./components/ReportView";
import type { PlanTask, RouteType, SseEvent } from "./types";

export default function App() {
  const [question, setQuestion] = useState("结合口径手册和销售数据，分析区域经营表现并给出图表");
  const [reviewMode, setReviewMode] = useState(true);
  const [threadId, setThreadId] = useState<string | null>(null);
  const [events, setEvents] = useState<SseEvent[]>([]);
  const [plan, setPlan] = useState<PlanTask[]>([]);
  const [route, setRoute] = useState<RouteType>();
  const [hitl, setHitl] = useState<SseEvent | null>(null);
  const [resumeLoading, setResumeLoading] = useState(false);
  const [streaming, setStreaming] = useState(false);
  const [liveText, setLiveText] = useState("");
  const [report, setReport] = useState("");
  const [charts, setCharts] = useState<Array<{ task_id: string; path: string }>>([]);
  const [verificationPassed, setVerificationPassed] = useState(false);
  const [taskStatuses, setTaskStatuses] = useState<Record<string, string>>({});
  const [retryCounts, setRetryCounts] = useState<Record<string, number>>({});
  const [citation, setCitation] = useState<string | null>(null);
  const [error, setError] = useState("");

  const handleEvent = (event: SseEvent) => {
    setEvents((current) => [...current, event]);
    switch (event.type) {
      case "route_decided":
        setRoute(event.route_type);
        break;
      case "plan_created":
        setPlan(event.plan ?? []);
        break;
      case "token":
        setLiveText((current) => current + (event.content ?? ""));
        break;
      case "verification_status":
        setVerificationPassed(Boolean(event.passed));
        break;
      case "hitl_interrupt":
        setHitl(event);
        setStreaming(false);
        break;
      case "final_report":
        setReport(event.report ?? "");
        setCharts(event.chart_paths ?? []);
        setHitl(null);
        setStreaming(false);
        break;
      case "error":
        setError(event.message ?? event.error ?? "Unknown streaming error");
        setStreaming(false);
        break;
    }
  };

  const startChat = async (event: FormEvent) => {
    event.preventDefault();
    if (!question.trim() || streaming) return;
    const nextThread = `web_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
    setThreadId(nextThread);
    setEvents([]);
    setPlan([]);
    setRoute(undefined);
    setHitl(null);
    setReport("");
    setCharts([]);
    setLiveText("");
    setVerificationPassed(false);
    setTaskStatuses({});
    setRetryCounts({});
    setError("");
    setStreaming(true);
    try {
      await streamChat(nextThread, question.trim(), reviewMode, handleEvent);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
      setStreaming(false);
    }
  };

  const submitDecision = async (decision: Record<string, unknown>) => {
    if (!threadId || !hitl?.resume_token) return;
    setResumeLoading(true);
    setError("");
    try {
      const result = await resumeChat(threadId, hitl.resume_token, decision);
      if (result.pending_interrupt) {
        setHitl({
          type: "hitl_interrupt",
          resume_token: result.pending_interrupt.resume_token,
          payload: result.pending_interrupt.payload,
        });
      } else {
        setHitl(null);
        setReport(result.final_report);
        setCharts(result.chart_paths);
        setVerificationPassed(result.verification_mismatches.length === 0);
        setTaskStatuses(result.task_status);
        setRetryCounts(result.retry_counts);
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setResumeLoading(false);
    }
  };

  return (
    <div className="min-h-screen bg-mist">
      <header className="border-b border-slate-200 bg-ink text-white">
        <div className="mx-auto flex max-w-[1500px] items-center justify-between px-6 py-5">
          <div className="flex items-center gap-3">
            <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-teal-500 font-bold">IA</div>
            <div>
              <h1 className="text-lg font-semibold tracking-wide">InsightAgent</h1>
              <p className="text-xs text-slate-300">多源混合决策分析工作台</p>
            </div>
          </div>
          <div className="hidden items-center gap-2 text-xs text-slate-300 sm:flex">
            <span className="h-2 w-2 rounded-full bg-emerald-400" />
            MCP · LangGraph · Deterministic Verifier
          </div>
        </div>
      </header>

      <main className="mx-auto grid max-w-[1500px] gap-6 px-6 py-6 lg:grid-cols-[minmax(0,1fr)_320px]">
        <section className="min-w-0 space-y-5">
          <form onSubmit={startChat} className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
            <label htmlFor="question" className="text-sm font-semibold text-ink">
              提出决策问题
            </label>
            <textarea
              id="question"
              value={question}
              onChange={(event) => setQuestion(event.target.value)}
              className="mt-3 h-24 w-full resize-none rounded-xl border border-slate-200 bg-slate-50 p-4 text-sm leading-6 outline-none transition focus:border-teal-500 focus:bg-white"
              placeholder="例如：结合区域复盘和销售明细，解释毛利率变化并画出区域拆解图"
            />
            <div className="mt-3 flex flex-wrap items-center justify-between gap-3">
              <label className="flex items-center gap-2 text-xs text-slate-500">
                <input
                  type="checkbox"
                  checked={reviewMode}
                  onChange={(event) => setReviewMode(event.target.checked)}
                  className="accent-teal-600"
                />
                审校模式（强制触出口径确认 HITL）
              </label>
              <button
                type="submit"
                disabled={streaming || !question.trim()}
                className="rounded-xl bg-teal-600 px-5 py-2.5 text-sm font-semibold text-white transition hover:bg-teal-700 disabled:cursor-not-allowed disabled:opacity-50"
              >
                {streaming ? "分析中…" : "开始研判"}
              </button>
            </div>
          </form>

          {error && (
            <div className="rounded-xl border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
              {error}
            </div>
          )}

          {hitl && <HitlCard event={hitl} loading={resumeLoading} onSubmit={submitDecision} />}

          {liveText && !report && (
            <div className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
              <p className="mb-2 text-xs font-semibold uppercase tracking-[0.16em] text-teal-700">Streaming</p>
              <p className="whitespace-pre-wrap text-sm leading-6 text-slate-600">{liveText}</p>
            </div>
          )}

          {report ? (
            <div className="rounded-2xl border border-slate-200 bg-white p-6 shadow-sm sm:p-8">
              <div className="mb-6 flex flex-wrap items-center justify-between gap-3 border-b border-slate-100 pb-4">
                <div>
                  <p className="text-xs font-semibold uppercase tracking-[0.18em] text-teal-700">Decision Report</p>
                  <h2 className="mt-1 text-xl font-semibold text-ink">研判报告</h2>
                </div>
                <span className="rounded-full bg-slate-100 px-3 py-1 font-mono text-xs text-slate-500">
                  {threadId}
                </span>
              </div>
              <ReportView report={report} chartPaths={charts} onCitation={setCitation} />
            </div>
          ) : (
            <div className="rounded-2xl border border-dashed border-slate-300 bg-white/60 p-10 text-center">
              <p className="font-semibold text-slate-600">报告将在这里流式生成</p>
              <p className="mt-2 text-sm text-slate-400">
                路由、并发任务、HITL 确认与确定性核验状态会实时显示在右侧。
              </p>
            </div>
          )}
        </section>

        <DagProgress
          events={events}
          plan={plan}
          route={route}
          verificationPassed={verificationPassed}
          taskStatuses={taskStatuses}
          retryCounts={retryCounts}
        />
      </main>

      <CitationDrawer citation={citation} threadId={threadId} onClose={() => setCitation(null)} />
    </div>
  );
}
