// Calendar — economic events (last 14d + next 14d).
//
// Read side: news.request.events.<corr> → news.response.events.<corr>
// Cache invalidation: news.refreshed event re-fetches.

import { useEffect, useMemo, useState } from "react";
import { busCall, busSubscribe, onBusEvent } from "../ipc/client";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { Card, CardBody, CardHeader } from "../ui/Card";
import { EmptyState } from "../ui/EmptyState";
import { Checkbox, Field, Select } from "../ui/Field";
import { PageHeader } from "../ui/PageHeader";
import { Table, Td, Th } from "../ui/Table";
import styles from "./CalendarPage.module.css";

interface EventRow {
  ts_utc: string;
  title: string;
  instrument_raw: string;
  impact: string;
  restriction: boolean;
  event_type: string;
  forecast: string | null;
  previous: string | null;
  actual: string | null;
}

const WINDOW_DAYS = 14;

function impactTone(impact: string): "danger" | "warn" | "neutral" {
  const normalized = impact.toLowerCase();
  if (normalized === "high") return "danger";
  if (normalized === "medium" || normalized === "med") return "warn";
  return "neutral";
}

export function CalendarPage(): JSX.Element {
  const [events, setEvents] = useState<EventRow[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [filterInstrument, setFilterInstrument] = useState<string>("");
  const [restrictedOnly, setRestrictedOnly] = useState(false);
  const [lastRefreshed, setLastRefreshed] = useState<Date | null>(null);

  async function refresh(): Promise<void> {
    setLoading(true);
    setError(null);
    try {
      const now = Date.now();
      const start = new Date(now - WINDOW_DAYS * 86_400_000).toISOString();
      const end = new Date(now + WINDOW_DAYS * 86_400_000).toISOString();
      const resp = await busCall("news.request.events", { start_iso: start, end_iso: end }, 8000);
      if (resp.ok) {
        setEvents(resp.result as EventRow[]);
        setLastRefreshed(new Date());
      } else {
        setError(resp.error?.message ?? resp.error?.code ?? "query failed");
      }
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void refresh();

    void busSubscribe("news.refreshed");
    const unsub = onBusEvent(({ topic }) => {
      if (topic === "news.refreshed") {
        void refresh();
      }
    });
    return () => unsub();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const instrumentOptions = useMemo(() => {
    const set = new Set<string>();
    events.forEach((e) => set.add(e.instrument_raw));
    return Array.from(set).sort();
  }, [events]);

  const visible = useMemo(() => {
    let rows = events;
    if (restrictedOnly) rows = rows.filter((e) => e.restriction);
    if (filterInstrument) {
      const needle = filterInstrument.toUpperCase();
      rows = rows.filter((e) => e.instrument_raw.toUpperCase().includes(needle));
    }
    return rows;
  }, [events, restrictedOnly, filterInstrument]);

  const restrictedCount = events.filter((e) => e.restriction).length;

  return (
    <div className={styles.page}>
      <PageHeader
        title="Calendar"
        description={`Economic events from ${WINDOW_DAYS} days back to ${WINDOW_DAYS} days ahead. Restricted events block new entries near the release.`}
        actions={
          <>
            {lastRefreshed && (
              <span className={styles.refreshed} data-testid="last-refreshed">
                refreshed {formatRelative(lastRefreshed)}
              </span>
            )}
            <Button onClick={() => void refresh()} busy={loading} data-testid="refresh-btn">
              Refresh
            </Button>
          </>
        }
      />

      {error && (
        <div className={styles.alertRow} role="alert" data-testid="cal-error">
          <span>{error}</span>
          <Button variant="ghost" size="sm" onClick={() => setError(null)}>
            Dismiss
          </Button>
        </div>
      )}

      <Card>
        <CardBody>
          <div className={styles.filters} data-testid="filters">
            <Field label="Instrument">
              {({ id }) => (
                <Select
                  id={id}
                  value={filterInstrument}
                  onChange={(e) => setFilterInstrument(e.target.value)}
                  data-testid="filter-instrument"
                >
                  <option value="">all</option>
                  {instrumentOptions.map((inst) => (
                    <option key={inst} value={inst}>
                      {inst}
                    </option>
                  ))}
                </Select>
              )}
            </Field>
            <div className={styles.checkCell}>
              <Checkbox
                label="Restricted only"
                checked={restrictedOnly}
                onChange={(e) => setRestrictedOnly(e.target.checked)}
                data-testid="filter-restricted"
              />
            </div>
            <span className={styles.count} data-testid="visible-count">
              {visible.length} / {events.length} events
            </span>
          </div>
        </CardBody>
      </Card>

      <Card flush>
        <CardHeader
          title="Events"
          meta={<Badge>{visible.length}</Badge>}
          subtitle={
            restrictedCount > 0
              ? `${restrictedCount} of ${events.length} events restrict entries`
              : "No entry restrictions in this window."
          }
        />
        {visible.length === 0 ? (
          <EmptyState
            title="no events in window"
            description="Nothing published for this filter. The importer refreshes on a schedule; Refresh re-queries now."
            compact
          />
        ) : (
          <Table dense label="Economic events">
            <thead>
              <tr>
                <Th>When (UTC)</Th>
                <Th>Title</Th>
                <Th>Instrument</Th>
                <Th>Impact</Th>
                <Th align="right">Forecast</Th>
                <Th align="right">Previous</Th>
                <Th align="right">Actual</Th>
              </tr>
            </thead>
            <tbody>
              {visible.map((ev, i) => (
                <tr
                  key={`${ev.ts_utc}-${ev.title}-${i}`}
                  className={ev.restriction ? styles.restrictedRow : undefined}
                  data-testid={`event-row-${i}`}
                >
                  <Td className={styles.mono}>{fmtTs(ev.ts_utc)}</Td>
                  <Td>
                    <span className={styles.titleCell}>
                      {ev.title}
                      {ev.restriction && <Badge tone="warn">restricted</Badge>}
                    </span>
                  </Td>
                  <Td className={styles.mono}>{ev.instrument_raw}</Td>
                  <Td>
                    <Badge tone={impactTone(ev.impact)}>{ev.impact}</Badge>
                  </Td>
                  <Td align="right" className={styles.mono}>
                    {ev.forecast ?? "—"}
                  </Td>
                  <Td align="right" className={styles.mono}>
                    {ev.previous ?? "—"}
                  </Td>
                  <Td align="right" className={styles.mono}>
                    {ev.actual ?? "—"}
                  </Td>
                </tr>
              ))}
            </tbody>
          </Table>
        )}
      </Card>
    </div>
  );
}

function fmtTs(iso: string): string {
  // YYYY-MM-DD HH:mm UTC — a calendar is read across time zones, so be explicit.
  const d = new Date(iso);
  const pad = (n: number) => n.toString().padStart(2, "0");
  return (
    `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ` +
    `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`
  );
}

function formatRelative(d: Date): string {
  const diff = Math.floor((Date.now() - d.getTime()) / 1000);
  if (diff < 60) return `${diff}s ago`;
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  return `${Math.floor(diff / 3600)}h ago`;
}
