import { useState, type ReactNode } from "react";
import { Check, Copy } from "lucide-react";

export function CodeBlock({
  code,
  language,
  title,
  maxHeight = 320,
  actions,
}: {
  code: string;
  language?: string;
  title?: string;
  maxHeight?: number;
  actions?: ReactNode;
}) {
  const [copied, setCopied] = useState(false);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(code);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } catch {
      /* clipboard can be blocked on insecure origins */
    }
  };

  return (
    <div className="codeblock">
      <div className="codeblock-head">
        <div className="codeblock-title">
          {title && <span>{title}</span>}
          {language && <span className="codeblock-lang">{language}</span>}
        </div>
        <div className="codeblock-actions">
          {actions}
          <button className="chip-btn" onClick={copy}>
            {copied ? <Check size={13} /> : <Copy size={13} />}
            {copied ? "Copied" : "Copy"}
          </button>
        </div>
      </div>
      <pre className="codeblock-body" style={{ maxHeight }}>
        <code>{code}</code>
      </pre>
    </div>
  );
}