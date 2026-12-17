import { useCallback, useRef, useState } from 'preact/hooks';
import type { DashcamEventDetail, CameraAngle, ViewerLayout } from '../../api/types';
import { useDashcamPlayback, ALL_CAMERAS, CAMERA_LABELS } from '../../hooks/useDashcamPlayback';
import { VideoGrid } from './VideoGrid';
import { Timeline } from './Timeline';
import { PlaybackControls } from './PlaybackControls';
import { LayoutSelector } from './LayoutSelector';

const LAYOUT_STORAGE_KEY = 'teslapi-dashcam-layout';

function getStoredLayout(): ViewerLayout {
  try {
    const stored = localStorage.getItem(LAYOUT_STORAGE_KEY);
    if (stored) return stored as ViewerLayout;
  } catch { /* ignore */ }
  return 'front-focus';
}

interface DashcamViewerProps {
  event: DashcamEventDetail | null;
}

export function DashcamViewer({ event }: DashcamViewerProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const [layout, setLayout] = useState<ViewerLayout>(getStoredLayout);
  const [focusedCamera, setFocusedCamera] = useState<CameraAngle>('front');
  const [secondaryCamera, setSecondaryCamera] = useState<CameraAngle>('back');

  const clips = event?.clips ?? [];
  const [playbackState, playbackControls] = useDashcamPlayback(clips);

  const currentClip = clips[playbackState.currentClipIndex] ?? null;

  const handleLayoutChange = useCallback((newLayout: ViewerLayout) => {
    setLayout(newLayout);
    try {
      localStorage.setItem(LAYOUT_STORAGE_KEY, newLayout);
    } catch { /* ignore */ }
  }, []);

  const handleCameraFocus = useCallback((camera: CameraAngle) => {
    setSecondaryCamera(focusedCamera);
    setFocusedCamera(camera);
  }, [focusedCamera]);

  const handleFullscreen = useCallback(() => {
    if (!containerRef.current) return;
    if (document.fullscreenElement) {
      document.exitFullscreen().catch(() => {});
    } else {
      containerRef.current.requestFullscreen().catch(() => {});
    }
  }, []);

  const handleDownload = useCallback(() => {
    if (!currentClip) return;
    const frontUrl = currentClip.cameras['front'] ?? Object.values(currentClip.cameras)[0];
    if (frontUrl) {
      const a = document.createElement('a');
      a.href = frontUrl;
      a.download = '';
      a.click();
    }
  }, [currentClip]);

  // Determine available cameras for camera selector (single/side-by-side)
  const availableCameras = currentClip
    ? ALL_CAMERAS.filter(c => currentClip.cameras[c])
    : [];

  const showCameraSelector = layout === 'single' || layout === 'side-by-side';

  if (event?.encrypted) {
    return (
      <div class="dashcam-main" ref={containerRef}>
        <EncryptedEvent event={event} />
      </div>
    );
  }

  return (
    <div class="dashcam-main" ref={containerRef}>
      {/* Layout selector bar */}
      <LayoutSelector layout={layout} onLayoutChange={handleLayoutChange} />

      {/* Camera selector for single/side-by-side modes */}
      {showCameraSelector && currentClip && (
        <div class="camera-selector" role="group" aria-label="Camera">
          {availableCameras.map(cam => (
            <button
              key={cam}
              type="button"
              aria-pressed={cam === focusedCamera}
              class={`camera-selector-btn${cam === focusedCamera ? ' active' : ''}`}
              onClick={() => handleCameraFocus(cam)}
              onKeyDown={(e) => {
                // Native Space activation still happens; the document play/pause shortcut doesn't.
                if (e.key === ' ' || e.key === 'Spacebar') e.stopPropagation();
              }}
            >
              {CAMERA_LABELS[cam]}
            </button>
          ))}
        </div>
      )}

      {/* Video grid */}
      <VideoGrid
        clip={currentClip}
        layout={layout}
        focusedCamera={focusedCamera}
        secondaryCamera={secondaryCamera}
        onCameraFocus={handleCameraFocus}
        controls={playbackControls}
      />

      {/* Timeline and controls (only when event is loaded) */}
      {event && (
        <>
          <Timeline
            state={playbackState}
            clips={clips}
            onSeek={playbackControls.seek}
            sentryTriggerTime={event.type === 'sentry' ? 60 : undefined}
          />
          <PlaybackControls
            state={playbackState}
            controls={playbackControls}
            clipCount={clips.length}
            onFullscreen={handleFullscreen}
            onDownload={handleDownload}
          />
        </>
      )}
    </div>
  );
}

// The car encrypted these clips, so a browser <video> can't decode them. Offer the
// files themselves: dashcam.tesla.com decrypts them locally for the car's account.
function EncryptedEvent({ event }: { event: DashcamEventDetail }) {
  return (
    <div class="dashcam-encrypted">
      <h2>Encrypted clip</h2>
      <p>
        The car recorded this event with dashcam encryption on, so it can't play here.
        It is archived on the NAS. To watch it, download the files and open them at{' '}
        <a href="https://dashcam.tesla.com" target="_blank" rel="noopener noreferrer">dashcam.tesla.com</a>
        {' '}signed in to the car's Tesla account, or play it in the car's Dashcam app.
      </p>
      <p>To stop encrypting new clips: in the car, Controls &gt; Safety &gt; Encrypt Dashcam Recordings.</p>
      <ul class="dashcam-encrypted-files">
        {event.clips.flatMap(clip =>
          Object.entries(clip.cameras).map(([camera, url]) => (
            <li key={url}>
              <a href={url} download>{clip.timestamp} {CAMERA_LABELS[camera as CameraAngle] ?? camera}</a>
            </li>
          )),
        )}
      </ul>
    </div>
  );
}
