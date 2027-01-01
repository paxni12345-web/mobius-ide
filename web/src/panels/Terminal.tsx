interface Props {
  lines: string[];
}

// Spec 15: Terminal is read-only log (users do not need to type CLI commands).
export function Terminal({ lines }: Props) {
  return (
    <pre className="terminal-pre">
      {lines.length === 0 ? "(ยังไม่มี output จาก tool)" : lines.join("\n")}
    </pre>
  );
}
