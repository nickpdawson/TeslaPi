import { describe, it, expect, vi, afterEach } from 'vitest';
import { renderHook } from '@testing-library/preact';
import { shouldApplyListing, useFiles } from './useFiles';

describe('shouldApplyListing (drive-switch stale-response guard, iters 17/18)', () => {
  it('applies a response that is both latest and for the current drive', () => {
    expect(shouldApplyListing(5, 5, 'music', 'music')).toBe(true);
  });

  it('drops a superseded response (seq behind the latest)', () => {
    // A newer navigate bumped the sequence while this one was in flight.
    expect(shouldApplyListing(4, 5, 'music', 'music')).toBe(false);
  });

  it('drops a response for a drive no longer on screen (the wrong-drive bug)', () => {
    // Stale-mutation navigate: seq is newest, but it was issued for the old drive.
    expect(shouldApplyListing(6, 6, 'music', 'boombox')).toBe(false);
  });

  it('drops when both seq and drive are stale', () => {
    expect(shouldApplyListing(4, 6, 'music', 'boombox')).toBe(false);
  });
});

// Minimal XHR stand-in: records abort() and fires the 'abort' listener like a browser.
class FakeXHR {
  static last: FakeXHR | null = null;
  listeners: Record<string, Array<() => void>> = {};
  upload = { addEventListener: vi.fn() };
  status = 0;
  open = vi.fn();
  send = vi.fn();
  abort = vi.fn(() => this.listeners.abort?.forEach((fn) => fn()));
  constructor() {
    FakeXHR.last = this;
  }
  addEventListener(type: string, fn: () => void) {
    (this.listeners[type] ||= []).push(fn);
  }
}

describe('useFiles uploadFile cancel (fable M-U8)', () => {
  const realXHR = globalThis.XMLHttpRequest;
  afterEach(() => {
    globalThis.XMLHttpRequest = realXHR;
    FakeXHR.last = null;
  });

  it('hands back an abort that calls xhr.abort() and resolves the upload as false', async () => {
    globalThis.XMLHttpRequest = FakeXHR as unknown as typeof XMLHttpRequest;
    const { result } = renderHook(() => useFiles());
    let abort: (() => void) | null = null;
    const pending = result.current.uploadFile(
      'music',
      '/',
      new File(['x'], 'song.mp3'),
      undefined,
      (fn) => { abort = fn; },
    );
    expect(FakeXHR.last?.send).toHaveBeenCalled();
    expect(abort).not.toBeNull();
    abort!();
    expect(FakeXHR.last?.abort).toHaveBeenCalledTimes(1);
    await expect(pending).resolves.toBe(false);
  });
});
