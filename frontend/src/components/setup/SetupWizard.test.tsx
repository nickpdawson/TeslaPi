import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { render, cleanup, fireEvent, waitFor } from '@testing-library/preact';

vi.mock('preact-router', () => ({ route: vi.fn() }));

// Hoisted so the mock answers before appState's import-time checkSetupStatus()
// runs. Without it that first call fails, and its 500 ms retry lands inside a
// later test and overwrites setupComplete (teslapi#13).
const { get, post, SETUP_STATUS } = vi.hoisted(() => {
  const SETUP_STATUS = { setupComplete: false, hasExistingConfig: false, detectedConfig: null };
  return {
    SETUP_STATUS,
    get: vi.fn((path: string): Promise<unknown> =>
      Promise.resolve(path === '/setup/status' ? SETUP_STATUS : { log: '' })),
    post: vi.fn((..._args: unknown[]): Promise<unknown> => Promise.resolve(undefined)),
  };
});
vi.mock('../../api/client', () => ({
  get: (path: string) => get(path),
  post: (...args: unknown[]) => post(...args),
}));

import { SetupWizard } from './SetupWizard';
import { setupComplete } from '../../stores/appState';

const drives = [
  { device: '/dev/sda', size: '500G', model: 'Samsung T7' },
  { device: '/dev/sdb', size: '1T', model: 'WD Passport' },
];

function mockGet(progress?: Record<string, unknown>) {
  get.mockImplementation((path: string) => {
    if (path === '/setup/status') {
      return Promise.resolve(SETUP_STATUS);
    }
    if (path === '/setup/detect') {
      return Promise.resolve({ existingConfig: {}, hardware: { drives, wifiInterfaces: [], hostname: 'pi' } });
    }
    if (path === '/setup/provision/progress' && progress) {
      return Promise.resolve({ totalSteps: 13, currentAction: '', progress: 0, error: null, ...progress });
    }
    return Promise.resolve({ log: '' });
  });
}

beforeEach(() => {
  get.mockReset();
  post.mockReset();
  setupComplete.value = false;
  mockGet();
});
afterEach(cleanup);

async function goToStorage() {
  const utils = render(<SetupWizard />);
  await waitFor(() => expect(get).toHaveBeenCalledWith('/setup/detect'));
  fireEvent.click(utils.getByText('Get Started'));
  fireEvent.click(utils.getByText('Skip')); // WiFi
  await utils.findByText('Storage Configuration');
  return utils;
}

describe('SetupWizard drive-wipe confirmation (SOL-006, fable H9)', () => {
  it('names the selected drive and blocks Next until the wipe is confirmed', async () => {
    const { getByText, getByRole, findByText, queryByText } = await goToStorage();
    fireEvent.click(getByText('WD Passport'));
    expect(getByText(/\/dev\/sdb \(WD Passport, 1T\)/)).toBeTruthy();

    fireEvent.click(getByText('Next'));
    expect(await findByText('Confirm that this drive can be erased.')).toBeTruthy();
    expect(queryByText('Storage Configuration')).toBeTruthy();

    const box = getByRole('checkbox') as HTMLInputElement;
    expect(box.closest('label')!.textContent).toContain('/dev/sdb');
    fireEvent.click(box);
    fireEvent.click(getByText('Next'));
    await waitFor(() => expect(queryByText('Storage Configuration')).toBeNull());
  });

  it('revokes the confirmation when a different drive is picked', async () => {
    const { getByText, getByRole } = await goToStorage();
    fireEvent.click(getByText('WD Passport'));
    fireEvent.click(getByRole('checkbox'));
    expect((getByRole('checkbox') as HTMLInputElement).checked).toBe(true);
    fireEvent.click(getByText('Samsung T7'));
    expect((getByRole('checkbox') as HTMLInputElement).checked).toBe(false);
  });
});

describe('SetupWizard completion (fable H13)', () => {
  async function goToFinish() {
    const utils = await goToStorage();
    fireEvent.click(utils.getByText('Samsung T7'));
    fireEvent.click(utils.getByRole('checkbox'));
    fireEvent.click(utils.getByText('Next'));
    fireEvent.click(await utils.findByText('Skip')); // Archive
    await utils.findByText('Complete Setup');
    return utils;
  }

  it('does not mark setup complete when /setup/complete fails', async () => {
    post.mockRejectedValue(new Error('Failed to save setup state'));
    const { getByText, findByRole } = await goToFinish();
    fireEvent.click(getByText('Complete Setup'));
    expect((await findByRole('alert')).textContent).toContain('Failed to save setup state');
    expect(setupComplete.value).toBe(false);
  });

  it('does not mark setup complete while provisioning is still running', async () => {
    post.mockResolvedValue({ success: true, provisioningStarted: true });
    mockGet({ running: true, step: 4, overallProgress: 0.3 });
    const { getByText, findByText } = await goToFinish();
    fireEvent.click(getByText('Complete Setup'));
    await findByText('Hardware Provisioning');
    expect(post).toHaveBeenCalledWith('/setup/complete', expect.objectContaining({
      storage: expect.objectContaining({ dataDrive: '/dev/sda' }),
    }));
    await waitFor(() => expect(get).toHaveBeenCalledWith('/setup/provision/progress'));
    expect(setupComplete.value).toBe(false);
  });

  it('marks setup complete once provisioning finishes', async () => {
    post.mockResolvedValue({ success: true, provisioningStarted: true });
    mockGet({ running: false, step: 13, progress: 1, overallProgress: 1 });
    const { getByText, findByText } = await goToFinish();
    fireEvent.click(getByText('Complete Setup'));
    await findByText('Setup Complete');
    expect(setupComplete.value).toBe(true);
  });
});
