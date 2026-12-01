<script lang="ts" setup>
import { ErrorPicture } from '@icon-park/vue-next';
import { posterThumbUrl } from '@/utils/poster';

const props = withDefaults(
  defineProps<{
    src?: string | null;
    aspectRatio?: number;
    objectFit?: 'fill' | 'contain' | 'cover' | 'none' | 'scale-down';
    /** Load the server's 300px thumbnail of a saved poster. */
    thumb?: boolean;
    lazy?: boolean;
  }>(),
  {
    src: null,
    aspectRatio: undefined,
    objectFit: 'cover',
    thumb: true,
    lazy: true,
  }
);

// A thumbnail that fails to load falls back to the full poster once.
const thumbFailed = ref(false);
watch(
  () => props.src,
  () => {
    thumbFailed.value = false;
  }
);

const thumbSrc = computed(() =>
  props.thumb && props.src ? posterThumbUrl(props.src) : null
);
const imgSrc = computed(() =>
  thumbSrc.value && !thumbFailed.value ? thumbSrc.value : props.src
);
const imgAttrs = computed(() =>
  props.lazy ? { loading: 'lazy' as const, decoding: 'async' as const } : {}
);

function onError() {
  if (thumbSrc.value && !thumbFailed.value) thumbFailed.value = true;
}
</script>

<template>
  <div rel>
    <template v-if="aspectRatio">
      <div
        w-full
        :style="{ paddingBottom: `calc(${1 / aspectRatio} * 100%)` }"
      ></div>

      <img
        v-if="imgSrc"
        :src="imgSrc"
        v-bind="imgAttrs"
        alt="poster"
        abs
        top-0
        left-0
        :style="{ objectFit }"
        wh-full
        @error="onError"
      />
    </template>

    <template v-else>
      <img
        v-if="imgSrc"
        :src="imgSrc"
        v-bind="imgAttrs"
        alt="poster"
        :style="{ objectFit }"
        wh-full
        @error="onError"
      />

      <div v-else wh-full f-cer border="1 white">
        <ErrorPicture theme="outline" size="24" fill="#333" />
      </div>
    </template>
  </div>
</template>

<style lang="scss" scope></style>
