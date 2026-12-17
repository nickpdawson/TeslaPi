import { describe, it, expect, afterEach } from 'vitest';
import { h } from 'preact';
import { render, cleanup } from '@testing-library/preact';
import type { TeslaPiStatus } from '../../api/types';
import { StatusHero, getRingLabel, getRingShortLabel, isRingAnimating } from './StatusHero';

afterEach(cleanup);

// Minimal status factory — the label helpers only read state + archive.status.
function status(state: TeslaPiStatus['state'], archiveStatus = 'idle'): TeslaPiStatus {
  return { state, archive: { status: archiveStatus } } as unknown as TeslaPiStatus;
}

function fullStatus(state: TeslaPiStatus['state']): TeslaPiStatus {
  return {
    state,
    system: { cpuTemp: 45, uptime: '2d 3h' },
    archive: { status: 'idle', lastArchiveTime: null },
  } as unknown as TeslaPiStatus;
}

describe('StatusHero ring label (iter 29 — reflect backend state, not archive alone)', () => {
  it('maps each backend state to its label', () => {
    expect(getRingLabel(status('archiving'))).toBe('Archiving');
    expect(getRingLabel(status('syncing'))).toBe('Syncing');
    expect(getRingLabel(status('error'))).toBe('Error');
    expect(getRingLabel(status('offline'))).toBe('Offline');
    expect(getRingLabel(status('connected'))).toBe('Connected');
    expect(getRingLabel(status('idle'))).toBe('All Systems Go');
  });

  it('surfaces an unreachable archive server when the top-level state is otherwise fine', () => {
    expect(getRingLabel(status('idle', 'unreachable'))).toBe('Server Unreachable');
    expect(getRingLabel(status('connected', 'unreachable'))).toBe('Server Unreachable');
  });

  it('a syncing state (happening now) outranks an unreachable archive note', () => {
    expect(getRingLabel(status('syncing', 'unreachable'))).toBe('Syncing');
  });
});

describe('StatusHero ring animation + label fit (Phase 6b, SOL-027)', () => {
  it('animates only for transient states', () => {
    expect(isRingAnimating('archiving')).toBe(true);
    expect(isRingAnimating('syncing')).toBe(true);
    expect(isRingAnimating('connecting')).toBe(true);
    for (const s of ['idle', 'connected', 'error', 'offline']) {
      expect(isRingAnimating(s)).toBe(false);
    }
  });

  it('idle/connected render no rotation and no pulse', () => {
    for (const s of ['idle', 'connected'] as const) {
      const { container, unmount } = render(h(StatusHero, { status: fullStatus(s) }));
      const ring = container.querySelector('.status-ring') as HTMLElement;
      expect(ring.dataset.animating).toBe('false');
      expect(container.querySelector('.status-ring__pulse')).toBeNull();
      const arc = container.querySelector('.status-ring__arc') as HTMLElement;
      expect(arc.style.animation === '' || arc.style.animation === 'none').toBe(true);
      unmount();
    }
  });

  it('archiving renders the rotating arc and the pulse', () => {
    const { container } = render(h(StatusHero, { status: fullStatus('archiving') }));
    expect((container.querySelector('.status-ring') as HTMLElement).dataset.animating).toBe('true');
    expect(container.querySelector('.status-ring__pulse')).not.toBeNull();
    expect((container.querySelector('.status-ring__arc') as HTMLElement).style.animation).toContain('ring-rotate');
  });

  it('the in-ring label is one short word; the full status sits beside it', () => {
    const cases: [TeslaPiStatus, string][] = [
      [status('idle'), 'Ready'],
      [status('connected'), 'Online'],
      [status('idle', 'unreachable'), 'Warning'],
      [status('archiving'), 'Archiving'],
      [status('syncing'), 'Syncing'],
      [status('error'), 'Error'],
      [status('offline'), 'Offline'],
    ];
    for (const [st, short] of cases) {
      const label = getRingShortLabel(st);
      expect(label).toBe(short);
      expect(label).not.toMatch(/\s/);
      expect(label.length).toBeLessThanOrEqual(9);
    }

    const { container, getByRole } = render(h(StatusHero, { status: fullStatus('idle') }));
    const inRing = container.querySelector('.status-ring__label') as HTMLElement;
    expect(inRing.textContent).toBe('Ready');
    expect(inRing.style.whiteSpace).toBe('nowrap');
    expect(getByRole('status').textContent).toBe('All Systems Go');
  });
});

describe('StatusHero connecting state (L3)', () => {
  const connecting = 'connecting' as unknown as TeslaPiStatus['state'];
  it('labels connecting explicitly instead of falling through to Ready', () => {
    expect(getRingLabel(status(connecting))).toBe('Connecting...');
    expect(getRingShortLabel(status(connecting))).toBe('Connecting');
  });

  it('draws the ring in the accent colour', () => {
    const { container } = render(h(StatusHero, { status: fullStatus(connecting) }));
    const arc = container.querySelector('.status-ring__arc') as HTMLElement;
    expect(arc.style.borderTopColor).toBe('var(--color-accent)');
    expect((container.querySelector('.status-ring__label') as HTMLElement).textContent).toBe('Connecting');
  });
});
