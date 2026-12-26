//! 保留每个逻辑写入位置。成本规划与宿主缓存都按清单、算法和分片身份去重。

use crate::{Chunk, Code, Error, File, Manifest, Result, Stage};
use hashbrown::HashSet;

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

/// 单次物理请求的限制，与调用方为整批逻辑请求指定的预算分开。
pub struct TransferLimits {
    pub gap_bytes: u32,
    pub max_span: u64,
    pub max_expanded: u64,
}

impl TransferLimits {
    pub fn ends(&self, chunks: impl IntoIterator<Item = (u64, Chunk)>) -> Vec<usize> {
        let mut ends = Vec::new();
        self.group(chunks, |end, _| ends.push(end));
        ends
    }

    /// 同一组内按偏移递增。间隙按整段累计，只有目标分片计入展开预算。
    fn group<K: Eq>(
        &self,
        chunks: impl IntoIterator<Item = (K, Chunk)>,
        mut emit: impl FnMut(usize, u64),
    ) {
        let mut bundle = None;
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
                && Some(&id) == bundle.as_ref()
                && gap.is_some_and(|n| n <= u64::from(self.gap_bytes) - extra)
                && next - start <= self.max_span
                && expanded + size <= self.max_expanded
            {
                extra += chunk.offset - end;
                expanded += size;
            } else {
                if count > 0 {
                    emit(count, extra);
                }
                bundle = Some(id);
                start = chunk.offset;
                extra = 0;
                expanded = size;
            }
            end = next;
            count += 1;
        }
        if count > 0 {
            emit(count, extra);
        }
    }
}

pub struct ReadBudget {
    pub logical: u64,
    pub expanded: u64,
    pub compressed: u64,
}

#[derive(Clone, Copy, Default)]
pub struct ReadBatch {
    pub start: usize,
    pub end: usize,
    pub logical: u64,
    pub expanded: u64,
    pub compressed: u64,
    pub transfer: u64,
    pub oversized: bool,
}

fn validate(entry: &File, file: usize, start: u64, len: u64) -> Result<()> {
    let error = |code| Error::new(code, Stage::Plan).at_file(file);
    let end = start
        .checked_add(len)
        .ok_or_else(|| error(Code::Overflow))?;
    if end > entry.size {
        return Err(error(Code::OutOfBounds).values(entry.size, end));
    }
    Ok(())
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
            validate(entry, file, start, len)?;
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
        let mut parts = Vec::new();
        for (request, &(start, len)) in ranges.iter().enumerate() {
            if len != 0 {
                let request = request.try_into().map_err(|_| error(Code::Overflow))?;
                parts.extend(self.parts(entry, request, start, len));
            }
        }
        Ok(Plan { parts, hash_type })
    }

    /// 仅遍历已校验的非空区间。分批规划直接消费迭代器，无需构造整批 Part 表。
    fn parts<'a>(
        &'a self,
        entry: &'a File,
        request: u32,
        start: u64,
        len: u64,
    ) -> impl Iterator<Item = Part> + 'a {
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
        let end = start + len;
        let first = offsets.partition_point(|&x| x <= start) - 1;
        (first..refs.len())
            .take_while(move |&i| offsets[i] < end)
            .map(move |i| {
                let left = offsets[i].max(start);
                let right = offsets[i + 1].min(end);
                Part {
                    request,
                    chunk: refs[i],
                    offset: (left - offsets[i]) as u32,
                    length: (right - left) as u32,
                    output: left - start,
                }
            })
    }

    /// 每批独立按冷缓存计费。预算只约束目标分片，物理间隙在边界确定后估算一次。
    pub fn plan_batches(
        &self,
        requests: &[(usize, u64, u64)],
        budget: ReadBudget,
        limits: TransferLimits,
    ) -> Result<Vec<ReadBatch>> {
        let mut batches = Vec::new();
        let mut seen = HashSet::new();
        let mut locations = Vec::new();
        let mut start = 0;
        while start < requests.len() {
            seen.clear();
            locations.clear();
            let mut batch = ReadBatch {
                start,
                end: start,
                ..Default::default()
            };
            for &(file, offset, len) in &requests[start..] {
                let invalid = || Error::new(Code::InvalidFile, Stage::Plan).at_file(file);
                let entry = self.files.get(file).ok_or_else(invalid)?;
                validate(entry, file, offset, len)?;
                let mut next = batch;
                next.end += 1;
                let Some(logical) = batch.logical.checked_add(len) else {
                    break;
                };
                next.logical = logical;
                let previous = locations.len();
                if len > 0 {
                    if entry.link.is_some() {
                        return Err(invalid());
                    }
                    let algorithm = self.hash_type(file)?;
                    for part in self.parts(entry, 0, offset, len) {
                        // 索引把同 ID 的所有文件引用指向同一个物理记录。
                        if seen.insert((algorithm, part.chunk)) {
                            let chunk = self.chunks[part.chunk as usize];
                            next.expanded += u64::from(chunk.size);
                            next.compressed += u64::from(chunk.compressed_size);
                            if limits.gap_bytes > 0 {
                                locations.push((file, part.chunk));
                            }
                        }
                    }
                }
                next.oversized = logical > budget.logical
                    || next.expanded > budget.expanded
                    || next.compressed > budget.compressed;
                if next.oversized && batch.end > start {
                    // 下一批从当前项重新计费，不能沿用它与上一批共享的分片。
                    locations.truncate(previous);
                    break;
                }
                batch = next;
                if batch.oversized {
                    break;
                }
            }
            batch.transfer = batch.compressed;
            if locations.len() > 1 {
                // 每个文件执行一次批读。跨文件共享的分片归首次用到它的文件。
                locations.sort_unstable_by_key(|&(file, index)| {
                    let chunk = self.chunks[index as usize];
                    (file, chunk.bundle, chunk.offset)
                });
                let chunks = locations.iter().map(|&(file, index)| {
                    let chunk = self.chunks[index as usize];
                    ((file, chunk.bundle), chunk)
                });
                limits.group(chunks, |_, gap| batch.transfer += gap);
            }
            start = batch.end;
            batches.push(batch);
        }
        Ok(batches)
    }
}
