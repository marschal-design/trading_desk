import styles from "./LED.module.css";

export type LedState = "online" | "offline" | "warn" | "unknown";

export function LED({ state, label }: { state: LedState; label?: string }): JSX.Element {
  return (
    <span className={`${styles.led} ${styles[state]}`} aria-label={label ?? state}>
      <span className={styles.dot} />
      {label && <span className={styles.label}>{label}</span>}
    </span>
  );
}
