import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, cleanup } from '@testing-library/preact';

// Shell polls /status on mount; keep the test off the network.
vi.mock('../../hooks/useStatus', () => ({ useStatus: () => {} }));

import { Shell, isActiveRoute } from './Shell';

afterEach(() => {
  cleanup();
  window.history.pushState({}, '', '/');
});

describe('Shell persistent navigation (fable H15)', () => {
  it('links every main page, including Files which had no entry point', () => {
    const { getByRole } = render(<Shell><p>page</p></Shell>);
    const nav = getByRole('navigation', { name: 'Main' });
    const hrefs = Array.from(nav.querySelectorAll('a')).map((a) => a.getAttribute('href'));
    expect(hrefs).toEqual(['/', '/dashcam', '/music', '/files', '/network', '/settings']);
  });

  it('marks the current route with aria-current', () => {
    window.history.pushState({}, '', '/files');
    const { getByRole } = render(<Shell><p>page</p></Shell>);
    const nav = getByRole('navigation', { name: 'Main' });
    const current = nav.querySelectorAll('a[aria-current="page"]');
    expect(current).toHaveLength(1);
    expect(current[0].getAttribute('href')).toBe('/files');
    expect(current[0].className).toContain('main-nav__link--active');
  });

  it('gives each link an accessible name for the icon-only layout', () => {
    const { getByRole } = render(<Shell><p>page</p></Shell>);
    for (const name of ['Dashboard', 'Dashcam', 'Music', 'Files', 'Network', 'Settings']) {
      expect(getByRole('link', { name })).toBeTruthy();
    }
  });
});

describe('isActiveRoute', () => {
  it('matches the dashboard only on /', () => {
    expect(isActiveRoute('/', '/')).toBe(true);
    expect(isActiveRoute('/files', '/')).toBe(false);
  });

  it('matches sub-paths and ignores query strings', () => {
    expect(isActiveRoute('/settings?tab=ha', '/settings')).toBe(true);
    expect(isActiveRoute('/dashcam/2026-01-01', '/dashcam')).toBe(true);
    expect(isActiveRoute('/musicx', '/music')).toBe(false);
  });
});
