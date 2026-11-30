import { NavLink } from "react-router-dom";
import styles from "./SideNav.module.css";

interface NavItem {
  path: string;
  label: string;
}

interface NavGroup {
  label: string;
  items: NavItem[];
}

/**
 * Grouped by what you are doing, not by which module publishes the data:
 * operate → look at markets and instances, analyze → look at history,
 * configure → set the platform up.
 */
export const NAV_GROUPS: NavGroup[] = [
  {
    label: "Operate",
    items: [
      { path: "/home", label: "Overview" },
      { path: "/strategy-manager", label: "Strategies" },
    ],
  },
  {
    label: "Analyze",
    items: [
      { path: "/analytics", label: "Analytics" },
      { path: "/calendar", label: "Calendar" },
    ],
  },
  {
    label: "Configure",
    items: [
      { path: "/management", label: "Accounts" },
      { path: "/demo", label: "Demo" },
      { path: "/live", label: "Live" },
    ],
  },
];

export function SideNav(): JSX.Element {
  return (
    <nav className={styles.nav} aria-label="Primary">
      {NAV_GROUPS.map((group) => (
        <div key={group.label} className={styles.group}>
          <p className={styles.groupLabel}>{group.label}</p>
          {group.items.map((item) => (
            <NavLink
              key={item.path}
              to={item.path}
              className={({ isActive }) =>
                isActive ? `${styles.item} ${styles.active}` : styles.item
              }
            >
              {item.label}
            </NavLink>
          ))}
        </div>
      ))}
    </nav>
  );
}
