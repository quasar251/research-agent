/**
 * 破坏性操作确认弹窗：替代原生 confirm()，与应用视觉一致的极简模态框。
 *
 * 用法：
 *   const ok = await askConfirm({
 *     title: '删除调研记录',
 *     message: '删除后不可恢复，是否继续？',
 *     detail: '「AI Agent 行业分析」',
 *     confirmText: '删除',
 *   });
 */

export interface ConfirmOptions {
  /** 弹窗标题 */
  title: string;
  /** 主体描述文案 */
  message: string;
  /** 额外的目标信息（如被删除对象的名称 / 条数），可省略 */
  detail?: string;
  /** 确认按钮文案，默认「确定」 */
  confirmText?: string;
  /** 取消按钮文案，默认「取消」 */
  cancelText?: string;
}

let activeModal: HTMLElement | null = null;

export function askConfirm(options: ConfirmOptions): Promise<boolean> {
  activeModal?.remove();
  const {
    title,
    message,
    detail,
    confirmText = '确定',
    cancelText = '取消',
  } = options;

  return new Promise<boolean>((resolve) => {
    const overlay = document.createElement('div');
    overlay.className = 'confirm-overlay';
    overlay.innerHTML = `
      <div class="confirm-dialog" role="dialog" aria-modal="true">
        <div class="confirm-title">${title}</div>
        <p class="confirm-message">${message}</p>
        ${detail ? `<p class="confirm-detail">${detail}</p>` : ''}
        <div class="confirm-actions">
          <button class="confirm-btn confirm-cancel" type="button">${cancelText}</button>
          <button class="confirm-btn confirm-ok" type="button">${confirmText}</button>
        </div>
      </div>`;

    document.body.appendChild(overlay);
    activeModal = overlay;

    const okBtn = overlay.querySelector<HTMLButtonElement>('.confirm-ok')!;
    const close = (result: boolean) => {
      overlay.remove();
      if (activeModal === overlay) activeModal = null;
      document.removeEventListener('keydown', onKey);
      resolve(result);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') close(false);
      if (e.key === 'Enter' && document.activeElement === okBtn) {
        e.preventDefault();
        close(true);
      }
    };

    overlay.querySelector('.confirm-cancel')!.addEventListener('click', () => close(false));
    okBtn.addEventListener('click', () => close(true));
    overlay.addEventListener('click', (e) => {
      if (e.target === overlay) close(false);
    });
    document.addEventListener('keydown', onKey);
    window.setTimeout(() => okBtn.focus(), 30);
  });
}