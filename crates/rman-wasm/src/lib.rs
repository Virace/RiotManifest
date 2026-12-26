//! 每份清单独占一个 Wasm 实例，Web 宿主通过受限缓冲区与索引交换数据。
//!
//! 输入由宿主写入 reserve 返回的切片，调用后即失效。输出为小端 u64 序列，
//! 其中字符串用低 32 位地址和高 32 位长度借用索引，下一次调用前必须读完。
//! 宿主永远不向 Rust 传指针，也无需维护分配和释放的配对关系。

use rman_core::{Error, Header, Manifest, ReadBudget, TransferLimits};
use std::cell::RefCell;

// 每个 Worker 独立实例化模块。共享线性内存时不能使用单线程分配器。
#[cfg(all(target_arch = "wasm32", not(target_feature = "atomics")))]
#[global_allocator]
static ALLOCATOR: talc::wasm::WasmDynamicTalc = talc::wasm::new_wasm_dynamic_allocator();

#[derive(Default)]
struct State {
    input: Vec<u8>,
    output: Vec<u64>,
    header: Option<Header>,
    manifest: Option<Manifest>,
}

thread_local! {
    static STATE: RefCell<State> = RefCell::default();
}

fn string(value: &str) -> u64 {
    (value.len() as u64) << 32 | value.as_ptr() as usize as u64
}

/// 保留完整的可选字段，即使实际值恰好是零或 u64::MAX 也不与缺失值混淆。
fn failure(out: &mut Vec<u64>, error: Error) -> i32 {
    let mask = u64::from(error.retryable())
        | (u64::from(error.expected.is_some()) << 1)
        | (u64::from(error.actual.is_some()) << 2)
        | (u64::from(error.chunk_id.is_some()) << 3)
        | (u64::from(error.bundle_id.is_some()) << 4)
        | (u64::from(error.file.is_some()) << 5);
    out.extend_from_slice(&[
        string(error.code.name()),
        string(error.stage.name()),
        mask,
        error.expected.unwrap_or_default(),
        error.actual.unwrap_or_default(),
        error.chunk_id.unwrap_or_default(),
        error.bundle_id.unwrap_or_default(),
        u64::from(error.file.unwrap_or_default()),
    ]);
    -1
}

/// 只有内部宿主按顺序调用。-1 表示核心错误，-2 表示绑定协议错误。
fn query(run: impl FnOnce(&mut State) -> i32) -> i32 {
    STATE.with_borrow_mut(|state| {
        state.output.clear();
        run(state)
    })
}

#[unsafe(no_mangle)]
pub extern "C" fn reserve(len: usize) -> *mut u8 {
    STATE.with_borrow_mut(|state| {
        state.input.clear();
        if state.input.try_reserve_exact(len).is_err() {
            return std::ptr::null_mut();
        }
        state.input.resize(len, 0);
        state.input.as_mut_ptr()
    })
}

#[unsafe(no_mangle)]
pub extern "C" fn output() -> *const u64 {
    STATE.with_borrow(|state| state.output.as_ptr())
}

#[unsafe(no_mangle)]
pub extern "C" fn header(total_len: usize) -> i32 {
    query(
        |state| match Header::parse_prefix(&state.input, total_len) {
            Ok(header) => {
                state.header = Some(header);
                state.output.extend_from_slice(&[
                    header.id,
                    u64::from(header.minor),
                    u64::from(header.offset),
                    u64::from(header.compressed_size),
                    u64::from(header.size),
                ]);
                0
            }
            Err(error) => failure(&mut state.output, error),
        },
    )
}

#[unsafe(no_mangle)]
pub extern "C" fn parse() -> i32 {
    query(|state| {
        let Some(header) = state.header.take() else {
            return -2;
        };
        // 展开数据只在建索引时使用，之后让分配器复用这块内存。
        match Manifest::parse(header, &std::mem::take(&mut state.input)) {
            Ok(index) => {
                state.output.extend_from_slice(&[
                    index.files.len() as u64,
                    index.bundles.len() as u64,
                    index.chunks.len() as u64,
                    index.refs.len() as u64,
                    index.unique_chunks as u64,
                ]);
                state.manifest = Some(index);
                0
            }
            Err(error) => failure(&mut state.output, error),
        }
    })
}

#[unsafe(no_mangle)]
pub extern "C" fn lookup() -> i32 {
    STATE.with_borrow(|state| {
        std::str::from_utf8(&state.input)
            .ok()
            .and_then(|name| state.manifest.as_ref()?.file_index(name))
            .map_or(-1, |i| i as i32)
    })
}

