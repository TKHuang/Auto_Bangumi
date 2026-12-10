// @vitest-environment jsdom
import { defineComponent, h } from 'vue';
import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import AbBangumiCard from './ab-bangumi-card.vue';
import { ruleTemplate } from '#/bangumi';
import { useMyI18n } from '@/hooks/useMyI18n';

await useMyI18n().ready;

const TagStub = defineComponent({
  props: { title: String, loading: Boolean, type: String },
  setup(props) {
    return () =>
      h(
        'span',
        {
          class: 'tag',
          'data-loading': String(props.loading),
          'data-type': props.type,
        },
        props.title
      );
  },
});

function mountCard(bangumi: Partial<typeof ruleTemplate>) {
  return mount(AbBangumiCard, {
    props: {
      bangumi: {
        ...ruleTemplate,
        id: 1,
        official_title: 'Show',
        season: 1,
        group_name: '',
        torrent_count: 3,
        episode_count: 3,
        completed_count: null,
        ...bangumi,
      },
    },
    global: { stubs: { AbTag: TagStub, AbImage: true } },
  });
}

describe('ab-bangumi-card count tag', () => {
  it('shows the count of an enabled bangumi at once, never a spinner', () => {
    const wrapper = mountCard({ deleted: false, completed_count: 2 });
    const tag = wrapper.find('.tag');
    expect(tag.text()).toBe('2/3');
    expect(
      wrapper.findAll('.tag').map((t) => t.attributes('data-loading'))
    ).not.toContain('true');
  });

  it('shows an unknown count as a dash on a server that sends none', () => {
    const wrapper = mountCard({ deleted: false, completed_count: null });
    expect(wrapper.find('.tag').text()).toBe('-/3');
    expect(wrapper.find('.tag').attributes('data-type')).toBe('inactive');
  });

  it('shows no count for a disabled bangumi, whose status is never fetched', () => {
    const wrapper = mountCard({ deleted: true });
    expect(wrapper.findAll('.tag').map((t) => t.text())).not.toContain(
      'null/3'
    );
    expect(
      wrapper.findAll('.tag').map((t) => t.attributes('data-loading'))
    ).not.toContain('true');
  });

  function countTag(bangumi: Partial<typeof ruleTemplate>) {
    const tag = mountCard({ deleted: false, ...bangumi }).find('.tag');
    return [tag.text(), tag.attributes('data-type')];
  }

  it('counts episodes, so a replaced release does not leave it unfinished', () => {
    expect(
      countTag({ torrent_count: 2, episode_count: 1, completed_count: 1 })
    ).toEqual(['1/1', 'active']);
  });

  it('marks an episode still downloading', () => {
    expect(
      countTag({ torrent_count: 2, episode_count: 2, completed_count: 1 })
    ).toEqual(['1/2', 'notify']);
  });

  it('shows a count read later above the episodes as all of them', () => {
    expect(
      countTag({ torrent_count: 3, episode_count: 2, completed_count: 3 })
    ).toEqual(['2/2', 'active']);
    expect(
      countTag({ torrent_count: 2, episode_count: 1, completed_count: 2 })
    ).toEqual(['1/1', 'active']);
  });

  it('shows no count before any episode is known', () => {
    expect(
      mountCard({ deleted: false, torrent_count: 0, episode_count: 0 })
        .findAll('.tag')
        .map((t) => t.attributes('data-loading'))
    ).not.toContain('true');
  });
});

describe('ab-bangumi-card relocate tag', () => {
  const moving = {
    op_id: 7,
    state: 'running',
    error_code: null,
    done: 2,
    total: 6,
    from: {
      title: 'Show',
      season: 1,
      year: null,
      offset: 0,
      path: '/Bangumi/Show/Season 1',
    },
    to: {
      title: 'Show',
      season: 2,
      year: null,
      offset: 0,
      path: '/Bangumi/Show/Season 2',
    },
    cleanup: null,
  };

  it('shows no move tag on a card whose files stay put', () => {
    const wrapper = mountCard({ deleted: false, relocating: null });
    expect(wrapper.find('[data-testid="card-relocating"]').exists()).toBe(
      false
    );
  });

  it('shows a running move with its progress', () => {
    const tag = mountCard({ deleted: false, relocating: moving }).get(
      '[data-testid="card-relocating"]'
    );
    expect(tag.attributes('data-type')).toBe('notify');
    expect(tag.text()).toContain('2/6');
    expect(tag.text()).toContain('S2');
  });

  it('shows a move that waits for the owner as a warning', () => {
    const tag = mountCard({
      deleted: false,
      relocating: { ...moving, state: 'needs_owner' },
    }).get('[data-testid="card-relocating"]');
    expect(tag.attributes('data-type')).toBe('warn');
  });
});
