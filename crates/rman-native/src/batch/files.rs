//! 本地校验与临时文件写入。最终提交路径和替换时机由宿主控制。

use std::collections::HashMap;
use std::fs::{self, File, Metadata, OpenOptions};
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};

use rman_core::{Chunk, Code, Error, Manifest, Stage};

/// 主线程按需读取进度。取消只通知当前计划，不与其他并发清单共享。
#[derive(Default)]
pub struct VerifyProgress {
    bytes: AtomicU64,
    files: AtomicUsize,
    cancelled: AtomicBool,
}

impl VerifyProgress {
    pub fn verified_bytes(&self) -> u64 {
        self.bytes.load(Ordering::Relaxed)
    }

    pub fn verified_files(&self) -> usize {
        self.files.load(Ordering::Relaxed)
    }

    pub fn cancel(&self) {
        self.cancelled.store(true, Ordering::Relaxed);
    }

    fn check(&self, stage: Stage, index: usize) -> Result<(), Error> {
        if self.cancelled.load(Ordering::Relaxed) {
            return Err(Error::new(Code::Cancelled, stage).at_file(index));
        }
        Ok(())
    }
}

pub(super) struct FilePlan {
    pub index: usize,
    pub hash_type: u8,
    pub source: Option<PathBuf>,
    pub complete: bool,
    pub reused: u64,
    pub misses: usize,
    hits: Vec<bool>,
}

impl FilePlan {
    pub fn new(manifest: &Manifest, index: usize, source: Option<PathBuf>) -> Result<Self, Error> {
        let file = manifest
            .files
            .get(index)
            .filter(|f| f.link.as_deref().is_none_or(str::is_empty))
            .ok_or_else(|| Error::new(Code::InvalidFile, Stage::Plan).at_file(index))?;
        // 空文件没有分片，无需推断其哈希算法。
        let hash_type = if file.refs.is_empty() {
            0
        } else {
            manifest.hash_type(index)?
        };
        Ok(Self {
            index,
            hash_type,
            source,
            complete: false,
            reused: 0,
            misses: file.refs.len(),
            hits: Vec::new(),
        })
    }

    pub fn is_hit(&self, pos: usize) -> bool {
        self.hits.get(pos).copied().unwrap_or(false)
    }

    pub fn verify(
        &mut self,
        manifest: &Manifest,
        progress: Option<&VerifyProgress>,
    ) -> Result<(), Error> {
        if let Some(counter) = progress {
            counter.check(Stage::Verify, self.index)?;
        }
        let file = &manifest.files[self.index];
        let source = match &self.source {
            Some(path) => match open_regular(path, false) {
                Ok(pair) => Some(pair),
                Err(err) if err.kind() == io::ErrorKind::NotFound => None,
                Err(err) => return Err(io_error(err, self.index, Stage::Verify)),
            },
            None => None,
        };
        if let Some((mut input, size)) = source {
            let mut offset = 0;
            let mut buffer = Vec::new();
            self.hits.reserve(file.refs.len());
            for &id in &manifest.refs[file.refs.clone()] {
                let chunk = &manifest.chunks[id as usize];
                if let Some(counter) = progress {
                    counter.check(Stage::Verify, self.index)?;
                }
                // 目标清单决定位置和算法。文件末尾不足整片时，余下部分全部计为缺口。
                offset += u64::from(chunk.size);
                let hit = if offset <= size {
                    buffer.resize(chunk.size as usize, 0);
                    input
                        .read_exact(&mut buffer)
                        .map_err(|e| io_error(e, self.index, Stage::Verify).at_chunk(chunk.id))?;
                    crate::hash_bytes(&buffer, self.hash_type)
                        .map_err(|e| e.at_file(self.index).at_chunk(chunk.id))?
                        == chunk.id
                } else {
                    false
                };
                self.hits.push(hit);
                if hit {
                    self.reused += u64::from(chunk.size);
                    self.misses -= 1;
                }
                if let Some(counter) = progress {
                    counter
                        .bytes
                        .fetch_add(u64::from(chunk.size), Ordering::Relaxed);
                }
            }
            self.complete = size == file.size && self.misses == 0;
        } else if let Some(counter) = progress {
            counter.bytes.fetch_add(file.size, Ordering::Relaxed);
        }
        if let Some(counter) = progress {
            counter.files.fetch_add(1, Ordering::Relaxed);
        }
        Ok(())
    }

    pub fn check(&self, chunk: &Chunk, bytes: &[u8]) -> Result<(), Error> {
        let actual = crate::hash_bytes(bytes, self.hash_type)
            .map_err(|err| err.at_file(self.index).at_chunk(chunk.id))?;
        chunk.verify(actual).map_err(|err| err.at_file(self.index))
    }

