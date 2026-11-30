import type { HTMLAttributes, ReactNode } from "react";
import styles from "./Badge.module.css";

export type BadgeTone = "neutral" | "ok" | "warn" | "danger" | "info" | "accent";

interface BadgeProps extends HTMLAttributes<HTMLSpanElement> {
  tone?: BadgeTone;
  /** Draws a status dot; use it for live state (running/stopped/connected). */
  dot?: boolean;
  children: ReactNode;
}

export function Badge({ tone = "neutral", dot = false, className, children, ...rest }: BadgeProps): JSX.Element {
  return (
    <span
      {...rest}
      className={[styles.badge, styles[tone], className ?? ""].filter(Boolean).join(" ")}
    >
      {dot && <span className={styles.dot} aria-hidden="true" />}
      {children}
    </span>
  );
}
