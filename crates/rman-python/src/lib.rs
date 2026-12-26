//! RiotManifest 的原生 Python 绑定。

mod batch;

use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};
use rman_core::{Chunk, Code, Error, Manifest, ReadBudget, Stage, TransferLimits};
use std::path::PathBuf;
use std::sync::Arc;

#[pyclass(frozen, module = "riotmanifest._native")]
pub(crate) struct Index {
    pub(crate) inner: Arc<rman_core::Manifest>,
    diagnostics: Vec<rman_core::Diagnostic>,
}

/// 只在错误路径构造 Python 对象。正常路径无需持有 GIL 调用宿主回调。
pub(crate) fn to_py_error(error: Error) -> PyErr {
    contextual_error(error, None)
}

fn contextual_error(error: Error, manifest_id: Option<u64>) -> PyErr {
    Python::attach(|py| -> PyResult<PyErr> {
        let ty = py.import("riotmanifest.errors")?.getattr("ManifestError")?;
        let fields = PyDict::new(py);
        fields.set_item("retryable", error.retryable())?;
        for (key, value) in [
            ("manifest_id", manifest_id),
            ("expected", error.expected),
            ("actual", error.actual),
            ("chunk_id", error.chunk_id),
            ("bundle_id", error.bundle_id),
            ("file_index", error.file.map(u64::from)),
        ] {
            if let Some(value) = value {
                fields.set_item(key, value)?;
            }
        }
        let instance = ty.call((error.code.name(), error.stage.name()), Some(&fields))?;
        Ok(PyErr::from_value(instance))
    })
    .unwrap_or_else(|error| error)
}

impl Index {
    fn error(&self, error: Error) -> PyErr {
        contextual_error(error, Some(self.inner.header.id))
    }

    fn invalid_file(&self, index: usize) -> PyErr {
        self.error(Error::new(Code::InvalidFile, Stage::Index).at_file(index))
    }
}