    pub fn prepare(
        &self,
        manifest: &Manifest,
        staging: &Path,
        progress: Option<&VerifyProgress>,
    ) -> Result<(), Error> {
        let file = &manifest.files[self.index];
        if let Some(counter) = progress {
            counter.check(Stage::Write, self.index)?;
        }
        let mut output = open_output(staging, self.index, file.size)?;
        if self.reused == 0 {
            return Ok(());
        }
        let source = self
            .source
            .as_ref()
            .ok_or_else(|| Error::new(Code::InvalidFile, Stage::Verify).at_file(self.index))?;
        let (mut input, _) =
            open_regular(source, false).map_err(|e| io_error(e, self.index, Stage::Verify))?;
        let mut buffer = Vec::new();
        let mut offset = 0;
        for (pos, &id) in manifest.refs[file.refs.clone()].iter().enumerate() {
            if let Some(counter) = progress {
                counter.check(Stage::Write, self.index)?;
            }
            let chunk = &manifest.chunks[id as usize];
            if self.is_hit(pos) {
                buffer.resize(chunk.size as usize, 0);
                input
                    .seek(SeekFrom::Start(offset))
                    .and_then(|_| input.read_exact(&mut buffer))
                    .map_err(|e| io_error(e, self.index, Stage::Verify).at_chunk(chunk.id))?;
                // 规划与写入之间源文件可能被替换。校验实际复制的字节才能避免误提交。
                self.check(chunk, &buffer)?;
                write_at(&mut output, offset, &buffer)
                    .map_err(|e| io_error(e, self.index, Stage::Write).at_chunk(chunk.id))?;
            }
            offset += u64::from(chunk.size);
        }
        Ok(())
    }
}

/// 每个作业独占其文件游标，多个作业可以并发写同一临时文件的不相交区间。
pub(super) struct Writers<'a> {
    paths: &'a HashMap<usize, PathBuf>,
    handles: HashMap<usize, File>,
}

impl<'a> Writers<'a> {
    pub fn new(paths: &'a HashMap<usize, PathBuf>) -> Self {
        Self {
            paths,
            handles: HashMap::new(),
        }
    }

    pub fn write(
        &mut self,
        index: usize,
        size: u64,
        offset: u64,
        bytes: &[u8],
    ) -> Result<(), Error> {
        // 同一分片可能出现在上千个文件中，句柄数量不能随写入位置无限增长。
        const MAX_OPEN_FILES: usize = 16;
        if self.handles.len() == MAX_OPEN_FILES && !self.handles.contains_key(&index) {
            self.handles.clear();
        }
        let output = match self.handles.entry(index) {
            std::collections::hash_map::Entry::Occupied(entry) => entry.into_mut(),
            std::collections::hash_map::Entry::Vacant(entry) => {
                let path = self
                    .paths
                    .get(&index)
                    .ok_or_else(|| Error::new(Code::InvalidFile, Stage::Write).at_file(index))?;
                entry.insert(open_output(path, index, size)?)
            }
        };
        write_at(output, offset, bytes).map_err(|e| io_error(e, index, Stage::Write))
    }
}

fn write_at(output: &mut File, offset: u64, bytes: &[u8]) -> io::Result<()> {
    output.seek(SeekFrom::Start(offset))?;
    output.write_all(bytes)
}

fn regular(metadata: &Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
        if metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
            return false;
        }
    }
    metadata.is_file()
}

fn open_regular(path: &Path, write: bool) -> io::Result<(File, u64)> {
    // 先过滤目录、管道和链接，再核对实开句柄，避免跟随被替换的末级路径。
    let before = fs::symlink_metadata(path)?;
    if !regular(&before) {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    let mut options = OpenOptions::new();
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000;
        options.custom_flags(FILE_FLAG_OPEN_REPARSE_POINT);
    }
    let file = options.read(!write).write(write).open(path)?;
    let metadata = file.metadata()?;
    if !regular(&metadata) {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if metadata.dev() != before.dev()
            || metadata.ino() != before.ino()
            || (write && metadata.nlink() != 1)
        {
            return Err(io::ErrorKind::InvalidInput.into());
        }
    }
    Ok((file, metadata.len()))
}

fn open_output(path: &Path, index: usize, size: u64) -> Result<File, Error> {
    let (file, actual) = open_regular(path, true).map_err(|e| io_error(e, index, Stage::Write))?;
    if size != actual {
        return Err(Error::new(Code::SizeMismatch, Stage::Write)
            .at_file(index)
            .values(size, actual));
    }
    Ok(file)
}

fn io_error(error: io::Error, index: usize, stage: Stage) -> Error {
    let mut failure = Error::new(Code::Io, stage).at_file(index);
    failure.actual = error
        .raw_os_error()
        .and_then(|code| u64::try_from(code).ok());
    failure
}
