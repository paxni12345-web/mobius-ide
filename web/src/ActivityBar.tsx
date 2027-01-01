export type ActivityTab = "tasks" | "explorer" | "memories" | "billing";

interface Props {
  active: ActivityTab;
  onSelect: (tab: ActivityTab) => void;
}

export function ActivityBar({ active, onSelect }: Props) {
  const items: { id: ActivityTab; label: string; icon: string }[] = [
    { id: "tasks", label: "Tasks", icon: "☰" },
    { id: "explorer", label: "Explorer", icon: "📁" },
    { id: "memories", label: "Memories", icon: "🧠" },
    { id: "billing", label: "Billing", icon: "💳" },
  ];
  return (
    <nav className="activity-bar" aria-label="Activity Bar">
      {items.map((item) => (
        <button
          key={item.id}
          type="button"
          title={item.label}
          className={`act-btn ${active === item.id ? "active" : ""}`}
          onClick={() => onSelect(item.id)}
        >
          {item.icon}
        </button>
      ))}
    </nav>
  );
}
