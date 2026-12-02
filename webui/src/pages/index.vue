<script lang="ts" setup>
definePage({
  name: 'Index',
  redirect: '/bangumi',
});

const { t } = useMyI18n();
const route = useRoute();

// Each page is titled with its sidebar label, in the chosen language.
const titleKeys: Record<string, string> = {
  '/bangumi': 'sidebar.homepage',
  '/calendar': 'sidebar.calendar',
  '/rss': 'sidebar.rss',
  '/mikan': 'sidebar.mikan',
  '/player': 'sidebar.player',
  '/downloader': 'sidebar.downloader',
  '/log': 'sidebar.log',
  '/config': 'sidebar.config',
  '/series': 'sidebar.series',
  '/pending-resolution': 'sidebar.pending',
  '/merge-history': 'sidebar.merge',
  '/version-center': 'sidebar.version_center',
};

const title = computed(() => {
  const key = titleKeys[route.path];
  return key ? t(key) : String(route.name ?? '');
});
</script>

<template>
  <div class="layout-container">
    <ab-topbar />

    <main class="layout-main">
      <ab-sidebar />

      <div class="layout-content">
        <ab-page-title :title="title"></ab-page-title>
        <MikanHealthBanner />

        <RouterView v-slot="{ Component }">
          <KeepAlive>
            <component :is="Component" />
          </KeepAlive>
        </RouterView>
      </div>
    </main>
  </div>
</template>

<style lang="scss" scoped>
.layout-container {
  position: fixed;
  top: 0;
  left: 0;

  width: 100%;
  height: 100%;

  padding: var(--layout-padding);
  gap: var(--layout-gap);

  display: flex;
  flex-direction: column;

  background: #f0f0f0;

  @include forPC {
    min-width: 1024px;
    min-height: 768px;
  }

  @include forMobile {
    overflow: hidden;
  }
}

.layout-main {
  display: flex;
  gap: 20px;

  overflow: hidden;
  height: calc(100vh - 2 * var(--layout-padding) - 60px - var(--layout-gap));

  @include forMobile {
    flex-direction: column-reverse;
    height: calc(100vh - var(--layout-padding) * 2 - var(--layout-gap));
    gap: var(--layout-gap);
  }
}

.layout-content {
  overflow: hidden;
  height: 100%;
  display: flex;
  flex-direction: column;
  flex: 1;
}
</style>
