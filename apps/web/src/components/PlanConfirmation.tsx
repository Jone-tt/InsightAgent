import { useEffect, useState } from "react";
import type { PlanTask } from "../types";

interface Props {
  plan: PlanTask[];
  onChange: (plan: PlanTask[]) => void;
  onValidityChange: (valid: boolean) => void;
}

const toolMeta: Record<
  PlanTask["tool_type"],
  { label: string; className: string }
> = {
  doc: { label: "文档检索", className: "bg-sky-50 text-sky-700 border-sky-200" },
  sql: { label: "SQL 取数", className: "bg-indigo-50 text-indigo-700 border-indigo-200" },
  sandbox: { label: "沙箱分析", className: "bg-teal-50 text-teal-700 border-teal-200" },
};

function validatePlan(value: unknown): asserts value is PlanTask[] {
  if (!Array.isArray(value) || !value.length || value.length > 20) {
    throw new Error("执行计划需包含 1 到 20 个步骤");
  }
  const ids = new Set<string>();
  for (const task of value) {
    if (typeof task?.id !== "string" || !/^[a-zA-Z0-9_-]{1,64}$/.test(task.id) || ids.has(task.id)) {
      throw new Error("步骤 ID 缺失、重复或格式错误");
    }
    ids.add(task.id);
    if (!["sql", "doc", "sandbox"].includes(task.tool_type) ||
        typeof task.description !== "string" || !task.description.trim() ||
        task.description.length > 4000 || !Array.isArray(task.deps)) {
      throw new Error("请检查步骤类型、描述和依赖列表");
    }
  }
  const pending = new Set(ids);
  while (pending.size) {
    const count = pending.size;
    for (const task of value) {
      if (task.deps.every((dep: string) => ids.has(dep) && !pending.has(dep))) {
        pending.delete(task.id);
      }
    }
    if (pending.size === count) throw new Error("步骤有循环依赖或引用了不存在的步骤");
  }
}

export function PlanConfirmation({ plan, onChange, onValidityChange }: Props) {
  const [jsonText, setJsonText] = useState(() => JSON.stringify(plan, null, 2));
  const [jsonError, setJsonError] = useState("");

  useEffect(() => {
    setJsonText(JSON.stringify(plan, null, 2));
    setJsonError("");
  }, [plan]);

  const updateDescription = (id: string, description: string) => {
    onValidityChange(true);
    onChange(plan.map((task) => (task.id === id ? { ...task, description } : task)));
  };

  const updateJson = (value: string) => {
    setJsonText(value);
    try {
      const parsed = JSON.parse(value);
      validatePlan(parsed);
      onValidityChange(true);
      onChange(parsed as PlanTask[]);
      setJsonError("");
    } catch (error) {
      onValidityChange(false);
      setJsonError(error instanceof Error ? error.message : "JSON 格式错误");
    }
  };

  return (
    <div className="space-y-4">
      <div className="rounded-xl border border-amber-200 bg-white p-4">
        <div className="mb-3 flex items-center justify-between">
          <div>
            <p className="text-sm font-semibold text-ink">执行步骤</p>
            <p className="mt-1 text-xs text-slate-500">可直接修改任务描述，JSON 将自动同步。</p>
          </div>
          <span className="rounded-full bg-slate-100 px-2.5 py-1 text-xs text-slate-500">
            {plan.length} 步
          </span>
        </div>
        <div className="space-y-2">
          {plan.map((task, index) => {
            const meta = toolMeta[task.tool_type];
            return (
              <div
                key={task.id}
                className="grid grid-cols-[28px_auto_minmax(0,1fr)] items-start gap-3 rounded-xl border border-slate-200 p-3"
              >
                <span className="flex h-7 w-7 items-center justify-center rounded-full bg-slate-900 text-xs font-bold text-white">
                  {index + 1}
                </span>
                <span
                  className={`mt-0.5 rounded-md border px-2 py-1 text-[11px] font-semibold ${meta.className}`}
                >
                  {meta.label}
                </span>
                <div className="min-w-0">
                  <div className="mb-1 flex flex-wrap break-all items-center gap-2 text-[11px] text-slate-400">
                    <span className="font-mono font-semibold text-slate-500">{task.id}</span>
                    {task.fiscal_period && task.fiscal_period !== "null" && <span>{task.fiscal_period}</span>}
                    {task.deps.length > 0 && <span>依赖 {task.deps.join(", ")}</span>}
                  </div>
                  <textarea
                    maxLength={4000}
                    disabled={!!jsonError}
                    value={task.description}
                    onChange={(event) => updateDescription(task.id, event.target.value)}
                    className="min-h-[58px] w-full resize-y rounded-lg border border-transparent bg-slate-50 p-2 text-sm leading-6 text-slate-700 outline-none transition focus:border-teal-400 focus:bg-white"
                  />
                </div>
              </div>
            );
          })}
        </div>
      </div>

      <details className="rounded-xl border border-amber-200 bg-white p-4">
        <summary className="cursor-pointer text-sm font-semibold text-slate-700">
          高级调试：查看 / 编辑原始 DAG JSON
        </summary>
        <textarea
          className="mt-3 h-52 w-full rounded-lg border border-slate-200 p-3 font-mono text-xs leading-5"
          value={jsonText}
          onChange={(event) => updateJson(event.target.value)}
          spellCheck={false}
        />
        {jsonError && <p className="mt-2 text-xs text-red-600">{jsonError}</p>}
      </details>
    </div>
  );
}
