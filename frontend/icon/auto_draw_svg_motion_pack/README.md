# 自动绘制 · SVG 动效素材

原始素材：上传的 vector-polygon.svg (Lucide vector-polygon 4 个线段 + 4 个顶点)。

## 文件
- `auto-draw-ready.svg`：自包含 CSS 的矢量循环动画；5.2s/轮，约 1.6s 逐笔描绘，约 3s 驻停。
- `auto-draw-static.svg`：同几何形状的静态图，供不可用、正在执行或兼容回退。
- `auto-draw-static-128.png`：不支持 SVG 的环境/文档预览备用资源。
- `auto-draw-motion-preview.gif`：白底动效演示，便于附件预览；非生产替代品。
- `preview.html`：本地打开即可观看 `<img src>` 渲染和切换；本目录下其他文件不要挪动。
- `AutoDrawIcon.example.vue`：最小 Vue 3 / TS 使用示例（不含业务触发代码）。

## 兼容性与下载
1. 两份 SVG 是纯 UTF-8 XML、带 xmlns，不需要 JavaScript、SMIL、外链字体或网络请求。
2. 桌面 Chrome/Edge/Firefox/Safari 可以按标准 SVG 图像资源加载；外部图片的 CSS 动画支持依赖浏览器/运行环境，若动画受限仍可见完整静态图标。
3. 用 `<img src="/icons/auto-draw-ready.svg">` 或原生 inline SVG；不要使用 SVG sprite 的 `<use>`、CSS `mask-image` 或将 SVG 当 Vue 组件直接导入，除非已确认构建器支持内嵌 CSS 动画。外部 `<img>` 中的 `currentColor` 不继承宿主 CSS，这份动画内部默认深松绿 `#267C62`；要动态主题色请内联 SVG 并在内部定义变量。
4. 建议放置 `frontend/public/icons/`，访问 `/icons/auto-draw-ready.svg`，服务端响应 `Content-Type: image/svg+xml; charset=utf-8`；下载接口可设 `Content-Disposition: attachment; filename="auto-draw-ready.svg"`。HTTP 不要把文件改成 `text/plain` 或 JSON。
5. `download` 属性对同源链接可靠；跨域文件需要服务端的 Content-Disposition 才能保证直接下载。此包 ZIP 适合作为统一下载备用。
6. 尊重系统 `prefers-reduced-motion: reduce`，动画禁用时显示完整原图。
7. 仅当现有 autoDrawReason 确认可绘制，且未运行时，使用动画图标；不可用/执行中则切静态或项目现有运行态。
8. 禁止动画驱动工具可用性、触发自动绘制或者重建按钮；仅视觉提示。
