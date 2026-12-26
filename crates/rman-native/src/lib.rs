//! 原生解压与校验，在解释器外完成文件级操作。

pub mod batch;
pub mod diff;

use hmac::{Hmac, KeyInit, Mac};
use rman_core::{Chunk, Code, Diagnostic, Error, Header, Manifest, Result, Stage, check_size};
use sha2::{Digest, Sha256, Sha512};
use std::{fs::File, io::Read, path::Path, time::Instant};

/// RMAN 正文可能拼接多个普通帧和可跳过帧，不能将首帧长度当成正文长度。
fn declared_size(mut input: &[u8]) -> Option<u64> {
    let mut total = 0u64;
    while !input.is_empty() {
        let size = zstd::zstd_safe::get_frame_content_size(input).ok()??;
        let length = zstd::zstd_safe::find_frame_compressed_size(input).ok()?;
        if length == 0 {
            return None;
        }
        total = total.checked_add(size)?;
        input = input.get(length..)?;
    }
    Some(total)
}

fn decompress(input: &[u8], size: u32) -> Result<Vec<u8>> {
    // 快速路径只做一次有界展开。缓冲区过小时才逐帧核对长度，以区分损坏和声明错误。
    let bytes = zstd::bulk::decompress(input, size as usize).map_err(|_| {
        if let Some(actual) = declared_size(input)
            && actual != u64::from(size)
        {
            Error::new(Code::SizeMismatch, Stage::Decompress).values(size as u64, actual)
        } else {
            Error::new(Code::DecompressionFailed, Stage::Decompress)
        }
    })?;
    check_size(size, bytes.len(), Stage::Decompress)?;
    Ok(bytes)
}

/// 阶段计量随结果一次交付，不在解析线程回调宿主。未启用时不读时钟或分配事件。
pub fn parse(
    raw: &[u8],
    expected_id: Option<u64>,
    diagnostics: bool,
) -> Result<(Manifest, Vec<Diagnostic>)> {
    let mut events = Vec::new();
    let mut previous = diagnostics.then(Instant::now);
    let mut record = |stage, input_bytes| {
        if let Some(start) = previous.as_mut() {
            let now = Instant::now();
            events.push(Diagnostic {
                stage,
                elapsed: now.duration_since(*start),
                input_bytes,
            });
            *start = now;
        }
    };
    let header = Header::parse(raw)?;
    if let Some(id) = expected_id
        && id != header.id
    {
        return Err(Error::new(Code::VersionMismatch, Stage::Open).values(id, header.id));
    }
    record(Stage::Header, header.offset as usize);
    let start = header.offset as usize;
    let body = decompress(
        &raw[start..start + header.compressed_size as usize],
        header.size,
    )?;
    record(Stage::Decompress, header.compressed_size as usize);
    let manifest = Manifest::parse(header, &body)?;
    record(Stage::Index, body.len());
    Ok((manifest, events))
}

fn prefix(bytes: &[u8]) -> u64 {
    u64::from_le_bytes(bytes[..8].try_into().unwrap())
}

/// RMAN 的 HKDF 标识使用 SHA-256 种子和 32 轮 HMAC 前八字节的异或。
fn hkdf(data: &[u8]) -> u64 {
    let base = Hmac::<Sha256>::new_from_slice(&Sha256::digest(data)).unwrap();
    let mut state = base.clone();
    state.update(&1u32.to_be_bytes());
    let mut block = state.finalize().into_bytes();
    let mut id = prefix(&block);
    for _ in 1..32 {
        let mut state = base.clone();
        state.update(&block);
        block = state.finalize().into_bytes();
        id ^= prefix(&block);
    }
    id
}

pub fn hash_bytes(data: &[u8], hash_type: u8) -> Result<u64> {
    match hash_type {
        1 => Ok(prefix(&Sha512::digest(data))),
        2 => Ok(prefix(&Sha256::digest(data))),
        3 => Ok(hkdf(data)),
        4 => Ok(prefix(blake3::hash(data).as_bytes())),
        _ => Err(Error::new(Code::UnsupportedHash, Stage::Parameters).values(4, hash_type as u64)),
    }
}

/// 对本地已有的完整展开分片和刚解压的分片使用相同的内容判定。
pub fn verify_chunk(chunk: &Chunk, hash_type: u8, data: &[u8]) -> Result<()> {
    let context = |e: Error| e.at_chunk(chunk.id);
    check_size(chunk.size, data.len(), Stage::Verify).map_err(context)?;
    chunk.verify(hash_bytes(data, hash_type).map_err(context)?)
}

pub fn restore(chunk: &Chunk, hash_type: u8, compressed: &[u8]) -> Result<Vec<u8>> {
    let context = |e: Error| e.at_chunk(chunk.id);
    check_size(chunk.compressed_size, compressed.len(), Stage::Fetch).map_err(context)?;
    if chunk.size > rman_core::MAX_CHUNK_SIZE {
        return Err(context(Error::new(Code::LimitExceeded, Stage::Decompress)));
    }
    let bytes = decompress(compressed, chunk.size).map_err(context)?;
    verify_chunk(chunk, hash_type, &bytes)?;
    Ok(bytes)
}

/// 摘要的输入固定为一个算法字节加有序的分片 ID。仅用于同算法内容判等。
pub fn file_digest(manifest: &Manifest, file: usize) -> Result<String> {
    let mut digest = blake3::Hasher::new();
    digest.update(&[manifest.hash_type(file)?]);
    for &index in &manifest.refs[manifest.files[file].refs.clone()] {
        digest.update(&manifest.chunks[index as usize].id.to_le_bytes());
    }
    Ok(digest.finalize().to_hex().to_string())
}

/// 仅用已记录的分片边界重新计算本地文件摘要。未知边界、长度变化或读失败均禁止清理。
pub fn check_file(path: &Path, sizes: &[u8], hash_type: u8, expected: &str) -> bool {
    if !sizes.len().is_multiple_of(4) || !(1..=4).contains(&hash_type) || expected.len() != 64 {
        return false;
    }
    let Ok(mut file) = File::open(path) else {
        return false;
    };
    let Ok(meta) = file.metadata() else {
        return false;
    };
    if !meta.is_file() {
        return false;
    }
    let mut digest = blake3::Hasher::new();
    digest.update(&[hash_type]);
    let mut buffer = Vec::new();
    let mut remaining = meta.len();
    for raw in sizes.as_chunks::<4>().0 {
        let size = u32::from_le_bytes(*raw);
        if size == 0 || size > rman_core::MAX_CHUNK_SIZE || u64::from(size) > remaining {
            return false;
        }
        remaining -= u64::from(size);
        buffer.resize(size as usize, 0);
        if file.read_exact(&mut buffer).is_err() {
            return false;
        }
        let Ok(id) = hash_bytes(&buffer, hash_type) else {
            return false;
        };
        digest.update(&id.to_le_bytes());
    }
    remaining == 0
        && matches!(file.read(&mut [0]), Ok(0))
        && digest.finalize().to_hex().as_str() == expected
}
