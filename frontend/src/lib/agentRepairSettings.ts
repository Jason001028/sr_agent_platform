import { computed, ref, watch } from 'vue';

/** Mask drawing policy shared by the Viewer's「自动绘制」and Agent repair. */
export type MaskDrawStrategy = 'fine' | 'balanced' | 'efficient';
export type RepairSurfaceScope = 'water' | 'land' | 'both';
export const MASK_DRAW_STRATEGIES: readonly MaskDrawStrategy[] = ['fine', 'balanced', 'efficient'];
export const MASK_DRAW_LABELS: Record<MaskDrawStrategy, string> = {
  fine: '精细', balanced: '均衡', efficient: '效率',
};
export const MASK_DRAW_LIMITS = { balanced: 5, efficient: 5 } as const;
export const STRONG_DRAW_LIMITS = { efficient: 2, balanced: 3, fine: 5 } as const;
export const MASK_DRAW_NOTES: Record<MaskDrawStrategy, string> = {
  fine: '绘制全部通过几何校验的候选，并提示未处理区域。整景 SSIM 最多补画 5 处高亮差异。',
  balanced: `通过几何校验后，按当前排序取前 ${MASK_DRAW_LIMITS.balanced} 个区域。整景 SSIM 最多补画 3 处高亮差异。`,
  efficient: `使用 1/8 预览，分析长边上限 1024 像素，最小区域面积 32 像素。通过几何校验后，按当前排序取前 ${MASK_DRAW_LIMITS.efficient} 个区域。整景 SSIM 最多补画 2 处高亮差异。`,
};

export interface AgentRepairSettings {
  inspection_only: boolean;
  detection_method: 'absdiff' | 'ssim' | 'smart';
  mask_draw_strategy: MaskDrawStrategy;
  classify_ssim?: boolean;
  tone_weight: boolean;
  skip_completed: boolean;
  require_mss_land: boolean;
  water_only: boolean;
  water_safety_px: number;
  confirm_before_start: boolean;
  auto_approve_mask: boolean;
  auto_play_preview: boolean;
}
export const AGENT_REPAIR_SETTINGS_KEY = 'sr.agent.repair-settings.v1';
/** 岸线安全距离固定 16 PAN 像素（候选水域裁剪，旧 localStorage 值一律归一到 16）；整景水面直出按 P0 传 0，不做内缩。 */
export const WATER_SAFETY_PX = 16;
export const DEFAULT_AGENT_REPAIR_SETTINGS: AgentRepairSettings = {inspection_only:false,detection_method:'ssim',mask_draw_strategy:'balanced',tone_weight:true,skip_completed:true,require_mss_land:false,water_only:false,water_safety_px:WATER_SAFETY_PX,confirm_before_start:false,auto_approve_mask:true,auto_play_preview:true};
export function normalizeAgentRepairSettings(value: Partial<AgentRepairSettings> = {}): AgentRepairSettings {
  const defaults=DEFAULT_AGENT_REPAIR_SETTINGS;
  return {inspection_only:typeof value.inspection_only==='boolean'?value.inspection_only:defaults.inspection_only,
    detection_method:['absdiff','ssim','smart'].includes(value.detection_method??'')?value.detection_method!:defaults.detection_method,
    mask_draw_strategy:MASK_DRAW_STRATEGIES.includes(value.mask_draw_strategy as MaskDrawStrategy)
      ?value.mask_draw_strategy as MaskDrawStrategy:defaults.mask_draw_strategy,
    ...(value.classify_ssim === true ? {classify_ssim:true} : {}),
    tone_weight:typeof value.tone_weight==='boolean'?value.tone_weight:defaults.tone_weight,
    skip_completed:typeof value.skip_completed==='boolean'?value.skip_completed:defaults.skip_completed,
    require_mss_land:value.require_mss_land===true&&value.water_only!==true,
    water_only:value.water_only===true,
    water_safety_px:WATER_SAFETY_PX,
    confirm_before_start:typeof value.confirm_before_start==='boolean'?value.confirm_before_start:defaults.confirm_before_start,
    auto_approve_mask:typeof value.auto_approve_mask==='boolean'?value.auto_approve_mask:defaults.auto_approve_mask,
    auto_play_preview:typeof value.auto_play_preview==='boolean'?value.auto_play_preview:defaults.auto_play_preview};
}
function load(){try{return normalizeAgentRepairSettings(JSON.parse(localStorage.getItem(AGENT_REPAIR_SETTINGS_KEY)||'{}')??{});}catch{return {...DEFAULT_AGENT_REPAIR_SETTINGS};}}
export const agentRepairSettings=ref(load());
export const repairSurfaceScope = computed<RepairSurfaceScope>({
  get: () => agentRepairSettings.value.water_only ? 'water'
    : agentRepairSettings.value.require_mss_land ? 'land' : 'both',
  set: scope => {
    agentRepairSettings.value = {
      ...agentRepairSettings.value,
      water_only: scope === 'water',
      require_mss_land: scope === 'land',
    };
  },
});
watch(agentRepairSettings,value=>{try{localStorage.setItem(AGENT_REPAIR_SETTINGS_KEY,JSON.stringify(value));}catch{/* Keep current tab settings. */}},{deep:true,flush:'sync'});

/** Agent 自动修复固定水陆都修、检测方法 SSIM：工具栏的自动掩码范围只约束 Viewer 自动绘制。 */
export function agentRepairSettingsForAgent(settings: AgentRepairSettings): AgentRepairSettings {
  return { ...settings, water_only: false, require_mss_land: false, detection_method: 'ssim' };
}
