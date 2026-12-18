import { useViewerStore, type ViewerRec } from './viewer';
import { snapshotWorkspace, type WorkspaceSnapshot } from '../lib/viewerContext';

interface Request {
  action: string; position?: number; positions?: number[]; query?: string; count?: number;
  selected_only?: boolean; satellite?: string; product?: string; serials?: string[];
  x?: number; y?: number;
  production_date?: string; balanced?: boolean; sort_by?: string;
  unchecked?: number;
}

function productionDate(r: ViewerRec) {
  return r.sceneDir?.replaceAll('\\','/').match(/\/(\d{4}\/\d{2}\/\d{2})\//)?.[1].replaceAll('/','-');
}

function serial(r: ViewerRec) {
  return [r.sceneDir?.split(/[\\/]/).pop(), r.name.replace(/\.tiff?$/i, '')]
    .find(s => s && /^[A-Z0-9-]+_[\w.-]+_(PAN|MSS)$/i.test(s)) || '';
}

function download(values: string[]) {
  const names = [...new Set(values.filter(Boolean))];
  if (!names.length) throw Error('没有可导出的完整生产序列号');
  const url = URL.createObjectURL(new Blob([names.join('\n') + '\n'], {type:'text/plain;charset=utf-8'}));
  const link = document.createElement('a');
  link.href = url;
  link.download = 'production-' + Date.now() + '.txt';
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
  return '已请求下载 ' + names.length + ' 条生产序列号';
}

class ActionCancelled extends Error {}

export async function executeViewerAction(name: string, request: Request, snapshot: WorkspaceSnapshot) {
  const v = useViewerStore();
  const a = request.action;
  if (name === 'production_report') {
    if (request.unchecked && !window.confirm('仅筛选前 100 景，还有 ' + request.unchecked + ' 景未筛选。下载部分结果？'))
      throw new ActionCancelled('已取消部分清单下载');
    return download(request.serials || []);
  }
  const cards = v.recsOrdered;
  if (JSON.stringify(snapshotWorkspace(cards, v.workspaceVersion)) !== JSON.stringify(snapshot))
    throw Error('列表已变化，请重新发送指令');
  if (v.drawMode || v.busy || v.fineTuneCompare) throw Error('请先结束绘制、加载或微调对比');
  if (name === 'control_viewer') {
    const active = v.activeRec;
    if (['open','next','previous'].includes(a)) {
      const index = cards.findIndex(r => r.id === active?.id);
      if (a !== 'open' && index < 0) throw Error('请先打开影像');
      const rec = cards[a === 'open' ? Number(request.position)-1 : index + (a === 'next' ? 1 : -1)];
      if (!rec || rec.pending) throw Error('该位置没有可打开的影像');
      await v.activate(rec.id);
      if (v.activeId !== rec.id || !rec.thumb) throw Error('影像尚未就绪，请检查加载状态');
      return '已打开 ' + rec.name;
    }
    if (!active?.thumb) throw Error('请先打开影像');
    if (a === 'fit') v.fit();
    else if (a === 'native') {
      if (!active.tileSource) throw Error('当前影像不支持原生分辨率');
      v.zoomNative();
    } else if (a === 'show_mask' || a === 'hide_mask') {
      if (a === 'show_mask') v.overlayMasterVisible = true;
      v.roiOverlaySelected = a === 'show_mask';
    } else if (a === 'center' || a === 'pixel') {
      const x = a === 'center' ? Math.floor(active.W/2) : Number(request.x);
      const y = a === 'center' ? Math.floor(active.H/2) : Number(request.y);
      if (!(x >= 0 && x < active.W && y >= 0 && y < active.H)) throw Error('坐标超出原图范围');
      v.locatePixel(x,y);
    } else throw Error('无法识别查看操作');
    return '已更新视图 · ' + active.name;
  }
  if (cards.some(r => r.pending)) throw Error('请等待列表加载完成');
  if (a === 'undo') {
    if (!v.canUndo) throw Error('没有可撤销的列表操作');
    if (!window.confirm('撤销上一次列表操作？')) throw new ActionCancelled('已取消撤销');
    return v.undo() || '无可撤销操作';
  }
  if (a === 'sort') {
    v.sortCollection(r => request.sort_by === 'date' ? productionDate(r) || 'unknown'
      : request.sort_by === 'satellite' ? serial(r).split('_')[0] : serial(r) || r.name);
    return '已排序，收藏仍置顶';
  }
  if (request.positions?.some(n => n > cards.length)) throw Error('指定序号超出列表范围');
  let matches = cards.filter((r,i) => {
    const id = serial(r);
    return (!request.positions || request.positions.includes(i+1))
      && (!request.production_date || productionDate(r) === request.production_date)
      && (!request.selected_only || v.selectedIds.includes(r.id))
      && (!request.product || id.endsWith('_' + request.product))
      && (!request.satellite || id.split('_')[0].toUpperCase().includes(request.satellite.toUpperCase()))
      && (!request.query || [id,r.name,r.collectionLabel].join(' ').toLowerCase().includes(request.query.toLowerCase()));
  });
  if (a === 'sample') {
    if (Number(request.count) > matches.length) throw Error('匹配影像不足，请减少抽样数量');
    for (let i=matches.length-1; i>0; i--) {
      const j = Math.floor(Math.random()*(i+1));
      [matches[i], matches[j]] = [matches[j], matches[i]];
    }
    if (request.balanced) {
      const ranks = new Map<string,number>();
      matches = matches.map(card => {
        const sat = serial(card).split('_')[0];
        const rank = ranks.get(sat) || 0;
        ranks.set(sat, rank+1);
        return {card,rank};
      }).sort((a,b) => a.rank-b.rank).map(entry => entry.card);
    }
  }
  if (request.count) matches = matches.slice(0,request.count);
  if (a === 'export') {
    const ids = matches.map(serial);
    const skipped = ids.filter(id => !id).length;
    return download(ids) + '，跳过无序列号影像 ' + skipped + ' 张';
  }
  if (a === 'invert') matches = cards.filter(r => !v.selectedIds.includes(r.id));
  if (a === 'deduplicate') {
    const seen = new Set<string>();
    matches = matches.filter(r => {
      const key = (r.lqPath || r.sceneId) && JSON.stringify([r.lqPath || r.sceneId,r.stageKind,r.resolvedSuffix ?? r.card?.meta.stageSuffix,r.name]);
      if (!key) return false;
      if (seen.has(key)) return true;
      seen.add(key);
      return false;
    });
  }
  if (!matches.length && a !== 'invert') throw Error('没有匹配的影像');
  if (['select','sample','invert'].includes(a)) {
    v.selectMode = true;
    v.selectedIds = matches.map(r => r.id);
    return '已选中 ' + matches.length + ' 张';
  }
  if (!['keep','remove','deduplicate'].includes(a)) throw Error('无法识别集合操作');
  const drop = a === 'keep' ? cards.filter(r => !matches.includes(r)) : matches;
  if (!drop.length) return '列表无需变更';
  if (drop.some(r => r.maskRois?.length || r.fav)) throw Error('涉及收藏或带掩码的卡片，未移除');
  if (!window.confirm('从左侧列表移除 ' + drop.length + ' 张？原文件保留。\n' +
    drop.slice(0,5).map(r => r.name).join('\n'))) throw new ActionCancelled('已取消移除');
  v.selectedIds = drop.map(r => r.id);
  return '已移除 ' + v.removeSelected() + ' 张，可撤销';
}

export async function applyViewerAction(name: string, data: unknown, snapshot: WorkspaceSnapshot) {
  const viewer = useViewerStore();
  try {
    const receipt = await executeViewerAction(name, data as Request, snapshot);
    viewer.showToast(receipt);
    return {value: receipt, state: 'success' as const};
  } catch (error) {
    const message = error instanceof Error ? error.message : '操作未完成';
    if (error instanceof ActionCancelled) {
      viewer.showToast(message);
      return {value: message, state: 'cancelled' as const};
    }
    viewer.showErr(message);
    return {value: message, state: 'failed' as const};
  }
}
