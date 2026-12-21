//! 对齐后的文件对在原生层一次比较。跨算法时是否比较标识由调用者明确选择。

use rayon::prelude::*;
use rman_core::{Code, Error, Manifest, Stage};

use crate::file_digest;

pub type Pair = (Option<usize>, Option<usize>);
// 两份清单可能有相同行号，跨版本失败还需保留实际来源。
type Comparison<T> = Result<T, (u64, Error)>;

pub struct Change {
    pub fields: Vec<&'static str>,
    pub skipped: bool,
    pub left_digest: Option<String>,
    pub right_digest: Option<String>,
}

fn compare_one(
    left: &Manifest,
    right: &Manifest,
    pair: Pair,
    strict: bool,
    include_unchanged: bool,
) -> Comparison<Change> {
    let old_error = |e| (left.header.id, e);
    let new_error = |e| (right.header.id, e);
    let mut fields = Vec::new();
    let mut skipped = false;
    if let (Some(a), Some(b)) = pair {
        let same_algorithm =
            left.hash_type(a).map_err(old_error)? == right.hash_type(b).map_err(new_error)?;
        let old = &left.files[a];
        let new = &right.files[b];
        if old.size != new.size {
            fields.push("size");
        }
        if old.link != new.link {
            fields.push("link");
        }
        if old.flags.len() != new.flags.len() || old.flags.iter().any(|v| !new.flags.contains(v)) {
            fields.push("flags");
        }
        skipped = !same_algorithm && !strict;
        if !same_algorithm && strict {
            fields.push("chunk_hash_types");
        }
        // 不同清单的索引号没有可比性。完整比较有序 ID，物理位置不参与判等。
        if !skipped {
            let before = left.refs[old.refs.clone()]
                .iter()
                .map(|&i| left.chunks[i as usize].id);
            let after = right.refs[new.refs.clone()]
                .iter()
                .map(|&i| right.chunks[i as usize].id);
            if !same_algorithm || before.ne(after) {
                fields.push("chunks");
            }
        }
        if fields.is_empty() && !include_unchanged {
            return Ok(Change {
                fields,
                skipped,
                left_digest: None,
                right_digest: None,
            });
        }
    } else if pair == (None, None) {
        return Err(old_error(Error::new(Code::InvalidFile, Stage::Index)));
    }

    let left_digest = pair
        .0
        .map(|i| file_digest(left, i))
        .transpose()
        .map_err(old_error)?;
    let right_digest = if fields.is_empty() && !skipped && pair.0.is_some() && pair.1.is_some() {
        left_digest.clone()
    } else {
        pair.1
            .map(|i| file_digest(right, i))
            .transpose()
            .map_err(new_error)?
    };
    Ok(Change {
        fields,
        skipped,
        left_digest,
        right_digest,
    })
}

pub fn compare(
    left: &Manifest,
    right: &Manifest,
    pairs: &[Pair],
    strict: bool,
    include_unchanged: bool,
) -> Comparison<Vec<Change>> {
    let compare = |&pair: &Pair| compare_one(left, right, pair, strict, include_unchanged);
    // 小范围查询不启动并行线程池。
    if pairs.len() < 128 {
        pairs.iter().map(compare).collect()
    } else {
        pairs.par_iter().map(compare).collect()
    }
}
