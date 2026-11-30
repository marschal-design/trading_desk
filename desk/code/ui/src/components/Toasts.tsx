// Toasts — the visible result of every operator action (see lib/useAction.ts).

import { useToastStore } from "../store/toastStore";
import styles from "./Toasts.module.css";

export function Toasts(): JSX.Element | null {
  const toasts = useToastStore((s) => s.toasts);
  const dismiss = useToastStore((s) => s.dismiss);

  if (toasts.length === 0) return null;

  return (
    <div className={styles.stack} role="status" aria-live="polite">
      {toasts.map((t) => (
        <div key={t.id} className={styles.toast} data-tone={t.tone}>
          <div className={styles.body}>
            <div className={styles.title}>{t.title}</div>
            {t.detail && <div className={styles.detail}>{t.detail}</div>}
          </div>
          <button
            className={styles.close}
            onClick={() => dismiss(t.id)}
            aria-label="Dismiss"
            data-testid={`toast-dismiss-${t.id}`}
          >
            ×
          </button>
        </div>
      ))}
    </div>
  );
}
