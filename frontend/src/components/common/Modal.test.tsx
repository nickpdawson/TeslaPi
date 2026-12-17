import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, cleanup, fireEvent } from '@testing-library/preact';
import { Modal } from './Modal';

afterEach(cleanup);

describe('Modal (a11y + double-fire guard, iter 35)', () => {
  it('exposes dialog semantics with a labelled title', () => {
    const { getByRole } = render(
      <Modal open onClose={() => {}} title="Delete Artist">body</Modal>,
    );
    const dialog = getByRole('dialog');
    expect(dialog.getAttribute('aria-modal')).toBe('true');
    const labelId = dialog.getAttribute('aria-labelledby');
    expect(labelId).toBeTruthy();
    expect(document.getElementById(labelId!)?.textContent).toBe('Delete Artist');
  });

  it('pending disables confirm AND cancel so the action cannot double-fire', () => {
    // The double-fire guard is "buttons disabled while pending" — a real browser then
    // suppresses further clicks. (jsdom's fireEvent dispatches to disabled elements
    // anyway, so we assert the disabled state, which is the actual guarantee.)
    const { getByText } = render(
      <Modal open onClose={() => {}} onConfirm={() => {}} title="X" confirmLabel="Delete" pending>body</Modal>,
    );
    expect((getByText('Delete') as HTMLButtonElement).disabled).toBe(true);
    expect((getByText('Cancel') as HTMLButtonElement).disabled).toBe(true);
  });

  it('fires onConfirm when not pending', () => {
    const onConfirm = vi.fn();
    const { getByText } = render(
      <Modal open onClose={() => {}} onConfirm={onConfirm} title="X" confirmLabel="Delete">body</Modal>,
    );
    fireEvent.click(getByText('Delete'));
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it('renders nothing when closed', () => {
    const { queryByRole } = render(<Modal open={false} onClose={() => {}} title="X">b</Modal>);
    expect(queryByRole('dialog')).toBeNull();
  });
});

const nextFrame = () => new Promise<void>((r) => requestAnimationFrame(() => r()));

describe('Modal focus management (Phase 6b)', () => {
  it('focuses the first enabled form field, else the first button', async () => {
    const { getByLabelText, unmount } = render(
      <Modal open onClose={() => {}} onConfirm={() => {}} title="Form">
        <button type="button">Show</button>
        <label for="f1">Name</label>
        <input id="f1" />
      </Modal>,
    );
    await nextFrame();
    expect(document.activeElement).toBe(getByLabelText('Name'));
    unmount();

    const { getByText } = render(
      <Modal open onClose={() => {}} onConfirm={() => {}} title="Confirm" confirmLabel="Delete">body</Modal>,
    );
    await nextFrame();
    expect(document.activeElement).toBe(getByText('Cancel'));
  });

  it('traps Tab and Shift+Tab inside the dialog', async () => {
    const { getByText } = render(
      <Modal open onClose={() => {}} onConfirm={() => {}} title="Trap" confirmLabel="OK">body</Modal>,
    );
    await nextFrame();
    const cancel = getByText('Cancel');
    const ok = getByText('OK');
    ok.focus();
    fireEvent.keyDown(document, { key: 'Tab' });
    expect(document.activeElement).toBe(cancel);
    fireEvent.keyDown(document, { key: 'Tab', shiftKey: true });
    expect(document.activeElement).toBe(ok);
    // Focus that escaped the dialog is pulled back in.
    (document.activeElement as HTMLElement).blur();
    fireEvent.keyDown(document, { key: 'Tab' });
    expect(document.activeElement).toBe(cancel);
  });

  it('Escape closes unless pending', () => {
    const onClose = vi.fn();
    const { rerender } = render(<Modal open onClose={onClose} title="E" pending>b</Modal>);
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(onClose).not.toHaveBeenCalled();
    rerender(<Modal open onClose={onClose} title="E">b</Modal>);
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('returns focus to the opener on close', async () => {
    const opener = document.createElement('button');
    opener.textContent = 'open';
    document.body.appendChild(opener);
    opener.focus();
    const { rerender } = render(<Modal open onClose={() => {}} title="R">b</Modal>);
    await nextFrame();
    expect(document.activeElement).not.toBe(opener);
    rerender(<Modal open={false} onClose={() => {}} title="R">b</Modal>);
    expect(document.activeElement).toBe(opener);
    opener.remove();
  });

  it('traps Tab on the card when pending leaves nothing focusable', async () => {
    const outside = document.createElement('button');
    document.body.appendChild(outside);
    render(<Modal open onClose={() => {}} onConfirm={() => {}} title="Busy" pending>Working</Modal>);
    await nextFrame();
    const card = document.querySelector<HTMLElement>('[role="dialog"]')!;
    outside.focus();
    fireEvent.keyDown(document, { key: 'Tab' });
    expect(document.activeElement).toBe(card);
    fireEvent.keyDown(document, { key: 'Tab', shiftKey: true });
    expect(document.activeElement).toBe(card);
    outside.remove();
  });

  it('does not throw or refocus when the opener was removed before close', async () => {
    const opener = document.createElement('button');
    document.body.appendChild(opener);
    opener.focus();
    const { rerender } = render(<Modal open onClose={() => {}} title="Gone">b</Modal>);
    await nextFrame();
    opener.remove();
    const focusSpy = vi.spyOn(opener, 'focus');
    expect(() => rerender(<Modal open={false} onClose={() => {}} title="Gone">b</Modal>)).not.toThrow();
    expect(focusSpy).not.toHaveBeenCalled();
    expect(document.activeElement).not.toBe(opener);
  });
});
