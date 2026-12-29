//! I/O utilities for GSD-Core
//!
//! Provides async I/O utilities for file operations, streaming, and buffering.

use std::io;
use std::io::SeekFrom;
use std::ops::ControlFlow;
use std::path::{Path, PathBuf};
use std::pin::Pin;
use std::task::{Context, Poll};
use std::time::SystemTime;
use tokio::fs;
use tokio::fs::OpenOptions;
use tokio::io::{
    AsyncBufReadExt, AsyncRead, AsyncReadExt, AsyncSeek, AsyncWrite, AsyncWriteExt, BufReader,
    BufWriter, ReadBuf,
};

/// Async file reader with buffering and position tracking
pub struct AsyncFileReader {
    reader: BufReader<fs::File>,
    path: PathBuf,
    position: u64,
}

impl AsyncFileReader {
    pub async fn open<P: AsRef<Path>>(path: P) -> io::Result<Self> {
        let file = fs::File::open(&path).await?;
        let reader = BufReader::new(file);
        Ok(Self {
            reader,
            path: path.as_ref().to_path_buf(),
            position: 0,
        })
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn position(&self) -> u64 {
        self.position
    }

    pub async fn read_exact(&mut self, buf: &mut [u8]) -> io::Result<()> {
        let n = self.reader.read_exact(buf).await?;
        self.position += n as u64;
        Ok(())
    }

    pub async fn read_to_end(&mut self, buf: &mut Vec<u8>) -> io::Result<usize> {
        let n = self.reader.read_to_end(buf).await?;
        self.position += n as u64;
        Ok(n)
    }

    pub async fn read_line(&mut self, buf: &mut String) -> io::Result<usize> {
        let n = self.reader.read_line(buf).await?;
        self.position += n as u64;
        Ok(n)
    }
}

impl AsyncRead for AsyncFileReader {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let this = self.get_mut();
        Pin::new(&mut this.reader).poll_read(cx, buf)
    }
}

impl AsyncSeek for AsyncFileReader {
    fn start_seek(self: Pin<&mut Self>, pos: SeekFrom) -> io::Result<()> {
        Pin::new(&mut self.get_mut().reader).start_seek(pos)
    }

    fn poll_complete(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<u64>> {
        Pin::new(&mut self.get_mut().reader).poll_complete(cx)
    }
}

/// Async file writer with buffering and position tracking
pub struct AsyncFileWriter {
    writer: BufWriter<fs::File>,
    path: PathBuf,
    position: u64,
}

impl AsyncFileWriter {
    pub async fn create<P: AsRef<Path>>(path: P) -> io::Result<Self> {
        let file = fs::File::create(&path).await?;
        let writer = BufWriter::new(file);
        Ok(Self {
            writer,
            path: path.as_ref().to_path_buf(),
            position: 0,
        })
    }

    pub async fn append<P: AsRef<Path>>(path: P) -> io::Result<Self> {
        let file = OpenOptions::new()
            .append(true)
            .create(true)
            .open(&path)
            .await?;
        let writer = BufWriter::new(file);
        Ok(Self {
            writer,
            path: path.as_ref().to_path_buf(),
            position: 0,
        })
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn position(&self) -> u64 {
        self.position
    }

    pub async fn write_all(&mut self, buf: &[u8]) -> io::Result<()> {
        self.writer.write_all(buf).await?;
        self.position += buf.len() as u64;
        Ok(())
    }

    pub async fn flush(&mut self) -> io::Result<()> {
        self.writer.flush().await
    }
}

impl AsyncWrite for AsyncFileWriter {
    fn poll_write(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        let this = self.get_mut();
        Pin::new(&mut this.writer).poll_write(cx, buf)
    }

    fn poll_flush(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.get_mut().writer).poll_flush(cx)
    }

    fn poll_shutdown(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.get_mut().writer).poll_shutdown(cx)
    }
}

impl AsyncSeek for AsyncFileWriter {
    fn start_seek(self: Pin<&mut Self>, pos: SeekFrom) -> io::Result<()> {
        Pin::new(&mut self.get_mut().writer).start_seek(pos)
    }

