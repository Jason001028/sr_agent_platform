# 动效令牌规范（sr_agent_platform）

> 日期：2026-10-21 · 状态：已定
>
> **定位**：统一前端动效的时长与缓动，规定每种交互用哪个令牌。
> **适用范围**：`frontend/src/` 下的 `.vue`、`.css` 与查看器驱动代码。
> **不适用**：`tif_viewer/tif-viewer.html`、`quick-look.html` 是独立单页，不引用 `style.css`。
> **相关**：[style.css](../../frontend/src/style.css)（令牌定义）、[gui-experience.md](../experience/gui-experience.md)（动效策略与实测依据）。

---

## 1. 规则

| 编号 | 规则 |
|---|---|
| R1 | `transition` / `animation` 只引用 `--motion-*`、`--ease-*`，不写裸时长与裸缓动 |
| R2 | 连续操作即时：滚轮缩放、拖拽平移、分隔线拖动不加过渡 |
| R3 | 入场淡入、退场即时；会挡住交互的遮罩与模态框，关闭不得有延迟 |
| R4 | 减少动效由 `style.css` 的全局媒体查询统一处理，组件不另写一套 |
| R5 | 动态列表只做插入动画，不用 `TransitionGroup`（离场行会留在 DOM 里） |

## 2. 令牌

### 2.1 时长

| 令牌 | 值 | 用途 |
|---|---|---|
| `--motion-follow` | 80ms | 跟随指针的即时反馈（对比落位提示） |
| `--motion-fold` | 100ms | 布局切换（侧栏折叠、侧舱 tab） |
| `--motion-fade` | 120ms | 淡入与非阻塞淡出（遮罩、提示条、列表行） |
| `--motion-hover` | 150ms | 悬停、按下、描边、底色 |
| `--motion-live` | 200ms | 连续量（进度条、状态点） |
| `--motion-emphasis` | 500ms | 一次性强调（结果闪烁） |
| `--motion-spin` | 900ms | 不定进度旋转 |
| `--motion-think` | 1200ms | 思考点循环 |
| `--motion-think-step` | 150ms | 思考点错峰延迟（第二个点 ×1，第三个点 ×2） |
| `--motion-breathe` | 2600ms | 状态指示灯呼吸（只改透明度与光晕，不旋转、不缩放） |

### 2.2 缓动

| 令牌 | 值 | 用途 |
|---|---|---|
| `--ease-standard` | `ease` | 悬停、淡出等常规过渡 |
| `--ease-enter` | `ease-out` | 入场 |
| `--ease-linear` | `linear` | 折叠、旋转；「按下即到位」 |
| `--ease-loop` | `ease-in-out` | 循环动画 |

### 2.3 JS 侧

绘制掩码按钮：`--motion-mask-ripple: 450ms`，点击坐标为圆心，圆形直径扩展至按钮宽度 2.4 倍，透明度 0.28 → 0，限制在按钮内；键盘操作使用按钮中心。减少动态效果时省略涟漪，模式状态通过底色与 aria-pressed 保留。

图层菜单开关：底色使用 `--motion-layer-switch: 280ms` + `--ease-standard`；`LayerSwitch.vue` 滑块移动时横向拉伸至 1.35，到位后以单位质量、刚度 200、阻尼 14 的解析弹簧恢复宽度。移动 180ms，含收敛共 1100ms；减少动态效果时直接落位，关闭组件或重复切换会取消旧动画。

查看器离散操作按钮按压反馈由 `lib/buttonPress.ts` 管理：`PRESS_SCALE=0.94`、`PRESS_MS=70`；释放使用单位质量、刚度 260、阻尼 12 的解析弹簧采样，`RELEASE_MS=1100`（末端收敛至 1）。仅动画 individual `scale` 与阴影，不覆盖既有 transform、不延迟业务点击。适用于工具栏打开/生成/对比/设置、左侧列表工具及任务卡操作；不用于滑块、画布、审批、菜单项或侧栏布局切换。减少动态效果时不创建动画；失焦、取消、卸载清理动画。

`frontend/src/lib/motion.ts`：

| 常量 | 值 | 用途 |
|---|---|---|
| `VIEW_FIT_MS` | 160 | 查看器双击适配 |
| `VIEW_RESET_MS` | 140 | 查看器分屏回正 |
| `CARD_CASCADE_MS` | 1800 | 批量入列的整段错峰窗口 |
| `CARD_STEP_MS` | 300 | 逐条固定间隔（不随份数摊薄） |
| `CARD_STAGGER_MAX` | 6 | 窗口内能排满步长的条数，其后的卡不做入场动画 |
| `CARD_ENTER_MS` | 120 | 单卡淡入（与 `--motion-fade` 同值） |
| `MESSAGE_FLY_MS` | 480 | 消息中心中央提示飞入右栏的总时长 |
| `MESSAGE_FLY_BOUNCE_MS` | 220 | 落位后目标行状态图标的轻弹 |

