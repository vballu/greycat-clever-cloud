//! The memory a request takes, counted on its worker thread.
//!
//! A sort, a grouping, a join or a `DISTINCT` keeps its rows in memory. The number of triples read does not tell
//! how much: a sort keeps every row it reads, a streamed read none. The bridge
//! therefore counts the bytes themselves: every allocation and every release made on a request's thread is added
//! up. Beyond `BRIDGE_REQUEST_MEMORY_MAX_MIB`, the request is stopped by the same paths as the maximum duration: at the
//! next read from GreyCat, or between two results.
//!
//! In a compute process (see `isolate.rs`), the ceiling is hard: a thread that would exceed it is stopped
//! before it even allocates, and the process returns the error. Memory then never exceeds the ceiling.
//!
//! The count belongs to the thread: what another thread releases is not seen. A request runs on a single thread.

use std::alloc::{GlobalAlloc, Layout, System};
use std::cell::{Cell, RefCell};

pub struct Counting;

thread_local! {
    /// Bytes allocated minus bytes released on this thread, since it was created.
    static HELD: Cell<i64> = const { Cell::new(0) };
    /// The level beyond which the current request is stopped. `i64::MAX`: no ceiling.
    static CEILING: Cell<i64> = const { Cell::new(i64::MAX) };
    static OVER: Cell<bool> = const { Cell::new(false) };
    /// What stops the computation of the current request.
    static CANCEL: RefCell<Option<spareval::CancellationToken>> = const { RefCell::new(None) };
}

/// A thread of this process has exceeded its ceiling: read by the watchdog thread of a compute process.
static OVER_ANYWHERE: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

/// True if a request of this process has exceeded its memory ceiling, on any thread.
pub fn over_anywhere() -> bool {
    OVER_ANYWHERE.load(std::sync::atomic::Ordering::Relaxed)
}

fn moved(bytes: i64) {
    // while the thread is being destroyed, its counters no longer exist: nothing is counted
    let held = HELD.try_with(|held| {
        let now = held.get() + bytes;
        held.set(now);
        now
    });
    let Ok(held) = held else { return };
    if bytes > 0
        && CEILING
            .try_with(|ceiling| held > ceiling.get())
            .unwrap_or(false)
        && !OVER.try_with(|over| over.replace(true)).unwrap_or(true)
    {
        OVER_ANYWHERE.store(true, std::sync::atomic::Ordering::Relaxed);
        // cancelling the token allocates nothing: it is a shared flag
        let _ = CANCEL.try_with(|cancel| {
            if let Ok(cancel) = cancel.try_borrow()
                && let Some(cancel) = cancel.as_ref()
            {
                cancel.cancel();
            }
        });
    }
}

/// In a compute process, the ceiling is hard: a thread that would exceed it is stopped BEFORE it allocates.
static HARD: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

/// Makes the ceiling hard for this whole process: see `held_back`.
pub fn harden() {
    HARD.store(true, std::sync::atomic::Ordering::Relaxed);
}

/// Stops this thread for good if this allocation would take it over its ceiling, in a compute process.
/// Nothing is allocated: memory therefore never exceeds the ceiling, however fast the computation runs.
/// The process's watchdog thread sees the flag, writes the error response and stops the process.
fn held_back(more: i64) {
    if !HARD.load(std::sync::atomic::Ordering::Relaxed) {
        return;
    }
    let over = HELD
        .try_with(|held| {
            CEILING
                .try_with(|ceiling| held.get().saturating_add(more) > ceiling.get())
                .unwrap_or(false)
        })
        .unwrap_or(false);
    if over {
        let _ = OVER.try_with(|over| over.set(true));
        OVER_ANYWHERE.store(true, std::sync::atomic::Ordering::Relaxed);
        loop {
            std::thread::park();
        }
    }
}

/// On Linux, glibc raises its separate mapping threshold (`M_MMAP_THRESHOLD`) to the size of each large block it
/// frees, then keeps blocks of that size in its heaps, one heap per thread, without returning them to the system.
/// Without this setting, on Linux, sixteen compressed 14 MiB responses, under a 64 MiB budget whose gauge stays under
/// it, leave the bridge's resident memory well above the budget, still held after the sends end. The budget
/// (`BRIDGE_PENDING_MEMORY_MAX_MIB`) then does not bound the bridge's memory. With the threshold set, memory stays
/// near the budget and falls back afterwards. Elsewhere, nothing changes (macOS already returns large blocks).
/// Returns the error if glibc refuses the setting: the bridge does not start without it.
pub fn give_back_big_blocks() -> Result<(), String> {
    #[cfg(all(target_os = "linux", target_env = "gnu"))]
    {
        // the size from which a block gets its own mapping from the system, and is returned to it as soon as it is freed
        const OWN_MAPPING: libc::c_int = 128 << 10;
        // SAFETY: mallopt only changes the allocator's settings
        if unsafe { libc::mallopt(libc::M_MMAP_THRESHOLD, OWN_MAPPING) } != 1 {
            return Err(format!(
                "the system allocator refuses the separate mapping threshold ({OWN_MAPPING} bytes, M_MMAP_THRESHOLD): without it, the bridge's memory exceeds its budget"
            ));
        }
    }
    Ok(())
}

/// What a block of `size` bytes really takes from the system allocator: the requested size, rounded up to its
/// 16-byte step, plus its header on Linux. The count follows the real size of blocks: counting the requested sizes
/// would let a compute process exceed its ceiling on a sort made of millions of small blocks, by their rounding and
/// headers.
fn real(size: usize) -> i64 {
    let rounded = if cfg!(target_os = "linux") {
        (size.saturating_add(8 + 15) & !15).max(32)
    } else {
        (size.saturating_add(15) & !15).max(16)
    };
    i64::try_from(rounded).unwrap_or(i64::MAX)
}

