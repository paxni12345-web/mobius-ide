import type { PlanStep } from "../useTask";

interface Props {
  steps: PlanStep[];
}

export function Plan({ steps }: Props) {
  if (steps.length === 0) {
    return <div style={{ color: "var(--muted)", fontSize: 12 }}>ยังไม่มีแผนงาน</div>;
  }
  return (
    <div>
      {steps.map((step, i) => (
        <div
          key={`${i}-${step.title}`}
          style={{ display: "flex", alignItems: "center", gap: 8, padding: "4px 0" }}
        >
          <span>{step.status === "done" ? "✅" : step.status === "doing" ? "⏳" : "○"}</span>
          <span>{step.title}</span>
        </div>
      ))}
    </div>
  );
}
