import { Asset } from 'expo-asset';
import { File } from 'expo-file-system';

export async function readMissionAsset(moduleId: number, _signal?: AbortSignal) {
  const asset = await Asset.fromModule(moduleId).downloadAsync();
  if (!asset.localUri) throw new Error('The bundled mission file could not be opened.');
  return new File(asset.localUri).bytes();
}
