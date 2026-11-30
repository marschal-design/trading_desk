// Bus topic builders + the module catalogue.
//
// Topic strings must be built in one place: a typo in a topic is a silent
// `no_subscriber` timeout in the UI, which is exactly the class of bug this
// round exists to remove. See desk/code/docs/BUS_TOPICS.md for the contract
// (`<topic>` request → `<topic>.response` reply).

export const REPLY_SUFFIX = ".response";

/** `strategy.<verb>_request.<instance_id>` — the orchestrator's command shape. */
export function strategyCommand(
  verb: "start" | "stop" | "pause" | "resume" | "despawn",
  instanceId: string
): string {
  return `strategy.${verb}_request.${instanceId}`;
}

/** Per-instance close / modify (paper-trader or broker-bridge handles them). */
export function positionCommand(
  verb: "close" | "modify",
  instanceId: string
): string {
  return `strategy.${verb}_request.${instanceId}`;
}

export function spawnTopic(): string {
  return "strategy.spawn_request";
}

/** Re-read the templates folder — same brain, no restart. */
export function rescanTemplatesTopic(): string {
  return "strategy.rescan_templates";
}

export function configTopic(
  kind: "set_instance_risk" | "set_account",
  targetId: string
): string {
  return `config.${kind}.${targetId}`;
}

export function analyticsQuery(name: string): string {
  return `analytics.request.${name}`;
}

export function wingletRestartTopic(moduleName: string): string {
  return `winglet.${moduleName}.restart`;
}

/**
 * The modules a running brain is expected to advertise, as `winglet.<name>.*`
 * events. One list for the whole cockpit: a second copy is how the UI and the
 * brain drift apart. Dynamic names use a `-<id>` suffix (e.g.
 * `candle-importer-mt5`), resolved by `resolveModuleName`.
 *
 * `paper-trader` is not listed: it runs in-process under strategy-orchestrator.
 */
export const KNOWN_MODULES: readonly string[] = [
  "logging-module",
  "credential-manager",
  "notification-module",
  "crisis-module",
  "terminal-manager",
  "news-importer",
  "candle-importer",
  "account-state",
  "strategy-orchestrator",
  "prop-demo-manager",
  "analytics-module",
  "strategy-grouping",
  "claude-cli-admin",
  "admin-watchdog",
  "telegram-bot",
  "paper-lifecycle-manager",
] as const;

/** Resolve a catalogue entry against live module names (exact, then `-<id>`). */
export function resolveModuleName(
  name: string,
  liveNames: Iterable<string>
): string | undefined {
  const names = Array.from(liveNames);
  return names.find((n) => n === name) ?? names.find((n) => n.startsWith(`${name}-`));
}

/** `*` = one segment, `**` = one or more segments (mirrors bus/server.py). */
export function matchesPattern(pattern: string, topic: string): boolean {
  const pParts = pattern.split(".");
  const tParts = topic.split(".");
  let pi = 0;
  let ti = 0;
  while (pi < pParts.length && ti < tParts.length) {
    const p = pParts[pi];
    if (p === "**") {
      if (pi === pParts.length - 1) return true;
      const nextP = pParts[pi + 1];
      while (ti < tParts.length && tParts[ti] !== nextP && nextP !== "*") {
        ti++;
      }
      pi++;
    } else if (p === "*" || p === tParts[ti]) {
      pi++;
      ti++;
    } else {
      return false;
    }
  }
  return pi === pParts.length && ti === tParts.length;
}
