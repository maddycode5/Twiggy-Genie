import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";

const MARKDOWN_COMPONENTS: Components = {
  p: ({ children }) => <p className="mb-2 last:mb-0 leading-relaxed">{children}</p>,
  strong: ({ children }) => <strong className="font-bold text-[#1c1917]">{children}</strong>,
  em: ({ children }) => <em className="italic text-[#44403c]">{children}</em>,
  h1: ({ children }) => (
    <h3 className="mb-2 mt-3 first:mt-0 text-base font-extrabold text-[#1c1917]">{children}</h3>
  ),
  h2: ({ children }) => (
    <h4 className="mb-1.5 mt-3 first:mt-0 text-sm font-extrabold text-[#1c1917]">{children}</h4>
  ),
  h3: ({ children }) => (
    <h5 className="mb-1 mt-2.5 first:mt-0 text-sm font-bold text-[#1c1917]">{children}</h5>
  ),
  ul: ({ children }) => (
    <ul className="mb-2 ml-4 list-disc space-y-1 last:mb-0">{children}</ul>
  ),
  ol: ({ children }) => (
    <ol className="mb-2 ml-5 list-decimal space-y-1.5 last:mb-0">{children}</ol>
  ),
  li: ({ children }) => <li className="leading-relaxed pl-0.5">{children}</li>,
  blockquote: ({ children }) => (
    <blockquote className="my-2 border-l-2 border-[#ea580c] pl-3 text-[#57534e] italic">
      {children}
    </blockquote>
  ),
  hr: () => <hr className="my-3 border-[#eadccb]" />,
  code: ({ children }) => (
    <code className="rounded bg-[#fbf1e4] px-1 py-0.5 font-mono text-[12px] text-[#9a3412]">
      {children}
    </code>
  ),
  pre: ({ children }) => (
    <pre className="my-2 overflow-x-auto rounded-xl border border-[#eadccb] bg-[#fffaf5] p-3 text-xs">
      {children}
    </pre>
  ),
  table: ({ children }) => (
    <div className="my-2 overflow-x-auto">
      <table className="w-full border-collapse text-xs">{children}</table>
    </div>
  ),
  th: ({ children }) => (
    <th className="border-b border-[#eadccb] bg-[#fffaf5] px-2 py-1.5 text-left font-bold text-[#1c1917]">
      {children}
    </th>
  ),
  td: ({ children }) => (
    <td className="border-b border-[#f3e4d0] px-2 py-1.5 text-[#44403c]">{children}</td>
  ),
  a: ({ href, children }) => {
    const safeHref =
      href && (href.startsWith("https://") || href.startsWith("http://")) ? href : undefined;
    if (!safeHref) return <span>{children}</span>;
    return (
      <a
        href={safeHref}
        target="_blank"
        rel="noopener noreferrer"
        className="font-semibold text-[#c2410c] underline hover:text-[#ea580c]"
      >
        {children}
      </a>
    );
  },
};

export function MarkdownMessage({ content }: { content: string }) {
  // Safe rendering: skipHtml keeps untrusted raw HTML inert; no raw HTML injection sinks.
  return (
    <div className="min-w-0 break-words text-sm text-[#1c1917]">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        skipHtml
        components={MARKDOWN_COMPONENTS}
      >
        {content}
      </ReactMarkdown>
    </div>
  );
}
