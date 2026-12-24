/**
 * 统计图表的深浅主题与动效开关：监听根元素的主题和动效等级（L0 为静态）以及系统减少动态效果设置，
 * 输出可供 ECharts 配置使用的颜色令牌与是否播放动画。
 */

import { computed, onScopeDispose, ref, type ComputedRef } from 'vue'
import { readChartTheme, type ChartTheme } from '../utils/chart-theme'

export interface ChartAppearance {
  theme: ComputedRef<ChartTheme>
  animation: ComputedRef<boolean>
}

export function useChartAppearance(): ChartAppearance {
  const root = document.documentElement
  const night = ref(root.dataset.theme === 'dark')
  const motion = ref(root.dataset.motion ?? '')
  const media = window.matchMedia('(prefers-reduced-motion: reduce)')
  const reduced = ref(media.matches)
  const observer = new MutationObserver(() => {
    night.value = root.dataset.theme === 'dark'
    motion.value = root.dataset.motion ?? ''
  })
  observer.observe(root, { attributes: true, attributeFilter: ['data-theme', 'data-motion'] })
  const syncMotion = () => {
    reduced.value = media.matches
  }
  media.addEventListener('change', syncMotion)
  onScopeDispose(() => {
    observer.disconnect()
    media.removeEventListener('change', syncMotion)
  })
  // 动效等级 L0（静态）或系统要求减少动态效果时不播放图表动画。
  const animation = computed(() => !reduced.value && motion.value !== '0')
  const theme = computed(() => readChartTheme(night.value, animation.value))
  return { theme, animation }
}
