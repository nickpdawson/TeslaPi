import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { render, cleanup, waitFor, fireEvent } from '@testing-library/preact';

type Routes = Record<string, unknown | Error>;
let routes: Routes = {};
const getMock = vi.fn(async (url: string) => {
  const key = Object.keys(routes).find((k) => url.startsWith(k));
  if (!key) throw new Error(`unexpected GET ${url}`);
  const v = routes[key];
  if (v instanceof Error) throw v;
  return v;
});
vi.mock('../../api/client', () => ({
  get: (url: string) => getMock(url),
  post: vi.fn(async () => ({})),
  del: vi.fn(async () => ({})),
}));
vi.mock('../../stores/appState', () => ({ addNotification: vi.fn() }));

import { MusicPage } from './MusicPage';

const idleIndex = {
  active: false, total_files: 0, indexed_files: 0, started_at: null, completed_at: null, error: null,
};
const emptyStats = { total_artists: 0, total_albums: 0, total_tracks: 0, total_size: 0 };

beforeEach(() => {
  getMock.mockClear();
  routes = {
    '/music/library/stats': emptyStats,
    '/music/library/index/status': idleIndex,
    '/music/sync/status': { status: 'idle', job: null },
    '/music/local': { artists: [], total_size: 0, total_tracks: 0, syncing: false },
  };
});
afterEach(cleanup);

describe('MusicPage', () => {
  it('polls indexing status on mount', async () => {
    render(<MusicPage />);
    await waitFor(() =>
      expect(getMock.mock.calls.some(([u]) => u === '/music/library/index/status')).toBe(true),
    );
  });

  it('shows Re-index even with an empty index', async () => {
    const { findByText } = render(<MusicPage />);
    const btn = (await findByText('Re-index')).closest('button') as HTMLButtonElement;
    expect(btn.disabled).toBe(false);
  });

  it('shows an indexing error with a retry action', async () => {
    routes['/music/library/index/status'] = { ...idleIndex, error: 'share not mounted' };
    const { findByText, getByText } = render(<MusicPage />);
    expect(await findByText('Indexing failed')).toBeTruthy();
    expect(getByText(/share not mounted/)).toBeTruthy();
    expect(getByText('Retry Re-index')).toBeTruthy();
  });

  it('warns when the index is incomplete', async () => {
    routes['/music/library/index/status'] = {
      ...idleIndex, complete: false, walked_artists: 349, total_artists: 1989, skipped_artists: 3,
    };
    const { findByText, container } = render(<MusicPage />);
    expect(await findByText('Library index is incomplete')).toBeTruthy();
    expect(container.textContent).toContain('Only 349 of 1,989 artists were indexed.');
    expect(container.textContent).toContain('3 artists skipped.');
  });

  it('treats a partial walk with an error as incomplete, not failed', async () => {
    const msg =
      'Index incomplete, stale entries kept: 1 artist folders could not be read; walked 1988 of 1989 artists';
    routes['/music/library/index/status'] = {
      ...idleIndex, complete: false, walked_artists: 1988, total_artists: 1989, skipped_artists: 1, error: msg,
    };
    const { findByText, container, queryByText } = render(<MusicPage />);
    expect(await findByText('Library index is incomplete')).toBeTruthy();
    expect(queryByText('Indexing failed')).toBeNull();
    expect(container.querySelector('.music-page__index-warning--error')).toBeNull();
    expect(container.textContent).toContain(msg);
    expect(container.textContent).not.toContain('artist skipped.');
  });

  it('keeps the red failure banner when no artists were walked', async () => {
    routes['/music/library/index/status'] = {
      ...idleIndex, complete: false, walked_artists: 0, total_artists: 0, error: 'share not mounted',
    };
    const { findByText, container } = render(<MusicPage />);
    expect(await findByText('Indexing failed')).toBeTruthy();
    expect(container.querySelector('.music-page__index-warning--error')).not.toBeNull();
  });

  it('fetches stats once on an idle mount', async () => {
    const { findByText } = render(<MusicPage />);
    await findByText('Re-index');
    await waitFor(() =>
      expect(getMock.mock.calls.some(([u]) => u === '/music/library/index/status')).toBe(true),
    );
    await new Promise((r) => setTimeout(r, 20));
    expect(getMock.mock.calls.filter(([u]) => u === '/music/library/stats').length).toBe(1);
  });

  it('shows artist progress while indexing', async () => {
    routes['/music/library/index/status'] = {
      ...idleIndex, active: true, indexed_files: 4000, total_files: 0, walked_artists: 349, total_artists: 1989,
    };
    const { findByText } = render(<MusicPage />);
    expect(await findByText(/349 \/ 1,989 artists/)).toBeTruthy();
  });

  it('shows the index summary with unsynced count and incomplete badge', async () => {
    routes['/music/library/stats'] = {
      total_artists: 349, total_albums: 900, total_tracks: 14685, total_size: 1,
      unsynced_tracks: 12, index_complete: false,
    };
    const { findByText, container } = render(<MusicPage />);
    expect(await findByText('Index incomplete')).toBeTruthy();
    expect(container.textContent).toContain('349 artists');
    expect(container.textContent).toContain('14,685 tracks indexed');
    expect(container.textContent).toContain('12 unsynced');
  });

  it('renders music.error and lets the user dismiss it', async () => {
    routes['/music/library/stats'] = new Error('Library database is locked');
    const { findByText, getByLabelText, queryByText } = render(<MusicPage />);
    expect(await findByText('Library database is locked')).toBeTruthy();
    fireEvent.click(getByLabelText('Dismiss error'));
    await waitFor(() => expect(queryByText('Library database is locked')).toBeNull());
  });

  it('resumes sync polling when a sync is already running', async () => {
    routes['/music/sync/status'] = {
      status: 'running',
      job: {
        id: 3, status: 'running', mode: 'full', paths_json: '[]', files_total: 10, files_copied: 2,
        bytes_total: 100, bytes_copied: 20, error_message: null, started_at: null,
        completed_at: null, created_at: '2026-12-16T10:00:00Z',
      },
    };
    render(<MusicPage />);
    await waitFor(() =>
      expect(getMock.mock.calls.filter(([u]) => u === '/music/sync/status').length).toBeGreaterThanOrEqual(2),
    );
  });
});