消息中心飞行动效（`MessageCenterPrompt.vue`）：点「知道了」先量提示卡片与右栏目标图标的实际位置，提示立即关闭；独立固定外壳按 `MESSAGE_FLY_MS` 沿短弧飞入，起步沿飞行方向拉宽 16%、压扁 18%，文字在前 28% 内淡出，末端缩进图标后按 `MESSAGE_FLY_BOUNCE_MS` 轻弹一次。飞行层不接收指针事件；目标不可见或减少动态效果时只关提示、保留记录。卡堆收起时目标回退到顶部优先卡的状态图标。

消息中心卡堆与回执：卡堆只露出优先卡，其余消息以纸边错位；悬浮时纸边错位加大，过渡用 `--motion-hover` + `--ease-standard`。临时回执单条停留 4000ms（`RECEIPT_LINGER_MS`）后以 `--motion-fade` + `--ease-standard` 淡出；悬浮或键盘焦点在回执内暂停计时，离开后按剩余时间续走。回执不入堆、不计数、不播放飞入。

CSS 变量无法在 `requestAnimationFrame` 循环里读取，故前两项以常量维护；曲线用 `viewMath.ts` 的 `easeOutCubic`，等价 `cubic-bezier(0.33, 1, 0.68, 1)`。

`cascadeDelay(i, n)` 给批量插入的第 `i` 张卡算延迟：**前 `CARD_STAGGER_MAX`（6）张按 `CARD_STEP_MS`（300ms）逐条固定累计**，第 0 张不等；第 7 张起返回 `undefined`，该卡**不做入场动画、直接显示**。步长不随份数摊薄 —— 曾经试过把整批等距压进 1800ms 窗口（`1680ms/(n-1)`），行数一多前几张的节奏就被压得看不出层次，不如省掉尾巴。6 张本身仍在窗口内（5 × 300ms + 120ms = 1620ms ≤ 1800ms）。延迟由组件内联到 `animation-delay`（`undefined` 即不加 `.entering`），CSS 只给 `--motion-fade` 与 `--ease-enter`；卡片从右侧 16px 滑入。`motion.test.ts` 会读 `style.css` 断言 `CARD_ENTER_MS === --motion-fade`，双写只许一起改。

## 3. 场景选型

| 交互 | 组合 |
|---|---|
| 悬停、按下、描边、底色 | `--motion-hover` + `--ease-standard` |
| 遮罩、提示条、列表行入场 | `--motion-fade` + `--ease-enter` |
| 一键解析批量入列 | `cascadeDelay(i, n)` 错峰，单卡 `--motion-fade` + `--ease-enter` |
| 遮罩、提示条退出（不阻塞交互） | `--motion-fade` + `--ease-standard` |
| 侧栏折叠、tab 内容切换 | `--motion-fold` + `--ease-linear`（tab 淡入用 `--ease-standard`） |
| 进度条、状态点 | `--motion-live` |
| 一次性的结果强调 | `--motion-emphasis` + `--ease-enter` |
| 加载旋转 | `--motion-spin` + `--ease-linear` |
| 思考点 | `--motion-think` + `--ease-loop` |
| 运行状态指示灯（环形呼吸） | `--motion-breathe` + `--ease-loop` |
| 消息中心卡堆悬浮错开纸边 | `--motion-hover` + `--ease-standard` |
| 消息中心临时回执进 / 出 | `--motion-fade` + `--ease-standard` |
| 查看器双击适配 / 分屏回正 | `VIEW_FIT_MS` / `VIEW_RESET_MS` + `easeOutCubic` |

## 4. 边界

- **退场**：会挡住交互的层（解码遮罩、模态框）不写 leave 过渡；不阻塞的提示条可以淡出，时长用 `--motion-fade`。解码遮罩淡出期间加 `pointer-events: none`。
- **手势优先**：任何手势、换图、改比例、改画布尺寸都先停止正在跑的一次性动画，不让动画和用户抢同一份状态。
- **布局过渡期间不重设画布**：侧栏折叠的 width 过渡由 `TifCanvas` 等 `transitionend` 后统一重建一次，见 [gui-experience.md §11](../experience/gui-experience.md)。
- **超时兜底不算动效**：`setTimeout` 兜底、`transitionend` 判定是同步机制，不套令牌。
- **全局减少动效块**：`style.css` 中把时长压到 `0.01ms` / `0ms` 的媒体查询是统一开关，直接写数值。

## 5. 新增动效前检查

1. 这属于连续操作还是一次性反馈？连续操作不加过渡。
2. 时长选 §2.1 的哪个角色；没有对应角色时先讨论是否新增令牌，不在组件里写裸值。
3. 缓动是否选对：入场 `--ease-enter`，折叠 `--ease-linear`，循环 `--ease-loop`。
4. 关闭动画后是否仍能立刻看到结果（`prefers-reduced-motion`）。
5. 动态列表是否只做插入动画。
