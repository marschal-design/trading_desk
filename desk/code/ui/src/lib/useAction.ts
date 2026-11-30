// useAction — one way to run an operator command from the cockpit.
//
// Every action goes through here so that:
//   - the button is disabled while its command is in flight (no double clicks),
//   - success and failure both land in a toast with the bus reply's own message,
//   - a transport failure (bus down) is reported as such instead of looking like
//     a successful no-op.

import { useCallback, useState } from "react";
import { busCall, type CallResult } from "../ipc/client";
import { toast as pushToast } from "../store/toastStore";

export interface ActionOptions {
  /** Toast title on success, e.g. "Instance paused". */
  success: string;
  /** Extra detail lines for the success toast (e.g. the ticket). */
  successDetail?: string;
}

export interface ActionApi {
  /** True while a command from this hook is in flight. */
  busy: boolean;
  /** Run one command; resolves false when the bus answered with an error. */
  run: (
    command: () => Promise<CallResult>,
    options: ActionOptions
  ) => Promise<boolean>;
}

export function useAction(): ActionApi {
  const [busy, setBusy] = useState(false);

  const run = useCallback(
    async (command: () => Promise<CallResult>, options: ActionOptions) => {
      setBusy(true);
      try {
        const result = await command();
        if (result.ok) {
          pushToast("success", options.success, options.successDetail);
          return true;
        }
        const code = result.error?.code ?? "error";
        const message = result.error?.message ?? "unknown error";
        pushToast("error", `${options.success} failed`, `${code}: ${message}`);
        return false;
      } catch (error) {
        const message = error instanceof Error ? error.message : String(error);
        pushToast("error", `${options.success} failed`, message);
        return false;
      } finally {
        setBusy(false);
      }
    },
    []
  );

  return { busy, run };
}

/** Shared `busCall` wrapper so call sites stay one line. */
export function callCommand(
  topic: string,
  payload: Record<string, unknown> = {},
  timeoutMs = 10_000
): Promise<CallResult> {
  return busCall(topic, payload, timeoutMs);
}
