import { forwardRef } from "react";
import type { ButtonHTMLAttributes, ReactNode } from "react";
import styles from "./Button.module.css";

type Variant = "primary" | "secondary" | "ghost" | "danger";
type Size = "sm" | "md";

interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: Variant;
  size?: Size;
  /** Shows a spinner and blocks input while an action is in flight. */
  busy?: boolean;
  icon?: ReactNode;
}

/**
 * forwardRef is required: Radix's `asChild` (tooltip/menu/dialog triggers) clones
 * this element and attaches a ref for positioning and focus management.
 */
export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  {
    variant = "secondary",
    size = "md",
    busy = false,
    icon,
    className,
    children,
    disabled,
    type = "button",
    ...rest
  },
  ref
) {
  const classes = [styles.button, styles[variant], styles[size], className ?? ""]
    .filter(Boolean)
    .join(" ");
  return (
    <button
      {...rest}
      ref={ref}
      type={type}
      className={classes}
      disabled={disabled || busy}
      aria-busy={busy || undefined}
      data-busy={busy || undefined}
    >
      {busy ? <span className={styles.spinner} aria-hidden="true" /> : icon}
      {children}
    </button>
  );
});