type FileInfo = (
    String,
    u64,
    u64,
    Option<String>,
    Vec<String>,
    Option<u8>,
    usize,
    usize,
);
type ChunkInfo = (u64, u64, u64, u32, u32);
type SliceInfo = (u32, u32, u32, u64, ChunkInfo);
type BatchInfo = (usize, usize, u64, u64, u64, u64, bool);
type Difference = (Vec<&'static str>, bool, Option<String>, Option<String>);

fn chunk_info(manifest: &Manifest, chunk: &Chunk) -> ChunkInfo {
    (
        chunk.id,
        manifest.bundles[chunk.bundle as usize].id,
        chunk.offset,
        chunk.compressed_size,
        chunk.size,
    )
}

#[pymethods]
impl Index {
    #[new]
    #[pyo3(signature = (raw, *, expected_id=None, diagnostics=false))]
    fn new(
        py: Python<'_>,
        raw: &[u8],
        expected_id: Option<u64>,
        diagnostics: bool,
    ) -> PyResult<Self> {
        py.detach(|| rman_native::parse(raw, expected_id, diagnostics))
            .map(|(manifest, diagnostics)| Self {
                inner: Arc::new(manifest),
                diagnostics,
            })
            .map_err(to_py_error)
    }

    fn diagnostics(&self) -> Vec<(&'static str, f64, usize)> {
        self.diagnostics
            .iter()
            .map(|event| {
                (
                    event.stage.name(),
                    event.elapsed.as_secs_f64(),
                    event.input_bytes,
                )
            })
            .collect()
    }

    fn summary(&self) -> (u64, u8, usize, usize, usize, usize, usize) {
        let m = &self.inner;
        (
            m.header.id,
            m.header.minor,
            m.files.len(),
            m.bundles.len(),
            m.chunks.len(),
            m.unique_chunks,
            m.refs.len(),
        )
    }

    fn file_index(&self, name: &str) -> Option<usize> {
        self.inner.file_index(name)
    }

    fn file(&self, index: usize) -> PyResult<FileInfo> {
        let f = self
            .inner
            .files
            .get(index)
            .ok_or_else(|| self.invalid_file(index))?;
        Ok((
            f.name.clone(),
            f.id,
            f.size,
            f.link.clone(),
            f.flags.clone(),
            f.parameter,
            f.refs.start,
            f.refs.len(),
        ))
    }

    fn file_name(&self, index: usize) -> PyResult<&str> {
        self.inner
            .files
            .get(index)
            .map(|f| f.name.as_str())
            .ok_or_else(|| self.invalid_file(index))
    }

    fn hash_type(&self, index: usize) -> PyResult<u8> {
        self.inner.hash_type(index).map_err(|e| self.error(e))
    }

    fn digest(&self, py: Python<'_>, file: usize) -> PyResult<String> {
        py.detach(|| rman_native::file_digest(&self.inner, file))
            .map_err(|e| self.error(e))
    }

    fn compare(
        &self,
        py: Python<'_>,
        other: &Index,
        pairs: Vec<rman_native::diff::Pair>,
        strict: bool,
        include_unchanged: bool,
    ) -> PyResult<Vec<Difference>> {
        let changes = py
            .detach(|| {
                rman_native::diff::compare(
                    &self.inner,
                    &other.inner,
                    &pairs,
                    strict,
                    include_unchanged,
                )
            })
            .map_err(|(id, error)| contextual_error(error, Some(id)))?;
        Ok(changes
            .into_iter()
            .map(|c| (c.fields, c.skipped, c.left_digest, c.right_digest))
            .collect())
    }

    fn chunk_sizes<'py>(&self, py: Python<'py>, index: usize) -> PyResult<Bound<'py, PyBytes>> {
        let m = &self.inner;
        let file = m.files.get(index).ok_or_else(|| self.invalid_file(index))?;
        PyBytes::new_with(py, file.refs.len() * 4, |out| {
            for (slot, &i) in out
                .as_chunks_mut::<4>()
                .0
                .iter_mut()
                .zip(&m.refs[file.refs.clone()])
            {
                *slot = m.chunks[i as usize].size.to_le_bytes();
            }
            Ok(())
        })
    }

    fn bundle(&self, index: usize) -> PyResult<(u64, u64, usize, usize)> {
        let b = self
            .inner
            .bundles
            .get(index)
            .ok_or_else(|| pyo3::exceptions::PyIndexError::new_err(index))?;
        Ok((b.id, b.size, b.chunks.start, b.chunks.len()))
    }

    fn chunk(&self, index: usize, reference: bool) -> PyResult<ChunkInfo> {
        let bounds = || pyo3::exceptions::PyIndexError::new_err(index);
        let m = &self.inner;
        let i = if reference {
            *m.refs.get(index).ok_or_else(bounds)? as usize
        } else {
            index
        };
        m.chunks.get(i).map(|c| chunk_info(m, c)).ok_or_else(bounds)
    }

    fn locations(&self, py: Python<'_>, id: u64) -> Vec<ChunkInfo> {
        let m = &self.inner;
        py.detach(|| {
            m.chunks
                .iter()
                .filter(|c| c.id == id)
                .map(|c| chunk_info(m, c))
                .collect()
        })
    }

    fn plan(
        &self,
        py: Python<'_>,
        file: usize,
        ranges: Vec<(u64, u64)>,
    ) -> PyResult<(u8, Vec<SliceInfo>)> {
        let m = &self.inner;
        let plan = py
            .detach(|| m.plan(file, &ranges))
            .map_err(|e| self.error(e))?;
        let parts = plan
            .parts
            .iter()
            .map(|part| {
                (
                    part.request,
                    part.offset,
                    part.length,
                    part.output,
                    chunk_info(m, &m.chunks[part.chunk as usize]),
                )
            })
            .collect();
        Ok((plan.hash_type, parts))
    }

    fn plan_batches(
        &self,
        py: Python<'_>,
        requests: Vec<(usize, u64, u64)>,
        budget: (u64, u64, u64),
        gap_bytes: u32,
        max_expanded: u64,
    ) -> PyResult<Vec<BatchInfo>> {
        let limits = transfer_limits(gap_bytes, max_expanded);
        let (logical, expanded, compressed) = budget;
        let budget = ReadBudget {
            logical,
            expanded,
            compressed,
        };
        let batches = py
            .detach(|| self.inner.plan_batches(&requests, budget, limits))
            .map_err(|e| self.error(e))?;
        Ok(batches
            .into_iter()
            .map(|b| {
                (
                    b.start,
                    b.end,
                    b.logical,
                    b.expanded,
                    b.compressed,
                    b.transfer,
                    b.oversized,
                )
            })
            .collect())
    }
}