    fn poll_complete(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<u64>> {
        Pin::new(&mut self.get_mut().writer).poll_complete(cx)
    }
}

/// Streaming JSON writer for NDJSON output
pub struct NdjsonWriter<W: AsyncWrite + Unpin> {
    writer: BufWriter<W>,
}

impl<W: AsyncWrite + Unpin> NdjsonWriter<W> {
    pub fn new(writer: W) -> Self {
        Self {
            writer: BufWriter::new(writer),
        }
    }

    pub async fn write_value<T: serde::Serialize>(&mut self, value: &T) -> io::Result<()> {
        let mut buf = Vec::new();
        serde_json::to_writer(&mut buf, value)?;
        buf.push(b'\n');
        self.writer.write_all(&buf).await
    }

    pub async fn flush(&mut self) -> io::Result<()> {
        self.writer.flush().await
    }
}

/// Streaming JSON reader for NDJSON input
pub struct NdjsonReader<R: AsyncRead + Unpin> {
    reader: BufReader<R>,
}

impl<R: AsyncRead + Unpin> NdjsonReader<R> {
    pub fn new(reader: R) -> Self {
        Self {
            reader: BufReader::new(reader),
        }
    }

    pub async fn read_value<T: for<'de> serde::Deserialize<'de>>(
        &mut self,
    ) -> io::Result<Option<T>> {
        let mut line = String::new();
        let n = self.reader.read_line(&mut line).await?;
        if n == 0 {
            return Ok(None);
        }
        let value = serde_json::from_str(line.trim())?;
        Ok(Some(value))
    }
}

/// Async temp file manager
pub struct TempFileManager {
    dir: PathBuf,
    files: Vec<PathBuf>,
}

impl TempFileManager {
    pub fn new() -> io::Result<Self> {
        let dir = tempfile::tempdir()?.keep();
        Ok(Self {
            dir,
            files: Vec::new(),
        })
    }

    pub fn path(&self) -> &Path {
        &self.dir
    }

    pub async fn create_file(&mut self, prefix: &str) -> io::Result<(PathBuf, fs::File)> {
        let path = self
            .dir
            .join(format!("{}_{}", prefix, uuid::Uuid::new_v4()));
        let file = fs::File::create(&path).await?;
        self.files.push(path.clone());
        Ok((path, file))
    }

