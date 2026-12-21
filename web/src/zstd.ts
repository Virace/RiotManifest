import { Decompress } from "fzstd";

/** 逐块交给宿主核对长度，避免预分配输出缓冲时发生静默截断或补零。 */
export function decode(data: Uint8Array, write: (bytes: Uint8Array) => void): void {
  new Decompress(write).push(data, true);
}
