/** 复制对话框内的文本，兼容普通 HTTP 内网部署。 */
export async function copyText(text: string, dialog: HTMLDialogElement): Promise<boolean> {
  if (!dialog.open || !dialog.isConnected) return false;
  try {
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // 浏览器拒绝剪贴板 API 时，仍可尝试用户主动触发的兼容复制。
  }
  if (!dialog.open || !dialog.isConnected) return false;
  const document = dialog.ownerDocument;
  const previousFocus = document.activeElement;
  const field = document.createElement("textarea");
  field.value = text;
  field.readOnly = true;
  field.tabIndex = -1;
  field.style.position = "fixed";
  field.style.inset = "0 auto auto 0";
  field.style.opacity = "0";
  // 模态对话框外的元素不可聚焦，临时选区须放在对话框内。
  dialog.append(field);
  try {
    field.focus({ preventScroll: true });
    field.select();
    return document.activeElement === field && document.execCommand("copy");
  } catch {
    return false;
  } finally {
    field.remove();
    if (previousFocus instanceof HTMLElement && dialog.contains(previousFocus)) {
      previousFocus.focus({ preventScroll: true });
    }
  }
}
