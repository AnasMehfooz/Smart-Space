// Turns a chat answer (light Markdown from a small model) into blocks the chat view can render.
// Pure functions, no React, so they can be tested with `node --test`.
//
// parseAnswer(text) -> [
//   { type: "code", lang, code }                     fenced ``` or ~~~ block (an unclosed one runs to the end)
//   { type: "text", parts: [                         everything else
//       { t: "text", v } | { t: "bold", v } | { t: "code", v } | { t: "cite", n } ] }
// ]

const FENCE = /^[ \t]*(`{3,}|~{3,})[ \t]*([\w+#.-]*)[^\n]*$/;
// inline code first, so `a[0]` or `**` inside it is left alone; bold needs non-star text on one line
const INLINE = /(`[^`\n]+`|\*\*[^*\n]+\*\*|\[\d{1,2}\])/g;

export function parseAnswer(text) {
  if (!text) return [];
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
  const blocks = [];
  let buf = [];
  let code = null; // { fence, lang, lines }

  const flushText = () => {
    const s = buf.join("\n").replace(/^(?:[ \t]*\n)+/, "").replace(/(?:\n[ \t]*)+$/, "");
    buf = [];
    if (s.trim()) blocks.push({ type: "text", parts: inlineParts(s) });
  };

  for (const line of lines) {
    if (code) {
      // a closing fence may be followed by a citation or text on the same line ("``` [1]")
      const close = line.match(/^[ \t]*(`{3,}|~{3,})(?![`~])(.*)$/);
      if (close && close[1][0] === code.fence[0] && close[1].length >= code.fence.length && !/^[\w+#.-]+[ \t]*$/.test(close[2])) {
        blocks.push({ type: "code", lang: code.lang, code: code.lines.join("\n") });
        code = null;
        if (close[2].trim()) buf.push(close[2].trim());
      } else {
        code.lines.push(line);
      }
      continue;
    }
    const open = line.match(FENCE);
    if (open) {
      flushText();
      code = { fence: open[1], lang: open[2].toLowerCase(), lines: [] };
      continue;
    }
    // "text ```python" on one line: keep the text, start the block
    const mid = line.match(/^(.*\S)[ \t]*(`{3,})[ \t]*([\w+#.-]*)[ \t]*$/);
    if (mid && !/`{3,}/.test(mid[1])) {
      buf.push(mid[1]);
      flushText();
      code = { fence: mid[2], lang: mid[3].toLowerCase(), lines: [] };
      continue;
    }
    buf.push(line);
  }
  if (code) {
    // still streaming (or the model forgot to close it): show what we have; drop a half-typed closing fence
    const ls = code.lines.slice();
    if (ls.length && /^[ \t]*[`~]{1,2}[ \t]*$/.test(ls[ls.length - 1])) ls.pop();
    blocks.push({ type: "code", lang: code.lang, code: ls.join("\n"), open: true });
  }
  flushText();
  return blocks;
}

export function inlineParts(s) {
  const out = [];
  for (const p of s.split(INLINE)) {
    if (!p) continue;
    if (p.length > 2 && p[0] === "`" && p[p.length - 1] === "`") out.push({ t: "code", v: p.slice(1, -1) });
    else if (p.length > 4 && p.startsWith("**") && p.endsWith("**")) out.push({ t: "bold", v: p.slice(2, -2) });
    else if (/^\[\d{1,2}\]$/.test(p)) out.push({ t: "cite", n: Number(p.slice(1, -1)) });
    else if (out.length && out[out.length - 1].t === "text") out[out.length - 1].v += p;
    else out.push({ t: "text", v: p });
  }
  return out;
}
