import { apiResolveScene, apiSceneSiblings, apiSceneTiffFiles, siblingRow } from './api';
import type { SceneResolveResult, SceneSibling, SceneSiblings } from './api';
import type { PreviewAsset } from './imageOpen';
import { importFamily, importType, SHORT_IMPORT_TIFF } from './importTypes';
import type { ImportFamily, ImportType } from './importTypes';
import { sourceFingerprint } from './local_preview';
import { loadSrConfig, sceneAnchors } from './scene';
import type { SceneOpenMeta, SceneRow } from './scene';

export type ImportSource = File | PreviewAsset;
export interface ImportCard {
  type: ImportType;
  family: ImportFamily;
  row: SceneRow;
  meta: SceneOpenMeta;
  discovered?: boolean;
}

export function familyOfDirectory(path?: string | null) {
  return importFamily(path?.split(/[\\/]/).filter(Boolean).at(-1) ?? '');
}

export function isImportCandidate(source: ImportSource, anchor?: string | null) {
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

function cardFor(row: SceneRow, family: ImportFamily, dir: string, kind: SceneOpenMeta['stageKind'],
  suffix?: string | null, resolved?: SceneResolveResult['resolved'], discovered = false): ImportCard | null {
  if (!kind) return null;
  const type = importType(kind, suffix);
  if (!type) return null;
  const lqPath = kind === 'input' && resolved?.sr_capable ? dir : null;
  return { type, family, discovered, row: { ...row, lq_path: lqPath }, meta: {
    name: row.name, sceneId: row.id, W: row.W ?? 0, H: row.H ?? 0, sceneDir: dir, lqPath,
    stageKind: kind, stageSuffix: suffix, srcRev: row.srcRev,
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
  const groups = new Map<string, SceneResolveResult[]>();
  for (const source of sources) {
    const res = verified.get(source);
    if (!res) continue;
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
      siblings(), siblings('old'), seed.discovery && family === 'GF'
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
      if (resolved.viewer_role !== 'other') add(cardFor(row, family, dir, resolved.kind, resolved.suffix, resolved));
    }
    for (const file of discovered ?? []) {
      if (!file.kind || file.kind === 'input') continue;
      add(cardFor({ ...file, satellite: null, sensor: null, date: null, fake: false,
        W: null, H: null, rel: null, jpgUrl: null, hasPreview: false, lq_path: null,
      }, family, dir, file.kind, file.suffix, undefined, true));
    }
    for (const card of cards) card.meta.previewPanSize = panSize;
    return { dir, cards };
  });

  const acceptedDirs = new Set(all.filter(group => group.cards.length).map(group => group.dir));
  const ordinary = sources.filter(source => !acceptedDirs.has(verified.get(source)?.resolved.dir ?? ''));
  const ids = new Set<string>(), revisions = new Set<string>();
  const cards = all.flatMap(group => group.cards).filter(({ row, meta }) => {
    const revision = importRevisionKey(meta.sceneDir, row.srcRev);
    if (ids.has(row.id) || (revision && revisions.has(revision))) return false;
    ids.add(row.id);
    if (revision) revisions.add(revision);
    return true;
  });
  return { cards, ordinary };
}
