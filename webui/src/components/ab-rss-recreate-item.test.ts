// @vitest-environment jsdom
import { defineComponent, h } from 'vue';
import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import AbRssRecreateItem from './ab-rss-recreate-item.vue';
import { ruleTemplate } from '#/bangumi';

const RuleStub = defineComponent({
  props: { rule: Object, readonlyOfficialTitle: Boolean },
  setup(props) {
    return () =>
      h('div', { 'data-readonly': String(props.readonlyOfficialTitle) });
  },
});

const torrents = [
  { name: 'keep-1', url: 'u1', filter: false },
  { name: 'keep-2', url: 'u2', filter: false },
  { name: 'drop-1', url: 'u3', filter: true },
];

function mountItem(
  props: Partial<InstanceType<typeof AbRssRecreateItem>['$props']>
) {
  return mount(AbRssRecreateItem, {
    props: {
      rule: { ...ruleTemplate, official_title: '' },
      layout: 'card',
      index: 2,
      expanded: false,
      torrents,
      loading: false,
      needsReview: false,
      readonlyOfficialTitle: false,
      ...props,
    },
    slots: { default: () => h('button', 'subscribe-slot') },
    global: {
      stubs: { 'ab-rule': RuleStub },
      mocks: { $t: (key: string) => key },
    },
  });
}

function leaf(wrapper: ReturnType<typeof mountItem>, text: string) {
  return wrapper
    .findAll('div')
    .find((d) => d.element.children.length === 0 && d.text() === text)!;
}

describe('ab-rss-recreate-item', () => {
  it('shows a collapsed card header with fallback title, keep count and review badge', async () => {
    const wrapper = mountItem({ needsReview: true });

    expect(wrapper.text()).toContain('rss.bangumi #3');
    expect(wrapper.text()).toContain('2 rss.torrents_will_download');
    expect(wrapper.text()).toContain('rss.needs_review_badge');
    expect(
      (
        leaf(wrapper, 'keep-1').element.closest(
          '.bangumi-content'
        ) as HTMLElement
      ).style.display
    ).toBe('none');

    await leaf(wrapper, 'rss.bangumi #3').trigger('click');
    expect(wrapper.emitted('toggle-expand')).toHaveLength(1);
  });

  it('renders the full layout without a header and passes the slot and read-only flag', () => {
    const wrapper = mountItem({
      layout: 'full',
      needsReview: true,
      readonlyOfficialTitle: true,
    });

    expect(wrapper.text()).not.toContain('rss.torrents_will_download');
    expect(wrapper.text()).not.toContain('rss.needs_review_badge');
    expect(wrapper.find('.bangumi-card').exists()).toBe(false);
    expect(wrapper.find('button').text()).toBe('subscribe-slot');
    expect(wrapper.find('[data-readonly]').attributes('data-readonly')).toBe(
      'true'
    );
    expect(wrapper.text()).toContain('rss.keep (2)');
    expect(wrapper.text()).toContain('rss.exclude (1)');
    expect(leaf(wrapper, 'keep-1').classes()).toContain('text-12');
  });

  it('asks the parent to toggle a clicked torrent', async () => {
    const wrapper = mountItem({ expanded: true });

    await leaf(wrapper, 'drop-1').trigger('click');

    expect(wrapper.emitted('toggle-torrent')).toEqual([[torrents[2]]]);
    expect(leaf(wrapper, 'keep-1').classes()).toContain('text-11');
  });

  it('hides the empty-list hint while the preview is loading', () => {
    const empty = mountItem({ layout: 'full', torrents: [] });
    const loading = mountItem({ layout: 'full', torrents: [], loading: true });

    expect(empty.text()).toContain('rss.no_torrents');
    expect(loading.text()).not.toContain('rss.no_torrents');
  });
});
