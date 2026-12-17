import { describe, it, expect, afterEach } from 'vitest';
import { render, cleanup } from '@testing-library/preact';
import { OnTeslaTab } from './OnTeslaTab';
import type { MusicSyncJob } from '../../api/types';

afterEach(cleanup);

function job(overrides: Partial<MusicSyncJob>): MusicSyncJob {
  return {
    id: 1,
    status: 'completed',
    mode: 'full',
    paths_json: '[]',
    files_total: 500,
    files_copied: 120,
    bytes_total: 1000,
    bytes_copied: 200,
    error_message: null,
    started_at: '2026-12-16T10:00:00Z',
    completed_at: '2026-12-16T11:00:00Z',
    created_at: '2026-12-16T10:00:00Z',
    ...overrides,
  };
}

function renderTab(syncJob: MusicSyncJob | null, extra: { indexingActive?: boolean } = {}) {
  return render(
    <OnTeslaTab
      localMusic={null}
      localMusicLoading={false}
      syncJob={syncJob}
      syncActive={syncJob?.status === 'running' || syncJob?.status === 'pending'}
      onFetchLocalMusic={async () => null}
      onDeleteLocalMusic={async () => true}
      onStartFullSync={async () => null}
      onStartNewSync={async () => null}
      onCancelSync={() => {}}
      {...extra}
    />,
  );
}

describe('OnTeslaTab sync status', () => {
  it('shows the partial job card with counts and the error instead of Idle', () => {
    const { container, getByText } = renderTab(
      job({ status: 'partial', error_message: '380 files failed to copy' }),
    );
    expect(getByText('Sync Incomplete')).toBeTruthy();
    expect(getByText('380 files failed to copy')).toBeTruthy();
    expect(container.textContent).toContain('120 of 500 files copied');
    expect(container.textContent).not.toContain('Sync Status: Idle');
    expect(container.textContent).toContain('Last sync: Incomplete');
  });

  it('shows the failed job card and a Failed footer', () => {
    const { container, getByText } = renderTab(
      job({ status: 'failed', error_message: 'music image not mounted' }),
    );
    expect(getByText('Sync Failed')).toBeTruthy();
    expect(getByText('music image not mounted')).toBeTruthy();
    expect(container.textContent).toContain('Last sync: Failed');
    expect(container.textContent).not.toContain('Sync Status: Idle');
  });

  it('shows an interrupted job card with counts and an Interrupted footer', () => {
    const { container, getByText } = renderTab(
      job({ status: 'interrupted', error_message: 'Service restarted during sync' }),
    );
    expect(getByText('Sync Interrupted')).toBeTruthy();
    expect(getByText('Service restarted during sync')).toBeTruthy();
    expect(container.textContent).toContain('120 of 500 files copied');
    expect(container.textContent).toContain('Last sync: Interrupted');
    expect(container.textContent).not.toContain('Sync Status: Idle');
  });

  it('reports a completed job in the footer', () => {
    const { container } = renderTab(job({ status: 'completed' }));
    expect(container.textContent).toContain('Last sync: Complete');
  });

  it('says Idle only when there is no job', () => {
    const { container } = renderTab(null);
    expect(container.textContent).toContain('Sync Status: Idle');
  });

  it('disables sync buttons while indexing', () => {
    const { getByText } = renderTab(null, { indexingActive: true });
    expect((getByText('Sync Everything').closest('button') as HTMLButtonElement).disabled).toBe(true);
    expect((getByText('Sync New').closest('button') as HTMLButtonElement).disabled).toBe(true);
  });
});
