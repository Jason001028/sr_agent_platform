import { compactScore, points, scoreVersion } from './liveScore';
import { fmt, labels, profile, summary, unionChanged, unit, type Quality } from './blockQuality';
import { grayPixels } from './fineTuneDn';
import { advancedLabel, type FineTuneParams } from './fineTune';
import { chart } from './qualityChart';

export interface Report {
  status: string;
  scope: string;
  time: string;
  image: string;
  scene: string;
  revision: string;
  commit?: string;
  entries: { id: string; q?: Quality; note: string; recommended?: FineTuneParams }[];
}
const definitions = [
  '局部一致性 v1 · PAN 同源参考，无独立真值。预评估与发布记录均不代表业务验收。',
  '沿矩形四边每 48 px 分段，匹配内外最多 12 行。有效列至少 4 且占 65%，排除无效列、已知邻块、外带饱和及不稳定趋势。覆盖率按可靠列 / 周长。',
  '亮度偏差取内带行中位数减外带线性外推的中位数绝对值。边界跳变取内侧前 3 行最大绝对残差。单位 DN。',
  '对比度以逐行去中位数后 P90−P10 为幅度，参考 ≥2 DN。偏差为 100 × |内 / 外 − 1|%。',
  '纹理取两级二项式高斯差分能量占比的总变差距离 × 100%。完整 5×5 支持 ≥8 个且均方能量 >0.25。',
  '逐项取前后共同有效段中位数。降幅 = 100 × (前 − 后) / 前，原值在噪声内或不足时留空。百分比偏差之差用百分点。整批仅汇总有值块。',
  '新增截断为取整后越界且最终改为端值的像元。逐块图像只展示本块候选。',
];
export function describeReport(r: Report) {
  const list = r.entries.flatMap((e) => (e.q ? [e.q] : []));
  const title = '压缩块修复效果' + (r.status.includes('预评估') ? '预评估' : '') + '报告';
  const scored=list.flatMap(q=>q.rating.after===null?[]:[q.rating.after]);
  const overview = [
    r.status + '　' + r.scope + '　' + r.time,
    '影像 ' + r.image + ' · ' + r.scene,
    '任务 压缩块修复 · 输入版本 ' + r.revision,
    r.commit || '尚无发布回执',
    '已评价 ' +
      list.length +
      ' / ' +
      r.entries.length +
      ' 块 · 提示复核 ' +
      list.filter((q) => q.warnings.length).length +
      ' 块',
    '已评价范围去重修改 ' + unionChanged(list) + ' px',
    '局部一致性试验评分 '+scoreVersion+' · 同源 PAN，现场阈值待校准 · 可评分 '+scored.length+
      ' 块 · 参考不足 '+(list.length-scored.length)+' 块 · 均分 '+(scored.length?fmt(scored.reduce((a,b)=>a+b,0)/scored.length):'—'),
    ...labels.map((_, k) => summary(list, k)),
  ];
  const blocks = r.entries.map(({ id, q, note, recommended }) => {
    const heading = '压缩块 ' + id + '　' + note;
    if (!q) return { heading, lines: [], table: [], q };
    const p = q.params,
      m = q.meta;
    const lines = [
      '全图 x,y,w,h = ' +
        m.region.join(', ') +
        ' px　有效 ' +
        m.count +
        '　黑白场 ' +
        fmt(m.black) +
        ' / ' +
        fmt(m.white),
      (recommended ? '基础推荐 B ' + recommended.brightness + ' DN　S ' + recommended.sharpness + '%　C ' + recommended.contrast + '%' : '无基础推荐') + '　高级参数未自动推荐',
      '实际使用　' + advancedLabel(p),
      '局部一致性 '+q.rating.version+' · 掩码 DN 指纹 '+q.fingerprint+' · 修复前 '+(q.rating.before??'—')+
        ' · 当前 '+compactScore(q.rating)+(q.rating.reason?' · '+q.rating.reason:''),
      '亮度有符号残差 '+(q.rating.signedBefore===null?'—':fmt(q.rating.signedBefore)+' → '+fmt(q.rating.signedAfter!)+' DN'),
      ...q.rating.items.map(i=>i.name+' '+i.weight+'% · '+i.n+' 段 · 参考 '+i.samples+' 段 · '+(i.before&&i.after?
        fmt(i.before.error)+' → '+fmt(i.after.error)+' '+i.unit+' · '+Math.round(i.before.score)+' → '+
        Math.round(i.after.score)+' 分 · '+points(i.before.score,i.after.score):'— '+i.reason)),
      'B ' +
        p.brightness +
        ' DN　S ' +
        p.sharpness +
        '%　C ' +
        p.contrast +
        '%　补偿 ' +
        q.edge +
        '　保护 ' +
        q.protected +
        ' px',
      '修改 ' + q.changed + ' px　选区外 ' + q.outside + ' px　新增截断 ' + q.clipped + '　无效变化 ' + q.invalid,
      '同源参考 ' + q.reference + ' px　覆盖 ' + fmt(q.coverage) + '%　候选计算 ' + fmt(q.ms) + ' ms',
      '最强残余 ' + (q.peak ? q.peak.location + ' ' + fmt(q.peak.after.jump) + ' DN' : '不可评价'),
      q.warnings.join(' · ') || '未触发分段复核阈值',
    ];
    const table = [
      ['偏差', '原始', '候选', '降幅 %', '可靠段', '最大增量 / 位置'],
      ...q.metrics.map((a, k) => [
        a.label + ' ' + unit(k),
        fmt(a.before),
        fmt(a.after),
        fmt(a.rate),
        a.n + '/' + q.total,
        fmt(a.loss) + (k < 2 ? ' DN' : ' 个百分点') + ' ' + (a.location ?? ''),
      ]),
    ];
    return { heading, lines, table, q };
  });
  return { title, overview, blocks };
}
export function record(r: Report) {
  const { title, overview, blocks } = describeReport(r);
  return [
    title,
    ...overview,
    ...blocks.flatMap(({ heading, lines, table, q }) => [
      '',
      heading,
      ...lines,
      ...table.map((row) => row.join('\t')),
      ...(q
        ? [
            '分段位置　亮度前后 DN　跳变前后 DN',
            ...q.details.map((d) =>
              [
                d.location,
                fmt(d.before.bias),
                fmt(d.after.bias),
                fmt(d.before.jump),
                fmt(d.after.jump),
                d.overshoot ? '反向过冲' : '',
              ].join('\t'),
            ),
            '剖面 x y 距离(px) 前DN 后DN ΔDN Mask',
            ...profile(q).map((p) =>
              [p.gx, p.gy, fmt(p.distance), p.before, p.after, p.after - p.before, +p.inside].join('\t'),
            ),
          ]
        : []),
    ]),
    '',
    ...definitions,
  ].join('\r\n');
}
function pair(q: Quality) {
  const {
    box: [, , w, h],
    black,
    white,
  } = q.meta;
  const canvas = document.createElement('canvas');
  canvas.width = w * 2 + 12;
  canvas.height = h;
  const ctx = canvas.getContext('2d')!;
  [q.raw, q.dn].forEach((d, k) => {
    const im = ctx.createImageData(w, h);
    im.data.set(grayPixels(d, q.flags, black, white));
    ctx.putImageData(im, k * (w + 12), 0);
  });
  return canvas;
}
async function word(r: Report, full: boolean) {
  const { Document, ImageRun, Paragraph, TextRun, Table, TableRow, TableCell, WidthType, Packer } = await import(
    'docx'
  );
  const { title, overview, blocks } = describeReport(r);
  const body: (InstanceType<typeof Paragraph> | InstanceType<typeof Table>)[] = [];
  function paragraph(text: string, size = 20, pageBreakBefore = false, keepNext = false) {
    body.push(
      new Paragraph({
        pageBreakBefore,
        keepNext,
        spacing: { after: 86 },
        children: [
          new TextRun({
            text,
            font: 'Microsoft YaHei',
            bold: size > 20,
            size,
            color: size > 20 ? '09644F' : '18332E',
          }),
        ],
      }),
    );
  }
  function figure(c: HTMLCanvasElement, caption: string, maxHeight: number) {
    const scale = Math.min(630 / c.width, maxHeight / c.height);
    body.push(
      new Paragraph({
        keepNext: true,
        alignment: 'center',
        children: [
          new ImageRun({
            type: 'png',
            data: Uint8Array.from(atob(c.toDataURL().split(',')[1]), (v) => v.charCodeAt(0)),
            transformation: { width: Math.round(c.width * scale), height: Math.round(c.height * scale) },
          }),
        ],
      }),
    );
    paragraph(caption, 18);
  }
  paragraph(title, 36);
  overview.forEach((s, k) => paragraph(s, k === 0 ? 26 : 21));
  definitions.forEach((t) => paragraph(t));
  blocks.forEach(({ heading, lines, table, q }, i) => {
    paragraph(heading, 28, !!q || i === 0);
    if (!q) return;
    lines.forEach((s) => paragraph(s));
    body.push(
      new Table({
        width: { size: 100, type: WidthType.PERCENTAGE },
        rows: table.map(
          (row, j) =>
            new TableRow({
              cantSplit: true,
              tableHeader: !j,
              children: row.map(
                (t) =>
                  new TableCell({
                    shading: { fill: j ? 'FFFFFF' : 'E5F4ED' },
                    children: [
                      new Paragraph({ children: [new TextRun({ text: t, font: 'Microsoft YaHei', size: 17 })] }),
                    ],
                  }),
              ),
            }),
        ),
      }),
    );
    figure(pair(q), '左 · 修复前　右 · 修复候选　同窗口、同拉伸', 185);
    const plot = (k: number) => {
      const c = document.createElement('canvas');
      chart(c, q, k);
      return c;
    };
    if (full || q === blocks.find((b) => b.q)?.q)
      figure(plot(0), 'DN 灰度剖面 · 局部端点 ' + q.line.join(', ') + ' px', 150);
    if (full) {
      paragraph(heading + ' · 分布与差值', 26, true);
      figure(plot(1), '灰度分布 · 各组独立归一化', 255);
      figure(plot(2), '候选 − 原图 · 蓝减橙增，深灰为无效值', 255);
      paragraph('剖面窗口原点 ' + q.meta.box.slice(0, 2).join(', ') + ' px');
      q.details
        .filter((d) => d.overshoot)
        .forEach((d) =>
          paragraph(d.location + ' 反向过冲 ' + fmt(d.before.bias) + ' → ' + fmt(d.after.bias) + ' DN'),
        );
    }
  });
  return Packer.toBlob(
    new Document({
      sections: [
        {
          properties: {
            page: {
              size: { width: 11906, height: 16838 },
              margin: { top: 900, bottom: 900, left: 1100, right: 1100 },
            },
          },
          children: body,
        },
      ],
    }),
  );
}
export async function download(r: Report, doc: boolean, full: boolean, current: () => boolean) {
  const blob = doc ? await word(r, full) : new Blob(['\ufeff', record(r)], { type: 'text/plain;charset=utf-8' });
  if (!current()) throw Error('候选已更新');
  const a = document.createElement('a');
  a.download =
    [r.image.slice(0, 32), r.status, r.scope, r.time].join('_').replace(/[\\/:*?"<>| ]/g, '-') +
    (doc ? '.docx' : '.txt');
  a.href = URL.createObjectURL(blob);
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 30000);
}
