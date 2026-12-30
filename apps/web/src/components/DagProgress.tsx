import type { PlanTask, SseEvent } from "../types";

const nodeLabels: Record<string, string> = {
  router: "意图路由",
  planner: "任务规划",
  hitl_plan: "口径确认",
  dispatcher: "并发调度",
  doc_direct: "文档检索",
  sql_direct: "数据查询",
  doc_worker: "文档检索",
  sql_worker: "数据查询",
  sandbox_worker: "沙箱计算",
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
  completed?: boolean;
  pending: boolean;
  incomplete: boolean;
  taskStatuses?: Record<string, string>;
  retryCounts?: Record<string, number>;
}

export function DagProgress({
  events,
  plan,
  route,
  verificationPassed,
  completed = false,
  pending,
  incomplete,
  taskStatuses = {},
  retryCounts = {},
}: Props) {
  const routes = {
    rag_only: "文档查阅", sql_only: "数据查询", hybrid_analysis: "综合分析", refusal: "请求未执行",
  };
  const statuses: Record<string, string> = {
    completed: "已完成", pending: "等待中", running: "进行中", failed: "失败",
    skipped: "已跳过", blocked_by_dependency: "上游任务未完成", awaiting_hitl: "等待确认",
  };
  const nodes = new Map<string, { name: string; done: boolean }>();
  for (const event of events) {
    if (event.node && (event.type === "node_start" || event.type === "node_end")) {
      nodes.set(event.node, { name: nodeLabels[event.node] ?? event.node, done: event.type === "node_end" });
    }
  }
  const outcome = route === "refusal" ? "未执行分析"
    : incomplete ? "缺少计算结果"
    : verificationPassed ? "数值核验通过" : "结果待核对";

  return (
    <aside className="progress-panel">
      <div className="flex items-center justify-between">
        <h2>执行进度</h2><span>{route ? routes[route] : "连接中"}</span>
      </div>
      <ol>
        {Array.from(nodes.entries()).map(([key, node]) => (
          <li key={key}>
            <i className={node.done ? "ran" : ""} />{node.name}
            <small>{node.done ? "已运行" : completed ? "已结束" : pending ? "等待确认" : "进行中"}</small>
          </li>
        ))}
      </ol>
      <div role="status" className={completed && !verificationPassed ? "notice" : "summary"}>
        {completed ? outcome : pending ? "等待你的确认" : "分析进行中…"}
      </div>
      {plan.length > 0 && (
        <section>
          <h3>执行计划 · {plan.length} 步</h3>
          {plan.map(task => {
            const status = taskStatuses[task.id];
            const retries = retryCounts[task.id] ?? 0;
            return <div key={task.id}>
              <strong>{task.id} · {{doc: "查阅文档", sql: "查询数据", sandbox: "沙箱计算"}[task.tool_type]}</strong>
              <small>{statuses[status] ?? (completed ? "未返回状态" : "等待中")}
                {retries > 0 && ` · 重试 ${retries} 次`}</small>
              <p>{task.description}</p>
            </div>;
          })}
        </section>
      )}
    </aside>
  );
}