fn unpack_chunk(chunk: ChunkInfo) -> (Chunk, u64) {
    let (id, bundle_id, offset, compressed_size, size) = chunk;
    (
        Chunk {
            id,
            bundle: 0,
            offset,
            compressed_size,
            size,
        },
        bundle_id,
    )
}

/// 连续读取沿用原有的分批解压。启用跨间隙读取时，整段也受展开预算限制。
fn transfer_limits(gap_bytes: u32, max_expanded: u64) -> TransferLimits {
    TransferLimits {
        gap_bytes,
        max_span: 2 << 20,
        max_expanded: if gap_bytes == 0 {
            u64::MAX
        } else {
            max_expanded
        },
    }
}

#[pyfunction]
fn transfer_ends(chunks: Vec<ChunkInfo>, gap_bytes: u32, max_expanded: u64) -> Vec<usize> {
    let chunks = chunks.into_iter().map(|info| {
        let (chunk, bundle) = unpack_chunk(info);
        (bundle, chunk)
    });
    transfer_limits(gap_bytes, max_expanded).ends(chunks)
}

#[pyfunction]
fn verify_chunk(py: Python<'_>, chunk: ChunkInfo, hash_type: u8, data: &[u8]) -> PyResult<()> {
    let (chunk, bundle_id) = unpack_chunk(chunk);
    py.detach(|| rman_native::verify_chunk(&chunk, hash_type, data))
        .map_err(|error| to_py_error(error.at_bundle(bundle_id)))
}

#[pyfunction]
fn restore<'py>(
    py: Python<'py>,
    chunk: ChunkInfo,
    hash_type: u8,
    compressed: &[u8],
) -> PyResult<Bound<'py, PyBytes>> {
    let (chunk, bundle_id) = unpack_chunk(chunk);
    py.detach(|| rman_native::restore(&chunk, hash_type, compressed))
        .map(|data| PyBytes::new(py, &data))
        .map_err(|error| to_py_error(error.at_bundle(bundle_id)))
}

/// 直接借用合并响应。部分等待者取消后，仍用原始响应基址切片，只重试失败项。
#[pyfunction]
fn restore_many(
    py: Python<'_>,
    compressed: &[u8],
    base: u64,
    chunks: Vec<(ChunkInfo, u8)>,
) -> Vec<Py<PyAny>> {
    let results: Vec<_> = py.detach(|| {
        chunks
            .into_iter()
            .map(|(info, hash_type)| {
                let (chunk, bundle_id) = unpack_chunk(info);
                let part = chunk
                    .offset
                    .checked_sub(base)
                    .and_then(|n| usize::try_from(n).ok())
                    .and_then(|start| compressed.get(start..))
                    .unwrap_or_default();
                let len = part.len().min(chunk.compressed_size as usize);
                rman_native::restore(&chunk, hash_type, &part[..len])
                    .map_err(|error| error.at_bundle(bundle_id))
            })
            .collect()
    });
    results
        .into_iter()
        .map(|result| match result {
            Ok(data) => PyBytes::new(py, &data).unbind().into_any(),
            Err(error) => to_py_error(error).into_value(py).into_any(),
        })
        .collect()
}

#[pyfunction]
fn hash_bytes(py: Python<'_>, data: &[u8], hash_type: u8) -> PyResult<u64> {
    py.detach(|| rman_native::hash_bytes(data, hash_type))
        .map_err(to_py_error)
}

#[pyfunction]
fn check_file(py: Python<'_>, path: PathBuf, sizes: &[u8], hash_type: u8, digest: &str) -> bool {
    py.detach(|| rman_native::check_file(&path, sizes, hash_type, digest))
}

#[pymodule]
fn _native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<Index>()?;
    module.add_function(wrap_pyfunction!(transfer_ends, module)?)?;
    module.add_function(wrap_pyfunction!(verify_chunk, module)?)?;
    module.add_function(wrap_pyfunction!(restore, module)?)?;
    module.add_function(wrap_pyfunction!(restore_many, module)?)?;
    module.add_function(wrap_pyfunction!(hash_bytes, module)?)?;
    module.add_function(wrap_pyfunction!(check_file, module)?)?;
    module.add("CORE_VERSION", env!("CARGO_PKG_VERSION"))?;
    batch::register(module)
}
