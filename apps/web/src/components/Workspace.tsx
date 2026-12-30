import { useRef, useState } from "react";

const paths = {
  data: "M4 6c0-4 16-4 16 0s-16 4-16 0Zm0 0v12c0 4 16 4 16 0V6M4 12c0 4 16 4 16 0",
  plus: "M5 12h14M12 5v14",
  up: "M12 20V4m-7 7 7-7 7 7",
  fill: "M19 5 5 19m0-11v11h11",
  rotate: "M3 10a9 9 0 0 1 15-5l3 3m0-6v6h-6M21 14a9 9 0 0 1-15 5l-3-3m0 6v-6h6",
  close: "m6 6 12 12M6 18 18 6",
  bars: "M4 20V10h3v10zM11 20V4h3v16zM18 20v-7h3v7z",
  file: "M6 3h8l5 5v13H5V3zM14 3v6h5M9 13h6M9 17h4",
  layers: "m2 7 10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5",
  progress: "M3 12h4l3-8 4 16 3-8h4",
  check: "M4 12l5 5L20 6",
  stop: "M5 5h14v14H5z",
};

export function Icon({ name, size = 18 }: { name: keyof typeof paths; size?: number }) {
  return <svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" fill="none"
    stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
    <path d={paths[name]} />
  </svg>;
}

export function ScopeGuide() {
  const ref = useRef<HTMLDialogElement>(null);
  return (
    <>
      <button className="nav-link" type="button" onClick={() => ref.current?.showModal()}>
        <Icon name="data" size={16} />数据范围
      </button>
      <dialog ref={ref} aria-labelledby="scope-title" className="scope-guide"
        onClick={(event) => { if (event.target === event.currentTarget) ref.current?.close(); }}>
        <div>
          <div className="flex items-center justify-between">
            <h2 id="scope-title">示例使用的数据</h2>
            <button className="nav-link" aria-label="关闭数据范围" onClick={() => ref.current?.close()}>
              <Icon name="close" />
            </button>
          </div>
          <h3>经营数据 · AdventureWorks</h3>
          <p>可按订单日期、区域和产品查询销售、运费、折扣与成本。比较多个季度时，请写清时间范围和分组方式。</p>
          <h3>口径手册与经营复盘</h3>
          <p>手册说明业务指标的定义。区域复盘覆盖 2024 年第三季度至 2025 年第二季度，可与内部订单数据对照。</p>
          <h3>上市公司年报</h3>
          <p>知识库包含微软、苹果、亚马逊、英伟达、特斯拉和可口可乐的 2024 年报。可要求注明币种、单位和原文页码。</p>
          <p className="scope-note">以上为项目内置资料范围，实际可查内容取决于已导入的数据和检索服务。</p>
        </div>
      </dialog>
    </>
  );
}

function point(x: number, z: number) {
  const ridge = (cx: number, cz: number, width: number) =>
    Math.exp(-(((x - cx) / width) ** 2 + ((z - cz) / 0.38) ** 2));
  const y = 55 + 88 * z - 91 * ridge(0.64, 0.54, 0.143) - 43 * ridge(0.34, 0.24, 0.12)
    - 42 * ridge(0.88, 0.82, 0.146) + 5 * Math.sin(11 * x + 4 * z);
  return [x * 555 + z * 65, y + 14];
}

// Decorative wireframe, unrelated to any query results.
const lines = Array.from({ length: 43 }, (_, row) => {
  const points = Array.from({ length: 131 }, (_, col) =>
    point(col / 130, row / 42).map(n => n.toFixed(1)).join(","));
  return points.join(" ");
});

