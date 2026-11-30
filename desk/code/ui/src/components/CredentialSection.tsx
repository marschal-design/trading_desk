// CredentialSection — set up MT5 accounts + credentials from the Management tab.
//
// Backend: CredentialManagerWinglet (bus). Store is DPAPI-encrypted at rest; the
// plaintext password transits the LOCAL bus (localhost WebSocket) as base64 only.

import { useEffect, useState } from "react";
import { busCall } from "../ipc/client";
import styles from "./CredentialSection.module.css";

interface AccountRow {
  account_id: string;
  account_type: string;
}

function b64(s: string): string {
  return btoa(unescape(encodeURIComponent(s)));
}

export function CredentialSection(): JSX.Element {
  const [accounts, setAccounts] = useState<AccountRow[]>([]);
  const [keyNames, setKeyNames] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);

  const [accountId, setAccountId] = useState("");
  const [login, setLogin] = useState("");
  const [password, setPassword] = useState("");
  const [server, setServer] = useState("mt5-demo.icmarkets.com");

  async function refresh(): Promise<void> {
    const acc = await busCall("analytics.request.accounts_list"
    );
    if (acc.ok) {
      // Guard the shape: a reply with the wrong payload must not take the tab down.
      setAccounts(Array.isArray(acc.result) ? (acc.result as AccountRow[]) : []);
    }
    const creds = await busCall("cred.list");
    if (creds.ok) {
      const names = (creds.result as { key_names?: string[] } | undefined)?.key_names ?? [];
      setKeyNames(names);
    }
  }

  useEffect(() => {
    void refresh();
  }, []);

  function hasCred(id: string): boolean {
    return keyNames.includes(`${id}_mt5_login`);
  }

  async function addCreds(): Promise<void> {
    setBusy(true);
    setMsg(null);
    try {
      if (!accountId.trim()) throw new Error("account_id required");
      const entries: [string, string][] = [
        [`${accountId}_mt5_login`, login],
        [`${accountId}_mt5_password`, password],
        [`${accountId}_mt5_server`, server],
      ];
      for (const [key, val] of entries) {
        const r = await busCall("cred.store", { key_name: key, plaintext_b64: b64(val) });
        if (!r.ok) {
          throw new Error(`store ${key}: ${r.error?.message ?? r.error?.code ?? "failed"}`);
        }
      }
      setMsg(`Stored credentials for ${accountId}`);
      setPassword("");
      await refresh();
    } catch (e) {
      setMsg(`Error: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  async function revoke(id: string): Promise<void> {
    setBusy(true);
    setMsg(null);
    try {
      for (const s of ["_mt5_login", "_mt5_password", "_mt5_server"]) {
        const r = await busCall("cred.revoke", { key_name: `${id}${s}` });
        if (!r.ok) {
          throw new Error(`revoke ${id}${s}: ${r.error?.message ?? r.error?.code ?? "failed"}`);
        }
      }
      setMsg(`Revoked credentials for ${id}`);
      await refresh();
    } catch (e) {
      setMsg(`Error: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className={styles.section}>
      <h2 className={styles.title}>Credentials</h2>

      <div className={styles.form} data-testid="cred-form">
        <label>
          Account ID
          <input
            value={accountId}
            onChange={(e) => setAccountId(e.target.value.toLowerCase())}
            placeholder="ic_demo_1"
            data-testid="cred-account-id"
          />
        </label>
        <label>
          MT5 login
          <input
            value={login}
            onChange={(e) => setLogin(e.target.value)}
            placeholder="12345678"
            data-testid="cred-login"
          />
        </label>
        <label>
          MT5 password
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            data-testid="cred-password"
          />
        </label>
        <label>
          MT5 server
          <input value={server} onChange={(e) => setServer(e.target.value)} />
        </label>
        <button onClick={() => void addCreds()} disabled={busy} data-testid="cred-store">
          {busy ? "..." : "Add MT5 credentials"}
        </button>
        {msg && <span className={styles.msg}>{msg}</span>}
      </div>

      <table className={styles.table}>
        <thead>
          <tr>
            <th>Account</th>
            <th>Type</th>
            <th>Credentials</th>
            <th>Actions</th>
          </tr>
        </thead>
        <tbody>
          {accounts.length === 0 ? (
            <tr>
              <td colSpan={4} className={styles.empty}>
                no accounts registered (spawn one first, or add credentials for a new account_id above)
              </td>
            </tr>
          ) : (
            accounts.map((a) => (
              <tr key={a.account_id}>
                <td className={styles.mono}>{a.account_id}</td>
                <td>{a.account_type}</td>
                <td>{hasCred(a.account_id) ? "configured" : "missing"}</td>
                <td>
                  <button onClick={() => void revoke(a.account_id)} disabled={busy}>
                    Revoke
                  </button>
                </td>
              </tr>
            ))
          )}
        </tbody>
      </table>
    </section>
  );
}
