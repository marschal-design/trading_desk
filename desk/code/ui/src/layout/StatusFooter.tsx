import { Badge } from "../ui/Badge";
import { useBusStore } from "../store/busStore";
import { ThemeToggle } from "./ThemeToggle";
import styles from "./StatusFooter.module.css";

/**
 * The always-visible answer to "is this thing alive?".
 *
 * Deliberately quiet: a healthy platform is one green dot. Everything louder
 * (degraded strip, crisis banner) is handled by the shell only when it matters,
 * so a red block on screen always means something needs a human.
 */
export function StatusFooter(): JSX.Element {
  const busStatus = useBusStore((s) => s.busStatus);
  const modules = useBusStore((s) => s.modules);
  const accounts = useBusStore((s) => s.accountStates);
  const crisisActive = useBusStore((s) => s.crisisActive);

  const online = Object.values(modules).filter((m) => m.online).length;
  const total = Object.keys(modules).length;
  const accountCount = Object.keys(accounts).length;

  const busTone =
    busStatus === "connected" ? "ok" : busStatus === "reconnecting" ? "warn" : "danger";
  const busLabel =
    busStatus === "connected" ? "Brain online" : busStatus === "reconnecting" ? "Reconnecting" : "Offline";

  return (
    <footer className={styles.footer}>
      <div className={styles.row}>
        <Badge
          tone={busTone}
          dot
          title={
            busStatus === "connected"
              ? "The brain keeps running when you close this window. Use `desk.cmd stop` to shut it down."
              : `bus ${busStatus}`
          }
          data-testid="bus-badge"
        >
          {busLabel}
        </Badge>
        {crisisActive && (
          <Badge tone="danger" dot>
            Crisis
          </Badge>
        )}
      </div>
      <p className={styles.meta}>
        <span title="winglet modules online / seen">
          {total > 0 ? `${online}/${total} modules` : "no modules yet"}
        </span>
        <span title="accounts publishing live state">
          {accountCount === 0
            ? "no live account state"
            : accountCount === 1
              ? "1 account"
              : `${accountCount} accounts`}
        </span>
      </p>
      <ThemeToggle />
    </footer>
  );
}
