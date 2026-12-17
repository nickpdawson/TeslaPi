import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { render, cleanup, fireEvent, waitFor } from '@testing-library/preact';

const route = vi.fn();
vi.mock('preact-router', () => ({ route: (...args: unknown[]) => route(...args) }));

const get = vi.fn();
vi.mock('../../api/client', () => ({
  get: (...args: unknown[]) => get(...args),
  post: vi.fn(),
}));

import { FinishStep } from './FinishStep';

const baseProps = {
  wifiConfig: { ssid: 'home', password: 'x' },
  storageConfig: { camSize: '40G', musicSize: '20G', filesystem: 'exfat' },
  archiveConfig: { type: 'none', server: '', path: '', username: '' },
  dataDrive: '/dev/sda',
  targetDrive: { device: '/dev/sda', size: '500G', model: 'Samsung T7' },
  wipeConfirmed: true,
  onBack: () => {},
};

function progress(over: Partial<Record<string, unknown>>) {
  return { running: false, step: 0, totalSteps: 13, currentAction: '', progress: 0, overallProgress: 0, error: null, ...over };
}

beforeEach(() => {
  route.mockReset();
  get.mockReset();
});
afterEach(cleanup);

describe('FinishStep completion flow (fable H13)', () => {
  it('shows the error and does not finish when /setup/complete fails', async () => {
    const onFinished = vi.fn();
    const onComplete = vi.fn().mockRejectedValue(new Error('Configuration file not found'));
    const { getByText, findByRole } = render(
      <FinishStep {...baseProps} onComplete={onComplete} onFinished={onFinished} />,
    );
    fireEvent.click(getByText('Complete Setup'));
    const alert = await findByRole('alert');
    expect(alert.textContent).toContain('Configuration file not found');
    expect(onFinished).not.toHaveBeenCalled();
  });

  it('stays on the provisioning view while provisioning runs', async () => {
    const onFinished = vi.fn();
    const onComplete = vi.fn().mockResolvedValue({ provisioningStarted: true });
    get.mockImplementation((path: string) =>
      Promise.resolve(path === '/setup/provision/progress'
        ? progress({ running: true, step: 4, overallProgress: 0.3 })
        : { log: '' }),
    );
    const { getByText, findByText, queryByText } = render(
      <FinishStep {...baseProps} onComplete={onComplete} onFinished={onFinished} />,
    );
    fireEvent.click(getByText('Complete Setup'));
    await findByText('Hardware Provisioning');
    await waitFor(() => expect(get).toHaveBeenCalledWith('/setup/provision/progress'));
    expect(queryByText('Setup Complete')).toBeNull();
    expect(onFinished).not.toHaveBeenCalled();
  });

  it('finishes only after provisioning reports done', async () => {
    const onFinished = vi.fn();
    const onComplete = vi.fn().mockResolvedValue({ provisioningStarted: true });
    get.mockImplementation((path: string) =>
      Promise.resolve(path === '/setup/provision/progress'
        ? progress({ step: 13, progress: 1, overallProgress: 1 })
        : { log: '' }),
    );
    const { getByText, findByText } = render(
      <FinishStep {...baseProps} onComplete={onComplete} onFinished={onFinished} />,
    );
    fireEvent.click(getByText('Complete Setup'));
    await findByText('Setup Complete');
    expect(onFinished).toHaveBeenCalledTimes(1);
  });

  it('surfaces a provisioning error instead of completing', async () => {
    const onFinished = vi.fn();
    const onComplete = vi.fn().mockResolvedValue({ provisioningStarted: true });
    get.mockImplementation((path: string) =>
      Promise.resolve(path === '/setup/provision/progress'
        ? progress({ step: 5, overallProgress: 0.4, error: 'mkfs failed' })
        : { log: '' }),
    );
    const { getByText, findByRole } = render(
      <FinishStep {...baseProps} onComplete={onComplete} onFinished={onFinished} />,
    );
    fireEvent.click(getByText('Complete Setup'));
    expect((await findByRole('alert')).textContent).toContain('mkfs failed');
    expect(onFinished).not.toHaveBeenCalled();
  });

  it('treats a run that stopped part-way without an error as a failure', async () => {
    const onFinished = vi.fn();
    const onComplete = vi.fn().mockResolvedValue({ provisioningStarted: true });
    get.mockImplementation((path: string) =>
      Promise.resolve(path === '/setup/provision/progress'
        ? progress({ step: 6, overallProgress: 0.5 })
        : { log: '' }),
    );
    const { getByText, findByRole } = render(
      <FinishStep {...baseProps} onComplete={onComplete} onFinished={onFinished} />,
    );
    fireEvent.click(getByText('Complete Setup'));
    expect((await findByRole('alert')).textContent).toContain('stopped before it finished');
    expect(onFinished).not.toHaveBeenCalled();
  });

  it('fails closed when provisioningStarted is false and the progress check fails', async () => {
    const onFinished = vi.fn();
    const onComplete = vi.fn().mockResolvedValue({ provisioningStarted: false });
    get.mockRejectedValue(new Error('network down'));
    const { getByText, findByRole, queryByText } = render(
      <FinishStep {...baseProps} onComplete={onComplete} onFinished={onFinished} />,
    );
    fireEvent.click(getByText('Complete Setup'));
    expect((await findByRole('alert')).textContent).toContain('Could not check provisioning status');
    expect(queryByText('Setup Complete')).toBeNull();
    expect(onFinished).not.toHaveBeenCalled();
  });

  it('shows the progress error when provisioningStarted is false', async () => {
    const onFinished = vi.fn();
    const onComplete = vi.fn().mockResolvedValue({ provisioningStarted: false });
    get.mockResolvedValue(progress({ step: 3, error: 'partition failed' }));
    const { getByText, findByRole } = render(
      <FinishStep {...baseProps} onComplete={onComplete} onFinished={onFinished} />,
    );
    fireEvent.click(getByText('Complete Setup'));
    expect((await findByRole('alert')).textContent).toContain('partition failed');
    expect(onFinished).not.toHaveBeenCalled();
  });

  it('fails closed when nothing is running, nothing finished and hardware is not set up', async () => {
    const onFinished = vi.fn();
    const onComplete = vi.fn().mockResolvedValue({ provisioningStarted: false });
    get.mockImplementation((path: string) =>
      Promise.resolve(path === '/setup/hardware'
        ? { setupComplete: false }
        : progress({ running: false, overallProgress: 0 })),
    );
    const { getByText, findByRole } = render(
      <FinishStep {...baseProps} onComplete={onComplete} onFinished={onFinished} />,
    );
    fireEvent.click(getByText('Complete Setup'));
    expect((await findByRole('alert')).textContent).toContain('Provisioning did not start');
    expect(get).toHaveBeenCalledWith('/setup/hardware');
    expect(onFinished).not.toHaveBeenCalled();
  });

  it('finishes when provisioningStarted is false but the hardware reports setup complete', async () => {
    const onFinished = vi.fn();
    const onComplete = vi.fn().mockResolvedValue({ provisioningStarted: false });
    get.mockImplementation((path: string) =>
      Promise.resolve(path === '/setup/hardware'
        ? { setupComplete: true }
        : progress({ running: false, overallProgress: 0 })),
    );
    const { getByText, findByText } = render(
      <FinishStep {...baseProps} onComplete={onComplete} onFinished={onFinished} />,
    );
    fireEvent.click(getByText('Complete Setup'));
    await findByText('Setup Complete');
    expect(onFinished).toHaveBeenCalledTimes(1);
  });

  it('shows the provisioning view when provisioningStarted is false but a run is going', async () => {
    const onFinished = vi.fn();
    const onComplete = vi.fn().mockResolvedValue({ provisioningStarted: false });
    get.mockImplementation((path: string) =>
      Promise.resolve(path === '/setup/provision/progress'
        ? progress({ running: true, step: 2, overallProgress: 0.1 })
        : { log: '' }),
    );
    const { getByText, findByText } = render(
      <FinishStep {...baseProps} onComplete={onComplete} onFinished={onFinished} />,
    );
    fireEvent.click(getByText('Complete Setup'));
    await findByText('Hardware Provisioning');
    expect(onFinished).not.toHaveBeenCalled();
  });

  it('disables Complete Setup until the drive wipe is confirmed', () => {
    const onComplete = vi.fn();
    const { getByText } = render(
      <FinishStep {...baseProps} wipeConfirmed={false} onComplete={onComplete} onFinished={() => {}} />,
    );
    const btn = getByText('Complete Setup') as HTMLButtonElement;
    expect(btn.disabled).toBe(true);
    fireEvent.click(btn);
    expect(onComplete).not.toHaveBeenCalled();
    expect(getByText(/Erases: \/dev\/sda \(Samsung T7, 500G\)/)).toBeTruthy();
  });
});

