// @vitest-environment jsdom
import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import AbImage from './ab-image.vue';
import { posterThumbUrl } from '@/utils/poster';

function mountImage(props: Record<string, unknown>) {
  return mount(AbImage, {
    props,
    global: { stubs: { ErrorPicture: true } },
  });
}

describe('posterThumbUrl', () => {
  it('points a saved poster at its thumbnail, keeping the prefix', () => {
    expect(posterThumbUrl('/posters/foo.jpg')).toBe('/posters/thumb/foo.jpg');
    expect(posterThumbUrl('posters/foo.jpg')).toBe('posters/thumb/foo.jpg');
    expect(posterThumbUrl('./posters/foo.jpg')).toBe('./posters/thumb/foo.jpg');
  });

  it('leaves external URLs and thumbnails as they are', () => {
    for (const src of [
      'https://mikanani.me/images/Bangumi/foo.jpg',
      'http://image.tmdb.org/t/p/w780/posters/foo.jpg',
      '/posters/thumb/foo.jpg',
      'posters/thumb/foo.jpg',
      '/images/posters/foo.jpg',
    ]) {
      expect(posterThumbUrl(src)).toBe(src);
    }
  });
});

describe('ab-image', () => {
  it('loads the thumbnail lazily and decodes it off the main thread', () => {
    const img = mountImage({ src: 'posters/foo.jpg', aspectRatio: 2 / 3 }).find(
      'img'
    );
    expect(img.attributes('src')).toBe('posters/thumb/foo.jpg');
    expect(img.attributes('loading')).toBe('lazy');
    expect(img.attributes('decoding')).toBe('async');
  });

  it('loads the full poster with thumb=false and eagerly with lazy=false', () => {
    const img = mountImage({
      src: '/posters/foo.jpg',
      thumb: false,
      lazy: false,
    }).find('img');
    expect(img.attributes('src')).toBe('/posters/foo.jpg');
    expect(img.attributes('loading')).toBeUndefined();
    expect(img.attributes('decoding')).toBeUndefined();
  });

  it('loads an external poster as it is', () => {
    const src = 'https://mikanani.me/images/Bangumi/foo.jpg';
    expect(mountImage({ src }).find('img').attributes('src')).toBe(src);
  });

  it('falls back to the full poster once when the thumbnail fails', async () => {
    const wrapper = mountImage({ src: '/posters/foo.jpg', aspectRatio: 2 / 3 });
    await wrapper.find('img').trigger('error');
    expect(wrapper.find('img').attributes('src')).toBe('/posters/foo.jpg');

    // The full poster failing too keeps it: no loop back to the thumbnail.
    await wrapper.find('img').trigger('error');
    await wrapper.find('img').trigger('error');
    expect(wrapper.find('img').attributes('src')).toBe('/posters/foo.jpg');
  });

  it('tries the thumbnail again for a new poster', async () => {
    const wrapper = mountImage({ src: '/posters/foo.jpg' });
    await wrapper.find('img').trigger('error');
    expect(wrapper.find('img').attributes('src')).toBe('/posters/foo.jpg');

    await wrapper.setProps({ src: '/posters/bar.jpg' });
    expect(wrapper.find('img').attributes('src')).toBe(
      '/posters/thumb/bar.jpg'
    );
  });
});
