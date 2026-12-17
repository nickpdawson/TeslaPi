import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, cleanup, fireEvent } from '@testing-library/preact';
import { DashcamViewer } from './DashcamViewer';
import type { DashcamEventDetail } from '../../api/types';

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

// Node's own experimental localStorage shadows jsdom's and is undefined without a
// backing file, so give the viewer a stored 'single' layout directly.
function stubLayout(layout: string) {
  vi.stubGlobal('localStorage', {
    getItem: (k: string) => (k === 'teslapi-dashcam-layout' ? layout : null),
    setItem: () => {},
  });
}

const event: DashcamEventDetail = {
  id: 'e1',
  type: 'saved',
  timestamp: '2026-12-01T10:00:00',
  clips: [{ timestamp: '2026-12-01T10:00:00', cameras: { front: '/f.mp4', back: '/b.mp4' }, duration: 60 }],
  totalDuration: 60,
  archived: false,
};

describe('DashcamViewer camera selector (H1)', () => {
  it('Space on a camera button never reaches the document play/pause shortcut', () => {
    stubLayout('single');
    const { getByRole } = render(<DashcamViewer event={event} />);
    const buttons = getByRole('group', { name: 'Camera' }).querySelectorAll('button');
    expect(buttons.length).toBe(2);
    const onDocKey = vi.fn();
    document.addEventListener('keydown', onDocKey);
    try {
      fireEvent.keyDown(buttons[1], { key: ' ', code: 'Space' });
      expect(onDocKey).not.toHaveBeenCalled();
    } finally {
      document.removeEventListener('keydown', onDocKey);
    }
  });
});
