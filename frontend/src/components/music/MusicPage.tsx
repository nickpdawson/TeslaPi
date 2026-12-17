import { useState, useEffect, useCallback } from 'preact/hooks';
import { useMusic } from '../../hooks/useMusic';
import { OnTeslaTab } from './OnTeslaTab';
import { LibraryTab } from './LibraryTab';
import type { MusicPageTab, MusicIndexingStatus, MusicLibraryStats } from '../../api/types';

function IndexingBanner({
  status,
  onRetry,
  retryDisabled,
}: {
  status: MusicIndexingStatus;
  onRetry: () => void;
  retryDisabled: boolean;
}) {
  if (status.active) {
    const walked = status.walked_artists ?? 0;
    const totalArtists = status.total_artists ?? 0;
    const walkingArtists = totalArtists > 0 && walked < totalArtists;
    const progress = walkingArtists
      ? Math.round((walked / totalArtists) * 100)
      : status.total_files > 0
        ? Math.round((status.indexed_files / status.total_files) * 100)
        : 0;

    return (
      <div class="music-page__indexing-banner" role="status">
        <span class="music-page__indexing-label animate-pulse">Indexing library...</span>
        <span class="font-mono text-sm">
          {walkingArtists
            ? `${walked.toLocaleString()} / ${totalArtists.toLocaleString()} artists · ${status.indexed_files.toLocaleString()} files (${progress}%)`
            : `${status.indexed_files.toLocaleString()} / ${status.total_files.toLocaleString()} files (${progress}%)`}
        </span>
      </div>
    );
  }

  if (!status.error && status.complete !== false) return null;

  // A walk that got through some artists but not all is incomplete, not failed:
  // the backend sets both complete=false and an error that already explains it.
  const walked = status.walked_artists ?? 0;
  const failed = Boolean(status.error) && (status.complete !== false || walked === 0);
  const skipped = status.skipped_artists ?? 0;
  let detail: string;
  if (status.error) {
    detail = status.error;
  } else {
    detail = status.total_artists
      ? `Only ${walked.toLocaleString()} of ${status.total_artists.toLocaleString()} artists were indexed.`
      : 'The last index run stopped before it finished.';
    if (skipped > 0) {
      detail += ` ${skipped.toLocaleString()} artist${skipped !== 1 ? 's' : ''} skipped.`;
    }
  }

  return (
    <div
      class={`music-page__index-warning ${failed ? 'music-page__index-warning--error' : ''}`}
      role="alert"
    >
      <div class="music-page__index-warning-text">
        <div class="font-semibold">{failed ? 'Indexing failed' : 'Library index is incomplete'}</div>
        <div class="text-sm">{detail} Sync only sees indexed music.</div>
      </div>
      <button class="btn btn--ghost btn--sm" onClick={onRetry} disabled={retryDisabled}>
        Retry Re-index
      </button>
    </div>
  );
}

function IndexSummary({ stats }: { stats: MusicLibraryStats }) {
  const unsynced = stats.unsynced_tracks ?? 0;
  return (
    <div class="music-page__index-summary text-xs text-muted">
      <span>
        {stats.total_artists.toLocaleString()} artists &middot; {stats.total_tracks.toLocaleString()} tracks indexed
        {unsynced > 0 && <> &middot; {unsynced.toLocaleString()} unsynced</>}
      </span>
      {stats.index_complete === false && (
        <span class="music-page__badge music-page__badge--warning">Index incomplete</span>
      )}
    </div>
  );
}

function CarIcon() {
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M5 17h14v-5l-2-6H7l-2 6v5z" />
      <circle cx="7.5" cy="17.5" r="1.5" />
      <circle cx="16.5" cy="17.5" r="1.5" />
    </svg>
  );
}

function LibraryIcon() {
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M9 18V5l12-2v13" />
      <circle cx="6" cy="18" r="3" />
      <circle cx="18" cy="16" r="3" />
    </svg>
  );
}

export function MusicPage({ path: _path }: { path?: string }) {
  const music = useMusic();
  const [activeTab, setActiveTab] = useState<MusicPageTab>('on-tesla');

  // Initial data load
  // Initial data load. Indexing and syncing can be started by the backend
  // (auto-sync, a run from another tab), so pick up any in-flight work here.
  useEffect(() => {
    music.fetchStats();
    music.pollIndexingStatus();
    music.fetchSyncStatus().then((s) => {
      if (s && (s.status === 'running' || s.status === 'pending')) music.startSyncPolling();
    });
  }, []);

  const handleIndexLibrary = useCallback(async () => {
    await music.indexLibrary();
  }, [music.indexLibrary]);

  const handleCancelSync = useCallback(async () => {
    await music.cancelSync();
  }, [music.cancelSync]);

  const syncJob = music.syncStatus?.job ?? null;
  const syncActive = syncJob?.status === 'running' || syncJob?.status === 'pending';
  const indexingActive = Boolean(music.indexingStatus?.active);

  return (
    <div class="music-page">
      {/* Header */}
      <div class="music-page__header">
        <div class="music-page__title-row">
          <h1 class="text-2xl font-bold">Music</h1>
          <div class="music-page__header-actions">
            <button
              class="btn btn--ghost btn--sm"
              onClick={handleIndexLibrary}
              disabled={indexingActive || syncActive}
            >
              {indexingActive ? 'Indexing...' : 'Re-index'}
            </button>
          </div>
        </div>

        {music.stats && <IndexSummary stats={music.stats} />}

        {music.error && (
          <div class="music-page__error" role="alert">
            <span class="music-page__error-text text-sm">{music.error}</span>
            <button
              class="music-page__error-dismiss"
              onClick={music.clearError}
              aria-label="Dismiss error"
            >
              &times;
            </button>
          </div>
        )}

        {music.indexingStatus && (
          <IndexingBanner
            status={music.indexingStatus}
            onRetry={handleIndexLibrary}
            retryDisabled={indexingActive || syncActive}
          />
        )}

        {/* Tab selector */}
        <div class="music-page__tab-selector">
          <button
            class={`music-page__tab-btn ${activeTab === 'on-tesla' ? 'music-page__tab-btn--active' : ''}`}
            onClick={() => setActiveTab('on-tesla')}
          >
            <CarIcon />
            <span>On Tesla</span>
          </button>
          <button
            class={`music-page__tab-btn ${activeTab === 'library' ? 'music-page__tab-btn--active' : ''}`}
            onClick={() => setActiveTab('library')}
          >
            <LibraryIcon />
            <span>Library</span>
          </button>
        </div>
      </div>

      {/* Tab content */}
      <div class="music-page__content">
        {activeTab === 'on-tesla' && (
          <OnTeslaTab
            localMusic={music.localMusic}
            localMusicLoading={music.localMusicLoading}
            syncJob={syncJob}
            syncActive={syncActive}
            indexingActive={indexingActive}
            onFetchLocalMusic={music.fetchLocalMusic}
            onDeleteLocalMusic={music.deleteLocalMusic}
            onStartFullSync={music.startFullSync}
            onStartNewSync={music.startNewSync}
            onCancelSync={handleCancelSync}
          />
        )}
        {activeTab === 'library' && (
          <LibraryTab
            syncJob={syncJob}
            syncActive={syncActive}
            indexingActive={indexingActive}
            onCancelSync={handleCancelSync}
            onFetchLocalMusic={music.fetchLocalMusic}
            onStartSyncPolling={music.startSyncPolling}
          />
        )}
      </div>
    </div>
  );
}
