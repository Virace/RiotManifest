//! 不依赖 I/O 的 RMAN 索引、范围规划和校验规则。所有区间均为左闭右开。

mod error;
mod flat;
mod index;
mod plan;

pub use error::{Code, Error, Result, Stage};
pub use index::{Bundle, Chunk, File, Manifest};
pub use plan::{Part, Plan, ReadBatch, ReadBudget, TransferLimits};

/// 仅传回阶段与计量值。计时由原生执行层或浏览器宿主负责，操作标识由发起者关联。
#[derive(Debug, Clone, Copy)]
pub struct Diagnostic {
    pub stage: Stage,
    pub elapsed: core::time::Duration,
    pub input_bytes: usize,
}

/// 限制单次外部输入引起的分配，检查在解码之前执行。
pub const MAX_BODY_SIZE: u32 = 256 * 1024 * 1024;
pub const MAX_CHUNK_SIZE: u32 = 64 * 1024 * 1024;
const HEADER_SIZE: u32 = 28;
const ZSTD: u16 = 1 << 9;

#[derive(Debug, Clone, Copy)]
pub struct Header {
    pub id: u64,
    pub minor: u8,
    pub offset: u32,
    pub compressed_size: u32,
    pub size: u32,
}

impl Header {
    /// 只取声明的压缩正文，尾部签名不属于 Zstd 数据。
    pub fn parse(raw: &[u8]) -> Result<Self> {
        Self::parse_prefix(raw, raw.len())
    }

    /// Wasm 宿主仅传固定头部，避免把压缩正文复制到线性内存后再交回宿主。
    pub fn parse_prefix(raw: &[u8], total_len: usize) -> Result<Self> {
        let available_header = raw.len().min(total_len);
        if available_header < HEADER_SIZE as usize {
            return Err(Error::new(Code::Truncated, Stage::Header)
                .values(HEADER_SIZE as u64, available_header as u64));
        }
        if &raw[..4] != b"RMAN" {
            return Err(Error::new(Code::InvalidMagic, Stage::Header));
        }
        if raw[4] != 2 || raw[5] > 1 {
            return Err(Error::new(Code::UnsupportedVersion, Stage::Header)
                .values(0x201, u16::from_be_bytes([raw[4], raw[5]]) as u64));
        }
        let flags = u16::from_le_bytes([raw[6], raw[7]]);
        if flags & ZSTD == 0 {
            return Err(
                Error::new(Code::UnsupportedFlags, Stage::Header).values(ZSTD as u64, flags as u64)
            );
        }
        let offset = u32::from_le_bytes(raw[8..12].try_into().unwrap());
        if offset != HEADER_SIZE {
            return Err(Error::new(Code::InvalidOffset, Stage::Header)
                .values(HEADER_SIZE as u64, offset as u64));
        }
        let compressed_size = u32::from_le_bytes(raw[12..16].try_into().unwrap());
        let id = u64::from_le_bytes(raw[16..24].try_into().unwrap());
        let size = u32::from_le_bytes(raw[24..28].try_into().unwrap());
        let available = total_len - offset as usize;
        if compressed_size as usize > available {
            return Err(Error::new(Code::Truncated, Stage::Header)
                .values(compressed_size as u64, available as u64));
        }
        if size > MAX_BODY_SIZE {
            return Err(Error::new(Code::LimitExceeded, Stage::Header)
                .values(MAX_BODY_SIZE as u64, size as u64));
        }
        Ok(Self {
            id,
            minor: raw[5],
            offset,
            compressed_size,
            size,
        })
    }
}

/// 检验宿主交还的字节数，防止短读与展开长度错误在切片后被掩盖。
pub fn check_size(expected: u32, actual: usize, stage: Stage) -> Result<()> {
    if expected as usize == actual {
        return Ok(());
    }
    let code = if stage == Stage::Fetch {
        Code::ShortRead
    } else {
        Code::SizeMismatch
    };
    Err(Error::new(code, stage).values(expected as u64, actual as u64))
}

impl Chunk {
    pub fn verify(&self, actual: u64) -> Result<()> {
        if self.id == actual {
            Ok(())
        } else {
            Err(Error::new(Code::HashMismatch, Stage::Verify)
                .values(self.id, actual)
                .at_chunk(self.id))
        }
    }
}
