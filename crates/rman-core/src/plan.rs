//! 保留请求顺序。物理去重由宿主按清单、算法和分片标识完成，不能合并逻辑写入位置。

use crate::{Chunk, Code, Error, Manifest, Result, Stage};

#[derive(Clone, Copy, Debug)]
pub struct Part {
    pub request: u32,
    pub chunk: u32,
    pub offset: u32,
    pub length: u32,
    pub output: u64,
}

pub struct Plan {
    pub parts: Vec<Part>,
    pub hash_type: u8,
}

/// 对宿主筛选、去重并按 Bundle 和偏移排序的分片，返回每段末尾的排他下标。
/// 间隙按整段累计，只有目标分片计入展开预算。单片无论多大都必须完整读取。
pub fn transfer_ends(
    chunks: impl IntoIterator<Item = (u64, Chunk)>,
    gap_bytes: u32,
    max_span: u64,
    max_expanded: u64,
) -> Vec<usize> {
    let mut ends = Vec::new();
    let mut bundle = 0;
    let mut start = 0;
    let mut end = 0;
    let mut extra = 0;
    let mut expanded = 0;
    let mut count = 0;
    for (id, chunk) in chunks {
        let next = chunk.offset + u64::from(chunk.compressed_size);
        let size = u64::from(chunk.size);
        let gap = chunk.offset.checked_sub(end);
        if count > 0
            && id == bundle
            && gap.is_some_and(|n| n <= u64::from(gap_bytes) - extra)
            && next - start <= max_span
            && expanded + size <= max_expanded
        {
            extra += chunk.offset - end;
            expanded += size;
        } else {
            if count > 0 {
                ends.push(count);
            }
            bundle = id;
            start = chunk.offset;
            extra = 0;
            expanded = size;
        }
        end = next;
        count += 1;
    }
    if count > 0 {
        ends.push(count);
    }
    ends
}

impl Manifest {
    pub fn plan(&self, file: usize, ranges: &[(u64, u64)]) -> Result<Plan> {
        let error = |code| Error::new(code, Stage::Plan).at_file(file);
        let entry = self
            .files
            .get(file)
            .ok_or_else(|| error(Code::InvalidFile))?;
        // 整批先校验，末尾坏区间不会触发前面合法请求的网络流量。
        let mut empty = true;
        for &(start, len) in ranges {
            let end = start
                .checked_add(len)
                .ok_or_else(|| error(Code::Overflow))?;
            if end > entry.size {
                return Err(error(Code::OutOfBounds).values(entry.size, end));
            }
            empty &= len == 0;
        }
        if empty {
            return Ok(Plan {
                parts: Vec::new(),
                hash_type: self.hash_type(file).unwrap_or_default(),
            });
        }
        if entry.link.is_some() {
            return Err(error(Code::InvalidFile));
        }
        let hash_type = self.hash_type(file)?;
        let refs = &self.refs[entry.refs.clone()];
        let offsets = entry.offsets.get_or_init(|| {
            let mut offsets = Vec::with_capacity(refs.len() + 1);
            let mut position = 0u64;
            offsets.push(position);
            for &i in refs {
                position += u64::from(self.chunks[i as usize].size);
                offsets.push(position);
            }
            offsets
        });
        let mut parts = Vec::new();
        for (request, &(start, len)) in ranges.iter().enumerate() {
            if len == 0 {
                continue;
            }
            let end = start + len;
            let mut i = offsets.partition_point(|&x| x <= start) - 1;
            while offsets[i] < end {
                let left = offsets[i].max(start);
                let right = offsets[i + 1].min(end);
                parts.push(Part {
                    request: request.try_into().map_err(|_| error(Code::Overflow))?,
                    chunk: refs[i],
                    offset: (left - offsets[i]) as u32,
                    length: (right - left) as u32,
                    output: left - start,
                });
                i += 1;
            }
        }
        Ok(Plan { parts, hash_type })
    }
}
