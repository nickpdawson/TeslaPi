import { describe, it, expect, vi, beforeEach } from 'vitest';

// Hoisted so the import-time checkSetupStatus() resolves on its first attempt
// and leaves no retry timer behind.
const { get } = vi.hoisted(() => ({
  get: vi.fn((_path: string): Promise<unknown> =>
    Promise.resolve({ setupComplete: false, hasExistingConfig: false, detectedConfig: null })),
}));
vi.mock('../api/client', () => ({
  get: (path: string) => get(path),
}));

import { checkSetupStatus, setupComplete, setupDetectedConfig } from './appState';

beforeEach(() => {
  get.mockReset();
  setupComplete.value = null;
  setupDetectedConfig.value = null;
});

describe('checkSetupStatus', () => {
  it('sets setupComplete true when the backend reports complete', async () => {
    get.mockResolvedValue({ setupComplete: true, hasExistingConfig: true, detectedConfig: null });
    await checkSetupStatus(0);
    expect(setupComplete.value).toBe(true);
    expect(get).toHaveBeenCalledWith('/setup/status');
  });

  it('sets setupComplete false when the backend reports not complete', async () => {
    get.mockResolvedValue({ setupComplete: false, hasExistingConfig: false, detectedConfig: null });
    await checkSetupStatus(0);
    expect(setupComplete.value).toBe(false);
  });

  it('stores detectedConfig when present', async () => {
    get.mockResolvedValue({ setupComplete: false, hasExistingConfig: true, detectedConfig: { CAM_SIZE: '40G' } });
    await checkSetupStatus(0);
    expect(setupDetectedConfig.value).toEqual({ CAM_SIZE: '40G' });
  });

  it.each([
    ['an empty object', {}],
    ['an unrelated payload', { log: '' }],
    ['null', null],
    ['undefined', undefined],
    ['a string setupComplete', { setupComplete: 'true' }],
  ])('fails closed to false on %s', async (_label, payload) => {
    setupComplete.value = true;
    get.mockResolvedValue(payload);
    await checkSetupStatus(0);
    expect(setupComplete.value).toBe(false);
    expect(setupDetectedConfig.value).toBeNull();
  });

  it('fails closed to false when the request rejects', async () => {
    get.mockRejectedValue(new Error('network down'));
    await checkSetupStatus(0);
    expect(setupComplete.value).toBe(false);
  });

  it('retries an invalid payload and accepts the next valid one', async () => {
    vi.useFakeTimers();
    try {
      get.mockResolvedValueOnce({ log: '' }).mockResolvedValueOnce({ setupComplete: true });
      const done = checkSetupStatus(1);
      await vi.advanceTimersByTimeAsync(500);
      await done;
      expect(get).toHaveBeenCalledTimes(2);
      expect(setupComplete.value).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });
});
