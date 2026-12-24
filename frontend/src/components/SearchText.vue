<script setup lang="ts">
import { computed, inject } from "vue";
import type { Site } from "../api/catalog";
import { highlights } from "../utils/search-text";
import { fuzzyMatches } from "../composables/useWebsiteSearch";
const fuzzy = inject(fuzzyMatches);
const props = defineProps<{
  text: string;
  query: string;
  field: string;
  site?: Site;
}>();
const parts = computed(() =>
  props.field === "name" && props.site && fuzzy?.value.has(props.site.id)
    ? [{ text: props.text, hit: true }]
    : highlights(props.text, props.query, props.field, props.site),
);
</script>
<template>
  <template v-if="!query">{{ text }}</template><template
    v-else
    v-for="(part, i) in parts"
    :key="i"
    ><mark v-if="part.hit">{{ part.text }}</mark
    ><template v-else>{{ part.text }}</template></template
  >
</template>
