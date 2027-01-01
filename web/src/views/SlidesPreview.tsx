import type { Artifact } from "../api";
import { apiUrl } from "../platform";

interface Props {
  artifact: Artifact;
}

export function SlidesPreview({ artifact }: Props) {
  return (
    <div style={{ padding: 24 }}>
      <h3 style={{ marginTop: 0 }}>📊 {artifact.name}</h3>
      <p style={{ color: "var(--muted)" }}>
        ไฟล์สไลด์ PowerPoint (.pptx) · {(artifact.size / 1024).toFixed(1)} KB
      </p>
      <a href={apiUrl(`/v1/artifacts/${artifact.id}/download`)} download={artifact.name}>
        <button type="button" className="primary">
          ดาวน์โหลด PPTX
        </button>
      </a>
    </div>
  );
}
