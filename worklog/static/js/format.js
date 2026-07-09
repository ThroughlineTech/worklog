// Small formatting helpers shared by every page. No dependencies, no Intl exotica beyond what
// every evergreen browser ships.

export function compactNumber(n) {
  if (n === null || n === undefined) return "-";
  const abs = Math.abs(n);
  if (abs >= 1_000_000) return (n / 1_000_000).toFixed(1).replace(/\.0$/, "") + "M";
  if (abs >= 1_000) return (n / 1_000).toFixed(1).replace(/\.0$/, "") + "K";
  return String(Math.round(n * 10) / 10);
}

export function hoursFmt(h) {
  if (h === null || h === undefined) return "-";
  return `${(Math.round(h * 10) / 10).toLocaleString()}h`;
}

export function pct(x) {
  if (x === null || x === undefined) return "-";
  return `${Math.round(x * 100)}%`;
}

// ISO week label to match worklog.query._bucket_label's Python implementation exactly
// (date.isocalendar()): 'YYYY-Www'. Re-implemented here because the /api/timeline endpoint is
// day-granularity only and the Gantt's week/month zoom re-buckets client-side (see
// worklog/query.py's timeline() docstring: "the web UI's Gantt zoom ... re-buckets
// client-side").
export function isoWeekLabel(dateStr) {
  // dateStr: 'YYYY-MM-DD' (UTC-less calendar date, treat as a plain date - no timezone math,
  // mirroring Python's date.fromisoformat which is also timezone-naive).
  const [y, m, d] = dateStr.split("-").map(Number);
  const date = new Date(Date.UTC(y, m - 1, d));
  // ISO-8601: Thursday of this week decides the week-year.
  const dayNum = (date.getUTCDay() + 6) % 7; // Mon=0..Sun=6
  date.setUTCDate(date.getUTCDate() - dayNum + 3);
  const isoYear = date.getUTCFullYear();
  const jan4 = new Date(Date.UTC(isoYear, 0, 4));
  const jan4DayNum = (jan4.getUTCDay() + 6) % 7;
  const week1Monday = new Date(jan4);
  week1Monday.setUTCDate(jan4.getUTCDate() - jan4DayNum);
  const weekNum = Math.round((date - week1Monday) / (7 * 86400000)) + 1;
  return `${isoYear}-W${String(weekNum).padStart(2, "0")}`;
}

export function monthLabel(dateStr) {
  return dateStr.slice(0, 7);
}

// Re-bucket a 'day' label to 'day' | 'week' | 'month'. Mirrors worklog.query._bucket_label.
export function bucketLabel(dateStr, by) {
  if (by === "day") return dateStr;
  if (by === "month") return monthLabel(dateStr);
  if (by === "week") return isoWeekLabel(dateStr);
  throw new Error(`unsupported bucket unit: ${by}`);
}

export function escapeHtml(s) {
  const d = document.createElement("div");
  d.textContent = s ?? "";
  return d.innerHTML;
}

export function fmtDate(dateStr) {
  if (!dateStr) return "-";
  return dateStr.length > 10 ? dateStr.slice(0, 10) : dateStr;
}
