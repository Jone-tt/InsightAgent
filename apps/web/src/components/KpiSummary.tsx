interface Props {
  metrics: Array<Record<string, unknown>>;
}

const metricNames: Record<string, string> = {
  finance_margin: "财务毛利率", adjusted_margin: "管理调整后毛利率",
  freight_rate: "运费率", net_sales: "净销售额", orders: "订单数",
  customers: "客户数", promo_discount: "促销补贴", freight: "运费",
};

function metricLabel(item: Record<string, unknown>) {
  const metric = String(item.metric ?? item.id);
  const entity = String(item.entity ?? "");
  const period = String(item.period ?? "");
  return [
    /^(direct_sql|unknown|T\d+)$/i.test(entity) ? "" : entity,
    period === "unknown" ? "" : period,
    metricNames[metric] ?? metric,
  ].filter(Boolean).join(" · ");
}

function formatValue(value: unknown, unit: unknown): string {
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return "—";
  const normalizedUnit = String(unit ?? "raw");
  if (normalizedUnit === "ratio") {
    return `${(numeric * 100).toLocaleString("zh-CN", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    })}%`;
  }
  if (normalizedUnit === "pct_point") {
    return `${numeric.toLocaleString("zh-CN", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    })} pp`;
  }
  return numeric.toLocaleString("zh-CN", {
    minimumFractionDigits: normalizedUnit === "currency" ? 2 : 0,
    maximumFractionDigits: 2,
  });
}

function metricScore(item: Record<string, unknown>): number {
  const unit = String(item.unit ?? "raw");
  const entity = String(item.entity ?? "");
  const metric = String(item.metric ?? "").toLowerCase();
  let score = 0;
  if (unit === "currency" || unit === "ratio" || unit === "pct_point") score += 40;
  if (
    entity
    && !["direct_sql", "unknown", "overall"].includes(entity.toLowerCase())
    && !/^(?:t\d+|task[_-]?)/i.test(entity)
  ) {
    score += 20;
  }
  if (/(total|sales|amount|margin|rate|订单|销售额|毛利率|运费|成本|收入)/i.test(metric)) score += 15;
  return score;
}

export function KpiSummary({ metrics }: Props) {
  const candidates = metrics
    .filter((item) => /^M\d+$/.test(String(item.id ?? "")) && item.value !== null && item.value !== undefined)
    .sort((left, right) => metricScore(right) - metricScore(left));
  const seen = new Set<string>();
  const selected = candidates.filter((item) => {
    const key = `${item.period ?? ""}|${item.entity ?? ""}|${item.metric ?? ""}|${item.value ?? ""}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  }).slice(0, 4);

  if (selected.length === 0) return null;

  return (
    <div className="mb-6 grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
      {selected.map((item) => (
        <div
          key={String(item.id)}
          className="rounded-xl border border-slate-200 bg-gradient-to-br from-slate-50 to-white px-4 py-3 shadow-sm"
        >
          <p className="truncate text-[11px] font-medium text-slate-500">
            {metricLabel(item)}
          </p>
          <p className="mt-1.5 text-xl font-semibold tracking-tight text-ink">
            {formatValue(item.value, item.unit)}
          </p>
          <p className="mt-1 font-mono text-[10px] text-teal-700">[{String(item.id)}]</p>
        </div>
      ))}
    </div>
  );
}
