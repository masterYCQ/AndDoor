<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Folder, Globe, Shapes } from 'lucide-vue-next'

import { useImageCache } from '../stores/image-cache'
import { usePreferences } from '../stores/preferences'
import { fallbackIconText, iconForeground } from '../utils/fallback-icon'
import { sampleIcon } from '../utils/icon-hue'

const props = defineProps<{ icon?: string | null; name: string; sample?: boolean; category?: boolean }>()
const preferences = usePreferences()
const fallback = computed(() => preferences.settings.fallbackIcon)
const appearance = computed(() => {
  const { iconBackground, iconScale, iconPadding } = preferences.settings
  const scale = iconScale / 100 * (1 - 2 * iconPadding / 100)
  return {
    '--icon-bg': iconBackground || undefined,
    '--icon-fg': iconBackground ? iconForeground(iconBackground) : undefined,
    '--icon-scale': scale === 1 ? undefined : String(scale),
  }
})
const emit = defineEmits<{ hue: [value: number | undefined] }>()
const image = ref<HTMLImageElement>()
function extractHue() {
  if (!props.sample || !image.value?.naturalWidth) return
  emit('hue', sampleIcon(image.value))
}
watch(() => props.sample, extractHue, { flush: 'post' })
const failed = ref(false)
const images = useImageCache()
const uploaded = computed(() => props.icon && /^\/api\/v1\/files\/[0-9a-f-]{36}$/.test(props.icon) ? props.icon : '')
const source = computed(() => {
  if (uploaded.value) return images.source(uploaded.value, 48)
  return props.icon && /^data:image\/(png|webp|jpeg|gif|x-icon);base64,/.test(props.icon) ? props.icon : ''
})
const resolutions = computed(() => uploaded.value
  ? `${source.value} 1x, ${images.source(uploaded.value, 96)} 2x, ${images.source(uploaded.value, 144)} 3x` : undefined)
const initial = computed(() => fallbackIconText(props.name, fallback.value))
const fallbackStyle = computed(() => source.value && !failed.value ? undefined : fallback.value)
watch(source, () => { failed.value = false })
</script>

<template>
  <span class="badge" :data-fallback-icon="fallbackStyle" :data-icon-shape="preferences.settings.iconShape"
    :class="{ 'custom-background': preferences.settings.iconBackground }" :style="appearance" aria-hidden="true">
    <img v-if="source && !failed" ref="image" @load="extractHue" :key="source" :src="source" :srcset="resolutions"
      loading="lazy" decoding="async" alt="" @error="failed = true" />
    <Shapes v-else-if="fallback === 'geometry'" />
    <Folder v-else-if="fallback === 'category' && category" />
    <Globe v-else-if="fallback === 'category'" />
    <span v-else>{{ initial }}</span>
  </span>
</template>

<style scoped>
.badge { flex: none; }
.badge img { width: 100%; height: 100%; border-radius: inherit; object-fit: contain; }
.badge svg { width: 54%; height: 54%; }
.badge[data-fallback-icon]:not(:where([data-fallback-icon='initial'])) {
  --icon-depth: color-mix(in srgb, var(--ink) 78%, var(--accent));
  --icon-glint: color-mix(in srgb, var(--paper) 12%, transparent);
  background: var(--ink);
  color: var(--paper);
}
.badge[data-fallback-icon='gradient'] { background: linear-gradient(145deg, var(--ink), var(--icon-depth)); }
.badge[data-fallback-icon='han'] { container-type: inline-size; }
.badge[data-fallback-icon='han'] > span { font-size: min(.85em, 42cqw); white-space: nowrap; }
.badge[data-fallback-icon='glass'] { box-shadow: inset 0 0 0 1px var(--icon-glint), inset 0 9px 12px var(--icon-glint); }
.badge[data-fallback-icon='metal'] { background: linear-gradient(155deg, var(--ink) 20%, var(--icon-depth) 45%, var(--ink) 62%); }
.badge[data-fallback-icon='raised'] { box-shadow: inset 0 2px var(--icon-glint), inset 0 -3px var(--icon-glint); }
.badge[data-fallback-icon='geometry'], .badge[data-icon-shape='round'] { border-radius: 50%; }
.badge[data-icon-shape='rounded'] { border-radius: var(--radius); }
.badge[data-icon-shape='original'] { border-radius: 0; background: transparent; color: var(--ink); }
.badge.custom-background { background: var(--icon-bg); color: var(--icon-fg); }
.badge > * { scale: var(--icon-scale, 1); }
@media (forced-colors: active) {
  .badge.custom-background { background: Canvas; color: CanvasText; }
}
</style>