describe('FinishStep next-step links (fable H15)', () => {
  async function renderComplete() {
    const onComplete = vi.fn().mockResolvedValue({ provisioningStarted: false });
    get.mockResolvedValue(progress({ overallProgress: 1 }));
    const utils = render(<FinishStep {...baseProps} onComplete={onComplete} onFinished={() => {}} />);
    fireEvent.click(utils.getByText('Complete Setup'));
    await utils.findByText('Setup Complete');
    return utils;
  }

  it('routes to Settings for Home Assistant and notifications', async () => {
    const { getByText } = await renderComplete();
    const ha = getByText('Set up Home Assistant integration').closest('a')!;
    expect(ha.getAttribute('href')).toBe('/settings');
    // fireEvent returns false when the handler called preventDefault (it routes instead).
    expect(fireEvent.click(ha)).toBe(false);
    expect(route).toHaveBeenCalledWith('/settings');
    fireEvent.click(getByText('Configure notifications'));
    expect(route).toHaveBeenLastCalledWith('/settings');
  });

  it('routes to Network for WireGuard', async () => {
    const { getByText } = await renderComplete();
    fireEvent.click(getByText('Set up WireGuard VPN'));
    expect(route).toHaveBeenCalledWith('/network');
  });

  it('leaves modified clicks to the browser and stops propagation on plain ones', async () => {
    const { getByText } = await renderComplete();
    const link = getByText('Set up WireGuard VPN').closest('a')!;
    // Cmd-click: the handler leaves it alone (no preventDefault, no in-app route).
    // The outer listener records that, then cancels so jsdom does not try to navigate.
    let preventedByHandler: boolean | null = null;
    const record = (e: Event) => { preventedByHandler = e.defaultPrevented; e.preventDefault(); };
    link.parentElement!.addEventListener('click', record);
    fireEvent.click(link, { metaKey: true });
    link.parentElement!.removeEventListener('click', record);
    expect(preventedByHandler).toBe(false);
    expect(route).not.toHaveBeenCalled();
    const outer = vi.fn();
    link.parentElement!.addEventListener('click', outer);
    fireEvent.click(link);
    expect(route).toHaveBeenCalledTimes(1);
    expect(outer).not.toHaveBeenCalled();
  });

  it('Go to Dashboard routes to /', async () => {
    const { getByText } = await renderComplete();
    fireEvent.click(getByText('Go to Dashboard'));
    expect(route).toHaveBeenCalledWith('/', true);
  });
});
