import { ref, watch, type Ref } from 'vue'

/** 按卡片实际高度分配网格行，保留目录的 DOM 顺序和键盘焦点。 */
export function useMasonry(enabled: Ref<boolean>) {
  const grid = ref<HTMLElement>()
  watch([grid, enabled], ([root, active], _, onCleanup) => {
    if (!root || !active || typeof ResizeObserver === 'undefined' || typeof MutationObserver === 'undefined') return
    const cards = new Set<HTMLElement>()
    const pending = new Set<HTMLElement>()
    let frame = 0
    function arrange() {
      frame = 0
      if (!root || !root.clientWidth) return
      const style = getComputedStyle(root)
      const step = parseFloat(style.gridAutoRows)
      const gap = parseFloat(style.columnGap) || 0
      if (!step) return
      // 先读取全部尺寸再批量写入，避免逐张卡片触发布局计算。
      const spans = Array.from(pending, card => [card, Math.ceil((card.offsetHeight + gap) / step)] as const)
      pending.clear()
      for (const [card, span] of spans) card.style.gridRowEnd = `span ${span}`
    }
    function schedule() {
      if (!frame) frame = requestAnimationFrame(arrange)
    }
    const resize = new ResizeObserver(entries => {
      for (const { target } of entries) {
        if (target instanceof HTMLElement && cards.has(target)) pending.add(target)
      }
      if (pending.size) schedule()
    })
    function sync() {
      if (!root) return
      for (const card of cards) {
        if (card.parentElement === root) continue
        resize.unobserve(card)
        pending.delete(card)
        cards.delete(card)
        card.style.removeProperty('grid-row-end')
      }
      for (const card of Array.from(root.children)) {
        if (!(card instanceof HTMLElement) || cards.has(card)) continue
        cards.add(card)
        pending.add(card)
        resize.observe(card, { box: 'border-box' })
      }
      if (pending.size) schedule()
    }
    const mutations = new MutationObserver(sync)
    mutations.observe(root, { childList: true })
    root.classList.add('masonry')
    sync()
    onCleanup(() => {
      cancelAnimationFrame(frame)
      mutations.disconnect()
      resize.disconnect()
      root.classList.remove('masonry')
      for (const card of cards) card.style.removeProperty('grid-row-end')
    })
  }, { flush: 'post' })
  return grid
}
