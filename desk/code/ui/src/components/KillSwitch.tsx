// Mass kill switch — dual-confirm guard before publishing crisis.kill_all.
//
// Bypass flag DESK_TEST_DISABLE_DUAL_CONFIRM=1 set via env in Playwright tests
// (per Phase 6 kickoff decision E). In production the dialog is mandatory.

import { useState } from "react";
import { busCall } from "../ipc/client";
import { Button } from "../ui/Button";
import { Input } from "../ui/Field";
import styles from "./KillSwitch.module.css";

const CONFIRM_TOKEN = "KILL";

// Vite exposes import.meta.env at build time
const TEST_BYPASS =
  (import.meta as unknown as { env?: { VITE_DESK_TEST_DISABLE_DUAL_CONFIRM?: string } }).env
    ?.VITE_DESK_TEST_DISABLE_DUAL_CONFIRM === "1";

export function KillSwitch(): JSX.Element {
  const [armed, setArmed] = useState(false);
  const [typed, setTyped] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function performKill(): Promise<void> {
    setSending(true);
    setError(null);
    try {
      const r = await busCall(
        "crisis.trigger",
        {
          mode: "kill_all",
          reason: "ui kill switch",
          confirmed: true,
          source: "ui-kill-switch",
        },
        10_000
      );
      if (!r.ok) {
        setError(r.error?.message ?? r.error?.code ?? "kill_all failed");
        return;
      }
      setArmed(false);
      setTyped("");
    } finally {
      setSending(false);
    }
  }

  if (!armed) {
    return (
      <Button
        variant="danger"
        onClick={() => {
          if (TEST_BYPASS) {
            void performKill();
            return;
          }
          setArmed(true);
        }}
        data-testid="kill-switch-arm"
      >
        Kill all positions
      </Button>
    );
  }

  return (
    <div
      className={styles.panel}
      data-testid="kill-switch-dialog"
      role="group"
      aria-label="Kill all positions"
    >
      <p className={styles.warning}>
        Closes <strong>every position on every account</strong> immediately. This cannot be undone.
        Type <code>{CONFIRM_TOKEN}</code> to confirm.
      </p>
      <div className={styles.row}>
        <Input
          value={typed}
          aria-label={`Type ${CONFIRM_TOKEN} to confirm`}
          onChange={(e) => setTyped(e.target.value)}
          placeholder={`Type ${CONFIRM_TOKEN}`}
          autoFocus
          data-testid="kill-switch-input"
        />
        <Button
          variant="ghost"
          onClick={() => {
            setArmed(false);
            setTyped("");
            setError(null);
          }}
          disabled={sending}
        >
          Cancel
        </Button>
        <Button
          variant="danger"
          onClick={() => void performKill()}
          disabled={typed !== CONFIRM_TOKEN}
          busy={sending}
          data-testid="kill-switch-confirm"
        >
          Execute kill-all
        </Button>
      </div>
      {error && (
        <p className={styles.error} role="alert">
          {error}
        </p>
      )}
    </div>
  );
}
