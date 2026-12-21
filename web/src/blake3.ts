import { blake3 } from "@noble/hashes/blake3.js";

/** 只在 RMAN 指定 BLAKE3 时按需加载，保留摘要低八字节的小端值。 */
export function digest(data: Uint8Array): bigint {
  const bytes = blake3(data, { dkLen: 8 });
  return new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength).getBigUint64(0, true);
}
