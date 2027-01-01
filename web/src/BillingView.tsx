import { useEffect, useState } from "react";
import { api, type LedgerEntry } from "./api";

interface Props {
  onBalanceChange: (credits: number) => void;
}

export function BillingView({ onBalanceChange }: Props) {
  const [balance, setBalance] = useState(0);
  const [ledger, setLedger] = useState<LedgerEntry[]>([]);
  const [packId, setPackId] = useState("price_starter");
  const [status, setStatus] = useState("");

  async function refresh() {
    try {
      const [bal, hist] = await Promise.all([api.getBalance(), api.getLedger()]);
      setBalance(bal.credits);
      onBalanceChange(bal.credits);
      setLedger(hist);
    } catch (err) {
      setStatus(err instanceof Error ? err.message : "Failed to load billing");
    }
  }

  useEffect(() => {
    void refresh();
  }, []);

  async function checkout() {
    try {
      const res = await api.createCheckout(packId);
      window.location.href = res.url;
    } catch (err) {
      setStatus(err instanceof Error ? err.message : "Checkout failed");
    }
  }

  return (
    <div className="pane">
      <div className="pane-header">
        <span>Billing</span>
        <button type="button" onClick={() => void refresh()}>
          ↻
        </button>
      </div>
      <div className="pane-body">
        <div
          style={{
            background: "var(--bg-elev)",
            border: "1px solid var(--border)",
            borderRadius: 8,
            padding: 12,
            marginBottom: 10,
          }}
        >
          <div style={{ color: "var(--muted)", fontSize: 11 }}>เครดิตคงเหลือ</div>
          <div style={{ fontSize: 22, fontWeight: 700, marginTop: 4 }}>{balance.toLocaleString()}</div>
        </div>

        <div style={{ display: "flex", gap: 6, marginBottom: 10 }}>
          <input
            value={packId}
            onChange={(e) => setPackId(e.target.value)}
            placeholder="Pack ID"
            style={{ flex: 1, minWidth: 0 }}
          />
          <button type="button" className="primary" onClick={() => void checkout()}>
            ซื้อเครดิต
          </button>
        </div>

        {status && <div style={{ color: "var(--warn)", fontSize: 12, marginBottom: 8 }}>{status}</div>}

        <div style={{ fontSize: 11, color: "var(--muted)", fontWeight: 600, marginBottom: 6 }}>
          ประวัติรายการ
        </div>
        {ledger.length === 0 ? (
          <div style={{ color: "var(--muted)", fontSize: 12 }}>ยังไม่มีรายการ</div>
        ) : (
          ledger.map((row) => (
            <div
              key={row.id}
              style={{
                display: "flex",
                justifyContent: "space-between",
                padding: "5px 0",
                borderBottom: "1px solid var(--border)",
                fontSize: 12,
              }}
            >
              <span>{row.kind}</span>
              <span style={{ color: row.delta >= 0 ? "var(--ok)" : "var(--err)" }}>
                {row.delta >= 0 ? `+${row.delta}` : row.delta}
              </span>
            </div>
          ))
        )}
      </div>
    </div>
  );
}
