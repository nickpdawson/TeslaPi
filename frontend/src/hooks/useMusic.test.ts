import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, act, cleanup } from '@testing-library/preact';

const getMock = vi.fn();
vi.mock('../api/client', () => ({
  get: (url: string) => getMock(url),
  post: vi.fn(async () => ({})),
  del: vi.fn(async () => ({})),
}));
vi.mock('../stores/appState', () => ({ addNotification: vi.fn() }));

import { useMusic } from './useMusic';

function job(status: string) {
  return {
    id: 9, status, mode: 'full', paths_json: '[]', files_total: 10, files_copied: 10,
    bytes_total: 100, bytes_copied: 100, error_message: null, started_at: null,
    completed_at: null, created_at: '2026-12-17T10:00:00Z',
  };
}

function calls(url: string) {
  return getMock.mock.calls.filter(([u]) => u === url).length;
}

beforeEach(() => {
  vi.useFakeTimers();
  getMock.mockReset();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('useMusic polling', () => {
  it('refreshes local music and stats when it sees a sync finish', async () => {
    const statuses = [
      { status: 'running', job: job('running') },
      { status: 'completed', job: job('completed') },
    ];
    getMock.mockImplementation(async (url: string) => {
      if (url === '/music/sync/status') return statuses.shift() ?? { status: 'completed', job: job('completed') };
      if (url === '/music/local') return { artists: [], total_size: 0, total_tracks: 0, syncing: false };
      if (url === '/music/library/stats') return { total_artists: 0, total_albums: 0, total_tracks: 0, total_size: 0 };
      throw new Error(`unexpected GET ${url}`);
    });

    const { result } = renderHook(() => useMusic());
    await act(async () => {
      result.current.startSyncPolling();
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(calls('/music/local')).toBe(0);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(calls('/music/local')).toBe(1);
    expect(calls('/music/library/stats')).toBe(1);
    expect(result.current.localMusic?.syncing).toBe(false);
  });

  it('does not schedule another sync poll after unmount', async () => {
    let resolve: (v: unknown) => void = () => {};
    getMock.mockImplementation(() => new Promise((r) => { resolve = r; }));

    const { result, unmount } = renderHook(() => useMusic());
    act(() => result.current.startSyncPolling());
    unmount();
    await act(async () => {
      resolve({ status: 'running', job: job('running') });
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(5000);
    expect(calls('/music/sync/status')).toBe(1);
  });

  it('does not schedule another index poll after unmount', async () => {
    let resolve: (v: unknown) => void = () => {};
    getMock.mockImplementation(() => new Promise((r) => { resolve = r; }));

    const { result, unmount } = renderHook(() => useMusic());
    act(() => { result.current.pollIndexingStatus(); });
    unmount();
    await act(async () => {
      resolve({ active: true, total_files: 0, indexed_files: 0, started_at: null, completed_at: null, error: null });
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(5000);
    expect(calls('/music/library/index/status')).toBe(1);
  });
});
