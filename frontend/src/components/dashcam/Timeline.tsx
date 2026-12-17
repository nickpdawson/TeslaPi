import { useCallback, useEffect, useRef } from 'preact/hooks';
import type { DashcamClip } from '../../api/types';
import type { PlaybackState } from '../../hooks/useDashcamPlayback';

interface TimelineProps {
  state: PlaybackState;
  clips: DashcamClip[];
  onSeek: (time: number) => void;
  sentryTriggerTime?: number;
}

function formatTime(seconds: number): string {
  const m = Math.floor(seconds / 60);
  const s = Math.floor(seconds % 60);
  return `${m}:${s.toString().padStart(2, '0')}`;
}

export function Timeline({ state, clips, onSeek, sentryTriggerTime }: TimelineProps) {
  const trackRef = useRef<HTMLDivElement>(null);
  const draggingRef = useRef(false);

  const clipDurations = clips.map(c => c.duration ?? 60);
  const totalDuration = state.duration || 1;

  // Compute clip boundary positions as fractions
  const clipBoundaries: number[] = [];
  let cumulative = 0;
  for (let i = 0; i < clipDurations.length - 1; i++) {
    cumulative += clipDurations[i];
    clipBoundaries.push(cumulative / totalDuration);
  }

  const progress = totalDuration > 0 ? (state.currentTime / totalDuration) * 100 : 0;

  // Returns null when the event carries no usable coordinate (touchend/touchcancel,
  // or a touch list emptied by the browser), so callers skip the seek.
  const getTimeFromEvent = useCallback((e: MouseEvent | TouchEvent): number | null => {
    const track = trackRef.current;
    if (!track) return null;
    let clientX: number;
    if ('touches' in e) {
      const touch = e.touches[0] ?? e.changedTouches?.[0];
      if (!touch) return null;
      clientX = touch.clientX;
    } else {
      clientX = e.clientX;
    }
    const rect = track.getBoundingClientRect();
    if (!(rect.width > 0)) return null;
    const fraction = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    return fraction * totalDuration;
  }, [totalDuration]);

  const seekFrom = useCallback((e: MouseEvent | TouchEvent) => {
    const t = getTimeFromEvent(e);
    if (t !== null) onSeek(t);
  }, [getTimeFromEvent, onSeek]);

  // Document-level mouse listeners live only for the length of a drag; this holds the
  // remover so an unmount mid-drag doesn't leak them.
  const detachMouseRef = useRef<(() => void) | null>(null);

  useEffect(() => () => {
    detachMouseRef.current?.();
    draggingRef.current = false;
  }, []);

  const handlePointerDown = useCallback((e: MouseEvent) => {
    if (e.button !== undefined && e.button !== 0) return;
    detachMouseRef.current?.();
    draggingRef.current = true;
    seekFrom(e);

    const handleMove = (me: MouseEvent) => {
      if (draggingRef.current) seekFrom(me);
    };

    const detach = () => {
      draggingRef.current = false;
      document.removeEventListener('mousemove', handleMove);
      document.removeEventListener('mouseup', detach);
      detachMouseRef.current = null;
    };

    document.addEventListener('mousemove', handleMove);
    document.addEventListener('mouseup', detach);
    detachMouseRef.current = detach;
  }, [seekFrom]);

  const handleTouchStart = useCallback((e: TouchEvent) => {
    // Multi-touch (pinch) is not a scrub.
    if (e.touches.length !== 1) {
      draggingRef.current = false;
      return;
    }
    draggingRef.current = true;
    seekFrom(e);
  }, [seekFrom]);

  // Touch drag: touch events keep targeting the element the touch started on, so a
  // continuous scrub works without document listeners. touch-action:none (below)
  // stops the page from scrolling under the finger.
  const handleTouchMove = useCallback((e: TouchEvent) => {
    if (!draggingRef.current) return;
    // A second finger mid-scrub turns it into a pinch: stop scrubbing.
    if (e.touches.length !== 1) {
      draggingRef.current = false;
      return;
    }
    if (e.cancelable) e.preventDefault();
    seekFrom(e);
  }, [seekFrom]);

  const handleTouchEnd = useCallback(() => {
    draggingRef.current = false;
  }, []);

  // Keyboard support for the slider role — arrows/Home/End seek.
  const handleKeyDown = useCallback((e: KeyboardEvent) => {
    const step = 5;
    let next: number | null = null;
    if (e.key === 'ArrowLeft') next = Math.max(0, state.currentTime - step);
    else if (e.key === 'ArrowRight') next = Math.min(totalDuration, state.currentTime + step);
    else if (e.key === 'Home') next = 0;
    else if (e.key === 'End') next = totalDuration;
    if (next !== null) {
      e.preventDefault();
      // useDashcamPlayback also maps the arrows (10s skip) on document; don't double-seek.
      e.stopPropagation();
      onSeek(next);
    }
  }, [state.currentTime, totalDuration, onSeek]);

  return (
    <div class="dashcam-timeline">
      <div
        class="timeline-bar-container"
        style={{ touchAction: 'none' }}
        onMouseDown={handlePointerDown}
        onTouchStart={handleTouchStart}
        onTouchMove={handleTouchMove}
        onTouchEnd={handleTouchEnd}
        onTouchCancel={handleTouchEnd}
        onKeyDown={handleKeyDown}
        ref={trackRef}
        role="slider"
        aria-label="Playback position"
        aria-valuemin={0}
        aria-valuemax={totalDuration}
        aria-valuenow={state.currentTime}
        aria-valuetext={`${formatTime(state.currentTime)} of ${formatTime(totalDuration)}`}
        tabIndex={0}
      >
        <div class="timeline-bar-track">
          <div
            class="timeline-bar-progress"
            style={{ width: `${progress}%` }}
          />
          {clipBoundaries.map((pos, i) => (
            <div
              key={i}
              class="timeline-clip-divider"
              style={{ left: `${pos * 100}%` }}
            />
          ))}
          {sentryTriggerTime !== undefined && (
            <div
              class="timeline-sentry-marker"
              style={{ left: `${(sentryTriggerTime / totalDuration) * 100}%` }}
              title="Sentry trigger"
            />
          )}
        </div>
      </div>
      <div class="timeline-time">
        <span>{formatTime(state.currentTime)}</span>
        <span>
          Clip {state.currentClipIndex + 1}/{clips.length}
        </span>
        <span>{formatTime(totalDuration)}</span>
      </div>
    </div>
  );
}
