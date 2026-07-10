// A small, self-contained, XSS-safe Markdown -> HTML renderer for the Report page (ticket 41,
// 6.11). The build-free vanilla-JS SPA has no bundler and vendors no libraries, so rather than
// pull in a markdown dependency this renders the modest subset the report actually emits
// (worklog/report_agent.py's render_deterministic + the model prose): ATX headings (#..######),
// bold/italic, inline code, fenced code blocks, unordered/ordered lists, GitHub-style pipe
// tables, and paragraphs.
//
// SECURITY INVARIANT: every character of the source markdown is HTML-escaped FIRST (escapeHtml
// below, run on each raw line/cell before any formatting), and the only tags ever emitted are
// ones THIS module writes (<h1..6>, <p>, <strong>, <em>, <code>, <pre>, <ul>/<ol>/<li>,
// <table>...). User/model text can therefore never introduce a tag - a literal "<script>" in
// the report arrives here as "&lt;script&gt;" and stays inert. The result is assembled as an
// HTML string set via innerHTML on a container we own; nothing is interpolated unescaped.

function escapeHtml(s) {
  return String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

// Inline spans over ALREADY-ESCAPED text. Inline code is split out first so bold/italic markers
// inside a code span are left literal; the remaining segments get bold then italic. Underscore
// emphasis is guarded by a boundary check so snake_case identifiers are not mangled.
function renderInline(escaped) {
  const parts = escaped.split(/(`[^`]+`)/g);
  return parts
    .map((part) => {
      if (part.length >= 2 && part.startsWith("`") && part.endsWith("`")) {
        return "<code>" + part.slice(1, -1) + "</code>";
      }
      let out = part;
      out = out.replace(/\*\*([^*]+?)\*\*/g, "<strong>$1</strong>");
      out = out.replace(/(^|[\s([{])__([^_]+?)__(?=[\s)\].,;:!?}]|$)/g, "$1<strong>$2</strong>");
      out = out.replace(/\*([^*\s][^*]*?)\*/g, "<em>$1</em>");
      out = out.replace(/(^|[\s([{])_([^_]+?)_(?=[\s)\].,;:!?}]|$)/g, "$1<em>$2</em>");
      return out;
    })
    .join("");
}

function splitRow(line) {
  // A pipe table row -> trimmed cell strings, dropping one optional leading/trailing pipe.
  return line
    .trim()
    .replace(/^\|/, "")
    .replace(/\|$/, "")
    .split("|")
    .map((c) => c.trim());
}

function isSeparatorRow(line) {
  if (!line || line.indexOf("|") === -1) return false;
  return splitRow(line).every((c) => /^:?-{1,}:?$/.test(c));
}

function alignOf(sepCell) {
  const left = sepCell.startsWith(":");
  const right = sepCell.endsWith(":");
  if (left && right) return "center";
  if (right) return "right";
  if (left) return "left";
  return "";
}

function alignAttr(align) {
  return align ? ` style="text-align:${align}"` : "";
}

function renderTable(lines, start) {
  // lines[start] is the header, lines[start+1] the separator (already validated by the caller).
  const header = splitRow(lines[start]);
  const seps = splitRow(lines[start + 1]);
  const aligns = header.map((_, i) => alignOf(seps[i] || ""));
  let i = start + 2;
  const bodyRows = [];
  while (i < lines.length && lines[i].indexOf("|") !== -1 && lines[i].trim() !== "") {
    if (isSeparatorRow(lines[i])) break;
    bodyRows.push(splitRow(lines[i]));
    i++;
  }
  const parts = ['<table class="md-table">', "<thead><tr>"];
  header.forEach((h, c) => {
    parts.push(`<th${alignAttr(aligns[c])}>${renderInline(escapeHtml(h))}</th>`);
  });
  parts.push("</tr></thead><tbody>");
  for (const row of bodyRows) {
    parts.push("<tr>");
    header.forEach((_, c) => {
      const cell = row[c] === undefined ? "" : row[c];
      parts.push(`<td${alignAttr(aligns[c])}>${renderInline(escapeHtml(cell))}</td>`);
    });
    parts.push("</tr>");
  }
  parts.push("</tbody></table>");
  return { html: parts.join(""), next: i };
}

function renderList(lines, start, ordered) {
  const itemRe = ordered ? /^\s*\d+\.\s+(.*)$/ : /^\s*[-*+]\s+(.*)$/;
  const items = [];
  let i = start;
  while (i < lines.length) {
    const m = lines[i].match(itemRe);
    if (!m) break;
    items.push(m[1]);
    i++;
  }
  const tag = ordered ? "ol" : "ul";
  const parts = [`<${tag}>`];
  for (const it of items) parts.push(`<li>${renderInline(escapeHtml(it))}</li>`);
  parts.push(`</${tag}>`);
  return { html: parts.join(""), next: i };
}

function mdToHtml(md) {
  const lines = String(md).replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];

    // blank line
    if (line.trim() === "") {
      i++;
      continue;
    }

    // fenced code block
    const fence = line.match(/^\s*(```+|~~~+)(.*)$/);
    if (fence) {
      const marker = fence[1][0];
      const codeLines = [];
      i++;
      while (i < lines.length && !new RegExp("^\\s*" + marker + "{3,}\\s*$").test(lines[i])) {
        codeLines.push(lines[i]);
        i++;
      }
      i++; // skip the closing fence (or run off the end if unterminated)
      out.push("<pre><code>" + escapeHtml(codeLines.join("\n")) + "</code></pre>");
      continue;
    }

    // ATX heading
    const heading = line.match(/^(#{1,6})\s+(.*?)\s*#*\s*$/);
    if (heading) {
      const level = heading[1].length;
      out.push(`<h${level}>${renderInline(escapeHtml(heading[2]))}</h${level}>`);
      i++;
      continue;
    }

    // table: a pipe line immediately followed by a separator row
    if (line.indexOf("|") !== -1 && i + 1 < lines.length && isSeparatorRow(lines[i + 1])) {
      const t = renderTable(lines, i);
      out.push(t.html);
      i = t.next;
      continue;
    }

    // lists
    if (/^\s*[-*+]\s+/.test(line)) {
      const l = renderList(lines, i, false);
      out.push(l.html);
      i = l.next;
      continue;
    }
    if (/^\s*\d+\.\s+/.test(line)) {
      const l = renderList(lines, i, true);
      out.push(l.html);
      i = l.next;
      continue;
    }

    // paragraph: gather consecutive "plain" lines until a blank/structural line
    const para = [];
    while (i < lines.length) {
      const l = lines[i];
      if (
        l.trim() === "" ||
        /^\s*(```+|~~~+)/.test(l) ||
        /^#{1,6}\s+/.test(l) ||
        /^\s*[-*+]\s+/.test(l) ||
        /^\s*\d+\.\s+/.test(l) ||
        (l.indexOf("|") !== -1 && i + 1 < lines.length && isSeparatorRow(lines[i + 1]))
      ) {
        break;
      }
      para.push(l.trim());
      i++;
    }
    if (para.length) {
      out.push("<p>" + renderInline(escapeHtml(para.join(" "))) + "</p>");
    }
  }
  return out.join("\n");
}

// Render `md` into a fresh container element (class "markdown-body"), returned to the caller to
// append. XSS-safe: see the module header.
export function renderMarkdown(md) {
  const container = document.createElement("div");
  container.className = "markdown-body";
  container.innerHTML = mdToHtml(md || "");
  return container;
}
