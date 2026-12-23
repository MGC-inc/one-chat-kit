import { defineConfig } from 'vite';
import { sections, links } from './src/page.js';
export default defineConfig({
  build: { target: 'es2022', chunkSizeWarningLimit: 900 },
  plugins: [{ name: 'machines', transformIndexHtml: html => html.replace('<!-- machines -->', sections()).replace('<!-- links -->', links()) }],
});
