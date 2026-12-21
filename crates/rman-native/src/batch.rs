//! 一个清单对应一个不可跨版本复用的下载计划。只将作业摘要交给宿主。

mod files;

use std::cmp::Reverse;
use std::collections::{BTreeSet, HashMap, HashSet};
use std::ops::Range;
use std::path::PathBuf;
use std::sync::Arc;

use rayon::prelude::*;
use rman_core::{Code, Error, Manifest, Stage};

pub use files::VerifyProgress;
use files::{FilePlan, Writers};

/// 物理请求合并参数。区间始终是左闭右开，只有传输层转换为 HTTP 格式。
pub struct Options {
    pub gap_tolerance: u64,
    pub max_ranges_per_request: usize,
    pub full_bundle_threshold: Option<f64>,
}

/// 只保留分片、所选文件下标和目标偏移。重复分片在排序后直接共享输入。
#[derive(Clone, Copy, Default)]
struct Target {
    chunk: u32,
    slot: u32,
    offset: u64,
}

struct Span {
    bytes: Range<u64>,
    targets: Range<usize>,
}

/// 一个网络作业。整包模式还原时只使用已知的压缩区域，忽略尾部索引。
pub struct Job {
    pub bundle_id: u64,
    pub full_bundle: bool,
    pub total_bytes: u64,
    spans: Vec<Span>,
}

impl Job {
    pub fn ranges(&self) -> impl Iterator<Item = (u64, u64)> + '_ {
        self.spans
            .iter()
            .map(|span| (span.bytes.start, span.bytes.end))
    }

    fn validate(&self, payloads: &[&[u8]]) -> Result<(), Error> {
        let mismatch = |expected: u64, actual: u64| {
            Error::new(Code::ShortRead, Stage::Fetch)
                .values(expected, actual)
                .at_bundle(self.bundle_id)
        };
        if self.spans.len() != payloads.len() {
            return Err(mismatch(self.spans.len() as u64, payloads.len() as u64));
        }
        for (span, payload) in self.spans.iter().zip(payloads) {
            let expected = span.bytes.end - span.bytes.start;
            let actual = payload.len() as u64;
            if actual < expected || (!self.full_bundle && actual != expected) {
                return Err(mismatch(expected, actual));
            }
        }
        Ok(())
    }
}

/// 在固定索引上生成批量计划，按文件和作业分别提供摘要。
pub struct BatchPlan {
    index: Arc<Manifest>,
    files: Vec<FilePlan>,
    targets: Vec<Target>,
    jobs: Vec<Job>,
    staging: Option<HashMap<usize, PathBuf>>,
    progress: Option<Arc<VerifyProgress>>,
    pub total_bytes: u64,
    pub useful_bytes: u64,
    pub chunk_count: usize,
    pub reused_bytes: u64,
    pub missing_bytes: u64,
}

impl BatchPlan {
    /// 先验证本地位置，再将全部缺口按物理分片合并。此阶段不写盘。
    pub fn build(
        index: Arc<Manifest>,
        selected: Vec<usize>,
        mut sources: HashMap<usize, PathBuf>,
        options: Options,
        progress: Option<Arc<VerifyProgress>>,
    ) -> Result<Self, Error> {
        if options.max_ranges_per_request == 0
            || options
                .full_bundle_threshold
                .is_some_and(|v| !(0.0 < v && v <= 1.0))
        {
            return Err(Error::new(Code::InvalidRange, Stage::Plan));
        }
        let mut seen = HashSet::with_capacity(selected.len());
        let mut files = Vec::with_capacity(selected.len());
        for file in selected {
            if !seen.insert(file) {
                return Err(Error::new(Code::InvalidFile, Stage::Plan).at_file(file));
            }
            files.push(FilePlan::new(&index, file, sources.remove(&file))?);
        }
        if !sources.is_empty() {
            return Err(Error::new(Code::InvalidFile, Stage::Plan));
        }

        // 全量下载不触碰磁盘，也不为纯内存规划启动线程池。
        if progress.is_some() || files.iter().any(|file| file.source.is_some()) {
            files
                .par_iter_mut()
                .try_for_each(|file| file.verify(&index, progress.as_deref()))?;
        }

        let mut reused_bytes = 0_u64;
        let mut missing_bytes = 0_u64;
        for file in &files {
            let record = &index.files[file.index];
            reused_bytes = checked_sum(reused_bytes, file.reused)?;
            missing_bytes = checked_sum(missing_bytes, record.size - file.reused)?;
        }
        let targets = ordered_targets(&index, &files)?;
        let mut plan = Self {
            index,
            files,
            targets,
            jobs: Vec::new(),
            staging: None,
            progress,
            total_bytes: 0,
            useful_bytes: 0,
            chunk_count: 0,
            reused_bytes,
            missing_bytes,
        };
        plan.plan_jobs(options)?;
        Ok(plan)
    }

