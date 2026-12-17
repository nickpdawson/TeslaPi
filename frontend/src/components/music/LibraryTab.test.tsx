import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { render, cleanup, fireEvent, waitFor } from '@testing-library/preact';

const getMock = vi.fn();
const postMock = vi.fn();
vi.mock('../../api/client', () => ({
  get: (...args: unknown[]) => getMock(...args),
  post: (...args: unknown[]) => postMock(...args),
}));

import { LibraryTab } from './LibraryTab';

beforeEach(() => {
  getMock.mockReset();
  postMock.mockReset();
  getMock.mockResolvedValue({
    items: [
      { name: 'Radiohead', path: '/Radiohead', isDirectory: true, size: 0 },
      { name: 'Wilco', path: 'Wilco', isDirectory: true, size: 0 },
    ],
    total: 2,
  });
  postMock.mockResolvedValue({ job_id: 7, status: 'pending' });
});
afterEach(cleanup);

describe('LibraryTab selective sync', () => {
  it('sends paths with a leading slash and starts sync polling', async () => {
    const onStartSyncPolling = vi.fn();
    const onFetchLocalMusic = vi.fn().mockResolvedValue(null);
    const { findByText, getAllByRole, getByText } = render(
      <LibraryTab
        syncJob={null}
        syncActive={false}
        onCancelSync={() => {}}
        onFetchLocalMusic={onFetchLocalMusic}
        onStartSyncPolling={onStartSyncPolling}
      />,
    );
    await findByText('Radiohead');
    const boxes = getAllByRole('checkbox');
    fireEvent.change(boxes[0]);
    fireEvent.change(boxes[1]);
    fireEvent.click(getByText('Sync Selected'));

    await waitFor(() => expect(postMock).toHaveBeenCalled());
    const [url, body] = postMock.mock.calls[0];
    expect(url).toBe('/music/sync');
    expect(body.mode).toBe('selected');
    expect([...body.paths].sort()).toEqual(['/Radiohead', '/Wilco']);
    await waitFor(() => expect(onStartSyncPolling).toHaveBeenCalledTimes(1));
    expect(onFetchLocalMusic).not.toHaveBeenCalled();
  });

  it('disables Sync Selected while the library is indexing', async () => {
    const { findByText, getAllByRole, getByText } = render(
      <LibraryTab
        syncJob={null}
        syncActive={false}
        indexingActive
        onCancelSync={() => {}}
        onFetchLocalMusic={async () => null}
      />,
    );
    await findByText('Radiohead');
    fireEvent.change(getAllByRole('checkbox')[0]);
    const btn = getByText('Sync Selected').closest('button') as HTMLButtonElement;
    expect(btn.disabled).toBe(true);
    fireEvent.click(btn);
    expect(postMock).not.toHaveBeenCalled();
  });
});
