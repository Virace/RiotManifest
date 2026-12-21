//! 保留物理分片表和每个文件的有序引用，查询时只构造命中文件的偏移索引。

use std::{ops::Range, sync::OnceLock};

use hashbrown::{HashMap, HashSet};

use crate::{
    Code, Error, Header, MAX_BODY_SIZE, MAX_CHUNK_SIZE, Result, Stage, check_size, flat::Table,
};

#[derive(Clone, Copy, Debug)]
pub struct Chunk {
    pub id: u64,
    pub offset: u64,
    pub bundle: u32,
    pub compressed_size: u32,
    pub size: u32,
}

pub struct Bundle {
    pub id: u64,
    pub size: u64,
    pub chunks: Range<usize>,
}

pub struct File {
    pub name: String,
    pub size: u64,
    pub id: u64,
    pub link: Option<String>,
    pub flags: Vec<String>,
    pub refs: Range<usize>,
    pub parameter: Option<u8>,
    pub(crate) offsets: OnceLock<Vec<u64>>,
}

pub struct Manifest {
    pub header: Header,
    pub files: Vec<File>,
    pub bundles: Vec<Bundle>,
    pub chunks: Vec<Chunk>,
    pub refs: Vec<u32>,
    pub parameters: Vec<u8>,
    by_name: Vec<u32>,
    pub unique_chunks: usize,
}

const LIMIT: Error = Error::new(Code::LimitExceeded, Stage::Index);
const DIRECTORY: Error = Error::new(Code::InvalidDirectory, Stage::Index);
const DUPLICATE: Error = Error::new(Code::Duplicate, Stage::Index);
const INVALID_FLAG: Error = Error::new(Code::InvalidFlag, Stage::Index);
const INVALID_FILE: Error = Error::new(Code::InvalidFile, Stage::Index);

/// 多个表可共享同一向量。限制累计引用和字符串，防止重复偏移将短输入放大成巨量索引。
struct Budget(usize);

impl Budget {
    fn charge(&mut self, bytes: usize) -> Result<()> {
        self.0 = self.0.checked_sub(bytes).ok_or(LIMIT)?;
        Ok(())
    }
}

