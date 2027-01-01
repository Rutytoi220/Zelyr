import type { ReactNode } from "react";

function renderInline(text: string, keyPrefix: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  const regex = /(`[^`]+`|\*\*[^*]+\*\*|\*[^*]+\*)/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let i = 0;

  while ((match = regex.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(text.slice(lastIndex, match.index));
    }
    const token = match[0];
    if (token.startsWith("`") && token.endsWith("`")) {
      nodes.push(
        <code
          key={`${keyPrefix}-c-${i++}`}
          className="rounded-md border border-white/[0.06] bg-white/[0.05] px-1.5 py-0.5 font-mono text-[13px] text-[#d8ccff]"
        >
          {token.slice(1, -1)}
        </code>,
      );
    } else if (token.startsWith("**") && token.endsWith("**")) {
      nodes.push(
        <strong key={`${keyPrefix}-b-${i++}`} className="font-semibold text-[#f4f4f9]">
          {token.slice(2, -2)}
        </strong>,
      );
    } else if (token.startsWith("*") && token.endsWith("*")) {
      nodes.push(
        <em key={`${keyPrefix}-i-${i++}`} className="italic text-[#f4f4f9]/90">
          {token.slice(1, -1)}
        </em>,
      );
    }
    lastIndex = regex.lastIndex;
  }

  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }
  return nodes;
}

/** Pure React markdown renderer (no dangerouslySetInnerHTML). */
export function Markdown({ content }: { content: string }) {
  const blocks = content.split(/(```[\s\S]*?```)/g);

  return (
    <div className="space-y-3.5 text-[15px] leading-relaxed text-[#e9e9f2]">
      {blocks.map((block, idx) => {
        if (block.startsWith("```") && block.endsWith("```")) {
          const inner = block.slice(3, -3);
          const nl = inner.indexOf("\n");
          const lang = nl > -1 ? inner.slice(0, nl).trim() : "";
          const code = nl > -1 ? inner.slice(nl + 1) : inner;
          return (
            <div
              key={`code-${idx}`}
              className="overflow-hidden rounded-xl border border-white/[0.07] bg-[#08080d]"
            >
              {lang && (
                <div className="border-b border-white/[0.06] px-3.5 py-1.5 font-mono text-[10px] uppercase tracking-wider text-[#6f7187]">
                  {lang}
                </div>
              )}
              <pre className="overflow-x-auto p-3.5 font-mono text-[12.5px] leading-5 text-[#e4e4f0]">
                <code>{code}</code>
              </pre>
            </div>
          );
        }

        const lines = block.split("\n");
        return lines.map((line, li) => {
          const trimmed = line.trim();
          if (!trimmed) return null;
          if (trimmed.startsWith("### ")) {
            return (
              <h3 key={`h3-${idx}-${li}`} className="pt-1 text-[15px] font-semibold text-[#f4f4f9]">
                {renderInline(trimmed.slice(4), `${idx}-${li}`)}
              </h3>
            );
          }
          if (trimmed.startsWith("## ")) {
            return (
              <h2 key={`h2-${idx}-${li}`} className="pt-1 text-[16px] font-semibold text-[#f4f4f9]">
                {renderInline(trimmed.slice(3), `${idx}-${li}`)}
              </h2>
            );
          }
          if (trimmed.startsWith("# ")) {
            return (
              <h1 key={`h1-${idx}-${li}`} className="pt-1 text-[18px] font-bold text-[#f4f4f9]">
                {renderInline(trimmed.slice(2), `${idx}-${li}`)}
              </h1>
            );
          }
          if (trimmed.startsWith("- ") || trimmed.startsWith("* ")) {
            return (
              <div key={`li-${idx}-${li}`} className="flex gap-2.5 pl-1">
                <span className="mt-px text-[#a78bfa]">•</span>
                <span className="min-w-0 flex-1">
                  {renderInline(trimmed.slice(2), `${idx}-${li}`)}
                </span>
              </div>
            );
          }
          return (
            <p key={`p-${idx}-${li}`} className="break-words">
              {renderInline(line, `${idx}-${li}`)}
            </p>
          );
        });
      })}
    </div>
  );
}
