// @vitest-environment jsdom
import { defineComponent, h } from 'vue';
import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import AbBangumiCard from './ab-bangumi-card.vue';
import { ruleTemplate } from '#/bangumi';

const TagStub = defineComponent({
  props: { title: String, loading: Boolean },
  setup(props) {
    return () =>
      h(
        'span',
        { class: 'tag', 'data-loading': String(props.loading) },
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
        completed_count: null,
        ...bangumi,
      },
    },
    global: { stubs: { AbTag: TagStub, AbImage: true } },
  });
}

describe('ab-bangumi-card count tag', () => {
  it('shows the count of an enabled bangumi, loading until it arrives', () => {
    const wrapper = mountCard({ deleted: false });
    const tags = wrapper.findAll('.tag');
    expect(tags.map((t) => t.attributes('data-loading'))).toContain('true');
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
});
