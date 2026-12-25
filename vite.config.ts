/// <reference types="vitest/config" />
import { readFile } from 'node:fs/promises';
import { defineConfig, type Plugin } from 'vite';
import { publicGeojson } from './src/publicData';

/** Hands the app houses.geojson without buyers' names, in dev, tests and builds alike. */
function publicData(): Plugin {
  return {
    name: 'public-data',
    enforce: 'pre', // before Vite's own ?raw loader, so the full file never enters the bundle
    async load(id) {
      const [path, query] = id.split('?');
      if (!path.endsWith('/houses.geojson')) return null;
      if (query !== 'raw') this.error('Import houses.geojson with ?raw: it holds names that must be removed');
      this.addWatchFile(path);
      return `export default ${JSON.stringify(publicGeojson(await readFile(path, 'utf8')))}`;
    },
  };
}

export default defineConfig({
  plugins: [publicData()],
  build: { chunkSizeWarningLimit: 1500 },
  test: {
    environment: 'jsdom',
    setupFiles: ['src/test/setup.ts'],
    // the app-lifecycle suite re-renders ~1800 table rows per filter change; CI runners need headroom
    testTimeout: 30000,
    coverage: {
      provider: 'v8',
      include: ['src/**/*.ts'],
      exclude: ['src/**/*.test.ts', 'src/test/**', 'src/vite-env.d.ts', 'src/types.ts'],
    },
  },
});
