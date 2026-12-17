import type { TeslaPiStatus } from '../../api/types';

interface StatusHeroProps {
  status: TeslaPiStatus;
}

function formatRelativeTime(isoString: string | null): string {
  if (!isoString) return 'Never';
  const diff = Date.now() - new Date(isoString).getTime();
  const mins = Math.floor(diff / 60000);
  if (mins < 1) return 'Just now';
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  return `${days}d ago`;
}

// Reflect the backend's overall `state` (which weighs archiving/syncing/failure/
// connected across sub-systems) rather than re-deriving health from archive.status
// alone — which showed "All Systems Go" during a music sync or a failed archive job.
function getRingColor(status: TeslaPiStatus): string {
  if (status.state === 'error') return 'var(--color-error)';
  if (status.state === 'offline' || status.archive.status === 'unreachable') return 'var(--color-warning)';
  if (status.state === 'archiving' || status.state === 'syncing') return 'var(--color-accent)';
  // 'connecting' is not a SystemState yet; handled so the ring is right when the backend sends it.
  if ((status.state as string) === 'connecting') return 'var(--color-accent)';
  return 'var(--color-success)';  // connected / idle
}

// Full status sentence shown beside the ring (and read by screen readers).
export function getRingLabel(status: TeslaPiStatus): string {
  switch (status.state as string) {
    case 'connecting': return 'Connecting...';
    case 'archiving': return 'Archiving';
    case 'syncing': return 'Syncing';
    case 'error': return 'Error';
    case 'offline': return 'Offline';
  }
  // No top-level problem — surface an unreachable archive server if that's the case.
  if (status.archive.status === 'unreachable') return 'Server Unreachable';
  if (status.state === 'connected') return 'Connected';
  return 'All Systems Go';  // idle
}

// One short word that fits on a single line inside the ring (SOL-027: "All Systems
// Go" wrapped to three lines in the 100px ring). The full label sits beside it.
export function getRingShortLabel(status: TeslaPiStatus): string {
  switch (status.state as string) {
    case 'connecting': return 'Connecting';
    case 'archiving': return 'Archiving';
    case 'syncing': return 'Syncing';
    case 'error': return 'Error';
    case 'offline': return 'Offline';
  }
  if (status.archive.status === 'unreachable') return 'Warning';
  if (status.state === 'connected') return 'Online';
  return 'Ready';
}

// Only work in progress moves. Idle/connected are steady states: a ring that pulses
// forever reads as "busy" and is the motion reduced-motion users asked not to see.
// 'connecting' is listed for when the backend reports it; it is not a SystemState yet.
const TRANSIENT_STATES: ReadonlySet<string> = new Set(['archiving', 'syncing', 'connecting']);

export function isRingAnimating(state: string): boolean {
  return TRANSIENT_STATES.has(state);
}

export function StatusHero({ status }: StatusHeroProps) {
  const ringColor = getRingColor(status);
  const ringLabel = getRingLabel(status);
  const shortLabel = getRingShortLabel(status);
  const isAnimating = isRingAnimating(status.state);

  return (
    <div class="card card--full" style={{ overflow: 'visible' }}>
      <div style={{
        display: 'flex',
        flexDirection: 'column',
        alignItems: 'center',
        padding: 'var(--space-4) 0',
      }}>
        {/* Status Ring */}
        <div
          class="status-ring"
          data-animating={isAnimating ? 'true' : 'false'}
          aria-hidden="true"
          style={{
            position: 'relative',
            width: '112px',
            height: '112px',
            marginBottom: 'var(--space-3)',
          }}
        >
          {/* Outer ring */}
          <div style={{
            position: 'absolute',
            inset: 0,
            borderRadius: '50%',
            border: `3px solid ${ringColor}`,
            opacity: 0.2,
          }} />
          {/* Arc: rotates only while work is in progress */}
          <div class="status-ring__arc" style={{
            position: 'absolute',
            inset: 0,
            borderRadius: '50%',
            border: '3px solid transparent',
            borderTopColor: ringColor,
            borderRightColor: ringColor,
            animation: isAnimating ? 'ring-rotate 2s linear infinite' : 'none',
          }} />
          {/* Pulse glow: only while work is in progress */}
          {isAnimating && (
            <div class="status-ring__pulse" style={{
              position: 'absolute',
              inset: '-4px',
              borderRadius: '50%',
              '--ring-color': ringColor,
              animation: 'ring-pulse 2s ease-in-out infinite',
            } as any} />
          )}
          {/* Center content */}
          <div style={{
            position: 'absolute',
            inset: '8px',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
          }}>
            <span class="status-ring__label" style={{
              fontSize: 'var(--text-xs)',
              color: ringColor,
              fontWeight: 'var(--font-weight-semibold)',
              textTransform: 'uppercase',
              letterSpacing: '0.04em',
              whiteSpace: 'nowrap',
            }}>
              {shortLabel}
            </span>
          </div>
        </div>

        {/* Full status in plain text; announced when it changes. */}
        <div
          class="status-hero__detail"
          role="status"
          style={{
            fontSize: 'var(--text-base)',
            fontWeight: 'var(--font-weight-semibold)',
            color: 'var(--color-text)',
            marginBottom: 'var(--space-6)',
            textAlign: 'center',
          }}
        >
          {ringLabel}
        </div>

        {/* Stats Row */}
        <div style={{
          display: 'flex',
          width: '100%',
          justifyContent: 'center',
          flexWrap: 'wrap',
        }}>
          <StatItem
            label="CPU Temp"
            value={`${(status.system.cpuTemp ?? 0).toFixed(1)}\u00B0C`}
            color={(status.system.cpuTemp ?? 0) > 70 ? 'var(--color-error)' : (status.system.cpuTemp ?? 0) > 55 ? 'var(--color-warning)' : 'var(--color-text)'}
          />
          <StatItem
            label="Uptime"
            value={status.system.uptime}
            color="var(--color-text)"
          />
          <StatItem
            label="Last Archive"
            value={formatRelativeTime(status.archive.lastArchiveTime)}
            color="var(--color-text)"
          />
        </div>
      </div>
    </div>
  );
}

function StatItem({ label, value, color }: { label: string; value: string; color: string }) {
  return (
    <div style={{
      textAlign: 'center',
      padding: 'var(--space-2) var(--space-6)',
      minWidth: '120px',
    }}>
      <div style={{
        fontSize: 'var(--text-xs)',
        color: 'var(--color-text-muted)',
        textTransform: 'uppercase',
        letterSpacing: '0.06em',
        marginBottom: 'var(--space-1)',
        fontWeight: 'var(--font-weight-medium)',
      }}>
        {label}
      </div>
      <div style={{
        fontSize: 'var(--text-xl)',
        fontWeight: 'var(--font-weight-semibold)',
        color,
        fontFamily: 'var(--font-mono)',
      }}>
        {value}
      </div>
    </div>
  );
}