#[unsafe(no_mangle)]
pub extern "C" fn file(index: usize) -> i32 {
    query(|state| {
        let Some(manifest) = &state.manifest else {
            return -2;
        };
        let Some(file) = manifest.files.get(index) else {
            return -2;
        };
        state.output.extend_from_slice(&[
            file.id,
            file.size,
            string(&file.name),
            file.link.as_deref().map_or(0, string),
            file.parameter.map_or(0, |n| u64::from(n) + 1),
            u64::from(manifest.hash_type(index).unwrap_or_default()),
            file.refs.len() as u64,
        ]);
        state.output.extend(file.flags.iter().map(|s| string(s)));
        file.flags.len() as i32
    })
}

#[unsafe(no_mangle)]
pub extern "C" fn plan(index: usize) -> i32 {
    query(|state| {
        let Some(manifest) = &state.manifest else {
            return -2;
        };
        let (pairs, remainder) = state.input.as_chunks::<16>();
        if index >= manifest.files.len() || !remainder.is_empty() {
            return -2;
        }
        // 逐段解析字节，避免把 JS 写入的缓冲区强转为依赖宿主对齐的 Rust 元组。
        let ranges: Vec<_> = pairs
            .iter()
            .map(|pair| {
                (
                    u64::from_le_bytes(pair[..8].try_into().unwrap()),
                    u64::from_le_bytes(pair[8..].try_into().unwrap()),
                )
            })
            .collect();
        let plan = match manifest.plan(index, &ranges) {
            Ok(value) => value,
            Err(error) => return failure(&mut state.output, error),
        };
        state.output.reserve(1 + plan.parts.len() * 10);
        state.output.push(u64::from(plan.hash_type));
        for part in &plan.parts {
            let chunk = &manifest.chunks[part.chunk as usize];
            let bundle = &manifest.bundles[chunk.bundle as usize];
            state.output.extend_from_slice(&[
                u64::from(part.request),
                part.output,
                u64::from(part.offset),
                u64::from(part.length),
                chunk.id,
                bundle.id,
                chunk.offset,
                u64::from(chunk.compressed_size),
                u64::from(chunk.size),
                u64::from(part.chunk),
            ]);
        }
        plan.parts.len() as i32
    })
}

fn transfer_limits(gap_bytes: u32) -> TransferLimits {
    TransferLimits {
        gap_bytes,
        max_span: 1 << 20,
        max_expanded: 4 << 20,
    }
}

/// 每行依次为文件序号、偏移和长度，文件大小与分片身份均由核心核对。
#[unsafe(no_mangle)]
pub extern "C" fn plan_batches(
    logical: u64,
    expanded: u64,
    compressed: u64,
    gap_bytes: u32,
) -> i32 {
    query(|state| {
        let Some(manifest) = &state.manifest else {
            return -2;
        };
        let (rows, remainder) = state.input.as_chunks::<20>();
        if !remainder.is_empty() {
            return -2;
        }
        let requests: Vec<_> = rows
            .iter()
            .map(|row| {
                (
                    u32::from_le_bytes(row[..4].try_into().unwrap()) as usize,
                    u64::from_le_bytes(row[4..12].try_into().unwrap()),
                    u64::from_le_bytes(row[12..].try_into().unwrap()),
                )
            })
            .collect();
        let budget = ReadBudget {
            logical,
            expanded,
            compressed,
        };
        let batches = match manifest.plan_batches(&requests, budget, transfer_limits(gap_bytes)) {
            Ok(value) => value,
            Err(error) => return failure(&mut state.output, error),
        };
        state.output.reserve(batches.len() * 7);
        for batch in &batches {
            state.output.extend_from_slice(&[
                batch.start as u64,
                batch.end as u64,
                batch.logical,
                batch.expanded,
                batch.compressed,
                batch.transfer,
                u64::from(batch.oversized),
            ]);
        }
        batches.len() as i32
    })
}

/// 宿主只传按物理位置排序的分片序号，长度和偏移取自当前清单。
#[unsafe(no_mangle)]
pub extern "C" fn transfer_ends(gap_bytes: u32) -> i32 {
    query(|state| {
        let Some(manifest) = &state.manifest else {
            return -2;
        };
        let (rows, remainder) = state.input.as_chunks::<4>();
        let indices = rows.iter().map(|row| u32::from_le_bytes(*row) as usize);
        if !remainder.is_empty() || indices.clone().any(|i| i >= manifest.chunks.len()) {
            return -2;
        }
        let chunks = indices.map(|i| {
            let chunk = manifest.chunks[i];
            (u64::from(chunk.bundle), chunk)
        });
        let ends = transfer_limits(gap_bytes).ends(chunks);
        state.output.extend(ends.into_iter().map(|n| n as u64));
        state.output.len() as i32
    })
}

/// 只接受宿主计算的摘要，预期值必须取自当前实例的原始索引。
#[unsafe(no_mangle)]
pub extern "C" fn verify(index: usize, actual: u64) -> i32 {
    query(|state| {
        let Some(chunk) = state.manifest.as_ref().and_then(|m| m.chunks.get(index)) else {
            return -2;
        };
        match chunk.verify(actual) {
            Ok(()) => 0,
            Err(error) => failure(&mut state.output, error),
        }
    })
}
