interface Props {
  tokens: number;
  seconds: number;
  credits: number;
  connection: "idle" | "connecting" | "open" | "reconnecting";
}

export function StatusBar({ tokens, seconds, credits, connection }: Props) {
  return (
    <footer className="statusbar">
      <div style={{ display: "flex", gap: 14 }}>
        <span>Tokens: {tokens.toLocaleString()}</span>
        <span>Time: {seconds.toFixed(1)}s</span>
        <span>Credits: {credits.toLocaleString()}</span>
      </div>
      <span>
        SSE:{" "}
        <strong
          style={{
            color:
              connection === "open"
                ? "var(--ok)"
                : connection === "reconnecting"
                  ? "var(--warn)"
                  : "var(--muted)",
          }}
        >
          {connection}
        </strong>
      </span>
    </footer>
  );
}
