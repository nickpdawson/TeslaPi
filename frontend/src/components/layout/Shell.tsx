import type { ComponentChildren, JSX } from 'preact';
import { useRouter, getCurrentUrl } from 'preact-router';
import { theme, toggleTheme } from '../../stores/appState';
import { StatusBar } from './StatusBar';
import { ToastContainer } from '../common/Toast';
import { useStatus } from '../../hooks/useStatus';

interface ShellProps {
  children: ComponentChildren;
}

function SunIcon() {
  return (
    <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <circle cx="12" cy="12" r="5" />
      <line x1="12" y1="1" x2="12" y2="3" />
      <line x1="12" y1="21" x2="12" y2="23" />
      <line x1="4.22" y1="4.22" x2="5.64" y2="5.64" />
      <line x1="18.36" y1="18.36" x2="19.78" y2="19.78" />
      <line x1="1" y1="12" x2="3" y2="12" />
      <line x1="21" y1="12" x2="23" y2="12" />
      <line x1="4.22" y1="19.78" x2="5.64" y2="18.36" />
      <line x1="18.36" y1="5.64" x2="19.78" y2="4.22" />
    </svg>
  );
}

function MoonIcon() {
  return (
    <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M21 12.79A9 9 0 1111.21 3 7 7 0 0021 12.79z" />
    </svg>
  );
}

function HomeIcon() {
  return (
    <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M3 9l9-7 9 7v11a2 2 0 01-2 2H5a2 2 0 01-2-2z" />
      <polyline points="9 22 9 12 15 12 15 22" />
    </svg>
  );
}

function CameraIcon() {
  return (
    <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <polygon points="23 7 16 12 23 17 23 7" />
      <rect x="1" y="5" width="15" height="14" rx="2" ry="2" />
    </svg>
  );
}

function MusicIcon() {
  return (
    <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M9 18V5l12-2v13" />
      <circle cx="6" cy="18" r="3" />
      <circle cx="18" cy="16" r="3" />
    </svg>
  );
}

function FolderIcon() {
  return (
    <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M22 19a2 2 0 01-2 2H4a2 2 0 01-2-2V5a2 2 0 012-2h5l2 3h9a2 2 0 012 2z" />
    </svg>
  );
}

function NetworkIcon() {
  return (
    <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M5 12.55a11 11 0 0114.08 0" />
      <path d="M1.42 9a16 16 0 0121.16 0" />
      <path d="M8.53 16.11a6 6 0 016.95 0" />
      <line x1="12" y1="20" x2="12.01" y2="20" />
    </svg>
  );
}

function SettingsIcon() {
  return (
    <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <circle cx="12" cy="12" r="3" />
      <path d="M19.4 15a1.65 1.65 0 00.33 1.82l.06.06a2 2 0 010 2.83 2 2 0 01-2.83 0l-.06-.06a1.65 1.65 0 00-1.82-.33 1.65 1.65 0 00-1 1.51V21a2 2 0 01-4 0v-.09A1.65 1.65 0 009 19.4a1.65 1.65 0 00-1.82.33l-.06.06a2 2 0 01-2.83 0 2 2 0 010-2.83l.06-.06A1.65 1.65 0 004.68 15a1.65 1.65 0 00-1.51-1H3a2 2 0 010-4h.09A1.65 1.65 0 004.6 9a1.65 1.65 0 00-.33-1.82l-.06-.06a2 2 0 012.83-2.83l.06.06A1.65 1.65 0 009 4.68a1.65 1.65 0 001-1.51V3a2 2 0 014 0v.09a1.65 1.65 0 001 1.51 1.65 1.65 0 001.82-.33l.06-.06a2 2 0 012.83 2.83l-.06.06A1.65 1.65 0 0019.4 9a1.65 1.65 0 001.51 1H21a2 2 0 010 4h-.09a1.65 1.65 0 00-1.51 1z" />
    </svg>
  );
}

export const NAV_ITEMS: { href: string; label: string; icon: () => JSX.Element }[] = [
  { href: '/', label: 'Dashboard', icon: HomeIcon },
  { href: '/dashcam', label: 'Dashcam', icon: CameraIcon },
  { href: '/music', label: 'Music', icon: MusicIcon },
  { href: '/files', label: 'Files', icon: FolderIcon },
  { href: '/network', label: 'Network', icon: NetworkIcon },
  { href: '/settings', label: 'Settings', icon: SettingsIcon },
];

/** "/" matches only the dashboard; every other item also matches its sub-paths. */
export function isActiveRoute(url: string, href: string): boolean {
  const path = url.split(/[?#]/)[0] || '/';
  if (href === '/') return path === '/';
  return path === href || path.startsWith(`${href}/`);
}

function MainNav() {
  // useRouter is only here to re-render on navigation. Its url is a stale snapshot
  // outside a Router, so read the live location instead.
  useRouter();
  const url = getCurrentUrl();

  return (
    <nav class="main-nav" aria-label="Main">
      {NAV_ITEMS.map(({ href, label, icon: Icon }) => {
        const active = isActiveRoute(url, href);
        return (
          <a
            key={href}
            href={href}
            class={`main-nav__link${active ? ' main-nav__link--active' : ''}`}
            aria-current={active ? 'page' : undefined}
            title={label}
            aria-label={label}
          >
            <Icon />
            <span class="main-nav__label">{label}</span>
          </a>
        );
      })}
    </nav>
  );
}

export function Shell({ children }: ShellProps) {
  // Poll status on every page — keeps the Connected/Offline indicator accurate
  useStatus();

  return (
    <div style={{ minHeight: '100vh' }}>
      <header class="app-header">
        <div class="app-header__inner">
          <a href="/" class="app-header__brand" style={{ textDecoration: 'none' }}>
            <h1 class="app-header__title">
              Tesla<span>Pi</span>
            </h1>
          </a>

          <MainNav />

          <div class="app-header__actions">
            <StatusBar />

            <button
              class="header-btn"
              onClick={toggleTheme}
              aria-label={`Switch to ${theme.value === 'dark' ? 'light' : 'dark'} mode`}
              title={`Switch to ${theme.value === 'dark' ? 'light' : 'dark'} mode`}
            >
              {theme.value === 'dark' ? <SunIcon /> : <MoonIcon />}
            </button>
          </div>
        </div>
      </header>

      <main class="app-main">
        {children}
      </main>

      <ToastContainer />
    </div>
  );
}
