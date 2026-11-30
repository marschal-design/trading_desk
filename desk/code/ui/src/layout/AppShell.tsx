import { useEffect, useState } from "react";
import { Outlet } from "react-router-dom";
import { busCall } from "../ipc/client";
import { useBusStore } from "../store/busStore";
import { Button } from "../ui/Button";
import { Input } from "../ui/Field";
import { SideNav } from "./SideNav";
import { StatusFooter } from "./StatusFooter";
import styles from "./AppShell.module.css";

/** Typed confirmation for `crisis.clear` — mirrors the kill switch (audit H14). */
const RESUME_TOKEN = "RESUME";

/**
 * Two-column shell: a fixed context rail and a content column that never grows
 * past a readable width. Everything global (connection, crisis) lives in the
 * shell so no page has to invent its own banner.
 */
export function AppShell(): JSX.Element {
  const busStatus = useBusStore((s) => s.busStatus);
  const crisisActive = useBusStore((s) => s.crisisActive);
  const [clearing, setClearing] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [typed, setTyped] = useState("");
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    if (!notice) return;
    const t = setTimeout(() => setNotice(null), 6000);
    return () => clearTimeout(t);
  }, [notice]);

  async function resume(): Promise<void> {
    setClearing(true);
    try {
      const r = await busCall("crisis.clear", { confirm_token: RESUME_TOKEN, source: "ui-shell" });
      if (r.ok) {
        const cleared = (r.result as { cleared?: boolean } | undefined)?.cleared;
        setNotice(cleared === false ? "No crisis lock was present." : "Crisis lock cleared.");
        setConfirming(false);
        setTyped("");
      } else {
        setNotice(`Could not clear the lock: ${r.error?.message ?? r.error?.code ?? "unknown"}`);
      }
    } finally {
      setClearing(false);
    }
  }

  return (
    <div className={styles.shell}>
      <aside className={styles.sidebar}>
        <div className={styles.brand}>
          <span className={styles.mark} aria-hidden="true" />
          <span className={styles.brandName}>Desk</span>
        </div>
        <SideNav />
        <StatusFooter />
      </aside>
      <div className={styles.content}>
        {crisisActive && (
          <div className={styles.crisis} role="alert">
            <span>
              <strong>Crisis lock active</strong> — new entries are blocked. Positions stay open
              until you resume.
            </span>
            {!confirming && (
              <Button variant="danger" size="sm" onClick={() => setConfirming(true)}>
                Resume trading
              </Button>
            )}
            {confirming && (
              <span className={styles.confirm}>
                <Input
                  value={typed}
                  aria-label={`Type ${RESUME_TOKEN} to confirm resuming`}
                  placeholder={`Type ${RESUME_TOKEN}`}
                  onChange={(e) => setTyped(e.target.value)}
                  autoFocus
                  data-testid="resume-confirm-input"
                />
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => {
                    setConfirming(false);
                    setTyped("");
                  }}
                  disabled={clearing}
                >
                  Cancel
                </Button>
                <Button
                  variant="danger"
                  size="sm"
                  busy={clearing}
                  disabled={typed !== RESUME_TOKEN}
                  onClick={() => void resume()}
                  data-testid="resume-confirm"
                >
                  Clear crisis lock
                </Button>
              </span>
            )}
          </div>
        )}
        {!crisisActive && notice && (
          <div className={styles.notice} role="status">
            {notice}
          </div>
        )}
        {busStatus !== "connected" && !crisisActive && (
          <div className={styles.degraded} role="status" data-testid="conn-banner" data-status={busStatus}>
            <span>
              {busStatus === "reconnecting"
                ? "Reconnecting to the brain — data may be stale until it answers."
                : "Not connected to a brain. Everything below is empty until one is running."}
            </span>
            <span className={styles.degradedHint}>
              {busStatus === "reconnecting" ? "Retrying automatically" : "It reconnects by itself once the brain is up."}
            </span>
          </div>
        )}
        <main className={styles.main}>
          <div className={styles.column}>
            <Outlet />
          </div>
        </main>
      </div>
    </div>
  );
}
