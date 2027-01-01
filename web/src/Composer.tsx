import { useRef, useState } from "react";

interface Props {
  disabled: boolean;
  onSend: (text: string) => Promise<void>;
  onUpload: (file: File) => Promise<void>;
}

export function Composer({ disabled, onSend, onUpload }: Props) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);

  async function submit() {
    const trimmed = text.trim();
    if (!trimmed || busy || disabled) return;
    setBusy(true);
    try {
      await onSend(trimmed);
      setText("");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="composer">
      <textarea
        rows={3}
        placeholder="พิมพ์ข้อความหรือคำสั่ง..."
        value={text}
        disabled={disabled}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && !e.shiftKey) {
            e.preventDefault();
            void submit();
          }
        }}
      />
      <div className="composer-row">
        <div>
          <input
            ref={fileRef}
            type="file"
            style={{ display: "none" }}
            onChange={(e) => {
              const file = e.target.files?.[0];
              if (file) void onUpload(file);
              e.target.value = "";
            }}
          />
          <button type="button" disabled={disabled} onClick={() => fileRef.current?.click()}>
            📎 แนบไฟล์ (≤20 MB)
          </button>
        </div>
        <button type="button" className="primary" disabled={disabled || busy} onClick={() => void submit()}>
          ส่ง
        </button>
      </div>
    </div>
  );
}
