import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { render, cleanup, fireEvent, act, waitFor } from '@testing-library/preact';

vi.mock('../../api/client', () => ({
  get: vi.fn((path: string) => {
    const dir = new URLSearchParams(path.split('?')[1]).get('path') || '/';
    return Promise.resolve({
      path: dir,
      parent: dir === '/' ? null : '/',
      entries: dir === '/'
        ? [{ name: 'Albums', path: '/Albums', isDirectory: true, size: 0, modified: '2026-01-01T00:00:00Z' }]
        : [],
    });
  }),
  post: vi.fn(() => Promise.resolve({})),
}));

import { FileBrowser } from './FileBrowser';

function setWidth(width: number) {
  act(() => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: width });
    window.dispatchEvent(new Event('resize'));
  });
}

beforeEach(() => setWidth(1200));
afterEach(() => {
  cleanup();
  setWidth(1024);
});

describe('FileBrowser mobile tree drawer (SOL-026)', () => {
  it('shows the tree pane on desktop and swaps to a drawer when the window shrinks', async () => {
    const { container, getByLabelText, queryByRole } = render(<FileBrowser />);
    expect(container.querySelector('.fb__tree-pane')).not.toBeNull();

    setWidth(500);
    expect(container.querySelector('.fb__tree-pane')).toBeNull();
    expect(queryByRole('dialog', { name: 'Folders' })).toBeNull();

    const toggle = getByLabelText('Show folders');
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    fireEvent.click(toggle);
    expect(queryByRole('dialog', { name: 'Folders' })).not.toBeNull();
    expect(toggle.getAttribute('aria-expanded')).toBe('true');

    fireEvent.click(getByLabelText('Close folders'));
    expect(queryByRole('dialog', { name: 'Folders' })).toBeNull();
  });

  it('closes the drawer after picking a folder from it', async () => {
    setWidth(500);
    const { getByLabelText, getByRole, queryByRole } = render(<FileBrowser />);
    fireEvent.click(getByLabelText('Show folders'));
    const drawer = getByRole('dialog', { name: 'Folders' });
    await waitFor(() => expect(drawer.textContent).toContain('Albums'));
    const albums = Array.from(drawer.querySelectorAll('button')).find((b) => b.textContent?.includes('Albums'))!;
    fireEvent.click(albums);
    expect(queryByRole('dialog', { name: 'Folders' })).toBeNull();
  });

  it('closes the drawer when the window grows back to desktop', () => {
    setWidth(500);
    const { container, getByLabelText, queryByRole } = render(<FileBrowser />);
    fireEvent.click(getByLabelText('Show folders'));
    expect(queryByRole('dialog', { name: 'Folders' })).not.toBeNull();
    setWidth(1200);
    expect(queryByRole('dialog', { name: 'Folders' })).toBeNull();
    expect(container.querySelector('.fb__tree-pane')).not.toBeNull();
  });
});

describe('FileBrowser mobile drawer accessibility (M3)', () => {
  it('is modal, takes focus, closes on Escape and hands focus back to the toggle', () => {
    setWidth(500);
    const { getByLabelText, getByRole, queryByRole } = render(<FileBrowser />);
    const toggle = getByLabelText('Show folders');
    toggle.focus();
    fireEvent.click(toggle);
    const drawer = getByRole('dialog', { name: 'Folders' });
    expect(drawer.getAttribute('aria-modal')).toBe('true');
    expect(drawer.contains(document.activeElement)).toBe(true);

    fireEvent.keyDown(document, { key: 'Escape' });
    expect(queryByRole('dialog', { name: 'Folders' })).toBeNull();
    expect(document.activeElement).toBe(toggle);
  });

  it('ignores Escape once the drawer is closed', () => {
    setWidth(500);
    const { getByLabelText, queryByRole } = render(<FileBrowser />);
    fireEvent.click(getByLabelText('Show folders'));
    fireEvent.click(getByLabelText('Close folders'));
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(queryByRole('dialog', { name: 'Folders' })).toBeNull();
  });
});

describe('FileBrowser upload cleanup (M5)', () => {
  const RealXHR = globalThis.XMLHttpRequest;
  const aborts: ReturnType<typeof vi.fn>[] = [];

  beforeEach(() => {
    aborts.length = 0;
    class FakeXHR {
      upload = { addEventListener: () => {} };
      status = 0;
      private listeners: Record<string, () => void> = {};
      abort = vi.fn(() => this.listeners.abort?.());
      constructor() { aborts.push(this.abort); }
      addEventListener(type: string, fn: () => void) { this.listeners[type] = fn; }
      open() {}
      send() {}
    }
    globalThis.XMLHttpRequest = FakeXHR as unknown as typeof XMLHttpRequest;
  });

  afterEach(() => {
    globalThis.XMLHttpRequest = RealXHR;
  });

  it('aborts in-flight uploads when the page unmounts', () => {
    const { container, unmount } = render(<FileBrowser />);
    const files = [new File(['a'], 'a.mp3'), new File(['b'], 'b.mp3')];
    fireEvent.drop(container.querySelector('.fb')!, { dataTransfer: { files, types: ['Files'] } });
    expect(aborts).toHaveLength(2);
    expect(aborts.every((a) => a.mock.calls.length === 0)).toBe(true);
    unmount();
    expect(aborts.every((a) => a.mock.calls.length === 1)).toBe(true);
  });
});
