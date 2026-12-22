// @vitest-environment jsdom
import { createApp, h, nextTick } from 'vue';
import { expect, it, vi } from 'vitest';
import ResidualBand from '../ResidualBand.vue';

const api = vi.hoisted(() => ({ send: vi.fn(), publishFineTune: vi.fn() }));
vi.mock('../../stores/viewer', () => ({ useViewerStore: () => ({
  fineTunePublication: { busy: false }, publishFineTune: api.publishFineTune,
}) }));
vi.mock('../../lib/fineTune', () => ({ send: api.send }));

it('keeps the incoming zoom, previews multiple strokes and publishes only the confirmed candidate', async () => {
  const width = 128, height = 96;
  const meta = { box:[0,0,width,height], region:[0,0,width,height], black:0, white:255,
    token:'test', residualBrush:true };
  const camera = {zoom:4,x:10,y:-20};
  const joint = {meta,risk:[16,40,100,3],params:{brightness:0,sharpness:0,contrast:0,edge_compensation:false}};
  api.send.mockImplementation(async (_, body) => {
    const header = JSON.stringify({candidate:'band.'+api.send.mock.calls.length,
      changed:body.stamps.length, outside:0,count:0,width:0,before:0,after:0});
    const n = (header.length+3)&~3;
    const buffer = new ArrayBuffer(4+n+width*height*5);
    new DataView(buffer).setUint32(0,n,true);
    new Uint8Array(buffer,4,n).set(new TextEncoder().encode(header.padEnd(n)));
    return {arrayBuffer:async()=>buffer};
  });
  api.publishFineTune.mockResolvedValue(true);
  const old = HTMLDialogElement.prototype.showModal;
  HTMLDialogElement.prototype.showModal = vi.fn();
  vi.spyOn(HTMLCanvasElement.prototype,'getContext').mockReturnValue(null);
  const app = createApp({render:()=>h(ResidualBand, {
    target:{id:1,scene_id:'scene',center:[5,5]}, joint:joint as never,
    initialView:{layout:'pair',divider:50,linked:true,views:[camera,camera]},
  })});
  const click = (label:string) => Array.from(document.querySelectorAll('button')).find(b=>b.textContent?.trim()===label)!.click();
  const ready = () => vi.waitFor(()=>expect(document.querySelector('.band p')?.textContent).not.toContain('…'));
  try {
    app.mount(document.createElement('div'));
    await ready();
    const plane = document.querySelector<HTMLElement>('.fine-plane')!;
    expect(plane.style.transform).toContain('translate(10px,-20px) scale(4)');
    click('平滑笔刷');
    await nextTick();
    const svg = document.querySelector<SVGSVGElement>('.brush-plane')!;
    svg.setPointerCapture=vi.fn();
    svg.getBoundingClientRect=()=>new DOMRect(0,0,width,height);
    function point(type:string,x:number) {
      svg.dispatchEvent(Object.assign(new MouseEvent(type,{clientX:x,clientY:40,bubbles:true}),{pointerId:1}));
    }
    for (const x of [20,70]) {
      point('pointerdown',x); point('pointermove',x+20); point('pointerup',x+20);
      await nextTick(); await ready();
    }
    const last = () => api.send.mock.calls.at(-1)![1];
    expect(last().include_detected).toBe(false);
    expect(last().stamps.at(-1)).toEqual([90,40,6]);
    click('撤销一笔'); await nextTick(); await ready();
    expect(last().stamps.at(-1)).toEqual([40,40,6]);
    click('一键融合全部残余带'); await nextTick(); await ready();
    expect(last().include_detected).toBe(true);
    expect(plane.style.transform).toContain('translate(10px,-20px) scale(4)');
    expect(api.publishFineTune).not.toHaveBeenCalled();
    click('确认联合写入 PAN');
    expect(api.publishFineTune).toHaveBeenCalledWith(1,'test',expect.objectContaining({candidate:'band.'+api.send.mock.calls.length}));
  } finally {
    app.unmount();
    HTMLDialogElement.prototype.showModal=old;
    vi.restoreAllMocks();
  }
});
