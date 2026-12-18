// @vitest-environment jsdom
import { beforeEach, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia } from 'pinia';
import { useViewerStore, type ViewerRec } from '../viewer';
import { executeViewerAction } from '../viewerActions';
import { snapshotWorkspace } from '../../lib/viewerContext';

beforeEach(() => {
  setActivePinia(createPinia());
  const v = useViewerStore();
  v.recs = ['JXGF07B03_PMS_20260101_L1_PAN','GF06_PMS_20260202_L1_MSS'].map((name,i) =>
    ({ name, sceneId:name, id:i+1, thumb:{}, W:80,H:40 } as ViewerRec));
  v.activeId = 1;
});

function snapshot() {
  const v = useViewerStore();
  return snapshotWorkspace(v.recsOrdered,v.workspaceVersion);
}

it('filters, inverts, sorts and rejects stale positions', async () => {
  const v = useViewerStore(), initial = snapshot();
  await executeViewerAction('manage_collection',{action:'select',satellite:'GF07'},initial);
  expect(v.selectedIds).toEqual([1]);
  await executeViewerAction('manage_collection',{action:'invert'},initial);
  expect(v.selectedIds).toEqual([2]);
  await executeViewerAction('manage_collection',{action:'sort'},initial);
  expect(v.recsOrdered[0].id).toBe(2);
  await expect(executeViewerAction('manage_collection',{action:'keep',positions:[1]},initial)).rejects.toThrow();
});

it('uses native viewer controls and rejects invalid pixels', async () => {
  const v = useViewerStore();
  const locate = vi.spyOn(v,'locatePixel').mockImplementation(()=>{});
  await executeViewerAction('control_viewer',{action:'center'},snapshot());
  expect(locate).toHaveBeenCalledWith(40,20);
  await expect(executeViewerAction('control_viewer',{action:'pixel',x:80,y:10},snapshot())).rejects.toThrow();
  await executeViewerAction('control_viewer',{action:'hide_mask'},snapshot());
  expect(v.roiOverlaySelected).toBe(false);
});

it('leaves cards intact on cancel and never drops favorites', async () => {
  const v = useViewerStore();
  const confirm = vi.spyOn(window,'confirm').mockReturnValue(false);
  await expect(executeViewerAction('manage_collection',{action:'remove',positions:[1]},snapshot())).rejects.toThrow('已取消移除');
  expect(confirm).toHaveBeenCalledOnce();
  v.recs[0].fav = true;
  await expect(executeViewerAction('manage_collection',{action:'remove',positions:[1]},snapshot())).rejects.toThrow();
  expect(v.recs).toHaveLength(2);
  confirm.mockRestore();
});

it('balances samples by satellite and filters by production directory date', async () => {
  const v = useViewerStore();
  v.recs[0].sceneDir = '/data/2026/12/07/sat/segment/' + v.recs[0].name;
  v.recs.push({...v.recs[0],id:3,sceneId:'third',sceneDir:null});
  await executeViewerAction('manage_collection',{action:'sample',count:2,balanced:true},snapshot());
  expect(v.selectedIds).toContain(2);
  await executeViewerAction('manage_collection',{action:'select',production_date:'2026-12-07'},snapshot());
  expect(v.selectedIds).toEqual([1]);
});

it('downloads unique full serials as a text file', async () => {
  const create = vi.fn(() => 'blob:test');
  vi.stubGlobal('URL', {createObjectURL:create,revokeObjectURL:vi.fn()});
  const click = vi.spyOn(HTMLAnchorElement.prototype,'click').mockImplementation(()=>{});
  try {
    await executeViewerAction('manage_collection',{action:'export',product:'PAN'},snapshot());
    expect(click).toHaveBeenCalledOnce();
    const blob = create.mock.calls[0] as unknown as [Blob];
    expect(blob[0].size).toBe(useViewerStore().recs[0].name.length+1);
  } finally {
    click.mockRestore();
    vi.unstubAllGlobals();
  }
});
