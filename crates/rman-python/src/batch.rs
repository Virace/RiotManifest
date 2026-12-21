//! 按文件提交、按网络作业执行的原生接口。分片和写入目标始终留在 Rust。

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;

use pyo3::prelude::*;
use pyo3::types::PyBytes;
use rman_native::batch::{self, Options};

use crate::{Index, to_py_error};

#[pyclass(frozen, module = "riotmanifest._native")]
#[derive(Default)]
struct VerifyProgress {
    inner: Arc<batch::VerifyProgress>,
}

#[pymethods]
impl VerifyProgress {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    #[getter]
    fn verified_bytes(&self) -> u64 {
        self.inner.verified_bytes()
    }

    #[getter]
    fn verified_files(&self) -> usize {
        self.inner.verified_files()
    }

    fn cancel(&self) {
        self.inner.cancel();
    }
}

type JobSummary = (u64, bool, Vec<(u64, u64)>, u64);

#[pyclass(module = "riotmanifest._native")]
struct BatchPlan {
    inner: batch::BatchPlan,
}

#[pymethods]
impl BatchPlan {
    #[new]
    #[pyo3(signature = (index, files, *, sources=None, gap_tolerance=32768, max_ranges_per_request=30, full_bundle_threshold=None, progress=None))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>,
        index: &Index,
        files: Vec<usize>,
        sources: Option<HashMap<usize, PathBuf>>,
        gap_tolerance: u64,
        max_ranges_per_request: usize,
        full_bundle_threshold: Option<f64>,
        progress: Option<&VerifyProgress>,
    ) -> PyResult<Self> {
        let manifest = Arc::clone(&index.inner);
        let counter = progress.map(|p| Arc::clone(&p.inner));
        let options = Options {
            gap_tolerance,
            max_ranges_per_request,
            full_bundle_threshold,
        };
        py.detach(|| {
            batch::BatchPlan::build(
                manifest,
                files,
                sources.unwrap_or_default(),
                options,
                counter,
            )
        })
        .map(|inner| Self { inner })
        .map_err(|e| index.error(e))
    }

    #[getter]
    fn job_count(&self) -> usize {
        self.inner.job_count()
    }

    #[getter]
    fn total_bytes(&self) -> u64 {
        self.inner.total_bytes
    }

    #[getter]
    fn useful_bytes(&self) -> u64 {
        self.inner.useful_bytes
    }

    #[getter]
    fn chunk_count(&self) -> usize {
        self.inner.chunk_count
    }

    #[getter]
    fn target_count(&self) -> usize {
        self.inner.target_count()
    }

    #[getter]
    fn reused_bytes(&self) -> u64 {
        self.inner.reused_bytes
    }

    #[getter]
    fn missing_bytes(&self) -> u64 {
        self.inner.missing_bytes
    }

    fn file_stats(&self) -> Vec<(usize, bool, u64, u64)> {
        self.inner.file_stats().collect()
    }

    fn job(&self, index: usize) -> PyResult<JobSummary> {
        let job = self.inner.job(index).map_err(to_py_error)?;
        Ok((
            job.bundle_id,
            job.full_bundle,
            job.ranges().collect(),
            job.total_bytes,
        ))
    }

    fn job_files(&self, py: Python<'_>, index: usize) -> PyResult<Vec<usize>> {
        py.detach(|| self.inner.job_files(index))
            .map_err(to_py_error)
    }

    fn prepare(&mut self, py: Python<'_>, staging: HashMap<usize, PathBuf>) -> PyResult<()> {
        py.detach(|| self.inner.prepare(staging))
            .map_err(to_py_error)
    }

    fn process(&self, py: Python<'_>, index: usize, payloads: Vec<Py<PyBytes>>) -> PyResult<u64> {
        // 持有不可变 bytes 的强引用直到原生任务结束，避免复制整份压缩响应。
        let slices: Vec<_> = payloads.iter().map(|data| data.as_bytes(py)).collect();
        py.detach(|| self.inner.process(index, &slices))
            .map_err(to_py_error)
    }
}

pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<VerifyProgress>()?;
    module.add_class::<BatchPlan>()
}
