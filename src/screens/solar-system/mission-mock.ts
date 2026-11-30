import { gunzipSync, strFromU8 } from 'fflate';
import { assets, runs } from '../../mocks/mission-pack';
import { readMissionAsset } from './mission-asset';
import type { TrajectorySample } from './mission-api';
import type { SurfaceReport } from './surface-sky-data';

type PackedSurface = Omit<SurfaceReport, 'samples'> & {
  firstElapsed: number;
  samples: [number, number, boolean, number, number, boolean][];
};
type SiteData = {
  results: Record<string, unknown>;
  trajectories: Record<string, [Record<string, unknown>, string, number, number]>;
};

const siteData = new Map<number, Promise<SiteData>>();

async function load(name: string, signal?: AbortSignal) {
  return gunzipSync(await readMissionAsset(assets[name], signal));
}

function getSite(id: number) {
  let pending = siteData.get(id);
  if (!pending) {
    pending = load('site-' + id)
      .then(bytes => JSON.parse(strFromU8(bytes)) as SiteData)
      .catch(error => { siteData.delete(id); throw error; });
    siteData.set(id, pending);
  }
  return pending;
}

function surfaceReport(packed: PackedSurface): SurfaceReport {
  const { firstElapsed, samples, ...report } = packed;
  const start = Date.parse(report.touchdownUtc);
  return {
    ...report,
    samples: samples.map(([sunAz, sunEl, sunVisible, earthAz, earthEl, earthVisible], i) => {
      const elapsedSeconds = firstElapsed + i * report.sampleStepSeconds;
      return {
        utc: new Date(start + elapsedSeconds * 1000).toISOString(), elapsedSeconds,
        sun: { azimuthDeg: sunAz, elevationDeg: sunEl, visible: sunVisible },
        earth: { azimuthDeg: earthAz, elevationDeg: earthEl, visible: earthVisible },
      };
    }),
  };
}

function flightSamples(bytes: Uint8Array, offset: number, count: number): TrajectorySample[] {
  const view = new DataView(bytes.buffer, bytes.byteOffset + offset, count * 28);
  const values = [0, 0, 0, 0, 0, 0];
  return Array.from({ length: count }, (_, i) => {
    const start = i * 28;
    for (let j = 0; j < values.length; j++) values[j] += view.getInt32(start + 4 * (j + 1), true);
    return {
      elapsedSeconds: view.getInt32(start, true),
      positionKm: values.slice(0, 3).map(value => value / 1000),
      velocityKmS: values.slice(3).map(value => value / 1_000_000),
    };
  });
}

function checkAbort(signal: AbortSignal) {
  if (signal.aborted) throw new Error('The mission request was cancelled.');
}

export async function loadMockResponse(path: string, signal: AbortSignal, options: RequestInit) {
  checkAbort(signal);
  if (path === '/landing-sites') {
    const bytes = await load('landing-sites', signal);
    checkAbort(signal);
    return JSON.parse(strFromU8(bytes));
  }
  const [, resource, resourceId] = path.split('/');
  const site = resource === 'landing-sites' ? Number(resourceId) : runs[decodeURIComponent(resourceId)];
  if (!site || !assets['site-' + site]) throw new Error('This mission is unavailable in the bundled data.');
  const data = await getSite(site);
  checkAbort(signal);
  const key = (options.method ?? 'GET') + ' ' + path;
  const trajectory = data.trajectories[key];
  if (trajectory) {
    const [metadata, asset, offset, count] = trajectory;
    const bytes = await load(asset, signal);
    checkAbort(signal);
    return { ...metadata, samples: flightSamples(bytes, offset, count) };
  }
  const response = data.results[key];
  if (response === undefined) throw new Error('This mission result is unavailable in the bundled data.');
  return path.endsWith('/post-landing') ? surfaceReport(response as PackedSurface) : response;
}
