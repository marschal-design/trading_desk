import type { HTMLAttributes, ReactNode, TdHTMLAttributes, ThHTMLAttributes } from "react";
import styles from "./Table.module.css";

interface TableProps extends HTMLAttributes<HTMLTableElement> {
  /** `dense` halves the row padding — use it for long tables of numbers. */
  dense?: boolean;
  /** Accessible name; without it a screen reader only announces "table". */
  label?: string;
}

export function Table({ dense = false, label, className, children, ...rest }: TableProps): JSX.Element {
  return (
    <div className={styles.scroll}>
      <table
        {...rest}
        aria-label={label}
        className={[styles.table, dense ? styles.dense : "", className ?? ""]
          .filter(Boolean)
          .join(" ")}
      >
        {children}
      </table>
    </div>
  );
}

export function Th({
  align = "left",
  className,
  children,
  ...rest
}: ThHTMLAttributes<HTMLTableCellElement> & { align?: "left" | "right" }): JSX.Element {
  return (
    <th
      {...rest}
      scope="col"
      className={[styles.th, align === "right" ? styles.right : "", className ?? ""]
        .filter(Boolean)
        .join(" ")}
    >
      {children}
    </th>
  );
}

export function Td({
  align = "left",
  className,
  children,
  ...rest
}: TdHTMLAttributes<HTMLTableCellElement> & { align?: "left" | "right" }): JSX.Element {
  return (
    <td
      {...rest}
      className={[styles.td, align === "right" ? styles.right : "", className ?? ""]
        .filter(Boolean)
        .join(" ")}
    >
      {children}
    </td>
  );
}

interface EmptyRowProps {
  colSpan: number;
  children: ReactNode;
}

/** One quiet row across the table, so an empty list still looks deliberate. */
export function EmptyRow({ colSpan, children }: EmptyRowProps): JSX.Element {
  return (
    <tr>
      <td className={styles.empty} colSpan={colSpan}>
        {children}
      </td>
    </tr>
  );
}
