import { useRef, useState, type FormEvent } from "react";
import { cancelChat, resumeChat, streamChat } from "./api";
import { CitationDrawer } from "./components/CitationDrawer";
import { DagProgress } from "./components/DagProgress";
import { HitlCard } from "./components/HitlCard";
import { KpiSummary } from "./components/KpiSummary";
import { ReportView } from "./components/ReportView";
import { TracePanel } from "./components/TracePanel";
import type { PlanTask, RouteType, SseEvent } from "./types";

import { Examples, Icon, ScopeGuide, Welcome } from "./components/Workspace";

function runError(message: string) {
  if (/model not found/i.test(message)) return "当前配置的聊天模型不可用，请检查服务端开放的模型名称。";
  if (/failed to fetch|stream request failed|networkerror/i.test(message)) {
    return "无法连接分析服务，请检查后端是否已启动。问题已保留，可以重新提交。";
  }
  return message;
}

export default function App() {
  const [question, setQuestion] = useState("");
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
  const [citations, setCitations] = useState<Array<Record<string, unknown>>>([]);
  const [calcResults, setCalcResults] = useState<Array<Record<string, unknown>>>([]);
  const [verificationPassed, setVerificationPassed] = useState(false);
  const [taskStatuses, setTaskStatuses] = useState<Record<string, string>>({});
  const [retryCounts, setRetryCounts] = useState<Record<string, number>>({});
  const [citation, setCitation] = useState<string | null>(null);
  const [traceOpen, setTraceOpen] = useState(false);
  const [mobileProgressOpen, setMobileProgressOpen] = useState(false);
  const [error, setError] = useState("");
  const abortRef = useRef<AbortController | null>(null);

  const inputRef = useRef<HTMLTextAreaElement>(null);
  const busy = streaming || resumeLoading;
  const home = !report && !hitl && !busy;
  const incomplete = /数据任务未完成|无法生成可靠结论/.test(report);
  const passed = verificationPassed && !incomplete && route !== "refusal";
  const fillQuestion = (value: string) => {
    setQuestion(value);
    setError("");
    requestAnimationFrame(() => {
      const input = inputRef.current;
      input?.focus({ preventScroll: true });
      input?.setSelectionRange(value.length, value.length);
      input?.scrollIntoView({ block: "center", behavior: "smooth" });
    });
  };
  const newAnalysis = (value = "") => {
    setReport("");
    setThreadId(null);
    setTraceOpen(false);
    setCitation(null);
    setMobileProgressOpen(false);
    setLiveText("");
    setHitl(null);
    fillQuestion(value);
  };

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
      case "node_end": {
        const output = event.output ?? {};
        const statuses = output.task_status as Record<string, string> | undefined;
        const counts = output.retry_counts as Record<string, number> | undefined;
        if (statuses) {
          setTaskStatuses((current) => ({ ...current, ...statuses }));
        }
        if (counts) {
          setRetryCounts((current) => ({ ...current, ...counts }));
        }
        break;
      }
      case "final_report":
        setReport(event.report ?? "");
        if (event.verification_mismatches?.length) setVerificationPassed(false);
        setCharts(event.chart_paths ?? []);
        setCitations(event.citations ?? []);
        setCalcResults(event.calc_results_json ?? []);
        setTaskStatuses((current) => ({ ...current, ...(event.task_status ?? {}) }));
        setRetryCounts((current) => ({ ...current, ...(event.retry_counts ?? {}) }));
        setHitl(null);
        setStreaming(false);
        break;
      case "done":
        setTaskStatuses((current) => ({ ...current, ...(event.task_status ?? {}) }));
        setRetryCounts((current) => ({ ...current, ...(event.retry_counts ?? {}) }));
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
    if (!question.trim() || busy || hitl) return;
    const nextThread = `web_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
    window.scrollTo(0, 0);
    setThreadId(nextThread);
    setEvents([]);
    setPlan([]);
    setRoute(undefined);
    setHitl(null);
    setReport("");
    setCharts([]);
    setCitations([]);
    setCalcResults([]);
    setLiveText("");
    setVerificationPassed(false);
    setTaskStatuses({});
    setRetryCounts({});
    setTraceOpen(false);
    setError("");
    setStreaming(true);
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      let finished = false;
      await streamChat(nextThread, question.trim(), reviewMode, (frame) => {
        if (controller.signal.aborted || abortRef.current !== controller) return;
        if (["final_report", "hitl_interrupt", "error"].includes(frame.type)) finished = true;
        handleEvent(frame);
      }, controller.signal);
      if (!finished && !controller.signal.aborted) {
        setError("分析连接已中断，未收到完整报告。请稍后重试。");
      }
    } catch (cause) {
      if (!controller.signal.aborted) {
        setError(cause instanceof Error ? cause.message : String(cause));
      }
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
        setStreaming(false);
      }
    }
  };

  const cancelRun = () => {
    abortRef.current?.abort();
    if (threadId) {
      void cancelChat(threadId).catch(() => undefined);
    }
    setStreaming(false);
    setMobileProgressOpen(false);
    setError("已停止本次分析，问题内容已保留。");
  };

  const downloadMarkdown = () => {
    const blob = new Blob([report], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = `InsightAgent_${threadId ?? "report"}.md`;
    anchor.click();
    URL.revokeObjectURL(url);
  };

  const submitDecision = async (decision: Record<string, unknown>) => {
    if (!threadId || !hitl?.resume_token) return;
    setResumeLoading(true);
    setError("");
    try {
      const result = await resumeChat(threadId, hitl.resume_token, decision);
      if (Array.isArray(decision.plan)) setPlan(decision.plan as PlanTask[]);
      if (result.pending_interrupt) {
        setHitl({
          type: "hitl_interrupt",
          resume_token: result.pending_interrupt.resume_token,
          payload: result.pending_interrupt.payload,
        });
      } else {
        setHitl(null);
        if (decision.action === "cancel" && hitl.payload?.type === "plan_confirmation") {
          newAnalysis(question);
          return;
        }
        if (!result.final_report) setError("任务已结束，未生成可用报告。");
        setReport(result.final_report);
        setCharts(result.chart_paths);
        setCitations(result.citations);
        setCalcResults(result.calc_results_json);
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
    <div className="workspace">
      <header className="masthead no-print">
        <div className="mast-inner">
          <div className="brand">
            <svg viewBox="0 0 36 36" width="34" height="34" aria-hidden="true">
              <path fill="#224ceb" d="M2 24 9 20V10l9-5v20L2 34Z"/>
              <path fill="#729aff" d="M20 4 28 0v21l-8 4Z"/>
              <path fill="#103abe" d="M11 32 34 19v8L22 34H11Z"/>
            </svg>
            InsightAgent<span>数据分析工作台</span>
          </div>
          <nav>
            <ScopeGuide />
            {!home && <button className="nav-link lg:hidden" onClick={() => setMobileProgressOpen(true)}>
              <Icon name="progress" size={16}/>进度
            </button>}
            {!home && !busy && !hitl && <button className="nav-link new-run" onClick={() => newAnalysis()}>
              <Icon name="plus" size={16}/>新分析
            </button>}
          </nav>
        </div>
      </header>

      <main className={home ? "landing" : "results"}>
        <section className="min-w-0">
          {home ? (
            <>
              <Welcome />
              <form className="composer" onSubmit={startChat}>
                <textarea ref={inputRef} id="question" maxLength={8000} aria-label="分析问题"
                  rows={3} placeholder="输入问题，或选择下方示例后编辑…"
                  value={question} onChange={(event) => setQuestion(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)
                      && !event.nativeEvent.isComposing && !event.repeat) {
                      event.preventDefault();
                      event.currentTarget.form?.requestSubmit();
                    }
                  }} />
                <div className="composer-controls">
                  <label className="review-switch" title="复杂分析会先展示执行计划，确认后再运行">
                    <input type="checkbox" checked={reviewMode}
                      onChange={(event) => setReviewMode(event.target.checked)}/>
                    <span aria-hidden="true" />综合分析前确认计划
                  </label>
                  <div className="flex items-center gap-3">
                    {question && <button type="button" className="nav-link clear" onClick={() => fillQuestion("")}>清空</button>}
                    <kbd>{navigator.platform.includes("Mac") ? "⌘" : "Ctrl"} + Enter</kbd>
                    <button type="submit" className="primary" disabled={!question.trim()}>
                      开始分析<Icon name="up" size={17}/>
                    </button>
                  </div>
                </div>
              </form>
            </>
          ) : (
            <div className="run-question no-print">
              <div><span>{hitl ? "等待确认" : busy ? "正在分析" : "分析问题"}</span>
                <p>{question}</p></div>
              {streaming ? <button className="nav-link" onClick={cancelRun}>
                <Icon name="stop" size={15}/>停止分析
              </button> : !hitl && <button className="nav-link" onClick={() => newAnalysis(question)}>
                修改问题
              </button>}
            </div>
          )}

          {error && (
            <div className="no-print flex items-center justify-between gap-3 rounded-xl border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
              <span role="alert" className="break-all">{runError(error)}</span>
              <button
                type="button"
                onClick={() => setError("")}
                className="shrink-0 rounded-full bg-white/70 px-2 py-1 text-xs text-red-600"
              >
                关闭
              </button>
            </div>
          )}

          {home && <Examples question={question} onPick={fillQuestion}/>}
          {hitl && <div className="no-print"><HitlCard event={hitl} loading={resumeLoading} onSubmit={submitDecision} /></div>}

          {busy && liveText && !report && (
            <div className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
              <p className="mb-2 text-xs font-semibold uppercase tracking-[0.16em] text-teal-700">Streaming</p>
              <p className="whitespace-pre-wrap text-sm leading-6 text-slate-600">{liveText}</p>
            </div>
          )}

          {report && (
            <div className="print-report rounded-2xl border border-slate-200 bg-white p-6 shadow-sm sm:p-8">
              <div className="mb-6 flex flex-wrap items-center justify-between gap-3 border-b border-slate-100 pb-4">
                <div>
                  <p className="text-xs font-semibold uppercase tracking-[0.18em] text-teal-700">Analysis Report</p>
                  <h2 className="mt-1 text-xl font-semibold text-ink">{incomplete ? "任务未完成" : route === "refusal" ? "请求未执行" : "分析报告"}</h2>
                </div>
                <div className="no-print flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    onClick={downloadMarkdown}
                    className="rounded-full border border-slate-200 px-3 py-1 text-xs text-slate-500 transition hover:border-teal-300 hover:text-teal-700"
                  >
                    导出 Markdown
                  </button>
                  <button
                    type="button"
                    onClick={() => window.print()}
                    className="rounded-full border border-slate-200 px-3 py-1 text-xs text-slate-500 transition hover:border-teal-300 hover:text-teal-700"
                  >
                    打印 / 存 PDF
                  </button>
                  <button
                    type="button"
                    onClick={() => setTraceOpen((current) => !current)}
                    className="rounded-full border border-slate-200 px-3 py-1 text-xs text-slate-500 transition hover:border-teal-300 hover:text-teal-700"
                  >
                    {traceOpen ? "收起执行溯源" : "查看 SQL 与指标明细"}
                  </button>
                  {traceOpen && <span className="break-all font-mono text-xs text-slate-500">{threadId}</span>}
                </div>
              </div>
              {passed && <KpiSummary metrics={calcResults} />}
              <TracePanel threadId={threadId} open={traceOpen} onClose={() => setTraceOpen(false)} />
              <ReportView
                report={report}
                chartPaths={charts}
                citations={citations}
                onCitation={setCitation}
              />
            </div>
          )}
          {busy && !hitl && !report && (
            <div role="status" className="run-wait">
              <span className="pulse" />
              {route === "sql_only" ? "正在查询经营数据" : route === "rag_only" ? "正在检索文档" : "正在处理分析请求"}
            </div>
          )}
        </section>

        {!home && <div className="hidden lg:block">
          <DagProgress
            events={events}
            plan={plan}
            route={route}
            verificationPassed={passed}
            pending={Boolean(hitl)}
            incomplete={incomplete}
            completed={Boolean(report)}
            taskStatuses={taskStatuses}
            retryCounts={retryCounts}
          />
        </div>}
      </main>

      {!home && mobileProgressOpen && (
        <div
          className="no-print fixed inset-0 z-50 flex justify-end bg-slate-950/35 lg:hidden"
          onClick={() => setMobileProgressOpen(false)}
        >
          <aside
            className="h-full w-[min(360px,92vw)] overflow-y-auto bg-mist p-4 shadow-2xl"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="mb-3 flex items-center justify-between">
              <span className="text-sm font-semibold text-ink">执行进度</span>
              <button
                type="button"
                onClick={() => setMobileProgressOpen(false)}
                className="flex h-9 w-9 items-center justify-center rounded-full bg-white text-slate-500 shadow-sm"
                aria-label="关闭执行进度"
              >
                ×
              </button>
            </div>
            <DagProgress
              events={events}
              plan={plan}
              route={route}
              verificationPassed={passed}
            pending={Boolean(hitl)}
            incomplete={incomplete}
              completed={Boolean(report)}
              taskStatuses={taskStatuses}
              retryCounts={retryCounts}
            />
          </aside>
        </div>
      )}

      <CitationDrawer citation={citation} threadId={threadId} onClose={() => setCitation(null)} />
    </div>
  );
}
