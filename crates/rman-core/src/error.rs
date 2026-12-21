//! 跨宿主传递的失败信息。稳定名称用于判错，宿主按需翻译和补充操作上下文。

macro_rules! names {
    ($ty:ident { $($variant:ident => $value:literal),+ $(,)? }) => {
        #[derive(Clone, Copy, Debug, PartialEq, Eq)]
        #[repr(u32)]
        pub enum $ty { $($variant),+ }

        impl $ty {
            pub fn name(self) -> &'static str {
                match self { $(Self::$variant => $value),+ }
            }
        }
    };
}

names!(Stage {
    Header => "header",
    Decompress => "decompress",
    Parse => "parse",
    Index => "index",
    Parameters => "parameters",
    Plan => "plan",
    Fetch => "fetch",
    Verify => "verify",
    Read => "read",
    Write => "write",
    Open => "open",
});

names!(Code {
    Truncated => "truncated",
    InvalidMagic => "invalid_magic",
    UnsupportedVersion => "unsupported_version",
    UnsupportedFlags => "unsupported_flags",
    InvalidOffset => "invalid_offset",
    InvalidTable => "invalid_table",
    InvalidString => "invalid_string",
    InvalidDirectory => "invalid_directory",
    InvalidFile => "invalid_file",
    InvalidFlag => "invalid_flag",
    Duplicate => "duplicate",
    MissingChunk => "missing_chunk",
    MissingParameters => "missing_parameters",
    InvalidParameter => "invalid_parameter",
    UnsupportedHash => "unsupported_hash",
    InvalidRange => "invalid_range",
    OutOfBounds => "out_of_bounds",
    Overflow => "overflow",
    LimitExceeded => "limit_exceeded",
    DecompressionFailed => "decompression_failed",
    SizeMismatch => "size_mismatch",
    ShortRead => "short_read",
    HashMismatch => "hash_mismatch",
    Io => "io",
    Cancelled => "cancelled",
    VersionMismatch => "version_mismatch",
});

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Error {
    pub code: Code,
    pub stage: Stage,
    pub expected: Option<u64>,
    pub actual: Option<u64>,
    pub chunk_id: Option<u64>,
    pub bundle_id: Option<u64>,
    pub file: Option<u32>,
}

impl Error {
    pub const fn new(code: Code, stage: Stage) -> Self {
        Self {
            code,
            stage,
            expected: None,
            actual: None,
            chunk_id: None,
            bundle_id: None,
            file: None,
        }
    }

    pub fn values(mut self, expected: u64, actual: u64) -> Self {
        self.expected = Some(expected);
        self.actual = Some(actual);
        self
    }

    pub fn at_file(mut self, file: usize) -> Self {
        self.file = file.try_into().ok();
        self
    }

    pub fn at_chunk(mut self, id: u64) -> Self {
        self.chunk_id = Some(id);
        self
    }

    pub fn at_bundle(mut self, id: u64) -> Self {
        self.bundle_id = Some(id);
        self
    }

    pub fn retryable(&self) -> bool {
        matches!(
            self.code,
            Code::ShortRead | Code::HashMismatch | Code::DecompressionFailed
        ) || (self.code == Code::SizeMismatch && self.stage == Stage::Decompress)
    }
}

pub type Result<T> = std::result::Result<T, Error>;
