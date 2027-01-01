import ReactMarkdown from "react-markdown";
import type { Artifact } from "../api";
import { apiUrl } from "../platform";

interface Props {
  artifact?: Artifact;
  markdownContent?: string;
  htmlContent?: string;
}

export function DocumentPreview({ artifact, markdownContent, htmlContent }: Props) {
  if (typeof htmlContent === "string") {
    // Spec 15: HTML preview MUST use sandbox="".
    return (
      <iframe
        title="HTML Preview"
        sandbox=""
        srcDoc={htmlContent}
        style={{ width: "100%", height: "100%", border: "none", background: "#fff" }}
      />
    );
  }

  if (typeof markdownContent === "string") {
    // Spec 15: markdown MUST NOT enable raw HTML.
    return (
      <div style={{ padding: 16, overflow: "auto", height: "100%", lineHeight: 1.6 }}>
        <ReactMarkdown skipHtml>{markdownContent}</ReactMarkdown>
      </div>
    );
  }

  if (!artifact) {
    return <div style={{ padding: 16, color: "var(--muted)" }}>ไม่มีเอกสารให้แสดง</div>;
  }

  const downloadUrl = apiUrl(`/v1/artifacts/${artifact.id}/download`);
  if (artifact.mime === "application/pdf" || artifact.name.toLowerCase().endsWith(".pdf")) {
    return (
      <iframe
        title={artifact.name}
        src={downloadUrl}
        style={{ width: "100%", height: "100%", border: "none", background: "#fff" }}
      />
    );
  }

  return (
    <div style={{ padding: 24 }}>
      <h3 style={{ marginTop: 0 }}>{artifact.name}</h3>
      <p style={{ color: "var(--muted)" }}>
        {artifact.mime} · {(artifact.size / 1024).toFixed(1)} KB
      </p>
      <a href={downloadUrl} download={artifact.name}>
        <button type="button" className="primary">
          ดาวน์โหลดไฟล์
        </button>
      </a>
    </div>
  );
}
