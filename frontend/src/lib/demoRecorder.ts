import { joinBase, loadSrConfig } from './scene';

export type Mode = 'Global' | 'Agent' | 'Canvas' | 'Custom';
export interface DemoOptions {
  seconds?: number;
  stage?: {width:number; height:number; draw:(ctx:CanvasRenderingContext2D)=>Promise<void>};
  halo?: boolean; ripple?: boolean; keys?: boolean; privacy?: boolean; names?: string[];
  crop?: DOMRect; png?: boolean; hideAnnotations?: boolean; hideMask?: boolean;
}


export function demoText(text:string,options:DemoOptions) {
  if (!options.privacy) return text;
  for (const [index,name] of (options.names ?? []).entries()) {
    if (name && text.includes(name)) text = text.split(name).join('Scene_'+String(index+1).padStart(3,'0'));
  }
  return text.replace(/(?:https?:\/\/|[a-z]:[\\/]|\\\\|\/[\w.-]+\/)[^\s，。]*/gi,'[路径]')
    .replace(/\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b/g,'Server')
    .replace(/[^\s\\/]+\.(?:tiff?|img|jpg|png|xml|rpb)\b/gi,'Scene')
    .replace(/(?:任务(?:编号|ID)?|task(?:_?id)?|用户名?|操作者|user(?:name)?|operator)\s*[:：#=]\s*[\w一-龥.-]+/gi,'[已隐藏]')
    .replace(/[-+]?\d{1,3}\.\d{4,}/g,'***');
}

// Keep split views intact. Only trim the viewer background outside a single image.
export function canvasBounds(stage: Element) {
  const box = stage.getBoundingClientRect();
  const panes = stage.querySelectorAll('.viewer-backdrop > .backdrop-pane');
  const image = panes.length === 1 ? panes[0].querySelector('.image-matte')?.getBoundingClientRect() : null;
  if (!image) return box;
  const x = Math.ceil(Math.max(box.left, image.left));
  const y = Math.ceil(Math.max(box.top, image.top));
  const width = Math.floor(Math.min(box.right, image.right)) - x;
  const height = Math.floor(Math.min(box.bottom, image.bottom)) - y;
  if (width < 1 || height < 1) throw Error('影像不在画布内');
  return new DOMRect(x, y, width, height);
}

function bounds(mode: Mode, crop?: DOMRect) {
  if (mode === 'Custom') {
    if (!crop || crop.right > innerWidth || crop.bottom > innerHeight) throw Error('请重新框选录制区域');
    return crop;
  }
  if (mode === 'Global') return new DOMRect(0, 0, innerWidth, innerHeight);
  const el = document.querySelector(mode === 'Agent' ? '#viewer-agent .at-scroll' : '.viewer-body > .stage');
  const box = el?.getBoundingClientRect();
  if (!box?.width || !box.height || el?.closest('[inert]') || box.x >= innerWidth)
    throw Error(mode === 'Agent' ? '请先展开 Agent 对话区域' : '画布不可见');
  return mode === 'Canvas' ? canvasBounds(el!) : box;
}

// A self-contained SVG image works on HTTP without desktop sharing permission.
// Reuse the page's own CSS. Snapshot live pixels and state absent from cloneNode.
function snapshot(mode: Mode, box: DOMRect, css: string, options: DemoOptions, backdropOnly = false) {
  const root = document.documentElement.cloneNode(false) as HTMLElement;
  const body = document.body.cloneNode(true) as HTMLElement;
  const style = document.createElement('style');
  style.textContent = css;
  root.append(style, body);
  const copies = body.querySelectorAll<HTMLElement>('*');
  const live = document.body.querySelectorAll<HTMLElement>('*');
  const animated = new Set(document.getAnimations().map(a => (a.effect as KeyframeEffect)?.target));
  live.forEach((node, i) => {
    const copy = copies[i];
    if (options.privacy) {
      copy.removeAttribute('title');
      copy.removeAttribute('aria-label');
    }
    if (backdropOnly && node instanceof HTMLCanvasElement) return;
    if (node.scrollTop || node.scrollLeft) {
      for (const child of copy.children) {
        (child as HTMLElement).style.translate = `${-node.scrollLeft}px ${-node.scrollTop}px`;
      }
    }
    if (animated.has(node)) {
      const current = getComputedStyle(node);
      for (const key of ['transform', 'opacity', 'translate', 'scale', 'width', 'height'])
        copy.style.setProperty(key, current.getPropertyValue(key), 'important');
    }
    if (node instanceof HTMLInputElement) {
      copy.setAttribute('value', node.type === 'password' ? '' : node.value);
      copy.toggleAttribute('checked', node.checked);
    } else if (node instanceof HTMLTextAreaElement) copy.textContent = node.value;
    else if (node instanceof HTMLCanvasElement || node instanceof HTMLImageElement) {
      const r = node.getBoundingClientRect();
      if (!r.width || !r.height || r.right <= box.left || r.left >= box.right ||
          r.bottom <= box.top || r.top >= box.bottom) return;
      if (node instanceof HTMLImageElement && (!node.naturalWidth || node.src.startsWith('data:'))) return;
      const raster = document.createElement('canvas');
      const ratio = options.png ? Math.min(devicePixelRatio,4096/Math.max(r.width,r.height)) : Math.min(1, 1280 / Math.max(r.width, r.height));
      raster.width = Math.max(1, Math.round(r.width * ratio));
      raster.height = Math.max(1, Math.round(r.height * ratio));
      raster.getContext('2d')!.drawImage(node, 0, 0, raster.width, raster.height);
      const img = document.createElement('img');
      for (const attr of copy.attributes) if (!['src', 'srcset'].includes(attr.name)) img.setAttribute(attr.name, attr.value);
      img.src = !options.png && node.classList.contains('view-canvas') ? raster.toDataURL('image/jpeg', .9) : raster.toDataURL();
      copy.replaceWith(img);
    }
  });
  body.querySelectorAll('script,style,link,[data-demo-control]').forEach(n => n.remove());
  if (options.privacy) {
    body.querySelectorAll('input,textarea,.demo-options,.sb-px,.rec-bar,.file-name,.fname,[data-private],.at-inputbar,.toast')
      .forEach(el => (el as HTMLElement).style.setProperty('opacity','0','important'));
    const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const node = walker.currentNode as Text;
      let text = node.data;
      if (!text.trim()) continue;
      node.data = demoText(text,options);
    }
  }
  if (options.hideAnnotations) body.querySelectorAll('.annotation-overlay,.question-tools,.polygon-close-hint,.polygon-completed').forEach(n=>n.remove());
  if (options.hideMask) body.querySelectorAll('.draw-canvas,.quality-mask,.auto-mask-layer').forEach(n=>n.remove());
  if (mode === 'Agent' || mode === 'Canvas') {
    const selector = mode === 'Agent' ? '#viewer-agent .at-scroll' : '.viewer-body > .stage';
    style.textContent += `body *{visibility:hidden!important}${selector},${selector} *{visibility:visible!important}`;
  }
  if (mode === 'Canvas') {
    body.querySelectorAll('.stage .navigator,.stage .viewer-history,.stage .toast,.stage button:not(.annotation-interactive)').forEach(n => n.remove());
  }
  if (backdropOnly) body.querySelectorAll('.stage > :not(.viewer-backdrop),.image-matte').forEach(n => n.remove());
  const html = new XMLSerializer().serializeToString(root);
  return `<svg xmlns="http://www.w3.org/2000/svg" width="${innerWidth}" height="${innerHeight}"><foreignObject width="100%" height="100%">${html}</foreignObject></svg>`;
}

const mimeType = 'video/mp4;codecs=avc1.42002a';
export function supportsMp4() {
  return typeof MediaRecorder !== 'undefined' && !!HTMLCanvasElement.prototype.captureStream &&
    MediaRecorder.isTypeSupported(mimeType);
}

function videoEncoder(canvas: HTMLCanvasElement, fps: number, seconds = 30) {
  const stream = canvas.captureStream();
  const chunks: Blob[] = [];
  let bytes = 0;
  let failed = false;
  const videoBitsPerSecond = Math.min(fps === 60 ? 8000000 : 5000000, Math.floor(42 * 1024 ** 2 * 8 / seconds));
  const encoder = new MediaRecorder(stream, { mimeType, videoBitsPerSecond });
  const done = new Promise<void>(resolve => {
    encoder.onstop = () => {
      stream.getTracks().forEach(track => track.stop());
      resolve();
    };
  });
  encoder.onerror = () => { failed = true; };
  encoder.ondataavailable = ({ data }) => {
    chunks.push(data);
    bytes += data.size;
  };
  let started = false;
  return {
    pause(paused: boolean) {
      if (paused && encoder.state === 'recording') encoder.pause();
      if (!paused && encoder.state === 'paused') encoder.resume();
    },
    ready() {
      if (!started) {
        encoder.start(500);
        started = true;
      }
      return !failed && bytes < 46 * 1024 ** 2;
    },
    stop() {
      if (encoder.state !== 'inactive') encoder.stop();
      else stream.getTracks().forEach(track => track.stop());
    },
    async finish() {
      if (!started) throw Error('未采集到画面');
      await done;
      if (failed || !bytes) throw Error('浏览器 H.264 编码失败，请尝试降低帧率');
      return chunks;
    },
  };
}

export async function savePng(scene: string, name: string, canvas: HTMLCanvasElement) {
  const body = await new Promise<Blob>((resolve,reject) =>
    canvas.toBlob(blob => blob ? resolve(blob) : reject(Error('截图编码失败')), 'image/png'));
  const url = joinBase(loadSrConfig().apiBase, `/api/scenes/${encodeURIComponent(scene)}/demo-png?mode=${name}`);
  const response = await fetch(url, {method:'POST', body});
  if (!response.ok) throw Error('截图保存失败 HTTP ' + response.status);
  return (await response.json()).path as string;
}

function pointerEffects({halo, ripple, keys}: DemoOptions) {
  let label = '', until = 0;
  function key(e: KeyboardEvent) {
    if (e.isComposing || (e.target as Element)?.closest?.('input,textarea,select,[contenteditable],[role=textbox]')) return;
    if (!/^(Arrow\w+|Enter|Escape|Tab|Backspace|Delete|Home|End| |[+\-]|F\d+)$/.test(e.key) && !e.ctrlKey && !e.metaKey && !e.altKey) return;
    label = [e.ctrlKey && 'Ctrl', e.metaKey && 'Meta', e.altKey && 'Alt', e.shiftKey && 'Shift', e.key === ' ' ? 'Space' : e.key].filter(Boolean).join(' + ');
    until = performance.now()+850;
  }
  if (keys) window.addEventListener('keydown',key,true);
  let point: PointerEvent | undefined, click: PointerEvent | undefined;
  function move(e: PointerEvent) { point = e; }
  function down(e: PointerEvent) {
    if (!(e.target as Element)?.closest?.('[data-demo-control]')) click = point = e;
  }
  if (halo) window.addEventListener('pointermove', move, true);
  if (ripple) window.addEventListener('pointerdown', down, true);
  return {
    stop() {
      window.removeEventListener('keydown',key,true);
      window.removeEventListener('pointermove', move, true);
      window.removeEventListener('pointerdown', down, true);
    },
    draw(ctx: CanvasRenderingContext2D, box: DOMRect, fit: number) {
      ctx.save();
      ctx.translate((ctx.canvas.width-box.width*fit)/2,(ctx.canvas.height-box.height*fit)/2);
      ctx.scale(fit,fit);
      ctx.beginPath(); ctx.rect(0,0,box.width,box.height); ctx.clip();
      if (until > performance.now()) {
        ctx.font='bold 16px system-ui';
        ctx.fillStyle='rgba(15,30,32,.82)';
        ctx.fillRect(14,box.height-54,ctx.measureText(label).width+24,36);
        ctx.fillStyle='#fff'; ctx.fillText(label,26,box.height-30);
      }
      function circle(e: PointerEvent, radius: number) {
        ctx.beginPath();
        ctx.arc(e.clientX-box.x,e.clientY-box.y,radius,0,Math.PI*2);
      }
      if (halo && point) {
        circle(point,23);
        ctx.fillStyle='rgba(255,211,55,.30)'; ctx.fill();
        ctx.strokeStyle='#e8b21a'; ctx.lineWidth=1.5; ctx.stroke();
      }
      if (click) {
        const t = (performance.now()-click.timeStamp)/450;
        if (t < 1) {
          circle(click,6+Math.max(0,t)*32);
          ctx.globalAlpha=1-t; ctx.strokeStyle='#12d1c2'; ctx.lineWidth=3; ctx.stroke();
        }
      }
      ctx.restore();
    },
  };
}

export function recorder(mode: Mode, scene: string, format: 'GIF' | 'MP4' | 'PNG', fps: number,
                         options: DemoOptions = {}) {
  const initial = options.stage ?? bounds(mode, options.crop);
  const css = options.stage ? '' : Array.from(document.styleSheets, sheet => {
    if (sheet.href && new URL(sheet.href).origin !== location.origin) return '';
    return Array.from(sheet.cssRules, rule => rule.cssText).join('\n');
  }).join('\n') +
    '\n*{animation:none!important;transition:none!important}';
  const output = document.createElement('canvas');
  const scale = format === 'PNG'
    ? Math.min(devicePixelRatio,4096/Math.max(initial.width, initial.height),Math.sqrt(9900000/(initial.width*initial.height)))
    : Math.min(1, 1280 / Math.max(initial.width, initial.height));
  output.width = Math.round(initial.width * scale);
  output.height = Math.round(initial.height * scale);
  if (format === 'MP4') {
    output.width += output.width % 2;
    output.height += output.height % 2;
  }
  const video = format === 'MP4' ? videoEncoder(output, fps, options.seconds) : null;
  const longGif = format === 'GIF' && (options.seconds ?? 0) > 30;
  const bytesPerTick = 46 * 1024 ** 2 / ((options.seconds ?? 30) * fps);
  const ctx = output.getContext('2d')!;
  const frames: { tick: number; blob: Blob }[] = [];
  let bytes = 0;
  const pointer = pointerEffects(options);
  let quality = .83;
  let backdrop: { key: string; image: HTMLCanvasElement } | undefined;
  return {
    output,
    pause(paused: boolean) { video?.pause(paused); },
    stop() { pointer.stop(); video?.stop(); },
    async sample(tick: number, freeze=false) {
      if (freeze && tick > 0) {
        if (video) ctx.drawImage(output,0,0);
        return video?.ready() ?? true;
      }
      if (document.hidden) return false;
      // Space JPEG samples across the upload budget. save() preserves their tick delays.
      if (longGif && bytes > (tick + 1) * bytesPerTick) return true;
      if (options.stage) {
        await options.stage.draw(ctx);
        if (format==='PNG') return true;
      } else {
        let box: DOMRect;
        try { box = bounds(mode, options.crop); }
        catch (error) {
          if (tick) return false;
          throw error;
        }
        // Reuse just the static background for ordinary pan/zoom. DOM annotations,
        // heatmaps and comparison overlays still go through the full renderer.
        const stage = mode === 'Canvas' ? document.querySelector('.viewer-body > .stage') : null;
        const layers = stage?.querySelectorAll<HTMLCanvasElement>(':scope > canvas');
        const direct = stage && layers?.length === 2 && !stage.querySelector(
          '.annotation-geometry > *, .annotation-pane button, .diff-overlay-root, .auto-mask-layer > *, .quality-mask polygon, ' +
          '.native-zoom-cue, .polygon-close-hint, .polygon-completed, canvas:not(.view-canvas,.draw-canvas,.navigator canvas), ' +
          ':scope > :not(.viewer-backdrop,canvas,.annotation-overlay,.auto-mask-layer,.quality-mask,.toast,.navigator,.viewer-history,.question-tools)');
        const key = JSON.stringify([innerWidth,innerHeight,box,stage?.querySelector('.viewer-backdrop')?.getAttribute('data-background')]);
        // Fill the fixed video frame even after resize or MP4 even-pixel rounding.
        const fit = (mode === 'Canvas' ? Math.max : Math.min)(output.width / box.width, output.height / box.height);
        const w = box.width * fit, h = box.height * fit;
        if (direct && backdrop?.key === key) {
          ctx.drawImage(backdrop.image, 0, 0);
        } else {
          const image = new Image();
          image.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(snapshot(mode, box, css, options, !!direct));
          await image.decode();
          ctx.fillStyle = '#fff';
          ctx.fillRect(0, 0, output.width, output.height);
          ctx.drawImage(image, box.left, box.top, box.width, box.height,
            (output.width-w)/2, (output.height-h)/2, w, h);
          if (direct) {
            const cached = document.createElement('canvas');
            cached.width = output.width;
            cached.height = output.height;
            cached.getContext('2d')!.drawImage(output, 0, 0);
            backdrop = { key, image: cached };
          }
        }
        if (direct) {
          ctx.save();
          ctx.translate((output.width-w)/2, (output.height-h)/2);
          ctx.scale(fit,fit);
          ctx.beginPath();
          ctx.rect(0,0,box.width,box.height);
          ctx.clip();
          ctx.fillStyle = '#e9edeb';
          stage.querySelectorAll('.image-matte').forEach(el => {
            const r = el.getBoundingClientRect();
            ctx.fillRect(r.x-box.x,r.y-box.y,r.width,r.height);
          });
          layers.forEach(layer => {
            if (options.hideMask && layer.classList.contains('draw-canvas')) return;
            const r = layer.getBoundingClientRect();
            ctx.drawImage(layer,r.x-box.x,r.y-box.y,r.width,r.height);
          });
          ctx.restore();
        }
        if (format === 'PNG') return true;
        if (options.halo || options.ripple || options.keys) pointer.draw(ctx,box,fit);
      }
      if (video) return video.ready();
      const blob = await new Promise<Blob>((resolve, reject) =>
        output.toBlob(b => b ? resolve(b) : reject(Error('无法采集界面')), 'image/jpeg', quality));
      // Keep noisy imagery within the same budget as text-heavy recordings.
      if (blob.size > 160000) quality = Math.max(.38, quality - .06);
      bytes += blob.size + 8;
      if (bytes > 48 * 1024 ** 2) return false;
      frames.push({ tick, blob });
      return true;
    },
    async save(ticks: number) {
      if (!video && !frames.length) throw Error('未采集到画面');
      const parts: BlobPart[] = video ? await video.finish() : [];
      frames.forEach(({ tick, blob }, i) => {
        const header = new DataView(new ArrayBuffer(8));
        header.setUint32(0, (frames[i+1]?.tick ?? Math.max(tick+1, ticks)) - tick);
        header.setUint32(4, blob.size);
        parts.push(header.buffer, blob);
      });
      const url = joinBase(loadSrConfig().apiBase, `/api/scenes/${encodeURIComponent(scene)}/demo-${format.toLowerCase()}?mode=${mode}&fps=${fps}`);
      const res = await fetch(url, { method: 'POST', body: new Blob(parts, {type: 'application/octet-stream'}) });
      if (!res.ok) throw Error('保存失败，请检查生产目录和服务端限制（HTTP ' + res.status + '）');
      return (await res.json()).path as string;
    },
  };
}

export function materialsUrl(scene: string) {
  return joinBase(loadSrConfig().apiBase, '/api/scenes/'+encodeURIComponent(scene)+'/materials');
}

// Replay one local clip at a time into the same silent H.264 encoder.
export async function joinVideos(scene: string, names: string[]) {
  const canvas=document.createElement('canvas');
  const ctx=canvas.getContext('2d')!;
  let encoder: ReturnType<typeof videoEncoder> | undefined;
  try {
    for (const name of names) {
      const res=await fetch(materialsUrl(scene)+'/'+encodeURIComponent(name));
      if (!res.ok) throw Error('无法读取片段');
      const video=document.createElement('video');
      video.muted=true;
      const url=URL.createObjectURL(await res.blob());
      try {
        video.src=url;
        await video.play();
        if (!encoder) {
          canvas.width=video.videoWidth; canvas.height=video.videoHeight;
          encoder=videoEncoder(canvas,30);
        }
        const scale=Math.min(canvas.width/video.videoWidth,canvas.height/video.videoHeight);
        const w=video.videoWidth*scale,h=video.videoHeight*scale;
        const start=performance.now();
        while (!video.ended) {
          if (document.hidden || video.error || performance.now()-start>125000) throw Error('拼接中断，请保持页面可见');
          ctx.fillStyle='#000'; ctx.fillRect(0,0,canvas.width,canvas.height);
          ctx.drawImage(video,(canvas.width-w)/2,(canvas.height-h)/2,w,h);
          if (!encoder.ready()) throw Error('拼接超出编码容量，请减少片段');
          await new Promise(resolve=>setTimeout(resolve,33));
        }
      } finally { video.pause(); URL.revokeObjectURL(url); }
    }
  } finally { encoder?.stop(); }
  if (!encoder) throw Error('未选择视频');
  const dest=joinBase(loadSrConfig().apiBase,'/api/scenes/'+encodeURIComponent(scene)+'/demo-mp4?mode=Montage&fps=30');
  const res=await fetch(dest,{method:'POST',body:new Blob(await encoder.finish(),{type:'video/mp4'})});
  if (!res.ok) throw Error('拼接保存失败');
  return (await res.json()).path;
}
