import { resolve } from 'node:path';
import UnoCSS from 'unocss/vite';
import { defineConfig } from 'vite';
import vue from '@vitejs/plugin-vue';
import AutoImport from 'unplugin-auto-import/vite';
import Components from 'unplugin-vue-components/vite';
import VueRouter from 'vue-router/vite';
import { VueRouterAutoImports } from 'vue-router/unplugin';
import VueI18nPlugin from '@intlify/unplugin-vue-i18n/vite';
import VueJsx from '@vitejs/plugin-vue-jsx';

// https://vitejs.dev/config/
export default defineConfig({
  base: './',
  plugins: [
    VueJsx(),
    VueRouter({
      dts: 'types/dts/route-map.d.ts',
      caseSensitive: false,
    }),
    vue(),
    UnoCSS(),
    AutoImport({
      imports: ['vue', 'vitest', 'pinia', VueRouterAutoImports, 'vue-i18n'],
      dts: 'types/dts/auto-imports.d.ts',
      dirs: ['src/api', 'src/store', 'src/hooks', 'src/utils'],
    }),
    Components({
      dts: 'types/dts/components.d.ts',
      dirs: [
        'src/components',
        'src/components/basic',
        'src/components/dashboard',
        'src/components/layout',
        'src/components/setting',
      ],
    }),
    VueI18nPlugin({
      include: resolve(import.meta.dirname, './src/i18n/**'),
      runtimeOnly: true,
      dropMessageCompiler: true,
    }),
  ],
  css: {
    preprocessorOptions: {
      scss: {
        additionalData: '@use "@/style/mixin.scss" as *;\n',
      },
    },
  },
  build: {
    cssCodeSplit: false,
    rolldownOptions: {
      output: {
        minify: {
          compress: {
            dropConsole: true,
            dropDebugger: true,
          },
        },
      },
    },
  },
  resolve: {
    alias: {
      '~': resolve(import.meta.dirname, './'),
      '@': resolve(import.meta.dirname, 'src'),
      '#': resolve(import.meta.dirname, 'types'),
    },
  },
  server: {
    host: '0.0.0.0',
    proxy: {
      // Use env variable for Docker, fallback to localhost for local dev
      '^/api/.*': process.env.VITE_API_PROXY_TARGET || 'http://localhost:7893',
      '^/posters/.*':
        process.env.VITE_API_PROXY_TARGET || 'http://localhost:7893',
    },
  },
});