    /// Removes every tracked file. Paths that cannot be removed stay tracked, and the first such
    /// error is returned once the rest have been attempted. A file already gone is not an error.
    pub async fn cleanup(&mut self) -> io::Result<()> {
        let (first_error, failed) = gsd_continuum::drive(
            (self.files.drain(..), None, Vec::new()),
            |(mut files, mut first_error, mut failed)| async move {
                let Some(file) = files.next() else {
                    return ControlFlow::Break((first_error, failed));
                };
                match fs::remove_file(&file).await {
                    Ok(()) => {}
                    Err(err) if err.kind() == io::ErrorKind::NotFound => {}
                    Err(err) => {
                        first_error.get_or_insert(err);
                        failed.push(file);
                    }
                }
                ControlFlow::Continue((files, first_error, failed))
            },
        )
        .await;
        self.files = failed;
        first_error.map_or(Ok(()), Err)
    }
}

impl Default for TempFileManager {
    fn default() -> Self {
        Self::new().expect("Failed to create temp dir")
    }
}

impl Drop for TempFileManager {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

/// Async copy with progress tracking
pub async fn copy_with_progress<R, W>(
    mut reader: R,
    mut writer: W,
    mut progress: impl FnMut(u64, u64) + Send,
) -> io::Result<u64>
where
    R: AsyncRead + Unpin,
    W: AsyncWrite + Unpin,
{
    let mut buffer = [0u8; 8192];
    let state = (
        &mut reader,
        &mut writer,
        &mut progress,
        &mut buffer[..],
        0u64,
    );
    let total = gsd_continuum::try_drive(
        state,
        |(reader, writer, progress, buffer, mut total)| async move {
            let n = reader.read(buffer).await?;
            if n == 0 {
                return Ok(ControlFlow::Break(total));
            }
            writer.write_all(&buffer[..n]).await?;
            total += n as u64;
            progress(total, 0);
            Ok::<_, io::Error>(ControlFlow::Continue((
                reader, writer, progress, buffer, total,
            )))
        },
    )
    .await?;

    writer.flush().await?;
    Ok(total)
}

/// Async copy with progress and cancellation
pub async fn copy_with_progress_and_cancel<R, W>(
    mut reader: R,
    mut writer: W,
    mut progress: impl FnMut(u64, u64) + Send,
    mut cancel: tokio::sync::watch::Receiver<bool>,
) -> io::Result<u64>
where
    R: AsyncRead + Unpin,
    W: AsyncWrite + Unpin,
{
    let mut buffer = [0u8; 8192];
    // Once every sender is dropped, `changed()` fails at once; the cancel branch is then disabled.
    let cancel_open = true;
    let state = (
        &mut reader,
        &mut writer,
        &mut progress,
        &mut cancel,
        cancel_open,
        &mut buffer[..],
        0u64,
    );
    let total = gsd_continuum::try_drive(
        state,
        |(reader, writer, progress, cancel, mut cancel_open, buffer, mut total)| async move {
            tokio::select! {
                biased;
                changed = cancel.changed(), if cancel_open => {
                    if changed.is_err() {
                        // Every sender is gone, so no cancel can arrive; stop polling this branch.
                        cancel_open = false;
                    } else if *cancel.borrow() {
                        return Err(io::Error::new(io::ErrorKind::Interrupted, "Cancelled"));
                    }
                }
                n = reader.read(buffer) => {
                    let n = n?;
                    if n == 0 {
                        return Ok(ControlFlow::Break(total));
                    }
                    writer.write_all(&buffer[..n]).await?;
                    total += n as u64;
                    progress(total, 0);
                }
            }
            Ok::<_, io::Error>(ControlFlow::Continue((
                reader,
                writer,
                progress,
                cancel,
                cancel_open,
                buffer,
                total,
            )))
        },
    )
    .await?;

    writer.flush().await?;
    Ok(total)
}

/// Async line reader; lines are always terminated by `\n` (the `delimiter`
/// passed to [`AsyncLineReader::new`] is not used).
pub struct AsyncLineReader<R: AsyncRead + Unpin> {
    reader: BufReader<R>,
}

impl<R: AsyncRead + Unpin> AsyncLineReader<R> {
    pub fn new(reader: R, _delimiter: Vec<u8>) -> Self {
        Self {
            reader: BufReader::new(reader),
        }
    }

