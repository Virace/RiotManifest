//! 只读 FlatBuffers 表。先界定 vtable、对象和向量的切片，再按字段号读取。
//! 同一清单中的表也可能采用不同布局，不能按第一行推断后续行的字段位置。

use crate::{Code, Error, Result, Stage};

const BAD_OFFSET: Error = Error::new(Code::InvalidOffset, Stage::Parse);
const BAD_TABLE: Error = Error::new(Code::InvalidTable, Stage::Parse);
const BAD_STRING: Error = Error::new(Code::InvalidString, Stage::Parse);

#[inline]
fn word(bytes: &[u8], at: usize) -> Result<u32> {
    bytes
        .get(at..)
        .and_then(|tail| tail.first_chunk())
        .map(|b| u32::from_le_bytes(*b))
        .ok_or(BAD_OFFSET)
}

#[inline]
fn target(bytes: &[u8], at: usize) -> Result<usize> {
    let delta = word(bytes, at)? as usize;
    if delta < 4 || delta > bytes.len() - at {
        return Err(BAD_OFFSET);
    }
    Ok(at + delta)
}

#[derive(Clone, Copy)]
pub struct Table<'a> {
    bytes: &'a [u8],
    start: usize,
    object: &'a [u8],
    fields: &'a [u8],
}

impl<'a> Table<'a> {
    pub fn root(bytes: &'a [u8]) -> Result<Self> {
        Self::at(bytes, target(bytes, 0)?)
    }

    #[inline]
    fn at(bytes: &'a [u8], start: usize) -> Result<Self> {
        // vtable 可在对象前后复用，偏移是有符号数，必须在减法前扩宽。
        let delta = word(bytes, start)? as i32;
        let pos = (start as i64 - i64::from(delta)) as usize;
        let v = bytes.get(pos..).ok_or(BAD_OFFSET)?;
        let sizes = v.first_chunk::<4>().ok_or(BAD_TABLE)?;
        let len = u16::from_le_bytes([sizes[0], sizes[1]]) as usize;
        let size = u16::from_le_bytes([sizes[2], sizes[3]]) as usize;
        if delta == 0 || len < 4 || len & 1 != 0 || size < 4 {
            return Err(BAD_TABLE);
        }
        let fields = v.get(4..len).ok_or(BAD_TABLE)?;
        let object = bytes[start..].get(..size).ok_or(BAD_TABLE)?;
        Ok(Self {
            bytes,
            start,
            object,
            fields,
        })
    }

    #[inline]
    fn position(self, index: usize) -> Result<Option<usize>> {
        let Some(pair) = self.fields.get(2 * index..2 * index + 2) else {
            return Ok(None);
        };
        match u16::from_le_bytes([pair[0], pair[1]]) as usize {
            0 => Ok(None),
            position if (4..self.object.len()).contains(&position) => Ok(Some(position)),
            _ => Err(BAD_TABLE),
        }
    }

    #[inline]
    pub fn scalar<const N: usize>(self, index: usize) -> Result<Option<[u8; N]>> {
        let Some(pos) = self.position(index)? else {
            return Ok(None);
        };
        Ok(Some(
            *self.object[pos..].first_chunk::<N>().ok_or(BAD_TABLE)?,
        ))
    }

    #[inline]
    pub fn u64(self, index: usize) -> Result<u64> {
        Ok(u64::from_le_bytes(self.scalar(index)?.unwrap_or_default()))
    }

    #[inline]
    pub fn u32(self, index: usize) -> Result<u32> {
        Ok(u32::from_le_bytes(self.scalar(index)?.unwrap_or_default()))
    }

    pub fn byte(self, index: usize) -> Result<Option<u8>> {
        Ok(self.scalar::<1>(index)?.map(|[v]| v))
    }

    fn vector(self, index: usize, width: usize) -> Result<Option<(usize, &'a [u8])>> {
        let Some(pos) = self.position(index)? else {
            return Ok(None);
        };
        if self.object.len() - pos < 4 {
            return Err(BAD_TABLE);
        }
        let v = target(self.bytes, self.start + pos)?;
        let count = word(self.bytes, v)? as usize;
        let len = count.checked_mul(width).ok_or(BAD_OFFSET)?;
        let data = self.bytes[v + 4..].get(..len).ok_or(BAD_OFFSET)?;
        Ok(Some((v + 4, data)))
    }

    pub fn text(self, index: usize) -> Result<Option<&'a str>> {
        let Some((start, data)) = self.vector(index, 1)? else {
            return Ok(None);
        };
        if self.bytes.get(start + data.len()) != Some(&0) {
            return Err(BAD_STRING);
        }
        std::str::from_utf8(data).map(Some).map_err(|_| BAD_STRING)
    }

    pub fn ids(self, index: usize) -> Result<impl ExactSizeIterator<Item = u64> + 'a> {
        let bytes = self
            .vector(index, 8)?
            .map(|(_, data)| data)
            .unwrap_or_default();
        Ok(bytes
            .as_chunks::<8>()
            .0
            .iter()
            .map(|cell| u64::from_le_bytes(*cell)))
    }

    pub fn tables(self, index: usize) -> Result<impl ExactSizeIterator<Item = Result<Self>> + 'a> {
        let (start, values) = self.vector(index, 4)?.unwrap_or_default();
        Ok((0..values.len() / 4)
            .map(move |i| Self::at(self.bytes, target(self.bytes, start + i * 4)?)))
    }
}
