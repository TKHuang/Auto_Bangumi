<script lang="ts" setup>
import { Write, CheckSmall } from '@icon-park/vue-next';
import type { BangumiRule } from '#/bangumi';

const props = withDefaults(
  defineProps<{
    type?: 'primary' | 'search';
    bangumi: BangumiRule;
    selectMode?: boolean;
    selected?: boolean;
  }>(),
  {
    type: 'primary',
    selectMode: false,
    selected: false,
  }
);

defineEmits(['click', 'select']);

const { t } = useMyI18n();

const countTagType = computed(() => {
  const { completed_count, episode_count } = props.bangumi;
  // null: a server without counts; never colour-hint an unknown state.
  if (completed_count === null) return 'inactive';
  if (completed_count >= episode_count) return 'active';
  if (completed_count > 0) return 'notify';
  return 'inactive';
});

/** The show's files are moving to a new Season folder, or the move waits
 * for the owner under Needs you. */
const relocateTag = computed(() => {
  const moving = props.bangumi.relocating;
  if (!moving) return null;
  if (moving.state === 'needs_owner') {
    return { type: 'warn' as const, title: t('homepage.relocating.paused') };
  }
  return {
    type: 'notify' as const,
    title: t('homepage.relocating.moving', {
      done: moving.done,
      total: moving.total,
      season: moving.to.season,
    }),
  };
});

const countTitle = computed(() => {
  const { completed_count, episode_count } = props.bangumi;
  const shown =
    completed_count === null ? '-' : Math.min(completed_count, episode_count);
  return `${shown}/${episode_count}`;
});
</script>

<template>
  <template v-if="type === 'primary'">
    <div
      w="full pc:150"
      is-btn
      @click="selectMode ? $emit('select') : $emit('click')"
    >
      <div rounded-4 overflow-hidden poster-shandow rel>
        <ab-image
          :src="bangumi.poster_link"
          :aspect-ratio="1 / 1.5"
          w-full
        ></ab-image>

        <div
          v-if="selectMode"
          abs
          z-2
          top-6
          left-6
          wh-24
          rounded="1/2"
          f-cer
          transition="all duration-200"
          :class="
            selected
              ? 'bg-blue-500 border-blue-500'
              : 'bg-white bg-opacity-80 border-gray-300'
          "
          border="2 solid"
          @click.stop="$emit('select')"
        >
          <CheckSmall
            v-if="selected"
            size="16"
            :stroke-width="4"
            theme="outline"
            fill="white"
          />
        </div>

        <div
          v-if="selectMode && selected"
          abs
          inset-0
          z-1
          bg-blue-500
          bg-opacity-15
          rounded-4
          pointer-events-none
        />

        <div
          v-if="!selectMode"
          abs
          f-cer
          z-1
          inset-0
          opacity-0
          transition="all duration-300"
          hover="backdrop-blur-2 bg-white bg-opacity-30 opacity-100"
          active="duration-0 bg-opacity-60"
          class="group"
        >
          <div
            text-white
            rounded="1/2"
            wh-44
            f-cer
            bg-theme-row
            group-active="poster-pen-active"
          >
            <Write size="20" />
          </div>
        </div>
      </div>

      <div py-4>
        <div text-h3 truncate>{{ bangumi.official_title }}</div>

        <div flex="~ wrap col" pc:flex-row gap-5>
          <ab-tag
            v-if="relocateTag"
            :title="relocateTag.title"
            :type="relocateTag.type"
            data-testid="card-relocating"
          />
          <ab-tag
            v-if="bangumi.episode_count > 0 && !bangumi.deleted"
            :title="countTitle"
            :type="countTagType"
          />
          <template v-for="i in ['season', 'group_name']" :key="i">
            <ab-tag
              v-if="bangumi[i]"
              :title="i === 'season' ? `Season ${bangumi[i]}` : bangumi[i]"
              type="primary"
              pc:max-w="1/2"
            />
          </template>
        </div>
      </div>
    </div>
  </template>

  <template v-else-if="type === 'search'">
    <div
      w-480
      max-w-90vw
      rounded-12
      p-4
      shadow
      bg="#eee5f4"
      transition="opacity ease-in-out duration-300"
    >
      <div w-full bg-white rounded-8 p-12 flex gap-x-14>
        <div w-72 rounded-6 overflow-hidden>
          <ab-image
            :src="bangumi.poster_link"
            :aspect-ratio="1 / 1.5"
            w-full
          ></ab-image>
        </div>

        <div flex="~ col 1 gap-y-4 justify-between">
          <div text="h3 primary">
            {{ bangumi.official_title }}
          </div>

          <div flex="~ wrap gap-8">
            <template
              v-for="i in ['season', 'group_name', 'subtitle']"
              :key="i"
            >
              <ab-tag
                v-if="bangumi[i]"
                :title="i === 'season' ? `Season ${bangumi[i]}` : bangumi[i]"
                type="primary"
              />
            </template>
          </div>
        </div>

        <ab-add
          my-auto
          :round="true"
          type="medium"
          @click="() => $emit('click')"
        />
      </div>
    </div>
  </template>
</template>
