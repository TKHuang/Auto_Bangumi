import pluginVue from 'eslint-plugin-vue';
import oxlint from 'eslint-plugin-oxlint';
import prettier from 'eslint-config-prettier/flat';
import tseslint from 'typescript-eslint';

// oxlint (.oxlintrc.json) lints the scripts; ESLint only adds the Vue
// template rules oxlint lacks.
export default [
  { ignores: ['dist/**', 'dev-dist/**', 'types/dts/**'] },
  ...pluginVue.configs['flat/recommended'].map((config) => ({
    ...config,
    files: ['**/*.vue'],
  })),
  {
    files: ['**/*.vue'],
    languageOptions: {
      parserOptions: {
        parser: tseslint.parser,
        extraFileExtensions: ['.vue'],
        ecmaFeatures: { jsx: true },
      },
    },
  },
  ...oxlint.buildFromOxlintConfigFile('./.oxlintrc.json'),
  {
    // File-based routing names pages after their path (index, rss, ...).
    files: ['src/pages/**/*.vue'],
    rules: { 'vue/multi-word-component-names': 'off' },
  },
  prettier,
];
