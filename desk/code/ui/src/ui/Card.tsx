import type { HTMLAttributes, ReactNode } from "react";
import styles from "./Card.module.css";

interface CardProps extends HTMLAttributes<HTMLElement> {
  /** `flush` removes body padding, for tables and lists that draw their own. */
  flush?: boolean;
}

export function Card({ flush = false, className, children, ...rest }: CardProps): JSX.Element {
  return (
    <section
      {...rest}
      className={[styles.card, flush ? styles.flush : "", className ?? ""]
        .filter(Boolean)
        .join(" ")}
    >
      {children}
    </section>
  );
}

interface CardHeaderProps {
  title: ReactNode;
  /** Rendered next to the title — a count, a badge, a hint. */
  meta?: ReactNode;
  subtitle?: ReactNode;
  actions?: ReactNode;
  id?: string;
}

export function CardHeader({ title, meta, subtitle, actions, id }: CardHeaderProps): JSX.Element {
  return (
    <header className={styles.header}>
      <div className={styles.headings}>
        <div className={styles.titleRow}>
          <h2 id={id} className={styles.title}>
            {title}
          </h2>
          {meta}
        </div>
        {subtitle !== undefined && <p className={styles.subtitle}>{subtitle}</p>}
      </div>
      {actions !== undefined && <div className={styles.actions}>{actions}</div>}
    </header>
  );
}

export function CardBody({ className, children, ...rest }: HTMLAttributes<HTMLDivElement>): JSX.Element {
  return (
    <div {...rest} className={[styles.body, className ?? ""].filter(Boolean).join(" ")}>
      {children}
    </div>
  );
}

export function CardFooter({ className, children, ...rest }: HTMLAttributes<HTMLDivElement>): JSX.Element {
  return (
    <div {...rest} className={[styles.footer, className ?? ""].filter(Boolean).join(" ")}>
      {children}
    </div>
  );
}
