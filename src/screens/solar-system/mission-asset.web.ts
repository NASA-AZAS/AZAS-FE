import { Asset } from 'expo-asset';

export async function readMissionAsset(moduleId: number, signal?: AbortSignal) {
  const response = await fetch(Asset.fromModule(moduleId).uri, { signal });
  if (!response.ok) throw new Error('The bundled mission file could not be opened.');
  return new Uint8Array(await response.arrayBuffer());
}
