/** Write on secure origins and retain the clipboard path used by the intranet Viewer. */
export async function copyText(text: string): Promise<boolean> {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch { /* Fall through to synchronous copy. */ }
  }
  const input = document.createElement('textarea');
  const focused = document.activeElement;
  input.value = text;
  input.readOnly = true;
  input.style.cssText = 'position:fixed;left:-9999px;top:0';
  document.body.append(input);
  try {
    input.focus({ preventScroll: true });
    input.select();
    return document.execCommand?.('copy') ?? false;
  } catch { return false; }
  finally {
    input.remove();
    if (focused instanceof HTMLElement) focused.focus({ preventScroll: true });
  }
}
