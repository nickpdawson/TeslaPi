import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, cleanup, fireEvent, act } from '@testing-library/preact';
import { FileList } from './FileList';
import type { FileEntry } from '../../api/types';

afterEach(cleanup);

const entries: FileEntry[] = [
  { name: 'Album A', path: '/Album A', isDirectory: true, size: 0, modified: '2026-01-01T00:00:00Z' },
  { name: 'song.mp3', path: '/song.mp3', isDirectory: false, size: 123, modified: '2026-01-02T00:00:00Z' },
];

function renderList(selected: string[] = [], handlers: { onSelect?: (p: Set<string>) => void; onDoubleClick?: (e: FileEntry) => void } = {}) {
  return render(
    <FileList
      entries={entries}
      currentPath="/"
      loading={false}
      selectedPaths={new Set(selected)}
      onNavigate={() => {}}
      onSelect={handlers.onSelect ?? (() => {})}
      onDoubleClick={handlers.onDoubleClick ?? (() => {})}
      onDelete={() => {}}
      onDownload={() => {}}
      onRename={() => {}}
    />,
  );
}

describe('FileList (listbox roles + active-descendant, iter 41)', () => {
  it('is a labelled listbox whose rows are options', () => {
    const { getByRole, getAllByRole } = renderList();
    expect(getByRole('listbox').getAttribute('aria-label')).toBe('Files');
    const options = getAllByRole('option');
    // The rows are sorted dirs-first; both entries render as options.
    expect(options).toHaveLength(2);
  });

  it('marks the selected row aria-selected and points aria-activedescendant at it', () => {
    // Select the file; after dirs-first sort it is the 2nd row (index 1 -> file-row-1).
    const { getByRole, getAllByRole } = renderList(['/song.mp3']);
    const options = getAllByRole('option');
    const selected = options.find((o) => o.getAttribute('aria-selected') === 'true');
    expect(selected?.textContent).toContain('song.mp3');
    expect(getByRole('listbox').getAttribute('aria-activedescendant')).toBe(selected?.id);
  });

  it('has no active-descendant when nothing is selected', () => {
    const { getByRole } = renderList();
    expect(getByRole('listbox').getAttribute('aria-activedescendant')).toBeNull();
  });
});

describe('FileList touch + click + keyboard opening (SOL-026, fable H14)', () => {
  it('a single touch tap on a folder opens it, without also selecting via the follow-up click', () => {
    const onDoubleClick = vi.fn();
    const onSelect = vi.fn();
    const { getAllByRole } = renderList([], { onDoubleClick, onSelect });
    const folder = getAllByRole('option')[0];
    fireEvent.touchStart(folder, { touches: [{ clientX: 10, clientY: 10 }] });
    fireEvent.touchEnd(folder);
    // Browsers synthesize a click after a tap; it must not turn into a selection.
    fireEvent.click(folder, { detail: 1 });
    expect(onDoubleClick).toHaveBeenCalledTimes(1);
    expect(onDoubleClick.mock.calls[0][0].path).toBe('/Album A');
    expect(onSelect).not.toHaveBeenCalled();
  });

  it('a touch that moves (scroll) does not open anything', () => {
    const onDoubleClick = vi.fn();
    const { getAllByRole } = renderList([], { onDoubleClick });
    const folder = getAllByRole('option')[0];
    fireEvent.touchStart(folder, { touches: [{ clientX: 10, clientY: 10 }] });
    fireEvent.touchMove(folder, { touches: [{ clientX: 10, clientY: 60 }] });
    fireEvent.touchEnd(folder);
    expect(onDoubleClick).not.toHaveBeenCalled();
  });

  it('a cancelled touch opens and downloads nothing', () => {
    const onDoubleClick = vi.fn();
    const { getAllByRole } = renderList([], { onDoubleClick });
    for (const row of getAllByRole('option')) {
      fireEvent.touchStart(row, { touches: [{ clientX: 10, clientY: 10 }] });
      fireEvent.touchCancel(row);
      fireEvent.touchEnd(row);
    }
    expect(onDoubleClick).not.toHaveBeenCalled();
  });

  it('a cancelled touch does not open the context menu later', () => {
    vi.useFakeTimers();
    try {
      const { getAllByRole, queryByRole } = renderList();
      const folder = getAllByRole('option')[0];
      fireEvent.touchStart(folder, { touches: [{ clientX: 10, clientY: 10 }] });
      fireEvent.touchCancel(folder);
      act(() => { vi.advanceTimersByTime(600); });
      expect(queryByRole('menu')).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('a touchstart with no touch points is ignored', () => {
    const onDoubleClick = vi.fn();
    const { getAllByRole } = renderList([], { onDoubleClick });
    const folder = getAllByRole('option')[0];
    fireEvent.touchStart(folder, { touches: [] });
    fireEvent.touchEnd(folder);
    expect(onDoubleClick).not.toHaveBeenCalled();
  });

  it('a long press opens the context menu instead of the folder', () => {
    vi.useFakeTimers();
    try {
      const onDoubleClick = vi.fn();
      const { getAllByRole, getByRole } = renderList([], { onDoubleClick });
      const folder = getAllByRole('option')[0];
      fireEvent.touchStart(folder, { touches: [{ clientX: 10, clientY: 10 }] });
      act(() => { vi.advanceTimersByTime(600); });
      fireEvent.touchEnd(folder);
      expect(onDoubleClick).not.toHaveBeenCalled();
      expect(getByRole('menu')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('a single mouse click selects; a double click opens', () => {
    const onDoubleClick = vi.fn();
    const onSelect = vi.fn();
    const { getAllByRole } = renderList([], { onDoubleClick, onSelect });
    const folder = getAllByRole('option')[0];
    fireEvent.click(folder, { detail: 1 });
    expect(onSelect).toHaveBeenCalledWith(new Set(['/Album A']));
    expect(onDoubleClick).not.toHaveBeenCalled();
    fireEvent.click(folder, { detail: 2 });
    expect(onDoubleClick).toHaveBeenCalledTimes(1);
  });

  it('Enter opens the selected row and arrows move the selection', () => {
    const onDoubleClick = vi.fn();
    const onSelect = vi.fn();
    const { getByRole } = renderList(['/Album A'], { onDoubleClick, onSelect });
    const list = getByRole('listbox');
    list.focus();
    fireEvent.keyDown(list, { key: 'ArrowDown' });
    expect(onSelect).toHaveBeenCalledWith(new Set(['/song.mp3']));
    fireEvent.keyDown(list, { key: 'Enter' });
    expect(onDoubleClick.mock.calls[0][0].path).toBe('/Album A');
  });
});
