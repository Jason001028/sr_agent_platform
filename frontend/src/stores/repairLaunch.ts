import { shallowReactive, shallowRef } from 'vue';
import { defineStore } from 'pinia';
import { apiConfirmRepair, apiStartRepair, HttpError, type RepairPlan } from '../lib/api';
import { useBatchGoalStore } from './batchGoal';
import { useChatStore } from './chat';

export const useRepairLaunchStore = defineStore('repairLaunch', () => {
  const launching = shallowReactive(new Map<string, { automatic: boolean }>());
  const lastFailure = shallowRef<{ planId: string; message: string }>();
  const draft = shallowRef<{ key: string; paths: string[]; method: 'absdiff' | 'ssim' | 'smart';
    preparing: boolean; plan?: RepairPlan; error?: string }>();

  async function prepareDraft(key: string, paths: string[], method: 'absdiff' | 'ssim' | 'smart',
    prepare: () => Promise<RepairPlan>) {
    if (draft.value?.preparing) return;
    const selection = { key, paths, method };
    draft.value = { ...selection, preparing: true };
    try { draft.value = { ...selection, preparing: false, plan: await prepare() }; }
    catch (error) { draft.value = { ...selection, preparing: false, error: String(error) }; }
  }

  async function launch(plan: RepairPlan, options: {
    automatic: boolean; confirmed: boolean; autoPreview: boolean;
    workspaceVersion?: number; workspace?: unknown; manualBatch?: boolean;
  }) {
    if (launching.has(plan.plan_id)) return;
    const chat = useChatStore();
    const batch = useBatchGoalStore();
    launching.set(plan.plan_id, { automatic: options.automatic });
    if (lastFailure.value?.planId === plan.plan_id) lastFailure.value = undefined;
    try {
      if (!chat.sessionId) await chat.newSession();
      const sessionId = chat.sessionId;
      if (!sessionId) throw new Error(chat.error || '无法创建修复会话');
      if (!options.confirmed) {
        const checked = await apiConfirmRepair(plan.plan_id, { session_id: sessionId });
        if (chat.sessionId !== sessionId) return;
        if (checked.version !== plan.version) throw new HttpError(409, '计划版本已变化，请核对新计划后再次确认。');
      }
      const result = await apiStartRepair(plan.plan_id, {
        session_id: sessionId, plan_version: plan.version,
        ...(options.manualBatch ? {} : { local_agent: true, workspace_version: options.workspaceVersion, workspace: options.workspace }),
      });
      if (draft.value?.plan?.plan_id === plan.plan_id) draft.value = undefined;
      if (chat.sessionId === sessionId) {
        if (options.manualBatch) {
          batch.setFollow(false);
          await batch.selectGoal(result.goal.goal_id);
        } else await batch.selectGoal(result.goal.goal_id, { autoPreview: result.reused === false && options.autoPreview });
      }
      return result;
    } catch (error) {
      const reason = error instanceof Error ? error.message : String(error);
      lastFailure.value = { planId: plan.plan_id, message: options.automatic ? `自动启动失败：${reason}` : reason };
      throw error;
    } finally {
      launching.delete(plan.plan_id);
    }
  }

  return { launching, lastFailure, draft, prepareDraft, launch };
});
