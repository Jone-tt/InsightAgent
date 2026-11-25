import type { PlanTask, SseEvent } from "../types";

const stageLabels = ["路由", "规划", "检索 / 取数", "沙箱计算", "确定性核验"];
const nodeLabels: Record<string, string> = {
  router: "意图路由",
  planner: "任务规划",
  hitl_plan: "口径确认",
  dispatcher: "并发调度",
  doc_direct: "文档检索",
  sql_direct: "数据查询",
  doc_worker: "文档 Worker",
  sql_worker: "SQL Worker",
  sandbox_worker: "沙箱 Worker",
  synthesize: "报告合成",
  verifier: "数值核验",
  patcher: "局部修订",
  degrade: "降级输出",
};

interface Props {
  events: SseEvent[];
  plan: PlanTask[];
  route?: SseEvent["route_type"];
  verificationPassed?: boolean;
  taskStatuses?: Record<string, string>;
  retryCounts?: Record<string, number>;
}

export function DagProgress({
  events,
  plan,
  route,
  verificationPassed,
  taskStatuses: externalStatuses = {},
  retryCounts: externalRetries = {},
}: Props) {
  const taskStatuses = new Map<string, string>(Object.entries(externalStatuses));
  const retries = new Map<string, number>(Object.entries(externalRetries));
  let activeNode = "";
  let sandboxRetries = 0;

  for (const event of events) {
    if (event.type === "node_start" && event.node) activeNode = event.node;
    if (event.type === "node_end") {
      const output = event.output ?? {};
      const statuses = output.task_status as Record<string, string> | undefined;
      const counts = output.retry_counts as Record<string, number> | undefined;
      if (statuses) Object.entries(statuses).forEach(([id, status]) => taskStatuses.set(id, status));
      if (counts) {
        Object.entries(counts).forEach(([id, count]) => retries.set(id, count));
        sandboxRetries = Math.max(sandboxRetries, ...Object.values(counts));
      }
    }
  }

  const stageIndex = verificationPassed
    ? 4
    : activeNode === "verifier" || activeNode === "patcher"
      ? 4
      : activeNode.includes("sandbox")
        ? 3
        : activeNode.includes("worker") || activeNode.includes("direct")
          ? 2
          : activeNode === "planner" || activeNode === "dispatcher"
            ? 1
            : 0;

  return (
    <aside className="space-y-5">
      <div className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
        <div className="mb-5 flex items-center justify-between">
          <div>
            <p className="text-xs font-semibold uppercase tracking-[0.18em] text-teal-700">Live DAG</p>
            <h2 className="mt-1 text-lg font-semibold text-ink">实时执行轨迹</h2>
          </div>
          <span className="flex h-9 w-9 items-center justify-center rounded-full bg-teal-50 text-sm font-bold text-teal-700">
            {plan.length || "—"}
          </span>
        </div>

        <ol className="space-y-3">
          {stageLabels.map((label, index) => {
            const complete = index < stageIndex || (index === 4 && verificationPassed);
            const active = index === stageIndex && !verificationPassed;
            return (
              <li key={label} className="flex items-center gap-3">
                <span
                  className={`flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-xs font-bold ${
                    complete
                      ? "bg-teal-600 text-white"
                      : active
                        ? "animate-pulse bg-amber-400 text-white"
                        : "bg-slate-100 text-slate-400"
                  }`}
                >
                  {complete ? "✓" : index + 1}
                </span>
                <span className={`text-sm ${active ? "font-semibold text-ink" : "text-slate-500"}`}>
                  {label}
                </span>
              </li>
            );
          })}
        </ol>

        <div className="mt-5 rounded-xl bg-slate-50 p-3 text-xs text-slate-500">
          {activeNode ? (
            <>
              当前节点：<span className="font-semibold text-slate-700">{nodeLabels[activeNode] ?? activeNode}</span>
            </>
          ) : (
            "等待任务启动"
          )}
          {route && <div className="mt-1">路由：{route}</div>}
          {sandboxRetries > 0 && <div className="mt-1">自愈重试：{sandboxRetries}</div>}
        </div>
      </div>

      <div
        className={`rounded-2xl border p-5 ${
          verificationPassed
            ? "border-emerald-200 bg-emerald-50"
            : "border-slate-200 bg-white"
        }`}
      >
        <p className="text-xs font-semibold uppercase tracking-[0.18em] text-slate-400">Verifier</p>
        <div className="mt-2 flex items-center gap-2">
          <span
            className={`flex h-8 w-8 items-center justify-center rounded-full ${
              verificationPassed ? "bg-emerald-600 text-white" : "bg-slate-200 text-slate-500"
            }`}
          >
            {verificationPassed ? "✓" : "…"}
          </span>
          <span className="font-semibold text-ink">
            {verificationPassed ? "确定性数值核验通过" : "等待确定性核验"}
          </span>
        </div>
      </div>

      {plan.length > 0 && (
        <div className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
          <h3 className="mb-3 text-sm font-semibold text-ink">任务清单</h3>
          <div className="space-y-2">
            {plan.map((task) => (
              <div key={task.id} className="rounded-lg border border-slate-100 p-3">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-mono text-xs font-bold text-teal-700">{task.id}</span>
                  <span className="text-[11px] text-slate-400">{task.tool_type}</span>
                </div>
                <p className="mt-1 line-clamp-2 text-xs text-slate-600">{task.description}</p>
                <p className="mt-1 text-[11px] text-slate-400">
                  {taskStatuses.get(task.id) ?? "pending"}
                  {(retries.get(task.id) ?? 0) > 0 ? ` · retry ${retries.get(task.id)}` : ""}
                </p>
              </div>
            ))}
          </div>
        </div>
      )}
    </aside>
  );
}
