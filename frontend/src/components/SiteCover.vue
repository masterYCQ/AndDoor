<script setup lang="ts">
import { computed, ref } from 'vue'
import type { Site } from '../api/catalog'
import { isCoverImage } from '../utils/cover-image'
import { useImageCache } from '../stores/image-cache'
import ArtCover from './ArtCover.vue'

const props = defineProps<{site: Site; full?: boolean; iconHue?: number}>()
const images = useImageCache()
const failed = ref('')
const path = computed(() => isCoverImage(props.site.cover_image) ? props.site.cover_image : '')
const source = computed(() => path.value ? images.source(path.value, props.full ? undefined : 480) : '')
const resolutions = computed(() => !props.full && path.value
  ? `${source.value} 1x, ${images.source(path.value, 960)} 2x` : undefined)
const visible = computed(() => !!source.value && failed.value !== source.value)
</script>

<template>
  <img v-if="visible" :key="source" :src="source" :srcset="resolutions"
    loading="lazy" decoding="async" alt="" :class="{full}" @error="failed = source">
  <ArtCover v-else :name="site.name" :category="site.category_id" :saved="site.cover" :icon-hue="iconHue" />
  <p v-if="full && site.cover_image && !visible" role="status">共享图片暂时不可用，当前展示自动封面。</p>
</template>

<style scoped>
img { display:block; width:100%; aspect-ratio:420/156; object-fit:cover; border-radius:var(--radius); pointer-events:none }
.full { aspect-ratio:auto; max-height:40vh; object-fit:contain }
</style>