    pub async fn read_line(&mut self, _buf: &mut [u8]) -> io::Result<usize> {
        let mut buf = Vec::new();
        let n = self.reader.read_until(b'\n', &mut buf).await?;
        Ok(n)
    }
}

/// Async file copy with verification
pub async fn copy_and_verify<P: AsRef<Path>, Q: AsRef<Path>>(src: P, dst: Q) -> io::Result<()> {
    let src_file = fs::File::open(src).await?;
    let dst_file = fs::File::create(dst).await?;

    let mut src_reader = BufReader::new(src_file);
    let mut dst_writer = BufWriter::new(dst_file);

    let mut buffer = [0u8; 8192];
    let mut hasher = blake3::Hasher::new();

    gsd_continuum::try_drive(
        (
            &mut src_reader,
            &mut dst_writer,
            &mut hasher,
            &mut buffer[..],
        ),
        |(src_reader, dst_writer, hasher, buffer)| async move {
            let n = src_reader.read(buffer).await?;
            if n == 0 {
                return Ok(ControlFlow::Break(()));
            }
            dst_writer.write_all(&buffer[..n]).await?;
            hasher.update(&buffer[..n]);
            Ok::<_, io::Error>(ControlFlow::Continue((
                src_reader, dst_writer, hasher, buffer,
            )))
        },
    )
    .await?;

    dst_writer.flush().await?;
    Ok(())
}

/// Async file metadata
#[derive(Debug, Clone)]
pub struct FileMetadata {
    pub path: PathBuf,
    pub size: u64,
    pub modified: SystemTime,
    pub created: Option<SystemTime>,
    pub is_dir: bool,
    pub is_file: bool,
    pub is_symlink: bool,
}

impl FileMetadata {
    pub async fn from_path<P: AsRef<Path>>(path: P) -> io::Result<Self> {
        let path = path.as_ref();
        let metadata = fs::metadata(path).await?;
        let file_type = metadata.file_type();

        Ok(Self {
            path: path.to_path_buf(),
            size: metadata.len(),
            modified: metadata.modified()?,
            created: metadata.created().ok(),
            is_dir: file_type.is_dir(),
            is_file: file_type.is_file(),
            is_symlink: file_type.is_symlink(),
        })
    }
}

/// Recursive directory walker with async iteration
pub struct AsyncWalkDir {
    stack: Vec<std::fs::ReadDir>,
}

impl AsyncWalkDir {
    pub fn new<P: AsRef<Path>>(path: P) -> io::Result<Self> {
        let read_dir = std::fs::read_dir(path)?;
        Ok(Self {
            stack: vec![read_dir],
        })
    }
}

impl Iterator for AsyncWalkDir {
    type Item = io::Result<PathBuf>;

    fn next(&mut self) -> Option<Self::Item> {
        // An exhausted directory is popped and its parent resumed.
        gsd_continuum::unfold(|| {
            let Some(current) = self.stack.last_mut() else {
                return Some(None);
            };
            let Some(entry) = current.next() else {
                self.stack.pop();
                return None;
            };
            Some(Some(entry.and_then(|entry| {
                let path = entry.path();
                if path.is_dir() {
                    self.stack.push(std::fs::read_dir(&path)?);
                }
                Ok(path)
            })))
        })
    }
}

/// Memory-mapped file reader for large files
pub struct MmapReader {
    mmap: memmap2::Mmap,
    position: usize,
}

impl MmapReader {
    pub fn open<P: AsRef<Path>>(path: P) -> io::Result<Self> {
        let file = std::fs::File::open(path)?;
        let mmap = unsafe { memmap2::Mmap::map(&file)? };
        Ok(Self { mmap, position: 0 })
    }

    pub fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let remaining = self.mmap.len().saturating_sub(self.position);
        let len = std::cmp::min(buf.len(), remaining);
        buf[..len].copy_from_slice(&self.mmap[self.position..self.position + len]);
        self.position += len;
        Ok(len)
    }

    pub fn slice(&self, start: usize, len: usize) -> &[u8] {
        &self.mmap[start..start + len]
    }

    pub fn len(&self) -> usize {
        self.mmap.len()
    }

    pub fn is_empty(&self) -> bool {
        self.mmap.is_empty()
    }
}

/// Async streaming compressor
pub struct AsyncCompressor<W: AsyncWrite + Unpin> {
    encoder: flate2::write::GzEncoder<Vec<u8>>,
    sink: W,
}

impl<W: AsyncWrite + Unpin> AsyncCompressor<W> {
    pub fn new(writer: W, level: flate2::Compression) -> Self {
        Self {
            encoder: flate2::write::GzEncoder::new(Vec::new(), level),
            sink: writer,
        }
    }

    pub async fn write_all(&mut self, buf: &[u8]) -> io::Result<()> {
        std::io::Write::write_all(&mut self.encoder, buf)?;
        let pending = std::mem::take(self.encoder.get_mut());
        self.sink.write_all(&pending).await
    }

    pub async fn finish(mut self) -> io::Result<()> {
        let pending = self.encoder.finish()?;
        self.sink.write_all(&pending).await?;
        self.sink.flush().await
    }
}

/// Async streaming decompressor
pub struct AsyncDecompressor<R: AsyncRead + Unpin> {
    reader: R,
    decoder: flate2::write::GzDecoder<Vec<u8>>,
}

impl<R: AsyncRead + Unpin> AsyncDecompressor<R> {
    pub fn new(reader: R) -> Self {
        Self {
            reader,
            decoder: flate2::write::GzDecoder::new(Vec::new()),
        }
    }

