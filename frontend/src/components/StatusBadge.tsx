import type { VerificationStatus } from "../api/types";
import { statusInfo } from "../domain/status";

interface Props {
  status: VerificationStatus | string;
  unreliable?: boolean;
  /** Compact form for dense lists. */
  size?: "sm" | "md";
}

/** Status of one property check. Inconclusive statuses are hatched and never green. */
export function StatusBadge({ status, size = "md", unreliable }: Props) {
  const info = statusInfo(status);
  if (unreliable) return (
    <span className={`status status--incomplete status--${size}`} title={`В архивном отчёте — «${info.label}»`}>Ненадёжно</span>
  );
  return (
    <span className={`status status--${info.tone} status--${size}`} title={info.meaning}>
      <span>{info.label}</span>
      {!info.conclusive && <span className="visually-hidden"> — вывод о свойстве не получен</span>}
    </span>
  );
}
