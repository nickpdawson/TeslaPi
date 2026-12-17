import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { render, cleanup, fireEvent, waitFor } from '@testing-library/preact';
import type { DashcamEvent } from '../../api/types';

const get = vi.fn();
vi.mock('../../api/client', () => ({ get: (path: string) => get(path) }));

import { EventList } from './EventList';

const events: DashcamEvent[] = [
  { id: 'e1', type: 'sentry', timestamp: '2026-12-01T10:00:00', cameras: ['front'], archived: false },
  { id: 'e2', type: 'saved', timestamp: '2026-12-01T11:00:00', cameras: ['front', 'back'], archived: true },
];

beforeEach(() => {
  get.mockReset();
  get.mockResolvedValue(events);
});
afterEach(cleanup);

describe('EventList filters (Phase 6b a11y)', () => {
  it('filter buttons are native buttons in a labelled group with accurate aria-pressed', async () => {
    const { getByRole } = render(<EventList selectedId={null} onSelect={() => {}} />);
    const group = getByRole('group', { name: 'Filter events by type' });
    const all = getByRole('button', { name: 'All' });
    const sentry = getByRole('button', { name: 'Sentry' });
    expect(group.contains(all)).toBe(true);
    // Native <button type="button">: Enter and Space activate them in a browser.
    expect(sentry.tagName).toBe('BUTTON');
    expect(sentry.getAttribute('type')).toBe('button');
    expect(all.getAttribute('aria-pressed')).toBe('true');
    expect(sentry.getAttribute('aria-pressed')).toBe('false');

    fireEvent.click(sentry);
    await waitFor(() => expect(sentry.getAttribute('aria-pressed')).toBe('true'));
    expect(all.getAttribute('aria-pressed')).toBe('false');
    await waitFor(() => expect(get).toHaveBeenLastCalledWith('/dashcam/events?type=sentry'));
  });

  it('event rows activate on Enter and Space', async () => {
    const onSelect = vi.fn();
    const { container } = render(<EventList selectedId="e1" onSelect={onSelect} />);
    await waitFor(() => expect(container.querySelectorAll('.event-item[role="button"]')).toHaveLength(2));
    const rows = Array.from(container.querySelectorAll<HTMLElement>('.event-item[role="button"]'));
    expect(rows[0].getAttribute('aria-pressed')).toBe('true');
    fireEvent.keyDown(rows[1], { key: ' ' });
    fireEvent.keyDown(rows[0], { key: 'Enter' });
    expect(onSelect.mock.calls.map((c) => c[0].id)).toEqual(['e2', 'e1']);
  });

  it('a failed load shows the error with a Retry button', async () => {
    get.mockRejectedValueOnce(new Error('NAS offline'));
    const { findByRole, getByRole } = render(<EventList selectedId={null} onSelect={() => {}} />);
    expect((await findByRole('alert')).textContent).toContain('NAS offline');
    fireEvent.click(getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
  });

  it('Space on filter buttons, Retry and event rows does not reach document listeners', async () => {
    get.mockRejectedValueOnce(new Error('NAS offline'));
    const onDocKey = vi.fn();
    document.addEventListener('keydown', onDocKey);
    try {
      const { findByRole, getByRole, container } = render(<EventList selectedId={null} onSelect={() => {}} />);
      await findByRole('alert');
      fireEvent.keyDown(getByRole('button', { name: 'Sentry' }), { key: ' ', code: 'Space' });
      fireEvent.keyDown(getByRole('button', { name: 'Retry' }), { key: ' ', code: 'Space' });
      expect(onDocKey).not.toHaveBeenCalled();
      // Other keys still bubble.
      fireEvent.keyDown(getByRole('button', { name: 'Sentry' }), { key: 'a' });
      expect(onDocKey).toHaveBeenCalledTimes(1);

      fireEvent.click(getByRole('button', { name: 'Retry' }));
      await waitFor(() => expect(container.querySelectorAll('.event-item')).toHaveLength(2));
      const row = container.querySelector<HTMLElement>('.event-item')!;
      fireEvent.keyDown(row, { key: ' ', code: 'Space' });
      fireEvent.keyDown(row, { key: 'Enter' });
      expect(onDocKey).toHaveBeenCalledTimes(1);
    } finally {
      document.removeEventListener('keydown', onDocKey);
    }
  });

  it('hides the error and Retry while a retry is loading', async () => {
    get.mockRejectedValueOnce(new Error('NAS offline'));
    let resolveRetry: (v: DashcamEvent[]) => void = () => {};
    get.mockImplementationOnce(() => new Promise((r) => { resolveRetry = r; }));
    const { findByRole, getByRole, queryByRole } = render(<EventList selectedId={null} onSelect={() => {}} />);
    await findByRole('alert');
    fireEvent.click(getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(queryByRole('button', { name: 'Retry' })).toBeNull());
    expect(queryByRole('alert')).toBeNull();
    resolveRetry(events);
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
  });
});