unsafe impl GlobalAlloc for Counting {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        held_back(real(layout.size()));
        let pointer = unsafe { System.alloc(layout) };
        if !pointer.is_null() {
            moved(real(layout.size()));
        }
        pointer
    }

    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        held_back(real(layout.size()));
        let pointer = unsafe { System.alloc_zeroed(layout) };
        if !pointer.is_null() {
            moved(real(layout.size()));
        }
        pointer
    }

    unsafe fn dealloc(&self, pointer: *mut u8, layout: Layout) {
        unsafe { System.dealloc(pointer, layout) };
        moved(-real(layout.size()));
    }

    unsafe fn realloc(&self, pointer: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
        held_back(real(new_size).saturating_sub(real(layout.size())));
        let moved_to = unsafe { System.realloc(pointer, layout, new_size) };
        if !moved_to.is_null() {
            moved(real(new_size) - real(layout.size()));
        }
        moved_to
    }
}

/// A request's memory ceiling, held for as long as this value lives.
pub struct Watching;

/// Counts from now on: the current request on this thread may take `most` more bytes. 0: no ceiling.
pub fn watch(most: u64, cancel: Option<spareval::CancellationToken>) -> Watching {
    let ceiling = if most == 0 {
        i64::MAX
    } else {
        HELD.with(Cell::get)
            .saturating_add(i64::try_from(most).unwrap_or(i64::MAX))
    };
    CANCEL.with(|held| *held.borrow_mut() = cancel);
    OVER.with(|over| over.set(false));
    OVER_ANYWHERE.store(false, std::sync::atomic::Ordering::Relaxed);
    CEILING.with(|held| held.set(ceiling));
    Watching
}

impl Drop for Watching {
    fn drop(&mut self) {
        let _ = CEILING.try_with(|ceiling| ceiling.set(i64::MAX));
        let _ = CANCEL.try_with(|cancel| {
            if let Ok(mut cancel) = cancel.try_borrow_mut() {
                *cancel = None;
            }
        });
    }
}

/// Lifts the ceiling of the current request on this thread until it ends. Called when a write leaves for GreyCat:
/// what is written is written, and the client must receive the outcome. Without this, a ceiling exceeded during
/// the write would turn a success into "500, too much memory" after the document had already been written.
pub fn lift() {
    let _ = CEILING.try_with(|ceiling| ceiling.set(i64::MAX));
}

/// True if the current request on this thread has exceeded its memory ceiling.
pub fn over() -> bool {
    OVER.try_with(Cell::get).unwrap_or(false)
}

/// The ceiling's message, naming its setting.
pub const TOO_BIG: &str = "the request takes too much memory (BRIDGE_REQUEST_MEMORY_MAX_MIB). Add LIMIT, or ask for less.";
/// The same, for writing a document: "add LIMIT" makes no sense for an upload.
pub const DOCUMENT_TOO_BIG: &str = "writing this document takes too much memory (BRIDGE_REQUEST_MEMORY_MAX_MIB): it holds too many triples for its size. Send it in several parts.";

/// The message for a reached memory ceiling, depending on what the request was doing.
pub fn too_big(document: bool) -> &'static str {
    if document { DOCUMENT_TOO_BIG } else { TOO_BIG }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_request_over_its_memory_is_seen_and_its_computation_cancelled() {
        let cancel = spareval::CancellationToken::new();
        let watching = watch(1 << 20, Some(cancel.clone()));
        let small = vec![0u8; 100_000];
        assert!(!over() && !cancel.is_cancelled());
        let big = vec![0u8; 2 << 20];
        assert!(over() && cancel.is_cancelled());
        drop((small, big));
        drop(watching);
        // the next request starts again from zero, and what is released is subtracted
        let _next = watch(1 << 20, None);
        assert!(!over());
        for _ in 0..100 {
            drop(vec![0u8; 500_000]);
        }
        assert!(!over());
    }

    /// A million 20-byte blocks take 32 MiB, not 20: the count follows what they take.
    #[test]
    fn small_blocks_are_counted_for_what_they_really_take() {
        assert_eq!(
            real(100_000),
            if cfg!(target_os = "linux") {
                100_016
            } else {
                100_000
            }
        );
        assert!(real(1) >= 16 && real(20) >= 32 && real(24) % 16 == 0 && real(usize::MAX) > 0);
        let cancel = spareval::CancellationToken::new();
        let _watching = watch(1_250_000, Some(cancel.clone()));
        // 40,000 blocks of 20 bytes and their list: 1.12 MB requested, 1.6 MB taken
        let small: Vec<Box<[u8; 20]>> = (0..40_000).map(|_| Box::new([0u8; 20])).collect();
        assert!(over() && cancel.is_cancelled());
        drop(small);
    }

    /// The separate mapping threshold is accepted (on Linux): without it, the bridge does not start.
    #[test]
    fn big_blocks_are_given_back() {
        assert_eq!(give_back_big_blocks(), Ok(()));
    }

    #[test]
    fn without_a_ceiling_nothing_is_stopped() {
        let cancel = spareval::CancellationToken::new();
        let _watching = watch(0, Some(cancel.clone()));
        drop(vec![0u8; 8 << 20]);
        assert!(!over() && !cancel.is_cancelled());
    }
}
