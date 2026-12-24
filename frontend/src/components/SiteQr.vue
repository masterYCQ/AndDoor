<script setup lang="ts">
import { onBeforeUnmount, ref, shallowRef, watch } from 'vue'

const props = defineProps<{ url: string; name: string }>()
const symbol = shallowRef<{size:number; path:string}>()
const visible = ref(false)
const error = ref('')
let sequence = 0

async function toggle() {
  const current = ++sequence
  visible.value = !visible.value
  symbol.value = undefined
  error.value = ''
  if (!visible.value) return
  try {
    const { qrSymbol } = await import('../utils/qr-matrix')
    if (sequence !== current) return
    symbol.value = qrSymbol(props.url)
  } catch (cause) {
    if (sequence !== current) return
    error.value = cause instanceof Error && cause.message.startsWith('网址超出')
      ? cause.message : '二维码生成失败，请重试或复制网址。'
  }
}
function close() {
  sequence++
  visible.value = false
  symbol.value = undefined
}
watch(() => props.url, close)
onBeforeUnmount(close)
</script>

<template>
  <div class="qr">
    <button type="button" :aria-expanded="visible" @click="toggle">{{ visible ? '收起二维码' : '生成二维码' }}</button>
    <template v-if="visible">
      <p v-if="error" role="alert">{{ error }}</p>
      <p v-else-if="!symbol" role="status">正在本地生成…</p>
      <figure v-else>
        <svg role="img" :aria-label="`${name} 的网址二维码`" :viewBox="`0 0 ${symbol.size} ${symbol.size}`" shape-rendering="crispEdges">
          <rect width="100%" height="100%" fill="white" />
          <path :d="symbol.path" fill="black" />
        </svg>
        <figcaption>扫码打开完整网址。请确认手机能访问该网络，分享前核对地址中的参数。</figcaption>
      </figure>
    </template>
  </div>
</template>

<style scoped>
figure { margin:var(--gap) 0 }
svg { display:block; width:min(100%,360px); margin:auto; aspect-ratio:1 }
figcaption { margin-top:var(--gap); color:var(--muted); font-size:0.875rem }
</style>