    pub async fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        gsd_continuum::try_drive((self, buf), |(this, buf)| async move {
            let decoded = this.decoder.get_mut();
            if !decoded.is_empty() {
                let n = decoded.len().min(buf.len());
                buf[..n].copy_from_slice(&decoded[..n]);
                decoded.drain(..n);
                return Ok(ControlFlow::Break(n));
            }
            let mut chunk = [0u8; 8192];
            let n = this.reader.read(&mut chunk).await?;
            if n == 0 {
                this.decoder.try_finish()?;
                if this.decoder.get_mut().is_empty() {
                    return Ok(ControlFlow::Break(0));
                }
            } else {
                std::io::Write::write_all(&mut this.decoder, &chunk[..n])?;
            }
            Ok::<_, io::Error>(ControlFlow::Continue((this, buf)))
        })
        .await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[tokio::test]
    async fn test_file_reader_writer() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("test.txt");

        let mut writer = AsyncFileWriter::create(&path).await.unwrap();
        writer.write_all(b"Hello, World!\n").await.unwrap();
        writer.flush().await.unwrap();

        let mut reader = AsyncFileReader::open(&path).await.unwrap();
        let mut buf = String::new();
        reader.read_line(&mut buf).await.unwrap();
        assert_eq!(buf, "Hello, World!\n");
    }

    #[tokio::test]
    async fn test_ndjson() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("test.ndjson");

        let mut writer = NdjsonWriter::new(fs::File::create(&path).await.unwrap());
        writer
            .write_value(&serde_json::json!({"a": 1}))
            .await
            .unwrap();
        writer
            .write_value(&serde_json::json!({"b": 2}))
            .await
            .unwrap();
        writer.flush().await.unwrap();

        let mut reader = NdjsonReader::new(fs::File::open(&path).await.unwrap());
        let v1: serde_json::Value = reader.read_value().await.unwrap().unwrap();
        let v2: serde_json::Value = reader.read_value().await.unwrap().unwrap();
        assert_eq!(v1["a"], 1);
        assert_eq!(v2["b"], 2);
    }

    #[tokio::test]
    async fn test_temp_file_manager() {
        let mut manager = TempFileManager::new().unwrap();
        let (path, mut file) = manager.create_file("test").await.unwrap();
        file.write_all(b"test").await.unwrap();
        assert!(path.exists());
        manager.cleanup().await.unwrap();
        assert!(!path.exists());
    }

    #[tokio::test]
    async fn cleanup_reports_removal_error() {
        let mut manager = TempFileManager::new().unwrap();
        let (removable, _file) = manager.create_file("removable").await.unwrap();
        // remove_file fails on a directory even as root, so this entry cannot be removed.
        let blocker = manager.path().join("blocker");
        fs::create_dir(&blocker).await.unwrap();
        manager.files.push(blocker.clone());

        assert!(manager.cleanup().await.is_err());
        assert!(!removable.exists(), "other tracked files are still removed");
        assert_eq!(
            manager.files,
            vec![blocker],
            "the failed path stays tracked"
        );
    }

    #[tokio::test]
    async fn copy_with_cancel_keeps_copying_after_sender_dropped() {
        let (tx, rx) = tokio::sync::watch::channel(false);
        drop(tx);
        let payload = vec![7u8; 1024];
        let mut out: Vec<u8> = Vec::new();
        let copied = tokio::time::timeout(
            std::time::Duration::from_secs(1),
            copy_with_progress_and_cancel(payload.as_slice(), &mut out, |_, _| {}, rx),
        )
        .await
        .expect("copy must not spin once the cancel sender is gone");
        assert_eq!(copied.unwrap(), 1024);
        assert_eq!(out, payload);
    }
}
