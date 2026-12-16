<script setup lang="ts">
// 应用外壳：顶部导航与路由视图
import { onMounted, onUnmounted, ref } from 'vue';
import { useRoute, RouterLink, RouterView } from 'vue-router';
import { APP_NAME } from './lib/brand';
import JobNoticeStack from './components/JobNoticeStack.vue';
import { useImageRefreshStore } from './stores/imageRefresh';
import { useQueueStore } from './stores/queue.js';
import { useExperiments } from './stores/srExperiments';
import { enabledExtensionNavigation } from './extensions/registry.js';

const route = useRoute();
const queue = useQueueStore();
const experiments = useExperiments();
onMounted(experiments.start);
onUnmounted(experiments.stop);
const extensionNavigation = enabledExtensionNavigation();

// 队列 SSE 的**常驻**订阅（2026-09-22）：持外壳这一份，切到任何页面都能收到「任务跑完了」
// 的提醒。队列页也会持有一份订阅，离开队列页时应用外壳仍保持连接。
// 放在外壳而不是某个页面里，正是因为提醒要在**用户不在**那个页面时也能到。
const imageRefresh = useImageRefreshStore();
onMounted(() => { queue.connect(); imageRefresh.start(); });
onUnmounted(() => { imageRefresh.stop(); queue.disconnect(); });

// 品牌 logo：素材不进仓库，部署后在服务器上换 `<APP>/dist/logo.png` 即可（见 brand.ts）。
// 没有这份文件时 <img> 触发 error，这里把它摘掉，退回到 .brand-mark 里那颗占位小方块 ——
// 预留区宽度不随有无 logo 变化，所以平台名不会左右跳。摘掉后不再重试，避免刷请求：
// 服务器上补了 logo 要硬刷一次页面。
// 用 BASE_URL 拼而不是写死 /logo.png：与 vite base:'./' 同一条规则，产物解压到子目录也跟得上。
const logoSrc = `${import.meta.env.BASE_URL}logo.png`;
const logoOk = ref(true);
</script>

<template>
  <div class="app-shell">
    <header class="app-nav">
      <RouterLink to="/viewer" class="brand" :class="{ 'has-logo': logoOk }">
        <span class="brand-mark">
          <img
            v-if="logoOk"
            class="brand-logo"
            :src="logoSrc"
            alt=""
            draggable="false"
            @error="logoOk = false"
          />
        </span>
        <span class="brand-name">{{ APP_NAME }}</span>
      </RouterLink>
      <nav class="nav-links" aria-label="主导航">
        <RouterLink to="/viewer">影像工作台</RouterLink>
        <RouterLink to="/chat">会话管理</RouterLink>
        <RouterLink to="/queue">任务管理</RouterLink>
        <RouterLink to="/plugins">工具管理</RouterLink>
        <RouterLink to="/scenes">场景库</RouterLink>
        <RouterLink v-for="item in extensionNavigation" :key="item.to" :to="item.to">
          {{ item.label }}
        </RouterLink>
      </nav>
    </header>
    <!-- flush 路由（查看器）去掉 padding，页面贴边填满 -->
    <main class="app-main" :class="{ flush: route.meta.flush }">
      <RouterView />
    </main>
    <!-- 右下角任务提醒：挂外壳（不是某个页面）—— 见上面 onMounted 的注释 -->
    <JobNoticeStack />
  </div>
</template>