export function Welcome() {
  return (
    <section className="welcome">
      <div>
        <h1>今天想分析什么<span>？</span></h1>
        <p>从一条业务问题开始，查数据、读文档、追溯每个结论。</p>
      </div>
      <svg viewBox="0 0 620 165" aria-hidden="true" className="terrain">
        <defs>
          <linearGradient id="line-ink">
            <stop stopColor="#3459df" stopOpacity="0" />
            <stop offset=".27" stopColor="#6d8fff" />
            <stop offset=".68" stopColor="#224ee5" />
            <stop offset="1" stopColor="#668fff" stopOpacity="0" />
          </linearGradient>
          <pattern id="dots" width="14" height="14" patternUnits="userSpaceOnUse">
            <circle cx="2" cy="2" r=".85" fill="#6287ec" opacity=".32" />
          </pattern>
        </defs>
        <rect x="110" y="4" width="476" height="142" fill="url(#dots)" />
        {lines.map((points, i) => <polyline key={i} points={points} stroke="url(#line-ink)"
          strokeWidth={i % 7 === 0 ? 1.4 : .85} opacity={.36 + i / 70} fill="none" />)}
        {[[.34,.24],[.64,.54],[.86,.8]].map(([u,v], i) => {
          const [x,y] = point(u,v);
          return <g key={u} fill={i === 1 ? "#fc7350" : "#2e57df"}>
            <path d={`M${x} ${y}V150`} stroke="currentColor" strokeDasharray="2 4" opacity=".36"/>
            <circle cx={x} cy={y} r="8" opacity=".16"/>
            <circle cx={x} cy={y} r="4" stroke="white" strokeWidth="1.4"/>
          </g>;
        })}
      </svg>
    </section>
  );
}

const categories = ["综合分析", "数据查询", "文档查阅"] as const;
const icons = ["layers", "bars", "file"] as const;
const examples: [number, string, string][] = [
  [0, "季度毛利复盘", "先查阅口径手册，再计算 2024Q3 的财务毛利率，并结合区域复盘解释变化。"],
  [1, "畅销产品排行", "按净销售额列出 2024 年第四季度排名前五的产品，给出产品名称、所属品类和净销售额。"],
  [2, "微软财报速查", "微软 2024 财年的总收入是多少？请从年报表格中提取精确值，以百万美元为单位并注明页码。"],
  [1, "订单运费率", "计算全部订单的运费率，分母为净销售额。"],
  [2, "客户口径对照", "查阅集团经营指标口径手册，比较活跃客户的 30 天与 90 天口径，列出定义和出处。"],
  [0, "区域销售对比", "结合 2025Q1 区域复盘与销售明细，按区域对比净销售额和订单数，用柱状图展示差异。"],
  [2, "亚马逊业务拆解", "查阅亚马逊 2024 年报，列出 AWS 分部的净销售额和上年同期值，注明单位和页码。"],
  [0, "促销补贴分析", "先查阅口径手册确认促销补贴的定义，再计算 2024Q4 的促销补贴，并结合区域复盘解释变化。"],
  [1, "客户复购情况", "统计 2024 年有下单记录的客户数，其中至少下单两次的客户有多少？占比是多少？"],
  [0, "月度订单趋势", "结合 2025Q2 经营复盘，按月统计该季度的订单数，绘制折线图并说明变化。"],
  [1, "管理调整后毛利率", "按历史成本计算 2025 年第一季度的管理调整后毛利率。"],
  [2, "季度订单记录", "2024Q4 区域复盘报告记录了多少订单？请给出报告名称和对应页码。"],
];

export function Examples({ onPick, question }: { onPick: (text: string) => void; question: string }) {
  const [category, setCategory] = useState(-1);
  const [page, setPage] = useState(0);
  const items = category === -1 ? examples.slice(page * 6, page * 6 + 6)
    : examples.filter(([type]) => type === category);
  return (
    <section className="examples" aria-labelledby="example-heading">
      <div className="example-header">
        <h2 id="example-heading">提问示例</h2>
        <div className="filters" role="group" aria-label="示例类别">
          {["全部", ...categories].map((name, index) =>
            <button key={name} type="button" aria-pressed={category === index - 1}
              onClick={() => { setCategory(index - 1); setPage(0); }}>{name}</button>)}
        </div>
        {category === -1 && <button type="button" className="nav-link shuffle"
          onClick={() => setPage(1 - page)}><Icon name="rotate" size={15}/>换一组</button>}
      </div>
      <div className="example-grid">
        {items.map(([type, title, text]) => (
          <button className={`example kind-${type}`} key={title} type="button"
            aria-pressed={text === question} onClick={() => onPick(text)}>
            <span className="example-name">
              <span className="tile-icon"><Icon name={icons[type]} size={17} /></span>
              <strong>{title}</strong>
              <span className="example-action"><Icon name={text === question ? "check" : "fill"} size={17}/></span>
            </span>
            <span className="example-body">{text}</span>
          </button>
        ))}
      </div>
    </section>
  );
}