struct Names<'a> {
    flags: [Option<&'a str>; 64],
    directories: HashMap<u64, (u64, &'a str)>,
}

impl<'a> Names<'a> {
    fn read(root: Table<'a>, budget: &mut Budget) -> Result<Self> {
        let mut flags = [None; 64];
        for row in root.tables(1)? {
            let row = row?;
            let id = row.byte(0)?.unwrap_or_default();
            if !(1..=64).contains(&id) {
                return Err(INVALID_FLAG);
            }
            let name = row.text(1)?.ok_or(INVALID_FLAG)?;
            if flags[id as usize - 1].replace(name).is_some() {
                return Err(DUPLICATE);
            }
        }
        let rows = root.tables(3)?;
        budget.charge(rows.len() * 8)?;
        let mut directories = HashMap::with_capacity(rows.len());
        for row in rows {
            let row = row?;
            let id = row.u64(0)?;
            let parent = row.u64(1)?;
            let name = row.text(2)?.unwrap_or_default();
            if id == 0 && (parent != 0 || !name.is_empty()) {
                return Err(DIRECTORY);
            }
            if directories.insert(id, (parent, name)).is_some() {
                return Err(DUPLICATE);
            }
        }
        Ok(Self { flags, directories })
    }

    fn path(&self, mut id: u64, leaf: &str, budget: &mut Budget) -> Result<String> {
        if leaf.is_empty() || leaf.contains('\0') {
            return Err(INVALID_FILE);
        }
        budget.charge(leaf.len())?;
        let mut parts = Vec::new();
        // 父目录数超过整个目录表只可能是环。用迭代避免恶意深度耗尽栈。
        while id != 0 {
            if parts.len() >= self.directories.len() {
                return Err(DIRECTORY);
            }
            let &(parent, name) = self.directories.get(&id).ok_or(DIRECTORY)?;
            if name.is_empty() || name.contains('\0') {
                return Err(DIRECTORY);
            }
            budget.charge(name.len() + 1)?;
            parts.push(name);
            id = parent;
        }
        let mut path = String::new();
        for name in parts.into_iter().rev() {
            path.push_str(name);
            path.push('/');
        }
        path.push_str(leaf);
        Ok(path)
    }

    fn labels(&self, mut mask: u64, budget: &mut Budget) -> Result<Vec<String>> {
        let mut flags = Vec::with_capacity(mask.count_ones() as usize);
        while mask != 0 {
            let name = self.flags[mask.trailing_zeros() as usize].ok_or(INVALID_FLAG)?;
            budget.charge(name.len() + 1)?;
            flags.push(name.to_owned());
            mask &= mask - 1;
        }
        Ok(flags)
    }
}

impl Manifest {
    pub fn parse(header: Header, body: &[u8]) -> Result<Self> {
        check_size(header.size, body.len(), Stage::Decompress)?;
        if header.size > MAX_BODY_SIZE {
            return Err(LIMIT);
        }
        let root = Table::root(body)?;
        let mut budget = Budget(body.len().saturating_mul(4).min(MAX_BODY_SIZE as usize));
        let names = Names::read(root, &mut budget)?;
        let params = root.tables(5)?;
        if params.len() > 256 {
            return Err(LIMIT);
        }
        let mut parameters = Vec::with_capacity(params.len());
        for param in params {
            parameters.push(param?.byte(1)?.unwrap_or_default());
        }

        // 先求物理分片数，按实际行数预留，避免构建时多次扩大大表并复制。
        let rows = root.tables(0)?;
        budget.charge(rows.len() * 8)?;
        let mut bundles = Vec::with_capacity(rows.len());
        let mut seen = HashSet::with_capacity(rows.len());
        let mut count = 0;
        for row in rows {
            let row = row?;
            let id = row.u64(0)?;
            if !seen.insert(id) {
                return Err(DUPLICATE.at_bundle(id));
            }
            let len = row.tables(1)?.len();
            budget.charge(len.saturating_mul(16))?;
            bundles.push(Bundle {
                id,
                chunks: count..count + len,
                size: 0,
            });
            count += len;
        }

        let mut chunks: Vec<Chunk> = Vec::with_capacity(count);
        let mut by_id = HashMap::with_capacity(count);
        for (bundle_index, row) in root.tables(0)?.enumerate() {
            let bundle = &mut bundles[bundle_index];
            for entry in row?.tables(1)? {
                let entry = entry?;
                let id = entry.u64(0)?;
                let compressed_size = entry.u32(1)?;
                let size = entry.u32(2)?;
                if size > MAX_CHUNK_SIZE || compressed_size > MAX_CHUNK_SIZE + 1024 * 1024 {
                    return Err(LIMIT.at_chunk(id).at_bundle(bundle.id));
                }
                if size == 0 || compressed_size == 0 {
                    return Err(Error::new(Code::InvalidTable, Stage::Index)
                        .at_chunk(id)
                        .at_bundle(bundle.id));
                }
                // 跨 Bundle 的重复位置完整留存。同一内容只能有一种展开长度。
                if let Some(old) = by_id.insert(id, chunks.len() as u32) {
                    let old_size = chunks[old as usize].size;
                    if old_size != size {
                        return Err(Error::new(Code::SizeMismatch, Stage::Index)
                            .at_bundle(bundle.id)
                            .at_chunk(id)
                            .values(old_size as u64, size as u64));
                    }
                }
                chunks.push(Chunk {
                    id,
                    offset: bundle.size,
                    bundle: bundle_index as u32,
                    compressed_size,
                    size,
                });
                bundle.size += u64::from(compressed_size);
            }
        }

        let rows = root.tables(2)?;
        budget.charge(rows.len().saturating_mul(32))?;
        let mut files = Vec::with_capacity(rows.len());
        let mut refs = Vec::new();
        for (index, row) in rows.enumerate() {
            let row = row?;
            let name = names
                .path(row.u64(1)?, row.text(3)?.ok_or(INVALID_FILE)?, &mut budget)
                .map_err(|err| err.at_file(index))?;
            let flags = names
                .labels(row.u64(4)?, &mut budget)
                .map_err(|err| err.at_file(index))?;
            let link = row.text(9)?.filter(|v| !v.is_empty());
            if let Some(value) = link {
                budget.charge(value.len())?;
            }
            let size = row.u64(2)?;
            let ids = row.ids(7)?;
            budget.charge(ids.len().saturating_mul(8))?;
            let start = refs.len();
            refs.reserve(ids.len());
            let mut total = 0u64;
            for id in ids {
                let Some(&i) = by_id.get(&id) else {
                    return Err(Error::new(Code::MissingChunk, Stage::Index)
                        .at_file(index)
                        .at_chunk(id));
                };
                total += u64::from(chunks[i as usize].size);
                refs.push(i);
            }
            if total != size && (link.is_none() || total != 0) {
                return Err(Error::new(Code::SizeMismatch, Stage::Index)
                    .at_file(index)
                    .values(size, total));
            }
            files.push(File {
                name,
                size,
                id: row.u64(0)?,
                flags,
                link: link.map(str::to_owned),
                refs: start..refs.len(),
                parameter: row.byte(11)?,
                offsets: OnceLock::new(),
            });
        }
        let mut by_name: Vec<_> = (0..files.len() as u32).collect();
        by_name.sort_unstable_by_key(|&i| &files[i as usize].name);
        if by_name
            .windows(2)
            .any(|p| files[p[0] as usize].name == files[p[1] as usize].name)
        {
            return Err(DUPLICATE);
        }
        Ok(Self {
            header,
            files,
            bundles,
            chunks,
            refs,
            parameters,
            by_name,
            unique_chunks: by_id.len(),
        })
    }

    pub fn file_index(&self, name: &str) -> Option<usize> {
        let i = self
            .by_name
            .binary_search_by(|&index| self.files[index as usize].name.as_str().cmp(name))
            .ok()?;
        Some(self.by_name[i] as usize)
    }

    /// FlatBuffers 省略的标量索引默认为 0。无表、坏索引和未知算法不能转成校验成功。
    pub fn hash_type(&self, file: usize) -> Result<u8> {
        let entry = self.files.get(file).ok_or(INVALID_FILE.at_file(file))?;
        let index = entry.parameter.unwrap_or_default() as usize;
        let error = |code| Error::new(code, Stage::Parameters).at_file(file);
        if self.parameters.is_empty() {
            return Err(error(Code::MissingParameters));
        }
        match self.parameters.get(index) {
            Some(&algorithm @ 1..=4) => Ok(algorithm),
            Some(&unknown) => Err(error(Code::UnsupportedHash).values(4, unknown as u64)),
            None => {
                Err(error(Code::InvalidParameter)
                    .values(self.parameters.len() as u64, index as u64))
            }
        }
    }
}
