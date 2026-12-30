// @vitest-environment jsdom
/* eslint-disable vue/one-component-per-file */
import { defineComponent, h } from 'vue';
import { mount } from '@vue/test-utils';
import { describe, expect, it, vi } from 'vitest';
import AbEditRule from './ab-edit-rule.vue';
import AbButtonMulti from './basic/ab-button-multi.vue';
import { ruleTemplate } from '#/bangumi';

const english: Record<string, string> = {
  'homepage.rule.delete': 'Delete',
  'homepage.rule.disable': 'Disable',
};

vi.mock('@/hooks/useMyI18n', () => ({
  useMyI18n: () => ({ t: (key: string) => english[key] ?? key }),
}));

const PopupStub = defineComponent({
  props: { show: Boolean },
  setup(props, { slots }) {
    return () => (props.show ? h('section', slots.default?.()) : null);
  },
});

const ButtonStub = defineComponent({
  emits: ['click'],
  setup(_, { slots, emit }) {
    return () =>
      h(
        'button',
        { class: 'ab-button', onClick: () => emit('click') },
        slots.default?.()
      );
  },
});

function mountRule() {
  return mount(AbEditRule, {
    attachTo: document.body,
    props: { show: true, rule: { ...ruleTemplate, id: 5 } },
    global: {
      components: { AbButtonMulti },
      stubs: {
        AbPopup: PopupStub,
        AbButton: ButtonStub,
        AbRule: true,
        AbBangumiTorrents: true,
        AbEpisodeVersions: true,
        AbSubscriptionSource: true,
      },
      mocks: { $t: (key: string) => key },
    },
  });
}

async function choose(wrapper: ReturnType<typeof mountRule>, label: string) {
  await wrapper.find('.selector-warn').trigger('click');
  const item = Array.from(
    document.body.querySelectorAll<HTMLElement>('.multi-select-item')
  ).find((node) => node.textContent?.trim() === label);
  if (!item) throw new Error(`no menu item ${label}`);
  item.click();
  await nextTick();
  await wrapper.find('button.type-warn').trigger('click');
  const yes = wrapper
    .findAll('button.ab-button')
    .find((button) => button.text() === 'homepage.rule.yes_btn');
  if (!yes) throw new Error('no confirm button');
  await yes.trigger('click');
}

describe('ab-edit-rule delete or disable in English', () => {
  it('disables the rule when Disable is chosen', async () => {
    const wrapper = mountRule();
    await choose(wrapper, 'Disable');
    expect(wrapper.emitted('deleteFile')?.[0]).toEqual([
      'disable',
      { id: 5, deleteFile: true },
    ]);
    wrapper.unmount();
  });

  it('deletes the rule when Delete is chosen', async () => {
    const wrapper = mountRule();
    await choose(wrapper, 'Delete');
    expect(wrapper.emitted('deleteFile')?.[0]).toEqual([
      'delete',
      { id: 5, deleteFile: true },
    ]);
    wrapper.unmount();
  });
});

describe('ab-edit-rule and the re-rename', () => {
  it('offers it with qBittorrent and never with the file ledger', async () => {
    const wrapper = mountRule();
    expect(wrapper.text()).toContain('homepage.rule.retrigger_rename');
    await wrapper.setProps({ ledger: true });
    expect(wrapper.text()).not.toContain('homepage.rule.retrigger_rename');
    wrapper.unmount();
  });
});

describe('ab-edit-rule and a move of the files', () => {
  const moving = {
    op_id: 7,
    state: 'running',
    error_code: null,
    done: 1,
    total: 3,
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

  function mountWith(props: Record<string, unknown>) {
    return mount(AbEditRule, {
      props: { show: true, rule: { ...ruleTemplate, id: 5 }, ...props },
      global: {
        components: { AbButtonMulti },
        stubs: {
          AbPopup: PopupStub,
          AbButton: ButtonStub,
          AbRule: true,
          AbBangumiTorrents: true,
          AbEpisodeVersions: true,
          AbSubscriptionSource: true,
        },
        mocks: { $t: (key: string) => key },
      },
    });
  }

  it('says the files are moving and locks the location fields', () => {
    const wrapper = mountWith({
      rule: { ...ruleTemplate, id: 5, relocating: moving },
    });
    expect(wrapper.find('[data-testid="rule-relocating"]').exists()).toBe(true);
    expect(
      wrapper.findComponent({ name: 'AbRule' }).props('locationLocked')
    ).toBe(true);
  });

  it('says when its own feed was not read yet, and only then', () => {
    const shown = (read_owed?: boolean) =>
      mountWith({ rule: { ...ruleTemplate, id: 5, read_owed } })
        .find('[data-testid="rule-read-owed"]')
        .exists();
    expect([shown(true), shown()]).toEqual([true, false]);
  });

  it('shows a legacy_unbound refusal with a way to the episode versions', async () => {
    const wrapper = mountWith({
      refusal: { code: 'legacy_unbound', message: 'Confirm the old videos.' },
    });
    const note = wrapper.get('[data-testid="rule-refusal"]');
    expect(note.text()).toContain('Confirm the old videos.');
    expect(
      wrapper.findComponent({ name: 'AbEpisodeVersions' }).props('show')
    ).toBe(false);

    await wrapper.get('[data-testid="rule-refusal-versions"]').trigger('click');

    expect(
      wrapper.findComponent({ name: 'AbEpisodeVersions' }).props('show')
    ).toBe(true);
  });

  it('shows another refusal with no button', () => {
    const wrapper = mountWith({
      refusal: { code: 'episode_below_one', message: 'Episode 0.' },
    });
    expect(wrapper.get('[data-testid="rule-refusal"]').text()).toContain(
      'Episode 0.'
    );
    expect(wrapper.find('[data-testid="rule-refusal-versions"]').exists()).toBe(
      false
    );
  });
});