    fn plan_jobs(&mut self, options: Options) -> Result<(), Error> {
        let chunks = &self.index.chunks;
        let bundle_of = |target: &Target| chunks[target.chunk as usize].bundle;
        let mut cursor = 0;
        for group in self.targets.chunk_by(|a, b| bundle_of(a) == bundle_of(b)) {
            let bundle = &self.index.bundles[bundle_of(&group[0]) as usize];
            let start = cursor;
            let mut spans: Vec<Span> = Vec::new();
            for copies in group.chunk_by(|a, b| a.chunk == b.chunk) {
                let chunk = &chunks[copies[0].chunk as usize];
                let size = u64::from(chunk.compressed_size);
                let end = chunk.offset + size;
                self.chunk_count += 1;
                self.useful_bytes = checked_sum(self.useful_bytes, size)?;
                let begin = cursor;
                cursor += copies.len();
                if let Some(span) = spans.last_mut()
                    && chunk.offset - span.bytes.end <= options.gap_tolerance
                {
                    span.bytes.end = end;
                    span.targets.end = cursor;
                } else {
                    spans.push(Span {
                        bytes: chunk.offset..end,
                        targets: begin..cursor,
                    });
                }
            }
            let covered: u64 = spans.iter().map(|s| s.bytes.end - s.bytes.start).sum();
            if options
                .full_bundle_threshold
                .is_some_and(|v| covered as f64 / bundle.size as f64 >= v)
            {
                self.jobs.push(Job {
                    bundle_id: bundle.id,
                    full_bundle: true,
                    total_bytes: bundle.size,
                    spans: vec![Span {
                        bytes: 0..bundle.size,
                        targets: start..cursor,
                    }],
                });
                self.total_bytes = checked_sum(self.total_bytes, bundle.size)?;
            } else {
                self.total_bytes = checked_sum(self.total_bytes, covered)?;
                let mut remaining = spans.into_iter();
                while !remaining.as_slice().is_empty() {
                    let spans: Vec<_> = remaining
                        .by_ref()
                        .take(options.max_ranges_per_request)
                        .collect();
                    let total_bytes = spans.iter().map(|s| s.bytes.end - s.bytes.start).sum();
                    self.jobs.push(Job {
                        bundle_id: bundle.id,
                        full_bundle: false,
                        total_bytes,
                        spans,
                    });
                }
            }
        }
        self.jobs
            .sort_by_key(|job| (Reverse(job.total_bytes), job.bundle_id));
        Ok(())
    }

    pub fn job_count(&self) -> usize {
        self.jobs.len()
    }

    pub fn target_count(&self) -> usize {
        self.targets.len()
    }

