<script lang="ts" setup>
import type { MikanCard } from '#/mikan';
import { cardState } from '@/utils/mikan';

/**
 * A show on the Mikan page: ◆ what Mikan subscribes, ◇ what AutoBangumi
 * follows, and a yellow mark when the two disagree.
 */
const props = withDefaults(
  defineProps<{
    card: MikanCard;
    /** Mikan's side is known: a logged-in catalog page, not a search. */
    mikanKnown: boolean;
    selected?: boolean;
  }>(),
  { selected: false }
);
defineEmits<{ (e: 'open'): void }>();

const state = computed(() => cardState(props.card, props.mikanKnown));
</script>

<template>
  <button
    type="button"
    class="mcard"
    :class="{ 'mcard--selected': selected }"
    :aria-expanded="selected"
    :data-testid="`mikan-card-${card.bangumi_id}`"
    @click="$emit('open')"
  >
    <div class="mcard__poster">
      <ab-image
        :src="card.poster_url"
        :thumb="false"
        :aspect-ratio="1 / 1.4"
        w-full
      ></ab-image>
      <span v-if="state.mikan" class="mcard__corner">◆ Mikan</span>
    </div>

    <div class="mcard__body">
      <div class="mcard__title" :title="card.title">{{ card.title }}</div>
      <div v-if="card.update_date" class="mcard__date">
        {{ $t('mikan.page.updated', { date: card.update_date }) }}
      </div>

      <div class="mcard__marks">
        <span
          v-if="state.ab === 'active'"
          class="mark mark--ab"
          :title="state.activeGroups.join(' · ')"
        >
          ◇
          {{
            state.activeRules === 1
              ? $t('mikan.page.mark_ab_group', {
                  group: state.activeGroups[0],
                })
              : $t(
                  'mikan.page.mark_ab',
                  { n: state.activeRules },
                  state.activeRules
                )
          }}
        </span>
        <span v-else-if="state.ab === 'pending'" class="mark mark--gray">
          ◇ {{ $t('mikan.page.mark_ab_pending') }}
        </span>
        <span v-else-if="state.ab === 'disabled'" class="mark mark--gray">
          ◇ {{ $t('mikan.page.mark_ab_disabled') }}
        </span>
        <span
          v-else-if="state.ab === 'unsubscribed'"
          class="mark mark--gray"
          :title="$t('mikan.expand.revive_hint')"
        >
          ◇ {{ $t('mikan.page.mark_unsubscribed') }}
        </span>
        <span
          v-if="state.outOfSync"
          class="mark mark--warn"
          :title="$t('mikan.page.out_of_sync_hint')"
        >
          {{ $t('mikan.page.out_of_sync') }}
        </span>
      </div>
    </div>
  </button>
</template>

<style lang="scss" scoped>
.mcard {
  display: flex;
  flex-direction: column;
  width: 100%;
  min-width: 0;
  padding: 0;
  border: 1.5px solid #e7e1f7;
  border-radius: 12px;
  overflow: hidden;
  background: #fff;
  text-align: left;
  cursor: pointer;
  transition:
    transform 0.14s ease,
    border-color 0.14s ease,
    box-shadow 0.14s ease;

  &:hover {
    transform: translateY(-2px);
    border-color: #a58fe0;
    box-shadow: 0 6px 16px rgba(82, 46, 194, 0.12);
  }

  &:focus-visible {
    outline: 2px solid #8a6be0;
    outline-offset: 2px;
  }

  &--selected {
    border-color: #6c46d9;
    box-shadow: 0 0 0 2px rgba(108, 70, 217, 0.25);
  }
}

.mcard__poster {
  position: relative;
  background: #eeebf5;
}

.mcard__corner {
  position: absolute;
  top: 6px;
  right: 6px;
  z-index: 1;
  padding: 2px 7px;
  border-radius: 999px;
  background: #5b3cc4;
  color: #fff;
  font-size: 11px;
  font-weight: 700;
  box-shadow: 0 2px 6px rgba(40, 20, 100, 0.3);
}

.mcard__body {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 8px 9px 10px;
}

.mcard__title {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  min-height: 2.8em;
  font-size: 13px;
  font-weight: 700;
  line-height: 1.4;
  color: #241d3b;
  word-break: break-word;
}

.mcard__date {
  font-size: 12px;
  color: #6b6385;
}

.mcard__marks {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  min-height: 18px;
}

.mark {
  display: inline-flex;
  align-items: center;
  max-width: 100%;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;

  &--mikan {
    background: #ede7ff;
    color: #522ec2;
  }

  &--ab {
    background: #e8f8ee;
    color: #1f7a42;
  }

  &--gray {
    background: #f0eef5;
    color: #5b546e;
  }

  &--warn {
    background: #fff4df;
    color: #9a5d00;
  }
}
</style>
