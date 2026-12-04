import { defineConfig } from 'vite';

export default defineConfig({
  // 前端入口 index.html 在 frontend/ 下，将 Vite 根目录指到 frontend
  root: 'frontend',
  plugins: [
    {
      name: 'spa-history-fallback',
      /**
       * dev server 的 History 路由兜底。
       * 不加这段时，/console 这类无扩展名的路由会被 Vite 当成同名模块
       * （frontend/console.ts）直接返回源码，而不是 index.html，
       * 导致刷新直达 /console、/research/:id 白屏。
       */
      configureServer(server) {
        server.middlewares.use((req, _res, next) => {
          const url = (req.url ?? '').split('?')[0];
          const wantsHtml = (req.headers.accept ?? '').includes('text/html');
          const hasExt = /\.[^/]+$/.test(url);
          if (wantsHtml && url !== '/' && !hasExt) req.url = '/index.html';
          next();
        });
      },
    },
  ],
  build: {
    // 构建产物仍输出到项目根目录的 dist/
    outDir: '../dist',
    emptyOutDir: true,
  },
});
