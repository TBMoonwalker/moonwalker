import { fileURLToPath, URL } from 'node:url'

import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import Components from 'unplugin-vue-components/vite'
import { NaiveUiResolver } from 'unplugin-vue-components/resolvers'

const lowMemoryBuild = process.env.MOONWALKER_LOW_MEMORY_BUILD === '1'

// https://vitejs.dev/config/
export default defineConfig({
  server: {
    // Keep SPA view paths local while forwarding dashboard data to the backend.
    proxy: {
      '^/(accumulation|analytics|autopilot|config|data|orders|statistic|strategies|trades)(/|$)': 'http://127.0.0.1:8130',
      '^/backtest/': 'http://127.0.0.1:8130',
      '^/control-center/[^/]+/': 'http://127.0.0.1:8130',
      '^/monitoring/': 'http://127.0.0.1:8130',
      '/ws': { target: 'ws://127.0.0.1:8130', ws: true },
    },
  },
  plugins: [
    vue(),
    Components({
      dts: false,
      resolvers: [NaiveUiResolver()],
    }),
  ],
  build: {
    ...(lowMemoryBuild ? { minify: false } : {}),
    cssCodeSplit: !lowMemoryBuild,
    chunkSizeWarningLimit: 600,
    // Keep the self-hosted woff2 files as separate files so unicode-range can
    // gate each subset at the network level (2026-11-25 design review DV-2).
    // Inlining small subsets as data URIs would ship them inside the CSS on
    // every page, even though the dashboard never renders those scripts.
    // Everything else keeps Vite's default 4KB inline threshold.
    assetsInlineLimit(filePath, content) {
      return filePath.endsWith('.woff2') ? false : content.length < 4096
    },
    // Automatic splitting keeps route-only dependencies out of startup.
    rollupOptions: {
      output: {
        // Stable vendor chunk (2026-12-09 benchmark-findings D5): the Vue
        // runtime and Pinia dominate the startup bundle and rarely change
        // between deploys, so splitting them out lets returning visitors
        // re-fetch only the app-code chunk after a deploy. naive-ui and the
        // charts stay on Vite's automatic splitting on purpose: a whole
        // naive-ui chunk pulled lazy-view-only components into the startup
        // chain and broke the 250 KB gzip budget measured by
        // buildLazyBoundaries.test.cjs (319.7 KB), so its per-component
        // tree-shaking across lazy boundaries is worth more than a stable
        // hash. Route-only dependencies stay behind the lazy view
        // boundaries asserted by the same test.
        manualChunks(id: string) {
          if (!id.includes('node_modules')) {
            return undefined
          }
          if (/[\\/]node_modules[\\/](?:@vue|vue|pinia)[\\/]/.test(id)) {
            return 'vendor'
          }
          return undefined
        },
      },
    },
  },
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url))
    }
  },
})
