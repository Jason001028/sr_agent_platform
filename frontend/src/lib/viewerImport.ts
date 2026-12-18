import { apiResolveScene, apiSceneSiblings, apiSceneTiffFiles, HttpError, siblingRow } from './api';
import type { SceneResolveResult, SceneSibling, SceneSiblings } from './api';
import type { PreviewAsset } from './imageOpen';
import { importFamily, importSerial, importType, SHORT_IMPORT_TIFF } from './importTypes';
import type { ImportFamily, ImportSerial, ImportType } from './importTypes';
import { sourceFingerprint } from './local_preview';
import { loadSrConfig, sceneAnchors } from './scene';
import type { SceneOpenMeta, SceneRow } from './scene';

export type ImportSource = File | PreviewAsset;
export interface ImportCard {
  type: ImportType;
  serial: ImportSerial;
  family: ImportFamily;
  row: SceneRow;
  meta: SceneOpenMeta;
  discovered?: boolean;
  requested?: boolean;
}

export function familyOfDirectory(path?: string | null) {
  return importFamily(path?.split(/[\\/]/).filter(Boolean).at(-1) ?? '');
}

export const EXPERIMENT_TIFF = /_sr_round[1-9]\d*\.tiff?$/i;

export function isImportCandidate(source: ImportSource, anchor?: string | null) {
  if (EXPERIMENT_TIFF.test(source.name)) return false;
  return /\.tiff?$/i.test(source.name) && (importFamily(source.name)
    || (!(source instanceof File) && familyOfDirectory((source.serverPath ?? source.clientPath)?.replace(/[\\/][^\\/]+$/, '')))
    || (familyOfDirectory(anchor) && SHORT_IMPORT_TIFF.test(source.name)));
}

export function importRevisionKey(directory?: string | null, revision?: string | null) {
  return directory && revision ? JSON.stringify([directory, revision]) : '';
}

async function inGroups<T, R>(entries: readonly T[], signal: AbortSignal, run: (entry: T) => Promise<R>) {
  const results: R[] = [];
  for (let start = 0; start < entries.length && !signal.aborted; start += 4) {
    results.push(...await Promise.all(entries.slice(start, start + 4).map(run)));
  }
  return results;
}

function siblingExists(item: SceneSibling) {
  return item.exists && !!item.id && !!item.name && !!item.srcRev && !!item.W && !!item.H;
}

function cardFor(row: SceneRow, family: ImportFamily, dir: string, kind: SceneOpenMeta['stageKind'] | null,
  suffix?: string | null, resolved?: SceneResolveResult['resolved'], discovered = false): ImportCard | null {
  const type = importType(row.name, dir, kind, suffix);
  if (!type) return null;
  if (type === 'mask') kind = 'mask';
  if (type === 'nosr' && kind !== 'nosr') {
    kind = 'nosr';
    suffix = undefined;
  }
  if (type === 'ori' || type === 'cloud') {
    kind ??= 'product';
    suffix = type;
  }
  const lqPath = kind === 'input' && resolved?.sr_capable ? dir : null;
  return { type, serial: importSerial(row.name), family, discovered, row: { ...row, lq_path: lqPath }, meta: {
    name: row.name, sceneId: row.id, W: row.W ?? 0, H: row.H ?? 0, sceneDir: dir, lqPath,
    stageKind: kind ?? undefined, stageSuffix: suffix, srcRev: row.srcRev,
    previewOnly: !lqPath, serverMaskPath: lqPath ? resolved?.mask_path : null,
  } };
}

