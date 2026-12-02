import type {KeyLike} from 'node:crypto';
export function proposeRelease(options: {
  url: string;
  token: string;
  repository: string;
  bytes: Buffer;
  signature: string;
  publicKey: KeyLike;
  signal?: AbortSignal;
}): Promise<{number: number; url: string}>;
