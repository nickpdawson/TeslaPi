import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, cleanup, fireEvent, waitFor } from '@testing-library/preact';
import { AddWiFiModal } from './AddWiFiModal';
import { notifications } from '../../stores/appState';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  notifications.value = [];
});

const ssidInput = (c: Element) => c.querySelector('#add-wifi-ssid') as HTMLInputElement;
const passwordInput = (c: Element) => c.querySelector('#add-wifi-password') as HTMLInputElement;

describe('AddWiFiModal (Phase 6b: shared Modal, reset in effect)', () => {
  it('renders inside the shared accessible dialog', () => {
    const { getByRole } = render(
      <AddWiFiModal open onClose={() => {}} onAdd={async () => {}} />,
    );
    const dialog = getByRole('dialog');
    expect(dialog.getAttribute('aria-modal')).toBe('true');
    const labelId = dialog.getAttribute('aria-labelledby');
    expect(document.getElementById(labelId!)?.textContent).toBe('Add WiFi Network');
    // No second, hand-rolled overlay.
    expect(document.querySelectorAll('.modal-overlay').length).toBe(1);
  });

  it('resets the form when reopened', async () => {
    const props = { onClose: () => {}, onAdd: async () => {} };
    const { container, rerender } = render(<AddWiFiModal open {...props} />);
    fireEvent.input(ssidInput(container), { target: { value: 'Cabin' } });
    fireEvent.input(passwordInput(container), { target: { value: 'secret' } });
    expect(ssidInput(container).value).toBe('Cabin');

    rerender(<AddWiFiModal open={false} {...props} />);
    rerender(<AddWiFiModal open {...props} />);
    await waitFor(() => expect(ssidInput(container).value).toBe(''));
    expect(passwordInput(container).value).toBe('');
  });

  it('reopening with a prefill sets the SSID and locks it', async () => {
    const props = { onClose: () => {}, onAdd: async () => {} };
    const { container, rerender } = render(<AddWiFiModal open={false} {...props} />);
    rerender(<AddWiFiModal open prefillSsid="Garage" {...props} />);
    await waitFor(() => expect(ssidInput(container).value).toBe('Garage'));
    expect(ssidInput(container).disabled).toBe(true);
  });

  it('submits trimmed values and closes after the success message', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const onAdd = vi.fn(async () => {});
    const onClose = vi.fn();
    const { container, getByText } = render(
      <AddWiFiModal open onClose={onClose} onAdd={onAdd} />,
    );
    fireEvent.input(ssidInput(container), { target: { value: '  Home  ' } });
    fireEvent.input(passwordInput(container), { target: { value: 'pw' } });
    fireEvent.click(getByText('Test & Add'));
    await waitFor(() => expect(onAdd).toHaveBeenCalledWith('Home', 'pw', 10, true, false));
    await waitFor(() => expect(getByText('Successfully added Home')).toBeTruthy());
    expect(onClose).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1300);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('a reopen cancels the pending auto-close from the previous add', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const onClose = vi.fn();
    const onAdd = vi.fn(async () => {});
    const { container, getByText, rerender } = render(
      <AddWiFiModal open onClose={onClose} onAdd={onAdd} />,
    );
    fireEvent.input(ssidInput(container), { target: { value: 'Home' } });
    fireEvent.click(getByText('Test & Add'));
    await waitFor(() => expect(getByText('Successfully added Home')).toBeTruthy());
    rerender(<AddWiFiModal open={false} onClose={onClose} onAdd={onAdd} />);
    rerender(<AddWiFiModal open onClose={onClose} onAdd={onAdd} />);
    vi.advanceTimersByTime(2000);
    expect(onClose).not.toHaveBeenCalled();
  });

  it('shows the error and stays open when the add fails', async () => {
    const onClose = vi.fn();
    const { container, getByText, getByRole } = render(
      <AddWiFiModal open onClose={onClose} onAdd={async () => { throw new Error('Wrong password'); }} />,
    );
    fireEvent.input(ssidInput(container), { target: { value: 'Home' } });
    fireEvent.click(getByText('Test & Add'));
    await waitFor(() => expect(getByRole('alert').textContent).toContain('Wrong password'));
    expect(onClose).not.toHaveBeenCalled();
  });

  it('rejects an empty SSID without calling onAdd', () => {
    const onAdd = vi.fn(async () => {});
    const { getByText } = render(<AddWiFiModal open onClose={() => {}} onAdd={onAdd} />);
    fireEvent.click(getByText('Test & Add'));
    expect(onAdd).not.toHaveBeenCalled();
    expect(notifications.value.some((n) => n.message === 'SSID is required')).toBe(true);
  });

  it('Cancel closes', () => {
    const onClose = vi.fn();
    const { getByText } = render(<AddWiFiModal open onClose={onClose} onAdd={async () => {}} />);
    fireEvent.click(getByText('Cancel'));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('two clicks in the same tick call onAdd once', async () => {
    const onAdd = vi.fn(() => new Promise<void>(() => {}));
    const { container, getByText } = render(<AddWiFiModal open onClose={() => {}} onAdd={onAdd} />);
    fireEvent.input(ssidInput(container), { target: { value: 'Home' } });
    const btn = getByText('Test & Add');
    fireEvent.click(btn);
    fireEvent.click(btn);
    await Promise.resolve();
    expect(onAdd).toHaveBeenCalledTimes(1);
  });

  it('cannot submit again during the 1.2s success delay; the button stays disabled', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const onAdd = vi.fn(async () => {});
    const onClose = vi.fn();
    const { container, getByText, getByRole } = render(<AddWiFiModal open onClose={onClose} onAdd={onAdd} />);
    fireEvent.input(ssidInput(container), { target: { value: 'Home' } });
    fireEvent.click(getByText('Test & Add'));
    await waitFor(() => expect(getByText('Successfully added Home')).toBeTruthy());
    const confirm = getByRole('button', { name: 'Test & Add' }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    // jsdom dispatches clicks to disabled buttons; the handler guard must still hold.
    fireEvent.click(confirm);
    await Promise.resolve();
    expect(onAdd).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(1300);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('closing and reopening mid-request drops the result and never auto-closes', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let finish: () => void = () => {};
    const onAdd = vi.fn(() => new Promise<void>((r) => { finish = r; }));
    const onClose = vi.fn();
    const { container, getByText, rerender, queryByText } = render(
      <AddWiFiModal open onClose={onClose} onAdd={onAdd} />,
    );
    fireEvent.input(ssidInput(container), { target: { value: 'Home' } });
    fireEvent.click(getByText('Test & Add'));
    rerender(<AddWiFiModal open={false} onClose={onClose} onAdd={onAdd} />);
    rerender(<AddWiFiModal open onClose={onClose} onAdd={onAdd} />);
    finish();
    await Promise.resolve();
    await Promise.resolve();
    vi.advanceTimersByTime(2000);
    expect(onClose).not.toHaveBeenCalled();
    expect(queryByText('Successfully added Home')).toBeNull();
    // The reopened form is usable.
    await waitFor(() => expect((getByText('Test & Add') as HTMLButtonElement).disabled).toBe(false));
  });

  it('unmounting mid-request never calls onClose', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let finish: () => void = () => {};
    const onAdd = vi.fn(() => new Promise<void>((r) => { finish = r; }));
    const onClose = vi.fn();
    const { container, getByText, unmount } = render(<AddWiFiModal open onClose={onClose} onAdd={onAdd} />);
    fireEvent.input(ssidInput(container), { target: { value: 'Home' } });
    fireEvent.click(getByText('Test & Add'));
    unmount();
    finish();
    await Promise.resolve();
    await Promise.resolve();
    vi.advanceTimersByTime(2000);
    expect(onClose).not.toHaveBeenCalled();
  });
});
