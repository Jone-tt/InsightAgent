export function formatDocCitation(
  citation: string,
  docTitles: Record<string, string> = {},
): string {
  const match = citation.match(/^Doc#(.+)-P(\d+)$/);
  if (!match) return citation;
  const [, docId, page] = match;
  const title = docTitles[docId] ?? "";
  let label = "Doc";

  if (title.includes("口径手册")) {
    label = "口径手册";
  } else {
    const quarter = title.match(/20\d{2}Q[1-4]/)?.[0];
    if (quarter && (title.includes("复盘") || title.includes("区域经营"))) {
      label = `${quarter}复盘`;
    } else if (title.includes("年报")) {
      const company = title.split(/[_\-]/)[0]?.trim();
      label = company ? `${company}年报` : "年报";
    }
  }

  return `[${label} · P${page}]`;
}