export async function prepareImportBatch(sources: readonly ImportSource[], anchor: string | null, signal: AbortSignal) {
  const cfg = loadSrConfig();
  const verified = new Map<ImportSource, SceneResolveResult>();
  const primary = sources.filter(source => isImportCandidate(source, anchor) && !SHORT_IMPORT_TIFF.test(source.name));
  const qualifiedShort = sources.filter(source => !(source instanceof File) && isImportCandidate(source, anchor)
    && SHORT_IMPORT_TIFF.test(source.name));
  const anchors = new Set<string>();

  async function verify(source: ImportSource, directory: string | null) {
    try {
      const fingerprint = source instanceof File ? await sourceFingerprint(source) : source.fingerprint;
      if (signal.aborted) return;
      const path = source instanceof File || source.uploaded ? null : source.serverPath ?? source.clientPath;
      const res = await apiResolveScene(cfg, path ? { path, source_fingerprint: fingerprint } : {
        name: source.name, size_bytes: source.size, anchor: sceneAnchors([directory]), source_fingerprint: fingerprint,
      }, { signal: AbortSignal.any([signal, AbortSignal.timeout(20000)]) });
      if (res.row.id && res.row.srcRev && res.row.W && res.row.H && familyOfDirectory(res.resolved.dir)) {
        verified.set(source, res);
        anchors.add(res.resolved.dir);
      }
    } catch { /* Unverified files keep the existing local import path. */ }
  }

  await inGroups([...primary, ...qualifiedShort], signal, source => verify(source, anchor));
  const shortAnchor = anchors.size === 1 ? [...anchors][0] : anchors.size ? null : anchor;
  if (familyOfDirectory(shortAnchor)) {
    await inGroups(sources.filter(source => !verified.has(source) && SHORT_IMPORT_TIFF.test(source.name)), signal,
      source => verify(source, shortAnchor));
  }
  const { all, cards, ids, revisions } = await collectImportCards([...verified.values()], signal);
  // A scene can contain both its production input and a separate PAN.tif.
  // Keep an explicitly selected preview-only PAN even when it has no import category.
  const directPan = new Map<string, SceneResolveResult>();
  for (const [source, res] of verified) {
    const revision = importRevisionKey(res.resolved.dir, res.row.srcRev);
    if (/^PAN\.tiff?$/i.test(source.name) && res.resolved.viewer_role === 'other'
        && !ids.has(res.row.id) && !revisions.has(revision)) directPan.set(res.row.id, res);
  }
  const acceptedDirs = new Set(all.filter(group => group.cards.length).map(group => group.dir));
  const ordinary = sources.filter(source => {
    const match = verified.get(source);
    return !match || (!directPan.has(match.row.id) && !acceptedDirs.has(match.resolved.dir));
  });
  return { cards, ordinary, directPan: [...directPan.values()] };
}

