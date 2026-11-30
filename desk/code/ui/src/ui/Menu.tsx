import * as RadixMenu from "@radix-ui/react-dropdown-menu";
import type { ReactNode } from "react";
import styles from "./Menu.module.css";

export interface MenuItem {
  label: string;
  onSelect: () => void;
  tone?: "default" | "danger";
  disabled?: boolean;
}

interface MenuProps {
  /** The element that opens the menu; it must be focusable. */
  trigger: ReactNode;
  items: MenuItem[];
  label: string;
  align?: "start" | "end";
}

/**
 * Row-actions menu: keeps a table from growing one button per action, and gives
 * keyboard users the arrow/Escape behaviour they expect for free.
 */
export function Menu({ trigger, items, label, align = "end" }: MenuProps): JSX.Element {
  return (
    <RadixMenu.Root>
      <RadixMenu.Trigger asChild aria-label={label}>
        {trigger}
      </RadixMenu.Trigger>
      <RadixMenu.Portal>
        <RadixMenu.Content className={styles.content} align={align} sideOffset={4}>
          {items.map((item) => (
            <RadixMenu.Item
              key={item.label}
              className={[styles.item, item.tone === "danger" ? styles.danger : ""]
                .filter(Boolean)
                .join(" ")}
              disabled={item.disabled}
              onSelect={item.onSelect}
            >
              {item.label}
            </RadixMenu.Item>
          ))}
        </RadixMenu.Content>
      </RadixMenu.Portal>
    </RadixMenu.Root>
  );
}
