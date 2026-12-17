import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, cleanup, fireEvent } from '@testing-library/preact';
import { Timeline } from './Timeline';
import type { PlaybackState } from '../../hooks/useDashcamPlayback';
import type { DashcamClip } from '../../api/types';

afterEach(cleanup);

const state: PlaybackState = {
  playing: false,
  currentTime: 0,
  duration: 120,
  currentClipIndex: 0,
  playbackRate: 1,
  buffering: new Set(),
};
const clips = [{ duration: 60 }, { duration: 60 }] as unknown as DashcamClip[];

function setup() {
  const onSeek = vi.fn();
  const utils = render(<Timeline state={state} clips={clips} onSeek={onSeek} />);
  const slider = utils.getByRole('slider');
  // jsdom has no layout: give the track a 200px box at x=100.
  slider.getBoundingClientRect = () =>
    ({ left: 100, width: 200, top: 0, height: 44, right: 300, bottom: 44, x: 100, y: 0, toJSON() {} }) as DOMRect;
  return { onSeek, slider, ...utils };
}

describe('Timeline touch scrubbing (fable M-F8)', () => {
  it('touchstart -> touchmove -> touchend scrubs continuously, then stops', () => {
    const { onSeek, slider } = setup();
    fireEvent.touchStart(slider, { touches: [{ clientX: 100 }] });
    fireEvent.touchMove(slider, { touches: [{ clientX: 200 }] });
    fireEvent.touchMove(slider, { touches: [{ clientX: 300 }] });
    expect(onSeek.mock.calls.map((c) => c[0])).toEqual([0, 60, 120]);
    fireEvent.touchEnd(slider, { touches: [], changedTouches: [{ clientX: 300 }] });
    fireEvent.touchMove(slider, { touches: [{ clientX: 150 }] });
    expect(onSeek).toHaveBeenCalledTimes(3);
  });

  it('clamps positions outside the track', () => {
    const { onSeek, slider } = setup();
    fireEvent.touchStart(slider, { touches: [{ clientX: 0 }] });
    fireEvent.touchMove(slider, { touches: [{ clientX: 999 }] });
    expect(onSeek.mock.calls.map((c) => c[0])).toEqual([0, 120]);
  });

  it('does not crash or seek on an empty touch list', () => {
    const { onSeek, slider } = setup();
    fireEvent.touchStart(slider, { touches: [{ clientX: 150 }] });
    expect(() => fireEvent.touchMove(slider, { touches: [] })).not.toThrow();
    expect(onSeek).toHaveBeenCalledTimes(1);
  });

  it('touchcancel ends the drag', () => {
    const { onSeek, slider } = setup();
    fireEvent.touchStart(slider, { touches: [{ clientX: 150 }] });
    fireEvent.touchCancel(slider, { touches: [] });
    fireEvent.touchMove(slider, { touches: [{ clientX: 250 }] });
    expect(onSeek).toHaveBeenCalledTimes(1);
  });

  it('a two-finger touch is not a scrub', () => {
    const { onSeek, slider } = setup();
    fireEvent.touchStart(slider, { touches: [{ clientX: 150 }, { clientX: 250 }] });
    fireEvent.touchMove(slider, { touches: [{ clientX: 200 }, { clientX: 260 }] });
    expect(onSeek).not.toHaveBeenCalled();
  });

  it('mouse drag removes its document listeners on mouseup and on unmount', () => {
    const { onSeek, slider, unmount } = setup();
    fireEvent.mouseDown(slider, { clientX: 200, button: 0 });
    fireEvent.mouseMove(document, { clientX: 300 });
    fireEvent.mouseUp(document);
    fireEvent.mouseMove(document, { clientX: 100 });
    expect(onSeek.mock.calls.map((c) => c[0])).toEqual([60, 120]);

    fireEvent.mouseDown(slider, { clientX: 200, button: 0 });
    unmount();
    fireEvent.mouseMove(document, { clientX: 100 });
    expect(onSeek).toHaveBeenCalledTimes(3);
  });

  it('keyboard arrows seek and the slider exposes a readable value', () => {
    const { onSeek, slider } = setup();
    expect(slider.getAttribute('aria-valuetext')).toBe('0:00 of 2:00');
    fireEvent.keyDown(slider, { key: 'ArrowRight' });
    fireEvent.keyDown(slider, { key: 'End' });
    expect(onSeek.mock.calls.map((c) => c[0])).toEqual([5, 120]);
  });

  it('a second finger mid-scrub cancels the scrub', () => {
    const { onSeek, slider } = setup();
    fireEvent.touchStart(slider, { touches: [{ clientX: 150 }] });
    fireEvent.touchMove(slider, { touches: [{ clientX: 200 }, { clientX: 260 }] });
    // Lifting back to one finger does not resume: the drag ended.
    fireEvent.touchMove(slider, { touches: [{ clientX: 250 }] });
    expect(onSeek.mock.calls.map((c) => c[0])).toEqual([30]);
  });

  it('handled arrow keys do not reach the document playback shortcuts', () => {
    const { onSeek, slider } = setup();
    const onDocKey = vi.fn();
    document.addEventListener('keydown', onDocKey);
    try {
      fireEvent.keyDown(slider, { key: 'ArrowRight', code: 'ArrowRight' });
      fireEvent.keyDown(slider, { key: 'ArrowLeft', code: 'ArrowLeft' });
      expect(onDocKey).not.toHaveBeenCalled();
      expect(onSeek).toHaveBeenCalledTimes(2);
      // Keys the slider ignores still bubble (Space -> play/pause).
      fireEvent.keyDown(slider, { key: ' ', code: 'Space' });
      expect(onDocKey).toHaveBeenCalledTimes(1);
    } finally {
      document.removeEventListener('keydown', onDocKey);
    }
  });
});