    pub fn file_stats(&self) -> impl Iterator<Item = (usize, bool, u64, u64)> + '_ {
        self.files.iter().map(|f| {
            (
                f.index,
                f.complete,
                f.reused,
                self.index.files[f.index].size - f.reused,
            )
        })
    }

    pub fn job(&self, index: usize) -> Result<&Job, Error> {
        self.jobs.get(index).ok_or_else(|| {
            Error::new(Code::InvalidRange, Stage::Plan).values(self.jobs.len() as u64, index as u64)
        })
    }

    /// 仅在失败时展开文件归属，避免逐作业复制成功路径全部目标。
    pub fn job_files(&self, index: usize) -> Result<Vec<usize>, Error> {
        let mut files = BTreeSet::new();
        for span in &self.job(index)?.spans {
            for target in &self.targets[span.targets.clone()] {
                files.insert(self.files[target.slot as usize].index);
            }
        }
        Ok(files.into_iter().collect())
    }

    /// 绑定宿主预分配的临时文件，在启动下载前复制验证通过的内容。
    pub fn prepare(&mut self, staging: HashMap<usize, PathBuf>) -> Result<(), Error> {
        if self.staging.is_some() {
            return Err(Error::new(Code::InvalidFile, Stage::Write));
        }
        let mut paths = HashSet::new();
        for file in &self.files {
            match staging.get(&file.index) {
                Some(path) if paths.insert(path) => (),
                None if file.complete => (),
                _ => return Err(Error::new(Code::InvalidFile, Stage::Write).at_file(file.index)),
            }
        }
        if staging.len() != paths.len()
            || self
                .files
                .iter()
                .filter_map(|f| f.source.as_ref())
                .any(|p| paths.contains(p))
        {
            return Err(Error::new(Code::InvalidFile, Stage::Write));
        }
        self.files
            .par_iter()
            .try_for_each(|file| match staging.get(&file.index) {
                Some(path) => file.prepare(&self.index, path, self.progress.as_deref()),
                None => Ok(()),
            })?;
        self.staging = Some(staging);
        Ok(())
    }

    /// 一次接收一份有序响应。失败时允许安全重试，同一目标只写相同的已校验字节。
    pub fn process(&self, index: usize, payloads: &[&[u8]]) -> Result<u64, Error> {
        let job = self.job(index)?;
        job.validate(payloads)?;
        let staging = self
            .staging
            .as_ref()
            .ok_or_else(|| Error::new(Code::InvalidFile, Stage::Write))?;
        let mut writers = Writers::new(staging);
        let mut written = 0;
        for (span, payload) in job.spans.iter().zip(payloads) {
            let targets = &self.targets[span.targets.clone()];
            for copies in targets.chunk_by(|a, b| a.chunk == b.chunk) {
                let chunk = &self.index.chunks[copies[0].chunk as usize];
                let file = &self.files[copies[0].slot as usize];
                let start = (chunk.offset - span.bytes.start) as usize;
                let compressed = &payload[start..start + chunk.compressed_size as usize];
                let bytes = crate::restore(chunk, file.hash_type, compressed).map_err(|err| {
                    err.at_file(file.index)
                        .at_bundle(job.bundle_id)
                        .at_chunk(chunk.id)
                })?;

                // 同一数字 ID 不能替代算法身份。不同参数的写入目标必须各自通过校验。
                for target in copies {
                    let destination = &self.files[target.slot as usize];
                    if destination.hash_type != file.hash_type {
                        destination
                            .check(chunk, &bytes)
                            .map_err(|err| err.at_bundle(job.bundle_id))?;
                    }
                    writers
                        .write(
                            destination.index,
                            self.index.files[destination.index].size,
                            target.offset,
                            &bytes,
                        )
                        .map_err(|err| err.at_bundle(job.bundle_id).at_chunk(chunk.id))?;
                    written += u64::from(chunk.size);
                }
            }
        }
        Ok(written)
    }
}

/// 核心中的分片下标按 Bundle、压缩偏移排列，同一内容的引用共用一个下标。
/// 同一分片写入的目标再按文件聚集，减少高扇出作业反复打开同一个文件。
fn ordered_targets(index: &Manifest, files: &[FilePlan]) -> Result<Vec<Target>, Error> {
    let count = files.iter().map(|file| file.misses).sum::<usize>();
    let mut targets = Vec::with_capacity(count);
    let mut starts = Vec::new();
    // 稠密计划直接计算每个分片的写入起点，临时表不超过目标表的四分之一。
    // 只下载一个文件或只补少量缺口时，不扫描整个清单的物理分片表。
    if count >= index.chunks.len() && u32::try_from(count).is_ok() {
        starts.resize(index.chunks.len(), 0_u32);
        for file in files.iter().filter(|f| f.misses != 0) {
            let refs = &index.refs[index.files[file.index].refs.clone()];
            for (pos, &chunk) in refs.iter().enumerate() {
                if !file.is_hit(pos) {
                    starts[chunk as usize] += 1;
                }
            }
        }
        let mut offset = 0;
        for start in &mut starts {
            let used = *start;
            *start = offset;
            offset += used;
        }
        targets.resize(count, Target::default());
    }
    for (slot, file) in files.iter().enumerate().filter(|(_, f)| f.misses != 0) {
        let slot = u32::try_from(slot).map_err(|_| Error::new(Code::Overflow, Stage::Plan))?;
        let refs = &index.refs[index.files[file.index].refs.clone()];
        let mut offset = 0;
        for (pos, &chunk) in refs.iter().enumerate() {
            if !file.is_hit(pos) {
                let target = Target {
                    chunk,
                    slot,
                    offset,
                };
                if starts.is_empty() {
                    targets.push(target);
                } else {
                    let next = &mut starts[chunk as usize];
                    targets[*next as usize] = target;
                    *next += 1;
                }
            }
            offset += u64::from(index.chunks[chunk as usize].size);
        }
    }
    if starts.is_empty() {
        targets.sort_unstable_by_key(|target| (target.chunk, target.slot));
    }
    Ok(targets)
}

fn checked_sum(total: u64, additional: u64) -> Result<u64, Error> {
    total
        .checked_add(additional)
        .ok_or_else(|| Error::new(Code::Overflow, Stage::Plan))
}