export async function collectImportCards(resolvedScenes: readonly SceneResolveResult[], signal: AbortSignal) {
  const cfg = loadSrConfig();
  const groups = new Map<string, SceneResolveResult[]>();
  for (const res of resolvedScenes) {
    if (!familyOfDirectory(res.resolved.dir)) continue;
    const group = groups.get(res.resolved.dir) ?? [];
    group.push(res);
    groups.set(res.resolved.dir, group);
  }

  const all = await inGroups([...groups], signal, async ([dir, seeds]) => {
    const family = familyOfDirectory(dir)!;
    const seed = seeds.find(res => res.discovery) ?? seeds[0];
    const requestSignal = AbortSignal.any([signal, AbortSignal.timeout(12000)]);
    async function siblings(suffix?: string): Promise<SceneSiblings | null> {
      try {
        const res = await apiSceneSiblings(cfg, seed.row.id, suffix, false, [], requestSignal);
        return res?.lqPath === dir ? res : null;
      } catch { return null; }
    }
    const [current, old, discovered] = await Promise.all([
      siblings(), siblings('old'), seed.discovery
        ? apiSceneTiffFiles(cfg, seed.row.id, seed.discovery, requestSignal).catch(() => []) : [],
    ]);
    const cards: ImportCard[] = [];
    const add = (card: ImportCard | null) => { if (card) cards.push(card); };
    const input = current?.items.find(item => item.kind === 'input' && siblingExists(item));
    const panSize = input ? { W: input.W!, H: input.H! } : undefined;
    let confirmedInput = seeds.find(({ row, resolved }) => resolved.sr_capable && (!input || row.id === input.id
      || (!!row.srcRev && row.srcRev === input.srcRev)));
    if (input && !confirmedInput && !signal.aborted) {
      try {
        const body = await apiResolveScene(cfg, { path: dir }, { signal: requestSignal });
        if (body.resolved.dir === dir && body.resolved.sr_capable && (body.row.id === input.id
          || (!!body.row.srcRev && body.row.srcRev === input.srcRev))) confirmedInput = body;
      } catch { /* Keep the verified sibling viewable without granting repair permissions. */ }
    }
    if (current) for (const item of current.items) {
      if (siblingExists(item)) add(cardFor(siblingRow(current, item), family, dir, item.kind, current.suffix,
        item.kind === 'input' ? confirmedInput?.resolved : undefined));
    }
    if (old) for (const item of old.items) {
      if (item.kind === 'product' && siblingExists(item)) add(cardFor(siblingRow(old, item), family, dir, 'product', 'old'));
    }
    for (const { row, resolved } of seeds) {
      add(cardFor(row, family, dir, resolved.viewer_role === 'other' ? null : resolved.kind, resolved.suffix, resolved));
    }
    for (const file of discovered ?? []) {
      if (file.kind === 'input') continue;
      add(cardFor({ ...file, satellite: null, sensor: null, date: null, fake: false,
        W: null, H: null, rel: null, jpgUrl: null, hasPreview: false, lq_path: null,
      }, family, dir, file.kind, file.suffix, undefined, true));
    }
    for (const card of cards) card.meta.previewPanSize = panSize;
    return { dir, cards };
  });

  const requestedIds = new Set<string>(), requestedRevisions = new Set<string>();
  for (const { row, resolved } of resolvedScenes) {
    requestedIds.add(row.id);
    const revision = importRevisionKey(resolved.dir, row.srcRev);
    if (revision) requestedRevisions.add(revision);
  }
  const ids = new Set<string>(), revisions = new Set<string>();
  const cards = all.flatMap(group => group.cards).filter(card => {
    const { row, meta } = card;
    const revision = importRevisionKey(meta.sceneDir, row.srcRev);
    if (ids.has(row.id) || (revision && revisions.has(revision))) return false;
    ids.add(row.id);
    if (revision) revisions.add(revision);
    card.requested = requestedIds.has(row.id) || requestedRevisions.has(revision);
    return true;
  });
  return { all, cards, ids, revisions };
}

export function productionGroupName(name: string) {
  const stem = name.replace(/\.tiff?$/i, '');
  return importSerial(stem) === 'production' ? stem.replace(/[_\s]+(?:PAN|MSS)$/i, '') : null;
}

export async function findProductionImages(name: string, signal: AbortSignal) {
  const cfg = loadSrConfig();
  const stem = name.trim().replace(/\.tiff?$/i, '');
  const base = productionGroupName(stem) ?? stem;
  const separator = base.match(/[_\s]+(?=L\d+$)/i)?.[0] ?? '_';
  const products = ['PAN', 'MSS'].map(code => ({ code, name: base + separator + code }));
  if (importSerial(products[0].name) !== 'production') throw new Error('请输入完整的生产序列号');
  const requestSignal = AbortSignal.any([signal, AbortSignal.timeout(25000)]);
  const matches = await Promise.all(products.map(async product => {
    try {
      const result = await apiResolveScene(cfg, { name: product.name }, { signal: requestSignal });
      if (!result.row.id || !result.row.W || !result.row.H || !familyOfDirectory(result.resolved.dir)) {
        throw new Error('产品元数据不完整');
      }
      return { ...product, result };
    } catch (error) {
      if (error instanceof HttpError && error.status === 404 && error.jsonBody) return product;
      throw error;
    }
  }));
  const resolved = matches.flatMap(match => 'result' in match && match.result ? [match.result] : []);
  const { cards } = await collectImportCards(resolved, signal);
  return { base, products: matches.map(match => {
    const directory = 'result' in match ? match.result?.resolved.dir ?? '' : '';
    return { code: match.code, name: match.name, directory, available: !!directory };
  }), cards };
}
