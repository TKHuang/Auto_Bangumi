<script lang="ts" setup>
definePage({
  name: 'Config',
});

const { getConfig, setConfig } = useConfigStore();
const { isMobile } = useBreakpointQuery();
const route = useRoute();

// "Log in to Mikan" elsewhere links here with ?panel=mikan: open that panel
// and bring it into view.
const mikanPanel = ref<HTMLElement | null>(null);
const openMikan = computed(() => route.query.panel === 'mikan');
const mikanKey = ref(0);

function focusMikan() {
  if (!openMikan.value) return;
  mikanKey.value += 1;
  nextTick(() =>
    mikanPanel.value?.scrollIntoView({ block: 'start', behavior: 'smooth' })
  );
}

watch(openMikan, focusMikan);

onActivated(() => {
  getConfig();
  focusMikan();
});
</script>

<template>
  <div overflow-auto mt-12 flex-grow>
    <div h-full>
      <div grid="~ pc:cols-2 gap-20" mb-auto>
        <div space-y-20>
          <config-normal></config-normal>

          <config-parser></config-parser>

          <config-download></config-download>

          <config-manage></config-manage>
        </div>

        <div space-y-20>
          <div ref="mikanPanel" class="scroll-mt-12">
            <config-mikan
              :key="mikanKey"
              :default-open="openMikan"
            ></config-mikan>
          </div>

          <config-notification></config-notification>

          <config-proxy></config-proxy>

          <config-player></config-player>

          <config-jellyfin></config-jellyfin>
        </div>
      </div>

      <div fx-cer justify-end gap-8 mt-20>
        <ab-button
          :class="[{ 'flex-1': isMobile }]"
          type="warn"
          @click="getConfig"
        >
          {{ $t('config.cancel') }}
        </ab-button>
        <ab-button
          :class="[{ 'flex-1': isMobile }]"
          type="primary"
          @click="setConfig"
        >
          {{ $t('config.apply') }}
        </ab-button>
      </div>
    </div>
  </div>
</template>
