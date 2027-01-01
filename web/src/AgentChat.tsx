import ReactMarkdown from "react-markdown";
import { ApprovalCard } from "./ApprovalCard";
import { Composer } from "./Composer";
import type { ChatMessage, PendingApproval } from "./useTask";

interface Props {
  taskId: string | null;
  messages: ChatMessage[];
  pendingApprovals: PendingApproval[];
  onSend: (text: string) => Promise<void>;
  onUpload: (file: File) => Promise<void>;
  onDecideApproval: (callId: string, approved: boolean, reason: string) => Promise<void>;
}

export function AgentChat({
  taskId,
  messages,
  pendingApprovals,
  onSend,
  onUpload,
  onDecideApproval,
}: Props) {
  return (
    <div className="pane">
      <div className="pane-header">
        <span>Agent Chat</span>
      </div>
      <div className="pane-body">
        {!taskId ? (
          <div style={{ color: "var(--muted)", fontSize: 12 }}>
            เลือกหรือสร้างงานทางซ้ายเพื่อเริ่มใช้งาน
          </div>
        ) : (
          <>
            {messages.map((m) => (
              <div key={m.seq} className={`chat-msg ${m.role}`}>
                {m.role === "assistant" ? (
                  // Spec 15: markdown MUST NOT enable raw HTML.
                  <ReactMarkdown skipHtml>{m.text}</ReactMarkdown>
                ) : (
                  m.text
                )}
              </div>
            ))}
            {pendingApprovals.map((ap) => (
              <ApprovalCard
                key={ap.call_id}
                taskId={taskId}
                approval={ap}
                onDecide={onDecideApproval}
              />
            ))}
          </>
        )}
      </div>
      <Composer disabled={!taskId} onSend={onSend} onUpload={onUpload} />
    </div>
  );
}
