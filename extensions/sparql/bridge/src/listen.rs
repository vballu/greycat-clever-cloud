//! The HTTP layer of the bridge, on `hyper`.
//!
//! A single thread holds all the connections: a connection costs only a descriptor and a few kilobytes,
//! whether it is slow, silent, or does not read its responses. Requests are handled by separate
//! threads, which only receive a complete request: headers read, caller admitted, body read.
//!
//! What bounds a connection:
//! - their number (`BRIDGE_CONNECTIONS_MAX`): beyond it, a new connection is closed without a response;
//! - their number per client (`BRIDGE_CLIENT_CONNECTIONS_MAX`, see `Seat`), from the first request to the close;
//! - reading the headers and waiting for the next request (`BRIDGE_HEADERS_TIMEOUT_SECONDS`);
//! - reading the body, in size (`BRIDGE_UPLOAD_MAX_MIB`) and in time (`BRIDGE_BODY_TIMEOUT_SECONDS`);
//! - the size of the headers: 64 KiB;
//! - sending the response: after `BRIDGE_SEND_RATE_GRACE_SECONDS`, a send that falls behind the required rate is cut. The
//!   required rate is 32 KiB per second, more for a large response, which must go out within `BRIDGE_SEND_TIMEOUT_SECONDS`;
//! - the memory of others: when a request is refused for lack of room on the bridge budget, the sends that
//!   hold room and are not moving are cut after five seconds.
//!
//! A send cut by the bridge leaves an `send_cut` line in the log, with the identifier of its request.
//!
//! What bounds body memory: a body under 64 KiB is read unconditionally. Larger bodies,
//! or bodies of undeclared size, are never more numerous at once than the worker threads.

use crate::{Bridge, Call, Handled, Outcome};
use bytes::Bytes;
use http_body_util::BodyExt;
use hyper::body::{Body, Incoming};
use hyper::service::service_fn;
use hyper::{Request, Response};
use hyper_util::rt::{TokioIo, TokioTimer};
use std::net::IpAddr;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, mpsc};
use std::task::{Context, Poll};
use std::time::{Duration, Instant};
use tokio::sync::{OwnedSemaphorePermit, Semaphore, oneshot, watch};

/// A body of at most this size is read without taking a large-body slot.
const SMALL_BODY: u64 = 64 << 10;
/// The maximum size of a request's headers. A Biscuit token fits in a few kilobytes.
/// `hyper` receives this size for its read buffer, but it only refuses once that buffer is full, and it
/// fills it with reads that go up to this size: headers twice as large would get through. The size of the
/// headers read is therefore counted when the request is received.
const HEAD_MAX: usize = 64 << 10;

/// What the watch over a connection and the handling of its requests tell each other.
#[derive(Default)]
struct Line {
    /// The bytes of the responses handed to `hyper` that hold room on the bridge memory budget, until
    /// everything has gone out.
    held: AtomicU64,
    /// The size of the largest response being sent.
    size: AtomicU64,
    /// The identifier of the last response handed to `hyper`, and its client's address: the one the request
    /// log carries, read behind the trusted proxies.
    last: Mutex<(Option<String>, Option<String>)>,
    /// The bytes of the current send that have gone out.
    sent: AtomicU64,
    /// The current send is behind the rate required of its response, or the bridge has cut it (see `Sending::behind`).
    behind: AtomicBool,
    /// The bridge has cut the send: why, and how many bytes had gone out. `hyper` does not return the cause of a
    /// write error: the watched connection records it here.
    cut: Mutex<Option<(String, u64)>>,
}

/// A watched connection: it can stay neither silent between two requests, nor behind in sending a response.
struct Guarded<T> {
    inner: T,
    /// A request of this connection is running: its silence on the read side is then normal.
    busy: Arc<AtomicBool>,
    idle_time: Duration,
    idle: Option<Pin<Box<tokio::time::Sleep>>>,
    line: Arc<Line>,
    budget: Arc<crate::ops::Budget>,
    write_time: Duration,
    send_time: Duration,
    /// The current send, if there is one.
    send: Option<Sending>,
    /// The wake-up that makes a blocked send be checked.
    tick: Option<Pin<Box<tokio::time::Sleep>>>,
}

/// The rate below which sending a response is cut, after the write timeout: 32 KiB per second.
/// Without this, a client that reads in trickles keeps its response, and its share of the budget, as long as it likes.
/// A large response requires more: it must go out within `BRIDGE_SEND_TIMEOUT_SECONDS`.
const SEND_RATE_MIN: u64 = 32 << 10;
/// The lead a burst can give a send, in write timeouts. The kernel takes in one go what its buffers
/// hold, then shows the client's progress only block by block: a client at the minimum rate then shows no
/// visible progress while it reads one block. Without this lead, cutting a "still" send during the write timeout
/// would cut, with a 5 s timeout, every client under 52 KiB per second (macOS shows progress in 256 KiB blocks).
/// The lead is bounded: a client that reads nothing is cut after three write timeouts at most.
const BURST_TIMES: f64 = 3.0;
/// When large responses have been refused for lack of memory for more than five seconds, a send that holds room on the
/// budget and from which the kernel has not taken, over this duration, what it would take at the minimum rate is cut and
/// gives its room back. The bridge cuts only as many as needed to serve the waiting request (`Budget::reclaims`). A slow but
/// honest client can be among them, because the kernel shows its progress only block by block: that is the price of the
/// memory given back to those who wait, and the `send_cut` log line records it.
const PRESSED_TIME: Duration = Duration::from_secs(5);
/// A client that leaves before the end of a large response was reading it if the kernel was still taking bytes of it in the
/// last second. This is also the length of the starting burst: what the kernel takes in one go into its buffers,
/// without the client having read a byte, does not count as read.
const LEFT_STALLED: Duration = Duration::from_secs(1);
/// The block by which a kernel shows a slow client's progress: 256 KiB on macOS.
/// A client at the required rate shows no visible progress while it reads one block.
const KERNEL_BLOCK: u64 = 256 << 10;
/// The interval at which a blocked send is checked.
const TICK: Duration = Duration::from_millis(250);
/// The wait before listening again after a connection the system did not let us accept (no free
/// descriptor left): the log gets at most one line per wait.
const ACCEPT_RETRY: Duration = Duration::from_millis(50);

/// Sending one response, or several in a row, until everything has gone out.
struct Sending {
    started: Instant,
    total: u64,
    /// The time the bytes sent would have taken at the required rate, in seconds.
    credit: f64,
    /// The total sent at each check over the last seconds.
    marks: std::collections::VecDeque<(Instant, u64)>,
    /// The last time bytes went out.
    moved: Instant,
    /// What went out during the starting burst (`LEFT_STALLED`): the kernel buffers, not a read by the client.
    burst: u64,
    /// After the burst: the longest silence between two advances, and the largest advance. This is the pace at which
    /// the kernel shows this client's reading.
    gap: Duration,
    step: u64,
}

impl Sending {
    fn new(now: Instant) -> Self {
        Self {
            started: now,
            total: 0,
            credit: 0.0,
            marks: std::collections::VecDeque::new(),
            moved: now,
            burst: 0,
            gap: Duration::ZERO,
            step: 0,
        }
    }

    /// The rate required of a response of this size: the minimum rate, or more so that it goes out within `send_time`.
    fn rate(size: u64, send_time: Duration) -> u64 {
        SEND_RATE_MIN.max(size / send_time.as_secs().max(1))
    }

    /// Bytes have gone out. The lead over the required rate never exceeds `BURST_TIMES` write timeouts.
    fn wrote(&mut self, bytes: u64, now: Instant, rate: u64, write_time: Duration) {
        self.total += bytes;
        if bytes > 0 {
            if now.duration_since(self.started) < LEFT_STALLED {
                self.burst = self.total;
            } else {
                // The first advance after the burst shows no pace: the kernel takes one on its own, without the
                // client reading, when it probes the client's window (on macOS, 1.3 MiB five seconds after the burst).
                if self.step > 0 {
                    self.gap = self.gap.max(now.duration_since(self.moved));
                }
                self.step = self.step.max(bytes);
            }
            self.moved = now;
        }
        let elapsed = now.duration_since(self.started).as_secs_f64();
        self.credit = (self.credit + bytes as f64 / rate as f64)
            .min(elapsed + BURST_TIMES * write_time.as_secs_f64());
    }

    /// Records the total sent at this instant, and forgets what is older than the duration checked under pressure.
    fn mark(&mut self, now: Instant) {
        self.marks.push_back((now, self.total));
        while self.marks.len() > 1
            && self
                .marks
                .get(1)
                .is_some_and(|(at, _)| now.duration_since(*at) >= PRESSED_TIME)
        {
            self.marks.pop_front();
        }
    }

    /// True if, after the write timeout, the send is behind the required rate.
    fn late(&self, now: Instant, write_time: Duration) -> bool {
        let elapsed = now.duration_since(self.started);
        elapsed > write_time && self.credit < elapsed.as_secs_f64()
    }

    /// True if the client of this send was not reading it. When a connection ends before the end of a large
    /// response, this tells the client that was reading it and cancelled from the one that held it without reading. `rate` is
    /// the rate the bridge requires of this response (`Sending::rate`).
    ///
    /// A client was reading if both hold:
    /// - the kernel was still taking bytes less than one second ago. For a client that has already shown its pace,
    ///   the silence allowed is one and a half times its longest silence, without exceeding that of a client at the
    ///   required rate (the time to read one kernel block);
    /// - after the starting burst, it has taken at least what the required rate gives, give or take one advance.
    ///
    /// The second condition follows the required rate, not the whole response in ten seconds: that would be 1.3 MiB per
    /// second for 13 MiB, thirty times the rate the bridge requires to keep from cutting the send. An honest client at
    /// 500 KiB per second that cancels would then be set aside.
    ///
    /// What stays closed: the starting burst does not count as a read (holding 13 MiB for twenty seconds without
    /// reading anything is seen after one second), and a trickle of bytes kept up below the required rate is seen as soon as
    /// it falls short by more than its largest advance.
    ///
    /// The bridge only sees what the kernel takes. An isolated advance, taken by the kernel alone when it probes the
    /// client's window, would give a pace: a response held for nine seconds without being read would pass for read. The pace
    /// is therefore read between two advances. Limit: two kernel takes in a row, without a read by the client, would pass
    /// for a pace (not seen in nine seconds).
    fn behind(&self, now: Instant, rate: u64) -> bool {
        let silence_of_the_rate = Duration::from_secs_f64(KERNEL_BLOCK as f64 / rate.max(1) as f64);
        let allowed = self
            .gap
            .mul_f64(1.5)
            .min(silence_of_the_rate.mul_f64(1.5))
            .max(LEFT_STALLED);
        if now.duration_since(self.moved) >= allowed {
            return true;
        }
        let after = now
            .duration_since(self.started)
            .saturating_sub(LEFT_STALLED)
            .as_secs_f64();
        ((self.total - self.burst + self.step) as f64) < rate as f64 * after
    }

    /// True if the send has not moved at the minimum rate over the last seconds.
    fn idle_lately(&self, now: Instant) -> bool {
        match self.marks.front() {
            Some((at, total)) if now.duration_since(*at) >= PRESSED_TIME => {
                self.total - total < SEND_RATE_MIN * PRESSED_TIME.as_secs()
            }
            _ => false,
        }
    }
}

impl<T> Guarded<T> {
    /// Bytes have gone out, or the write is waiting: checks whether the current send must be cut, and arranges to be
    /// woken to check it again. Returns the error that cuts the connection.
    fn watched(&mut self, cx: &mut Context<'_>, written: usize) -> Option<std::io::Error> {
        let now = Instant::now();
        let size = self.line.size.load(Ordering::Relaxed);
        let rate = Sending::rate(size, self.send_time);
        let send = self.send.get_or_insert_with(|| Sending::new(now));
        if written > 0 {
            send.wrote(written as u64, now, rate, self.write_time);
            self.line.sent.store(send.total, Ordering::Relaxed);
        }
        // the response is moving or waiting: the connection is not silent
        self.idle = None;
        // a send that goes out in one go needs no wake-up: it is checked again only if it waits
        while written == 0 || self.tick.is_some() {
            let tick = self
                .tick
                .get_or_insert_with(|| Box::pin(tokio::time::sleep(TICK)));
            if tick.as_mut().poll(cx).is_pending() {
                break;
            }
            self.tick = None;
            send.mark(now);
        }
        let reason = if send.late(now, self.write_time) {
            Some(format!(
                "send too slow: {} bytes sent in {} s, {} KiB per second are required after {} s (BRIDGE_SEND_RATE_GRACE_SECONDS, BRIDGE_SEND_TIMEOUT_SECONDS)",
                send.total,
                now.duration_since(send.started).as_secs(),
                rate >> 10,
                self.write_time.as_secs()
            ))
        } else if self.line.held.load(Ordering::Relaxed) > 0
            && send.idle_lately(now)
            && self
                .budget
                .reclaims(self.line.held.load(Ordering::Relaxed), now)
        {
            // The reason does not say "not moving at 32 KiB per second", which the bridge does not know. It only knows
            // what the kernel has taken: that is what it writes.
            Some(format!(
                "send reclaimed: large responses have been refused for lack of memory for more than {} s, and the kernel took less than {} KiB of this send over the last {} seconds (BRIDGE_PENDING_MEMORY_MAX_MIB)",
                crate::ops::RECLAIM_AFTER.as_secs(),
                (SEND_RATE_MIN * PRESSED_TIME.as_secs()) >> 10,
                PRESSED_TIME.as_secs()
            ))
        } else {
            None
        };
        self.line.behind.store(
            reason.is_some() || send.behind(now, rate),
            Ordering::Relaxed,
        );
        let reason = reason?;
        *crate::ops::locked(&self.line.cut, "reason for a cut send") =
            Some((reason.clone(), send.total));
        Some(std::io::Error::new(std::io::ErrorKind::TimedOut, reason))
    }

    /// Everything that was to be sent has gone out: the connection waits for the next request.
    fn sent(&mut self) {
        // A large response read to the end: its client is one of those that read, for responses of this size
        // (see `Budget`). "Read" means the kernel took it all: a response that fits in its buffers counts
        // without the client having read a byte of it. That is why it only vouches for takes of its size.
        let held = self.line.held.load(Ordering::Relaxed);
        if held > 0
            && let Some(client) =
                crate::ops::locked(&self.line.last, "last request of a connection")
                    .1
                    .clone()
        {
            self.budget
                .read_whole(&client, held.min(self.line.size.load(Ordering::Relaxed)));
        }
        self.send = None;
        self.tick = None;
        self.line.behind.store(false, Ordering::Relaxed);
        self.line.held.store(0, Ordering::Relaxed);
        self.line.size.store(0, Ordering::Relaxed);
        self.line.sent.store(0, Ordering::Relaxed);
    }
}

fn timed_out(what: &str) -> std::io::Error {
    std::io::Error::new(std::io::ErrorKind::TimedOut, what.to_owned())
}

impl<T: hyper::rt::Read + Unpin> hyper::rt::Read for Guarded<T> {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: hyper::rt::ReadBufCursor<'_>,
    ) -> Poll<std::io::Result<()>> {
        let polled = Pin::new(&mut self.inner).poll_read(cx, buf);
        // silent: nothing to read, no request running, and no response being sent (without this last
        // condition, a response whose send lasts longer than this timeout would be cut on the way)
        if polled.is_pending() && !self.busy.load(Ordering::Relaxed) && self.send.is_none() {
            let time = self.idle_time;
            let idle = self
                .idle
                .get_or_insert_with(|| Box::pin(tokio::time::sleep(time)));
            if idle.as_mut().poll(cx).is_ready() {
                return Poll::Ready(Err(timed_out("silent connection")));
            }
        } else {
            self.idle = None;
        }
        polled
    }
}

impl<T: hyper::rt::Write + Unpin> hyper::rt::Write for Guarded<T> {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<std::io::Result<usize>> {
        let polled = Pin::new(&mut self.inner).poll_write(cx, buf);
        let written = match &polled {
            Poll::Ready(Ok(bytes)) => *bytes,
            Poll::Ready(Err(_)) => return polled,
            Poll::Pending => 0,
        };
        match self.watched(cx, written) {
            Some(cut) => Poll::Ready(Err(cut)),
            None => polled,
        }
    }

    /// Vectored writes are passed through as they are: without them, `hyper` copies the whole response into its own
    /// buffer before sending it, which doubles a response's memory and takes it outside the bridge budget.
    fn is_write_vectored(&self) -> bool {
        self.inner.is_write_vectored()
    }

    fn poll_write_vectored(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        bufs: &[std::io::IoSlice<'_>],
    ) -> Poll<std::io::Result<usize>> {
        let polled = Pin::new(&mut self.inner).poll_write_vectored(cx, bufs);
        let written = match &polled {
            Poll::Ready(Ok(bytes)) => *bytes,
            Poll::Ready(Err(_)) => return polled,
            Poll::Pending => 0,
        };
        match self.watched(cx, written) {
            Some(cut) => Poll::Ready(Err(cut)),
            None => polled,
        }
    }

    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<std::io::Result<()>> {
        let flushed = Pin::new(&mut self.inner).poll_flush(cx);
        if flushed.is_ready() {
            self.sent();
        }
        flushed
    }

    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<std::io::Result<()>> {
        Pin::new(&mut self.inner).poll_shutdown(cx)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const KIB: u64 = 1 << 10;

    /// A write the quota refuses with nothing written gives back its body: the 413 of a write that can never fit and
    /// the 409 of an update whose second run grew, like the 429. Otherwise the body would hold the client's window
    /// for a minute, and the next part of a write split in two would be refused with 429. Another 413 or 409 (a
    /// conflict in GreyCat, a write too long under the lock) keeps its share, as any other outcome.
    #[test]
    fn a_write_the_quota_refuses_with_nothing_written_gives_back_its_body() {
        let response = |status: u16, message: &str| crate::protocol::Response {
            status,
            content_type: "text/plain; charset=utf-8".into(),
            body: message.as_bytes().to_vec(),
            location: None,
        };
        for (status, message) in [
            (413, crate::WRITE_VOLUME_NEVER),
            (409, crate::WRITE_VOLUME_GREW),
            (429, crate::WRITE_VOLUME_SPENT),
            (401, "unknown account"),
            (403, "this token does not write into <urn:g>"),
        ] {
            assert!(
                wrote_nothing(false, &response(status, message)),
                "{status} {message}"
            );
        }
        for (status, message) in [
            (413, "the write ran too long under the write lock"),
            (409, "conflicting write: send it again"),
            (409, crate::WRITE_VOLUME_NEVER),
            (413, crate::WRITE_VOLUME_GREW),
            (200, ""),
            (502, crate::WRITE_VOLUME_NEVER),
        ] {
            assert!(
                !wrote_nothing(false, &response(status, message)),
                "{status} {message}"
            );
        }
        assert!(wrote_nothing(true, &response(400, "expected INSERT")));
    }

    /// Plays out a send: `burst` bytes go out in one go, then `block` bytes every `every` seconds.
    /// Returns the second at which the send is judged behind, if it is before `last`.
    fn cut_at(
        burst: u64,
        block: u64,
        every: u64,
        write_time: u64,
        size: u64,
        last: u64,
    ) -> Option<u64> {
        let (start, write_time) = (Instant::now(), Duration::from_secs(write_time));
        let rate = Sending::rate(size, Duration::from_secs(300));
        let mut send = Sending::new(start);
        send.wrote(burst, start, rate, write_time);
        (1..=last).find(|second| {
            let now = start + Duration::from_secs(*second);
            if block > 0 && second % every == 0 {
                send.wrote(block, now, rate, write_time);
            }
            send.late(now, write_time)
        })
    }

    /// With a 5 s write timeout, a client at 40 KiB per second is not cut, although the kernel shows
    /// its progress only in 256 KiB blocks, every 6.4 s. The values are those of macOS.
    #[test]
    fn a_reader_above_the_minimal_rate_is_not_cut_whatever_the_blocks_of_the_kernel() {
        // the 940 KiB starting burst, then 256 KiB blocks: at 40 KiB per second, one block every 6 s
        assert_eq!(cut_at(940 * KIB, 256 * KIB, 6, 5, 4 << 20, 600), None);
        // at exactly the minimum rate, one block every 8 s: with the 5 s timeout, and with the default one
        assert_eq!(cut_at(940 * KIB, 256 * KIB, 8, 5, 4 << 20, 600), None);
        assert_eq!(cut_at(940 * KIB, 256 * KIB, 8, 30, 4 << 20, 600), None);
        // below the minimum rate (20 KiB per second: one block every 13 s), the send is cut
        let slow = cut_at(940 * KIB, 256 * KIB, 13, 5, 4 << 20, 600).unwrap();
        assert!((15..60).contains(&slow), "{slow}");
    }

    /// A client that reads nothing is cut: at the write timeout if nothing went out, otherwise within three timeouts at most.
    #[test]
    fn a_reader_that_reads_nothing_is_cut_within_three_write_delays() {
        assert_eq!(cut_at(0, 0, 1, 5, 4 << 20, 600), Some(6));
        assert_eq!(cut_at(100 * KIB, 0, 1, 5, 4 << 20, 600), Some(6));
        assert_eq!(cut_at(940 * KIB, 0, 1, 1, 4 << 20, 600), Some(4));
        assert_eq!(cut_at(940 * KIB, 0, 1, 5, 4 << 20, 600), Some(16));
        // a huge burst (64 MiB buffers) gives no more lead
        assert_eq!(cut_at(64 << 20, 0, 1, 30, 64 << 20, 600), Some(91));
        // with the default timeout and the buffers of macOS: cut at the write timeout, give or take one second
        assert_eq!(cut_at(940 * KIB, 0, 1, 30, 4 << 20, 600), Some(31));
    }

    /// A large response must go out within the send time: at 33 KiB per second, 64 MiB would be held for more than
    /// half an hour.
    #[test]
    fn a_big_answer_must_leave_faster_than_a_small_one() {
        let send_time = Duration::from_secs(300);
        assert_eq!(Sending::rate(1 << 20, send_time), 32 * KIB);
        assert_eq!(Sending::rate(8 << 20, send_time), 32 * KIB);
        assert_eq!(Sending::rate(64 << 20, send_time), (64 << 20) / 300);
        // 64 MiB read at 64 KiB per second (one 256 KiB block every 4 s): cut, well before half an hour
        let cut = cut_at(940 * KIB, 256 * KIB, 4, 30, 64 << 20, 3600).unwrap();
        assert!(cut < 150, "{cut}");
        // the same 64 MiB read at 256 KiB per second go through
        assert_eq!(cut_at(940 * KIB, 256 * KIB, 1, 30, 64 << 20, 300), None);
    }

    /// When memory runs short, a send that does not move at the minimum rate over five seconds is spotted.
    #[test]
    fn an_idle_send_is_seen_over_the_last_seconds() {
        let start = Instant::now();
        let mut send = Sending::new(start);
        send.wrote(940 * KIB, start, 32 * KIB, Duration::from_secs(30));
        let at = |millis: u64| start + Duration::from_millis(millis);
        // during the first five seconds, nothing is judged
        for tick in 1..=19 {
            send.mark(at(tick * 250));
            assert!(!send.idle_lately(at(tick * 250)), "{tick}");
        }
        send.mark(at(5000));
        send.mark(at(5250));
        assert!(send.idle_lately(at(5250)));
        // 256 KiB go out: the send has moved over the last five seconds, then that is no longer true
        send.wrote(256 * KIB, at(5300), 32 * KIB, Duration::from_secs(30));
        for tick in 22..=40 {
            send.mark(at(tick * 250));
        }
        assert!(!send.idle_lately(at(10_000)));
        for tick in 41..=44 {
            send.mark(at(tick * 250));
        }
        assert!(send.idle_lately(at(11_000)));
        // the record of checks stays small
        assert!(send.marks.len() <= 22, "{}", send.marks.len());
    }

    /// Whoever leaves before the end of a large response was either reading it, or holding it without reading.
    /// A slow client that reads above the rate the bridge requires was reading it.
    #[test]
    fn a_send_is_behind_when_it_stalls_or_goes_slower_than_the_rate_the_bridge_asks_for() {
        let (mib, start) = (1u64 << 20, Instant::now());
        let at = |millis: u64| start + Duration::from_millis(millis);
        // the rate required of 13 MiB: 44 KiB per second; of 64 MiB: 218 KiB per second
        let (rate, rate_of_big) = (
            Sending::rate(13 * mib, Duration::from_secs(300)),
            Sending::rate(64 * mib, Duration::from_secs(300)),
        );
        assert_eq!((rate >> 10, rate_of_big >> 10), (44, 218));
        let wrote = |send: &mut Sending, bytes: u64, millis: u64| {
            send.wrote(bytes, at(millis), rate, Duration::from_secs(30))
        };
        // a client that reads 13 MiB at 4 MiB per second and cancels after half a second: it was reading
        let mut reading = Sending::new(start);
        for tick in 0..=5 {
            wrote(&mut reading, 400 * KIB, tick * 100);
        }
        assert!(!reading.behind(at(550), rate));
        // the kernel took 1.8 MiB in one go, then nothing: one second later, the response is held without being read,
        // and it still is twenty seconds later
        let mut idle = Sending::new(start);
        wrote(&mut idle, 1800 * KIB, 0);
        assert!(
            !idle.behind(at(500), rate)
                && idle.behind(at(1000), rate)
                && idle.behind(at(1500), rate)
                && idle.behind(at(20_000), rate)
        );
        // 13 MiB read at 500 KiB per second (one 256 KiB block every half second),
        // cancelled after four seconds. This client was reading, at fifteen times the required rate.
        let mut slow = Sending::new(start);
        wrote(&mut slow, 1800 * KIB, 0);
        for block in 1..=8 {
            wrote(&mut slow, 256 * KIB, block * 500);
            assert!(!slow.behind(at(block * 500 + 400), rate), "block {block}");
        }
        // the same 500 KiB per second for 64 MiB, whose required rate is higher: it was reading too
        assert!(!slow.behind(at(4400), rate_of_big));
        // at 100 KiB per second, the kernel shows a block only every two and a half seconds: once this pace
        // is seen, a two-second silence is not a held response
        let mut slower = Sending::new(start);
        wrote(&mut slower, 1800 * KIB, 0);
        for block in 1..=4 {
            wrote(&mut slower, 256 * KIB, block * 2500);
        }
        assert!(!slower.behind(at(12_000), rate) && !slower.behind(at(13_500), rate));
        // ... but this pace does not cover a stop: beyond one and a half times its longest silence, it no longer reads
        assert!(slower.behind(at(14_000), rate));
        // and the silence allowed never exceeds that of a client at the required rate (one and a half blocks, 8.6 s here):
        // advances of 4 MiB every thirty seconds do not earn forty-five seconds of silence
        let mut paused = Sending::new(start);
        wrote(&mut paused, 1800 * KIB, 0);
        wrote(&mut paused, 4 * mib, 30_000);
        wrote(&mut paused, 4 * mib, 60_000);
        assert!(!paused.behind(at(68_000), rate) && paused.behind(at(69_000), rate));
        // on macOS, a client that reads nothing: five seconds after the burst the kernel
        // still takes 1.3 MiB in one go (it probes the client's window, whose buffers have grown). A single
        // advance shows no pace: four seconds later, the response is held without being read.
        let mut probed = Sending::new(start);
        wrote(&mut probed, 1757 * KIB, 0);
        wrote(&mut probed, 1358 * KIB, 5050);
        assert!(
            !probed.behind(at(5500), rate)
                && probed.behind(at(6100), rate)
                && probed.behind(at(9000), rate)
        );
        // a trickle of bytes kept up below the required rate is not enough: 4 KiB per second for 13 MiB
        let mut trickle = Sending::new(start);
        wrote(&mut trickle, 1800 * KIB, 0);
        for tick in 4..=40 {
            wrote(&mut trickle, KIB, tick * 250);
        }
        assert!(trickle.behind(at(10_000), rate));
        // the same trickle is seen early: the starting burst gives it no lead
        let mut early = Sending::new(start);
        wrote(&mut early, 1800 * KIB, 0);
        for tick in 4..=10 {
            wrote(&mut early, KIB, tick * 250);
        }
        assert!(early.behind(at(2600), rate));
        // a trickle at the required rate, however, is a read: it is the rate at which the bridge does not cut the send
        let mut fair = Sending::new(start);
        wrote(&mut fair, 1800 * KIB, 0);
        for tick in 4..=40 {
            wrote(&mut fair, 12 * KIB, tick * 250);
        }
        assert!(!fair.behind(at(10_100), rate));
    }
}

/// The open connections: at shutdown, those with a response not fully sent are named.
static LINES: Mutex<Vec<std::sync::Weak<Line>>> = Mutex::new(Vec::new());

/// Records a new connection, and now and then forgets those that are closed.
fn noted(line: &Arc<Line>) {
    if let Ok(mut lines) = LINES.lock() {
        if lines.len() % 256 == 255 {
            lines.retain(|line| line.strong_count() > 0);
        }
        lines.push(Arc::downgrade(line));
    }
}

/// The responses being sent: the request identifier, the client address, the size, the bytes sent.
fn sending() -> Vec<(Option<String>, Option<String>, u64, u64)> {
    let lines = LINES
        .lock()
        .map(|lines| {
            lines
                .iter()
                .filter_map(std::sync::Weak::upgrade)
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();
    lines
        .iter()
        .filter(|line| line.size.load(Ordering::Relaxed) > 0)
        .map(|line| {
            let (id, client) = line
                .last
                .lock()
                .map(|last| last.clone())
                .unwrap_or_default();
            (
                id,
                client,
                line.size.load(Ordering::Relaxed),
                line.sent.load(Ordering::Relaxed),
            )
        })
        .collect()
}

/// The requests handed to the worker threads and not finished yet: their identifier, and what they do.
/// At shutdown, the bridge also looks at these requests, not only at its connections. A write whose client has left
/// has no connection any more: without this list, the bridge would say "everything has finished" and exit while it still runs.
static WORKING: Mutex<std::collections::BTreeMap<String, String>> =
    Mutex::new(std::collections::BTreeMap::new());

/// A request handed to a worker thread: it counts as running as long as this value lives.
struct Working(String);

impl Working {
    fn of(call: &Call) -> Self {
        if let Ok(mut working) = WORKING.lock() {
            working.insert(
                call.id.clone(),
                format!(
                    "{} {}",
                    call.method,
                    call.url
                        .split('?')
                        .next()
                        .unwrap_or("")
                        .chars()
                        .take(200)
                        .collect::<String>()
                ),
            );
        }
        Working(call.id.clone())
    }
}

impl Drop for Working {
    fn drop(&mut self) {
        if let Ok(mut working) = WORKING.lock() {
            working.remove(&self.0);
        }
    }
}

fn working() -> Vec<(String, String)> {
    WORKING
        .lock()
        .map(|working| {
            working
                .iter()
                .map(|(id, what)| (id.clone(), what.clone()))
                .collect()
        })
        .unwrap_or_default()
}

/// The received requests whose response the HTTP layer has not returned yet: admission, body reading, waiting
/// for a thread, handling. At shutdown, a request whose admission is waiting for GreyCat counts among the cut requests:
/// this list makes it possible to name it.
static RECEIVED: Mutex<std::collections::BTreeMap<String, String>> =
    Mutex::new(std::collections::BTreeMap::new());

/// A received request: it counts as long as this value lives.
struct Received(String);

impl Received {
    fn of(call: &Call) -> Self {
        if let Ok(mut received) = RECEIVED.lock() {
            received.insert(
                call.id.clone(),
                format!(
                    "{} {}",
                    call.method,
                    call.url
                        .split('?')
                        .next()
                        .unwrap_or("")
                        .chars()
                        .take(200)
                        .collect::<String>()
                ),
            );
        }
        Received(call.id.clone())
    }
}

impl Drop for Received {
    fn drop(&mut self) {
        if let Ok(mut received) = RECEIVED.lock() {
            received.remove(&self.0);
        }
    }
}

fn received() -> Vec<(String, String)> {
    RECEIVED
        .lock()
        .map(|received| {
            received
                .iter()
                .map(|(id, what)| (id.clone(), what.clone()))
                .collect()
        })
        .unwrap_or_default()
}

/// A complete request, handed to a worker thread.
struct Job {
    call: Call,
    account: Option<String>,
    body: Bytes,
    /// Raised when the client goes away: the computation stops.
    cancel: spareval::CancellationToken,
    reply: oneshot::Sender<Handled>,
    /// The large-body slot, given back when the request has been handled.
    _place: Option<(OwnedSemaphorePermit, Vec<crate::ops::Place>)>,
    /// The body bytes, taken from the bridge budget, given back when the request has been handled.
    _held: Option<crate::ops::Held>,
    /// The client's open-connection slot, shared with its connection (`Seat`): a request that carries on after its
    /// client has left keeps it until it ends.
    _open: Option<Arc<OpenPlace>>,
    /// The write lock and the client's slot under the per-client throttle, for a write of the embedded Oxigraph
    /// architecture: given back when this value is dropped, so at the end of the request whatever happens to it.
    _lock: Option<OwnedSemaphorePermit>,
    _throttled: Option<crate::Throttled>,
    /// The client's write turn (`Turns`), for a write of the embedded Oxigraph architecture: given back at the end of the request.
    _turn: Option<ClientTurn>,
    /// The compute process of a write of the embedded Oxigraph architecture, started before the lock: it has read the
    /// request and waits for the bridge's go-ahead, or it returned its response while reading (`isolate::start`).
    started: Option<Result<crate::isolate::Running, Outcome>>,
    /// The write counted against the client's write volume quota: given back if it is refused with nothing written
    /// (`wrote_nothing`).
    charged: Option<crate::ops::Ticket>,
    /// The request counts as running until its log line is written.
    _working: Working,
}

/// What the connections share.
struct Shared {
    bridge: Arc<Bridge>,
    queue: mpsc::SyncSender<Job>,
    big_bodies: Arc<Semaphore>,
    /// The large bodies in progress, per client: a client holds no more than half of the slots.
    big_by_client: Arc<crate::ops::PerClient>,
    /// The open connections, per client, and per /48 in IPv6 (see `Seat`).
    open_by_client: Arc<crate::ops::PerClient>,
    /// The open connections of a /48 in IPv6, all its /64s together (`open_per_48`).
    open_per_48: u64,
    /// The tokens being verified: per client, and in all.
    tokens_by_client: Arc<crate::ops::PerClient>,
    token_admissions: Arc<Semaphore>,
    /// The write lock: a single write of the embedded Oxigraph architecture at a time, in order of arrival.
    write_lock: Arc<Semaphore>,
    /// The large bodies waiting for this lock, once read: no more than half of the large-body slots. A client
    /// has only one, since it has only one write at a time (`turns`).
    big_waits: Arc<Semaphore>,
    /// The writes of the embedded Oxigraph architecture read before the lock, from their reading to taking the lock: no more
    /// than there are worker threads. Each holds a compute process and what it has read: this is what bounds their memory.
    readings: Arc<Semaphore>,
    /// The reading slots held by writes that wait for a `LOAD` document: half at most. The
    /// other writes keep the other half.
    loads: Arc<Semaphore>,
    /// Each client's write turn: one write of the embedded Oxigraph architecture at a time per client.
    turns: Arc<Turns>,
    /// Turns true when the bridge shuts down: the bodies being received are abandoned.
    stopping: watch::Receiver<bool>,
}

impl Shared {
    /// Takes an open-connection slot for the client at this address: per address (IPv6 per /64), and per /48 in
    /// IPv6. Nothing if either is full.
    fn enter_open(&self, address: &str) -> Option<OpenPlace> {
        let own = self.open_by_client.enter(
            &crate::guess_scope(address),
            self.bridge.config.open_per_client,
        )?;
        match crate::guess_scope_48(address) {
            Some(wide) => Some((
                own,
                Some(self.open_by_client.enter(&wide, self.open_per_48)?),
            )),
            None => Some((own, None)),
        }
    }
}

/// The open-connection slot a connection holds, and the key of the client that holds it (`guess_scope`).
///
/// The bridge counts each client's connections, not only its open requests. A connection kept open after
/// a response (keep-alive, up to `BRIDGE_HEADERS_TIMEOUT_SECONDS`) would otherwise hold no slot, and a single address that
/// renews about 100 `GET /` per second would fill `BRIDGE_CONNECTIONS_MAX`.
/// A connection therefore holds its client's slot until it closes: between two requests, while sending
/// a response nobody reads, while reading a refused body (`drained`).
///
/// When the slot is taken:
/// - without a trusted proxy (`BRIDGE_TRUSTED_PROXIES=0`), or for a connection from an address outside the list
///   of load balancers (the private network, for example), the client is the connection
///   address: the slot is taken on accept, and a connection beyond its client's ceiling is closed
///   at once;
/// - for a connection from an admitted proxy, the client is only known from the request headers
///   (`X-Forwarded-For`). All these connections come from the proxy: counting them on accept would close the bridge
///   to everyone. The slot is taken at the first request, before anything else. Before it, the connection is bounded only by `BRIDGE_HEADERS_TIMEOUT_SECONDS`
///   and `BRIDGE_CONNECTIONS_MAX`. If a later request comes from another client (a proxy that reuses its
///   connection), the slot passes to that client: the previous one's is given back, the new one's taken, or 429.
type Seat = Arc<Mutex<Option<(String, Arc<OpenPlace>)>>>;

/// Raises the cancellation token and stops counting the request when its handling on the connection side ends,
/// response sent or client gone.
struct Leaving<'a> {
    shared: &'a Shared,
    busy: Arc<AtomicBool>,
    cancel: spareval::CancellationToken,
}

impl Drop for Leaving<'_> {
    fn drop(&mut self) {
        self.cancel.cancel();
        self.busy.store(false, Ordering::Relaxed);
        self.shared
            .bridge
            .metrics
            .open_requests
            .fetch_sub(1, Ordering::Relaxed);
    }
}

/// The body of a response: its bytes, handed to `hyper` in one go.
pub struct Sent {
    data: Option<Bytes>,
    size: u64,
    /// These bytes hold room on the bridge memory budget.
    held: bool,
    /// The address of the client the response goes to.
    client: Option<String>,
}

/// The bytes of a response and what they took from the budget. `hyper` drops the body as soon as it has taken its
/// bytes, well before sending them: so the budget is given back with the bytes themselves.
struct Owned {
    data: Vec<u8>,
    _held: Option<crate::ops::Held>,
}

impl AsRef<[u8]> for Owned {
    fn as_ref(&self) -> &[u8] {
        &self.data
    }
}

impl Sent {
    fn of(data: Bytes) -> Self {
        Self {
            size: data.len() as u64,
            data: Some(data),
            held: false,
            client: None,
        }
    }
}

impl hyper::body::Body for Sent {
    type Data = Bytes;
    type Error = std::convert::Infallible;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        _cx: &mut Context<'_>,
    ) -> Poll<Option<Result<hyper::body::Frame<Bytes>, Self::Error>>> {
        Poll::Ready(
            self.data
                .take()
                .map(|data| Ok(hyper::body::Frame::data(data))),
        )
    }

    fn is_end_stream(&self) -> bool {
        self.data.is_none()
    }

    fn size_hint(&self) -> hyper::body::SizeHint {
        hyper::body::SizeHint::with_exact(if self.data.is_some() { self.size } else { 0 })
    }
}

fn plain_response(status: u16, text: &'static str, retry: Option<u64>) -> Response<Sent> {
    let mut response = Response::new(Sent::of(Bytes::from_static(text.as_bytes())));
    *response.status_mut() =
        hyper::StatusCode::from_u16(status).unwrap_or(hyper::StatusCode::INTERNAL_SERVER_ERROR);
    response.headers_mut().insert(
        "Content-Type",
        hyper::header::HeaderValue::from_static("text/plain; charset=utf-8"),
    );
    response.headers_mut().insert(
        "X-Content-Type-Options",
        hyper::header::HeaderValue::from_static("nosniff"),
    );
    if let Some(seconds) = retry {
        response
            .headers_mut()
            .insert("Retry-After", hyper::header::HeaderValue::from(seconds));
    }
    response
}

/// A ready response, as an HTTP response. Its room on the bridge memory budget was taken when it was
/// closed (`Bridge::close`): it is given back when its bytes are sent or abandoned.
fn response_of(
    handled: Handled,
    _budget: &Arc<crate::ops::Budget>,
    client: &str,
) -> Response<Sent> {
    let held = handled.held.is_some();
    let mut response = Response::new(Sent {
        held,
        client: Some(client.to_owned()),
        ..Sent::of(Bytes::from_owner(Owned {
            data: handled.body,
            _held: handled.held,
        }))
    });
    *response.status_mut() = hyper::StatusCode::from_u16(handled.status)
        .unwrap_or(hyper::StatusCode::INTERNAL_SERVER_ERROR);
    for (name, value) in handled.headers {
        // a value that cannot be written into a header is left out
        if let Ok(value) = hyper::header::HeaderValue::from_str(&value) {
            response.headers_mut().append(name, value);
        }
    }
    response
}

/// How much of a refused body is still read, and for how long.
const DRAINED_MAX: usize = 4 << 20;
const DRAINED_TIME: Duration = Duration::from_secs(2);

/// A client's open-connection slot: per address (IPv6 per /64), and per /48 in IPv6.
type OpenPlace = (crate::ops::Place, Option<crate::ops::Place>);

/// Reads and discards a little of the body of an already refused request. A client busy sending its body reads its
/// response only afterwards: if the connection were cut at once, it would see a cut and never the refusal.
/// Bounded in size and in time: beyond that, the connection is cut.
/// The connection lives until this reading ends, and keeps its client's slot until then (`Seat`). Given back as soon as
/// the refusal is made, the slot would let an address without an account that keeps renewing slow bodies hold the whole of
/// `BRIDGE_CONNECTIONS_MAX`.
async fn drained(mut body: Incoming) {
    let reading = async {
        let mut read = 0;
        while let Some(Ok(frame)) = body.frame().await {
            read += frame.data_ref().map_or(0, Bytes::len);
            if read > DRAINED_MAX {
                break;
            }
        }
    };
    let _ = tokio::time::timeout(DRAINED_TIME, reading).await;
}

/// Returns a response given without reading the body, or while reading it: the connection is closed after it, and the body
/// is still read a little (`drained`).
fn before_body(
    response: Response<Sent>,
    body: Incoming,
) -> Result<Response<Sent>, std::convert::Infallible> {
    tokio::spawn(drained(body));
    Ok(closing(response))
}

/// A write waiting for the write lock, including while its request is read: counted in the gauge as long as
/// this value lives. If its client leaves during the wait, `hyper` drops the request on the spot: this value, dropped
/// while still armed, writes its log line (499), as for the other left requests. Its compute process,
/// if it was started, is stopped without writing anything.
struct Waiting<'a> {
    bridge: &'a Bridge,
    call: &'a Call,
    account: &'a Option<String>,
    armed: bool,
    /// The write counts in the gauge of waiting writes: not while waiting for its client's turn.
    counted: bool,
    /// Its body, held on the client's write volume quota: given back when the client leaves during the wait, as
    /// nothing has been sent to GreyCat.
    charged: Option<&'a crate::ops::Ticket>,
}

impl Drop for Waiting<'_> {
    fn drop(&mut self) {
        if self.counted {
            self.bridge
                .metrics
                .writes_waiting
                .fetch_sub(1, Ordering::Relaxed);
        }
        if self.armed {
            self.bridge.give_back_write(self.charged);
            let left = Outcome {
                architecture: "oxigraph",
                ..Outcome::plain(
                    499,
                    "the client left while waiting for its turn, while the request was read or while waiting for the write lock: nothing was written",
                    None,
                )
            };
            drop(
                self.bridge
                    .close(self.call, self.account.clone(), left, &[]),
            );
        }
    }
}

/// Each client's write turn: a single write of the embedded Oxigraph architecture at a time per client, from waiting
/// for its reading slot to its end. The next writes of the same client wait their turn, in order of arrival, before
/// anything else: they hold neither a reading slot, nor a compute process, nor a place in the lock queue.
///
/// Without a turn per client, a client could keep two or three costly updates in the lock queue: each would
/// hold the lock up to its bound (`BRIDGE_WRITE_LOCK_HOLD_MAX_SECONDS`), then the next would take it again, and every write from others
/// would get 503. With a turn per client, a write from others waits only for this client's current write.
///
/// The client: its verified account, otherwise its address (a /64 in IPv6), as for the limit on refused passwords. For a client
/// without an account in IPv6, also its /48, which has a single turn for all its /64s.
#[derive(Default)]
struct Turns {
    /// Per client: its turn, and the number of writes that hold it or wait for it.
    held: Mutex<std::collections::HashMap<String, (Arc<Semaphore>, usize)>>,
}

/// A write that holds or waits for a client's turn. When this value is dropped, the turn passes to the client's next
/// write, and the client is forgotten if nothing waits for it any more.
struct Turn {
    turns: Arc<Turns>,
    key: String,
    held: Option<OwnedSemaphorePermit>,
}

/// A client's turn, and that of its /48 for a client without an account in IPv6.
type ClientTurn = (Turn, Option<Turn>);

/// A write's wait for its `LOAD` documents: the slot held among the `LOAD` slots and the start of the current
/// wait, and the time already spent waiting for the network.
#[derive(Default)]
struct Network {
    load: Option<(OwnedSemaphorePermit, Instant)>,
    time: Duration,
}

impl Turns {
    /// Waits for this client's turn. Nothing if the turn has gone (never: it lives as long as a write waits for it).
    async fn take(self: &Arc<Self>, key: &str) -> Option<Turn> {
        let turn = {
            let mut held = crate::ops::locked(&self.held, "client write turns");
            let (turn, users) = held
                .entry(key.to_owned())
                .or_insert_with(|| (Arc::new(Semaphore::new(1)), 0));
            *users += 1;
            Arc::clone(turn)
        };
        // created before the wait: if the wait is abandoned, this value stops counting the write
        let mut taken = Turn {
            turns: Arc::clone(self),
            key: key.to_owned(),
            held: None,
        };
        taken.held = Some(turn.acquire_owned().await.ok()?);
        Some(taken)
    }

    /// Waits for the write turn of this request's client, under each of its keys (`Caller::keys`): per account,
    /// otherwise per address, and per /48 in IPv6.
    async fn of_client(
        self: &Arc<Self>,
        account: Option<&str>,
        address: &str,
    ) -> Option<ClientTurn> {
        let keys = crate::ops::Caller {
            account: account.map(str::to_owned),
            address: address.to_owned(),
        }
        .keys();
        let own = self.take(&keys[0]).await?;
        let wide = match keys.get(1) {
            Some(wide) => Some(self.take(wide).await?),
            None => None,
        };
        Some((own, wide))
    }
}

impl Drop for Turn {
    fn drop(&mut self) {
        drop(self.held.take());
        let mut held = crate::ops::locked(&self.turns.held, "client write turns");
        if let Some((_, users)) = held.get_mut(&self.key) {
            *users = users.saturating_sub(1);
            if *users == 0 {
                held.remove(&self.key);
            }
        }
    }
}

/// The longest wait for a token verification slot.
const TOKEN_WAIT: Duration = Duration::from_secs(2);

const TOKENS_BUSY: &str =
    "too many tokens being verified, for this client or for all: come back in a moment";

/// The slots of a token verification: the client's, the origin token's, and a shared slot.
type TokenPlaces = (
    crate::ops::Place,
    Option<crate::ops::Place>,
    OwnedSemaphorePermit,
);

/// Takes the slots of a token verification, waiting `TOKEN_WAIT` at most for them. Nothing if they do not come.
async fn token_places(shared: &Shared, client: &str, origin: Option<&str>) -> Option<TokenPlaces> {
    // the client's slot is waited for too: an honest client that sends three requests at once is not refused
    let asked = Instant::now();
    let mut of_client = shared.tokens_by_client.enter(client, 2);
    while of_client.is_none() && asked.elapsed() < TOKEN_WAIT {
        tokio::time::sleep(Duration::from_millis(10)).await;
        of_client = shared.tokens_by_client.enter(client, 2);
    }
    // A single origin token, wherever it comes from and whatever was added to it, has no more than two
    // requests verified at once: from twenty addresses, it holds no more than two of the shared slots. This slot
    // is waited for too.
    let mut of_origin = match (&of_client, origin) {
        (Some(_), Some(origin)) => shared.tokens_by_client.enter(origin, 2),
        _ => None,
    };
    while of_client.is_some()
        && origin.is_some()
        && of_origin.is_none()
        && asked.elapsed() < TOKEN_WAIT
    {
        tokio::time::sleep(Duration::from_millis(10)).await;
        of_origin = origin.and_then(|origin| shared.tokens_by_client.enter(origin, 2));
    }
    let allowed = of_client.is_some() && (origin.is_none() || of_origin.is_some());
    let place = if allowed {
        tokio::time::timeout(
            TOKEN_WAIT,
            Arc::clone(&shared.token_admissions).acquire_owned(),
        )
        .await
        .ok()
        .and_then(Result::ok)
    } else {
        None
    };
    match (of_client, place) {
        (Some(of_client), Some(place)) => Some((of_client, of_origin, place)),
        _ => None,
    }
}

/// Receives a request: the headers are read. Admits the caller, reads the body, hands the request to a thread.
async fn receive(
    request: Request<Incoming>,
    peer: IpAddr,
    busy: Arc<AtomicBool>,
    seat: Seat,
    shared: Arc<Shared>,
) -> Result<Response<Sent>, std::convert::Infallible> {
    let started = Instant::now();
    let (parts, mut body) = request.into_parts();
    let target = parts
        .uri
        .path_and_query()
        .map_or("/", |target| target.as_str());
    if (target == "/" || target.starts_with("/?"))
        && (parts.method == hyper::Method::GET || parts.method == hyper::Method::HEAD)
    {
        // Platform health check: the bridge is running. Answered here, without reading a body or waiting for a thread, and
        // before any per-client count: the connection is therefore closed after the response. A probe does not
        // need to keep it.
        return Ok(closing(plain_response(
            200,
            "SPARQL bridge: /sparql\n",
            None,
        )));
    }
    // the request line and its headers, as they were received, give or take a few blanks
    let head = parts.method.as_str().len()
        + target.len()
        + 12
        + parts
            .headers
            .iter()
            .map(|(name, value)| name.as_str().len() + value.len() + 4)
            .sum::<usize>();
    if head > HEAD_MAX {
        // Before any per-client count: the body is not read, the connection is closed after the response
        let call = shared
            .bridge
            .call(parts.method.as_str(), target, &[], Some(peer), started);
        drop(body);
        let refused = shared.bridge.close(
            &call,
            None,
            Outcome::plain(431, format!("headers larger than {HEAD_MAX} bytes"), None),
            &[],
        );
        return Ok(closing(response_of(
            refused,
            &shared.bridge.bytes,
            &call.address,
        )));
    }
    busy.store(true, Ordering::Relaxed);
    shared
        .bridge
        .metrics
        .open_requests
        .fetch_add(1, Ordering::Relaxed);
    let cancel = spareval::CancellationToken::new();
    let _leaving = Leaving {
        shared: &shared,
        busy,
        cancel: cancel.clone(),
    };
    let bridge = &shared.bridge;
    let budget = &bridge.bytes;
    let headers: Vec<(String, String)> = parts
        .headers
        .iter()
        .map(|(name, value)| {
            (
                name.as_str().to_owned(),
                String::from_utf8_lossy(value.as_bytes()).into_owned(),
            )
        })
        .collect();
    let call = bridge.call(parts.method.as_str(), target, &headers, Some(peer), started);
    let _received = Received::of(&call);
    let client = call.address.clone();
    // A client holds no more open connections than allowed: beyond that, immediate refusal and the connection closed (a
    // client without an account counts by its address, IPv6 per /64, and per /48 in IPv6, all its /64s together: see
    // `open_per_48`). The connection keeps its slot
    // until it closes, and so does the request, if it carries on after its client has left (see `Seat`).
    let open = {
        let key = crate::guess_scope(&call.address);
        let mut seat = crate::ops::locked(&seat, "client connection slot");
        match seat.as_ref() {
            Some((held, open)) if *held == key => Some(Arc::clone(open)),
            _ => {
                // first request behind a proxy, or a request from another client: the previous slot is given back
                *seat = None;
                let open = shared.enter_open(&call.address).map(Arc::new);
                *seat = open.as_ref().map(|open| (key, Arc::clone(open)));
                open
            }
        }
    };
    let Some(open) = open else {
        bridge.metrics.throttled.fetch_add(1, Ordering::Relaxed);
        let refused = bridge.close(&call, None, Outcome::plain(429, "too many open connections at the same time for this client (BRIDGE_CLIENT_CONNECTIONS_MAX; in IPv6, also for its whole /48: four times as many, under one sixteenth of BRIDGE_CONNECTIONS_MAX)", Some(1)), &[]);
        return Ok(closing(response_of(refused, budget, &client)));
    };
    // Reading a token starts a process and takes an admission thread for up to half a second. A client has no more
    // than two verified at once, and tokens never take more than half of the admission threads:
    // password accounts and the health check always keep theirs.
    // A taken slot is waited for, in order of arrival, at most `TOKEN_WAIT`: a client that holds two does not
    // deprive the other holders for longer than a name reading.
    // What is read from the token before taking a slot: the address's refusal limit, the number of blocks, then
    // the origin token identifier, which requires checking its signatures. Off this thread, which holds all the
    // connections: nothing costly, nor proportional to what the client sends, runs on it.
    let (call, origin) = if call.bearer() {
        let gating = Arc::clone(bridge);
        let gated = tokio::task::spawn_blocking(move || {
            let gate = gating.token_gate(&call);
            (call, gate)
        });
        match gated.await {
            Ok((call, Ok(origin))) => (call, origin.map(|origin| format!("token:{origin}"))),
            Ok((call, Err(early))) => {
                return before_body(
                    response_of(bridge.close(&call, None, early, &[]), budget, &client),
                    body,
                );
            }
            Err(_) => {
                crate::ops::warn(
                    "unexpected error while reading a token: see the previous message",
                );
                bridge.metrics.record("bridge", 500, 0, 0, 0, 0);
                return Ok(plain_response(500, "internal bridge error", None));
            }
        }
    } else {
        (call, None)
    };
    let checking = if call.bearer() {
        match token_places(&shared, &client, origin.as_deref()).await {
            Some(places) => Some(places),
            None => {
                bridge.metrics.throttled.fetch_add(1, Ordering::Relaxed);
                let refused =
                    bridge.close(&call, None, Outcome::plain(429, TOKENS_BUSY, Some(1)), &[]);
                return before_body(response_of(refused, budget, &client), body);
            }
        }
    } else {
        None
    };
    // who calls: before reading the body. This may call GreyCat, so off the connection thread.
    let admitting = Arc::clone(bridge);
    let (call, admitted) = match tokio::task::spawn_blocking(move || {
        // The verification slots belong to this task, not to the request: if the client closes its connection,
        // the task carries on, and its slots stay taken until it ends. Given back when the client leaves, they
        // would let connections closed at once start unbounded verifications.
        // They only serve the verification: the request, which may last, does not keep them.
        let _checking = checking;
        let mut call = call;
        let admitted = admitting
            .admit(&call)
            .map_err(|early| admitting.close(&call, None, early, &[]));
        // a token's rate, read at admission, follows the request
        let account = admitted.map(|(account, rate)| {
            call.own_rate = rate;
            call.never_writes = admitting.token_never_writes(&call);
            account
        });
        (call, account)
    })
    .await
    {
        Ok(done) => done,
        Err(_) => {
            // admission stopped on an unexpected error: the request has no record any more, the log records it
            crate::ops::warn(
                "unexpected error while admitting a request: see the previous message",
            );
            bridge.metrics.record("bridge", 500, 0, 0, 0, 0);
            return Ok(plain_response(500, "internal bridge error", None));
        }
    };
    let account = match admitted {
        Ok(account) => account,
        // response returned without reading the body (refusal, health check): see `drained`
        Err(early) => return before_body(response_of(early, budget, &client), body),
    };
    // The counters are returned here, without waiting for a worker thread: writing a few kilobytes of text
    // needs neither GreyCat nor computation. So, when all eight threads are taken, `/metrics` still answers, at the very
    // moment the operator needs it.
    if call.url == "/metrics" && call.method == "GET" {
        tokio::spawn(drained(body));
        let counters = bridge.handle(&call, account.clone(), &Bytes::new(), cancel.clone(), None);
        return Ok(response_of(
            bridge.close(&call, account, counters, &[]),
            budget,
            &client,
        ));
    }
    let respond = |status: u16, message: String, retry: Option<u64>| {
        response_of(
            bridge.close(
                &call,
                account.clone(),
                Outcome::plain(status, message, retry),
                &[],
            ),
            budget,
            &client,
        )
    };
    let refuse =
        |status: u16, message: String, retry: Option<u64>| Ok(respond(status, message, retry));
    // A document write this account has no right to make is refused here: no point reading 100 MiB to
    // answer 403.
    if let Some(early) = bridge.refused_before_body(&call) {
        return before_body(
            response_of(
                bridge.close(&call, account.clone(), early, &[]),
                budget,
                &client,
            ),
            body,
        );
    }
    // The maximum body size depends on what the body is, and the refusal names the limit that applies (a SPARQL text
    // that is too long, sent in chunks, is refused under BRIDGE_QUERY_TEXT_MAX_KIB, not BRIDGE_UPLOAD_MAX_MIB):
    // - any body: BRIDGE_UPLOAD_MAX_MIB;
    // - a document to write (PUT or POST on /store): as much as the memory of one request lets it write;
    // - everything else is a SPARQL text, or a request that will be refused: four times BRIDGE_QUERY_TEXT_MAX_KIB, the
    //   room of an encoded form. No point reading 100 MiB only to refuse it afterwards.
    let text_max = bridge.config.text_max as u64;
    let whole = bridge.config.body_max;
    let too_big_at_all = format!("body larger than {whole} bytes (BRIDGE_UPLOAD_MAX_MIB)");
    let of_kind = if call.writes_document() {
        (
            bridge.config.upload_max(),
            format!(
                "document larger than {} bytes: writing it would not fit in the memory of one request (BRIDGE_REQUEST_MEMORY_MAX_MIB, {} times the size of the document). Send the document in several parts.",
                bridge.config.upload_max(),
                crate::config::DOCUMENT_TIMES
            ),
        )
    } else {
        (
            text_max.saturating_mul(4),
            format!(
                "SPARQL text larger than {text_max} bytes (BRIDGE_QUERY_TEXT_MAX_KIB). To load data, send a document."
            ),
        )
    };
    // a body declared larger than its limit is refused without being read
    let announced = body.size_hint().upper();
    if announced.is_some_and(|length| length > whole) {
        return before_body(respond(413, too_big_at_all, None), body);
    }
    if announced.is_some_and(|length| length > of_kind.0) {
        return before_body(respond(413, of_kind.1, None), body);
    }
    // without a declared length, reading stops at the lower of the two limits, and the refusal names it
    let (body_max, too_big) = if whole <= of_kind.0 {
        (whole, too_big_at_all)
    } else {
        of_kind
    };
    // Large bodies, and those of undeclared size, are no more numerous than the worker threads,
    // and a single client holds no more than half of them: eight slow uploads from one client do not shut the door on others.
    // The client counts as for the write turn (`Caller::keys`): its verified account, otherwise its address, its
    // /64 and its /48 in IPv6. Counted by full address, an account using two addresses, or two addresses of the same
    // /64, would hold all eight slots.
    let keys = crate::ops::Caller {
        account: account.clone(),
        address: call.address.clone(),
    }
    .keys();
    let big = announced.is_none_or(|length| length > SMALL_BODY);
    let place = if big {
        let of_client = shared
            .big_by_client
            .enter_all(&keys, (bridge.config.workers as u64 / 2).max(1));
        match (
            of_client,
            Arc::clone(&shared.big_bodies).try_acquire_owned(),
        ) {
            (Some(of_client), Ok(place)) => Some((place, of_client)),
            _ => {
                return before_body(respond(503, "too many large bodies being received: come back in a moment (BRIDGE_CONCURRENT_REQUESTS)\n".into(), Some(1)), body);
            }
        }
    } else {
        None
    };
    // A body larger than what a client can hold on the budget does not get "503, come back in a moment" at
    // every attempt for ever. It is refused for good (413), on its declared length if it has one.
    let most = budget.most_at_once();
    let over_share = || {
        format!(
            "body larger than {most} bytes: the bridge keeps no more than that for one client (BRIDGE_PENDING_MEMORY_MAX_MIB). Send the document in several parts."
        )
    };
    if big && announced.is_some_and(|length| length > most && length > crate::ops::SMALL_TAKE) {
        return before_body(respond(413, over_share(), None), body);
    }
    // A large body whose declared length does not fit in the free room at this instant is refused before being
    // read. Nothing is reserved: the room is taken as the body arrives, and may still run short on the
    // way. This refusal counts like the others for reclaiming sends that do not move (see `Budget::reclaims`).
    let no_room = "the bridge holds too many bodies and responses in memory, for this client or for all: come back in a moment (BRIDGE_PENDING_MEMORY_MAX_MIB)\n";
    if big
        && announced.is_some_and(|length| {
            length > crate::ops::SMALL_TAKE && budget.try_take_as(&client, &keys, length).is_err()
        })
    {
        return before_body(respond(503, no_room.into(), Some(2)), body);
    }
    // The body: bounded in size and in time, and taken from the bridge memory budget as it arrives.
    // The time spent reading it counts in the request duration. If the bridge shuts down, the reading is abandoned.
    let time = bridge
        .config
        .request_time
        .map_or(bridge.config.body_time, |whole| {
            whole.min(bridge.config.body_time)
        });
    let mut held = budget.try_take_as(&client, &keys, 0).ok();
    let mut stopping = shared.stopping.clone();
    let reading = async {
        let mut read = bytes::BytesMut::with_capacity(
            usize::try_from(announced.unwrap_or(0).min(body_max))
                .unwrap_or(0)
                .min(1 << 20),
        );
        while let Some(frame) = body.frame().await {
            let Ok(frame) = frame else { return Err(400) };
            let Ok(data) = frame.into_data() else {
                continue;
            };
            if (read.len() + data.len()) as u64 > body_max {
                return Err(413);
            }
            if big {
                match held.as_mut().map(|held| held.try_grow(data.len() as u64)) {
                    Some(Ok(())) => {}
                    // a body larger than what a client can hold will never go through
                    Some(Err(crate::ops::NoRoom::Never)) => return Err(4131),
                    _ => return Err(503),
                }
            }
            read.extend_from_slice(&data);
        }
        Ok(read.freeze())
    };
    let read = tokio::select! {
        read = tokio::time::timeout(time, reading) => read,
        _ = stopping.wait_for(|stopping| *stopping) => return refuse(503, "the bridge is shutting down\n".into(), Some(5)),
    };
    let body = match read {
        Err(_) => {
            return refuse(
                408,
                format!(
                    "body not received within {} s (BRIDGE_BODY_TIMEOUT_SECONDS)",
                    time.as_secs()
                ),
                None,
            );
        }
        // (a body refused while being read is still read a little, like a body refused before: see `drained`)
        Ok(Err(413)) => {
            return before_body(respond(413, too_big, None), body);
        }
        Ok(Err(4131)) => {
            return before_body(respond(413, over_share(), None), body);
        }
        // This refusal still reads the rest of the body, like the 413. Otherwise, a client that sends its whole body before
        // reading its response would see a cut, never the 503 nor its `Retry-After`.
        Ok(Err(503)) => {
            return before_body(respond(503, no_room.into(), Some(2)), body);
        }
        // a body cut before its declared length is not a complete body: nothing of it is handled
        Ok(Err(_)) => return refuse(400, "body unreadable or incomplete".into(), None),
        Ok(Ok(body)) => body,
    };
    // a request marked Bridge-Federation that carries a SERVICE block is not read. A document is not counted
    if let Some(refused) = crate::federation::relayed_with_a_block(
        call.relayed,
        call.writes_document(),
        &call.url,
        &body,
    ) {
        return refuse(400, refused.into(), None);
    }
    // The client's write volume quota (`BRIDGE_WRITE_MIB_PER_MINUTE`): its body, at least 64 KiB, in both
    // architectures, before the per-client throttle, the lock and any reading. Refused, the write is not counted and nothing is written.
    // Admitted, the body is held until the request ends (the drop of `charged`), then dated in the client's window:
    // GreyCat may write it at any moment until then (`ops::Ticket`).
    // Counted then refused with nothing written (before anything is sent to GreyCat: per-client throttle, client
    // turn, full queue, token right; or after, as `wrote_nothing` lists), it is given back (`charged`): a read-only
    // token derived from another does not drain its holder's quota, which it shares.
    let mut charged = None;
    if call.writes(&body) {
        match bridge.charge_write(
            &call,
            account.as_deref(),
            (0, (body.len() as u64).max(crate::ops::WRITE_FLOOR)),
        ) {
            Ok(ticket) => charged = Some(ticket),
            Err(refused) => {
                return Ok(response_of(
                    bridge.close(&call, account.clone(), refused, &[]),
                    budget,
                    &client,
                ));
            }
        }
    }
    // The write lock: the writes of the embedded Oxigraph architecture go through one at a time, in order of arrival, because
    // the bridge reads then writes in two steps there. A single lock for the whole bridge, waited for here,
    // before a worker thread receives the request: a waiting write holds no worker thread. The
    // right to write according to the headers, then the per-client throttle, come first. The lock goes with the request
    // (`Job::_lock`) and comes back when the request is dropped.
    // A body without a declared length does not count as a large body to the end: otherwise, at most four small
    // updates sent in chunks would wait for the lock. Its size is known once read: if small, it gives back its
    // large-body slot and waits like the others.
    // The request is read before the lock, by its compute process, under the read timeout (see `read_result`): taken
    // before this reading, the lock would be held for 300 s by a 184-byte request (or a 12 MB document). The
    // lock is therefore only requested once the reading is done, and the process waits for the bridge's go-ahead to compute.
    // A refused reading does not take the lock.
    let big = body.len() as u64 > SMALL_BODY;
    let place = place.filter(|_| big);
    let mut call = call;
    let mut started = None;
    let mut throttled_for_job = None;
    let mut turn_for_job = None;
    let lock = if bridge.takes_write_lock(&call, &body) {
        let throttled = match bridge.enter_throttle(&call, account.as_deref()) {
            Ok(throttled) => throttled,
            Err(too_many) => {
                bridge.give_back_write(charged.as_ref());
                return Ok(response_of(
                    bridge.close(&call, account.clone(), too_many, &[]),
                    budget,
                    &client,
                ));
            }
        };
        call.throttled = true;
        let refused = |message: &str, retry: u64| {
            throttled.give_back();
            bridge.give_back_write(charged.as_ref());
            bridge
                .metrics
                .writes_refused
                .fetch_add(1, Ordering::Relaxed);
            Ok(response_of(
                bridge.close(
                    &call,
                    account.clone(),
                    Outcome {
                        architecture: "oxigraph",
                        ..Outcome::plain(503, message, Some(retry))
                    },
                    &[],
                ),
                budget,
                &client,
            ))
        };
        let mut waiting = Waiting {
            bridge,
            call: &call,
            account: &account,
            armed: true,
            counted: false,
            charged: charged.as_ref(),
        };
        let wait = bridge
            .config
            .request_time
            .map_or(bridge.config.write_wait, |whole| {
                whole
                    .saturating_sub(call.started.elapsed())
                    .min(bridge.config.write_wait)
            });
        let waited = Instant::now();
        // The time spent waiting for a `LOAD` document does not count in the wait: it has its own bounds
        // (`main::outbound`) and that of the request.
        let network = Arc::new(Mutex::new(Network::default()));
        let spent = || {
            waited
                .elapsed()
                .saturating_sub(crate::ops::locked(&network, "wait for a LOAD document").time)
        };
        // (the wait stops at the nearer of the two bounds: the refusal names the one that applied)
        let bound = if wait < bridge.config.write_wait {
            "BRIDGE_REQUEST_TIMEOUT_SECONDS"
        } else {
            "BRIDGE_WRITE_LOCK_WAIT_SECONDS"
        };
        let too_long = || {
            format!(
                "another write has been running for more than {} s: come back in a moment. Writes to /sparql and /store go through one at a time ({bound}). Nothing was written.\n",
                wait.as_secs()
            )
        };
        // Its client's turn first: one write at a time per client, with no reading slot or compute process
        // while it waits.
        let turn = tokio::select! {
            turn = tokio::time::timeout(wait, shared.turns.of_client(account.as_deref(), &call.address)) => turn.ok().flatten(),
            _ = stopping.wait_for(|stopping| *stopping) => {
                waiting.armed = false;
                return refused("the bridge is shutting down\n", 5);
            }
        };
        let Some(turn) = turn else {
            waiting.armed = false;
            return refused(
                &format!(
                    "another write from this client has been running for more than {} s: come back in a moment. The writes of one client go through one at a time, those to /sparql and /store one at a time for everyone ({bound}). Nothing was written.\n",
                    wait.as_secs()
                ),
                1,
            );
        };
        if bridge.metrics.writes_waiting.load(Ordering::Relaxed) >= bridge.config.queue_max as u64 {
            waiting.armed = false;
            return refused(
                "too many writes are already waiting for their turn: come back in a moment. Writes to /sparql and /store go through one at a time (BRIDGE_QUEUE_MAX).\n",
                1,
            );
        }
        bridge
            .metrics
            .writes_waiting
            .fetch_add(1, Ordering::Relaxed);
        waiting.counted = true;
        // a reading slot: no more compute processes started before the lock than there are worker threads
        let left = wait.saturating_sub(spent());
        let reading = match Arc::clone(&shared.readings).try_acquire_owned() {
            Ok(reading) => Some(reading),
            Err(_) => tokio::select! {
                reading = tokio::time::timeout(left, Arc::clone(&shared.readings).acquire_owned()) => reading.ok().and_then(Result::ok),
                _ = stopping.wait_for(|stopping| *stopping) => {
                    waiting.armed = false;
                    return refused("the bridge is shutting down\n", 5);
                }
            },
        };
        let Some(reading) = reading else {
            waiting.armed = false;
            return refused(&too_long(), 1);
        };
        // The reading, by the request's compute process, on a thread of its own: it may wait for a `LOAD`
        // document, and does not take the admission threads. During this wait, the write keeps its reading slot,
        // so its process's memory stays counted. But the writes waiting for a document hold no more
        // than half of the slots, and beyond that the process is stopped (503). Without this half, eight `LOAD`s to a
        // slow server would hold all eight slots. Giving the slots back during the wait would not be enough: 64 slow
        // `LOAD`s would fill the write queue and the memory.
        let (read, read_result) = oneshot::channel();
        {
            let (bridge, call, account, body, cancel) = (
                Arc::clone(bridge),
                call.clone(),
                account.clone(),
                body.clone(),
                cancel.clone(),
            );
            let (loads, network) = (Arc::clone(&shared.loads), Arc::clone(&network));
            let launched = std::thread::Builder::new()
                .name("reading".into())
                .spawn(move || {
                    // On leaving, a slot among the writes waiting for a document. On receipt, the document
                    // counts against the client's write volume quota: beyond it, nothing is written.
                    let (charging, charged_call, charged_account) =
                        (Arc::clone(&bridge), call.clone(), account.clone());
                    let body_size = body.len() as u64;
                    // a `Seat`: its error is the response to the client (`Outcome`), built once, on the refusal
                    // path; boxing it would add an allocation for nothing
                    #[allow(clippy::result_large_err)]
                    let seat = move |seated: crate::isolate::Seated| {
                        let mut network = crate::ops::locked(&network, "wait for a LOAD document");
                        match seated {
                            crate::isolate::Seated::Leaving => {
                                let Ok(place) = Arc::clone(&loads).try_acquire_owned() else {
                                    return Err(Outcome::plain(
                                        503,
                                        crate::isolate::LOADS_BUSY,
                                        Some(1),
                                    ));
                                };
                                network.load = Some((place, Instant::now()));
                            }
                            crate::isolate::Seated::Received(bytes) => {
                                if let Some((_, at)) = network.load.take() {
                                    network.time += at.elapsed();
                                }
                                drop(network);
                                if let Some(refused) = charging.write_volume_refused(
                                    &charged_call,
                                    charged_account.as_deref(),
                                    body_size,
                                    bytes,
                                ) {
                                    return Err(refused);
                                }
                            }
                            // (a send of changes comes after the bridge's go-ahead, under the lock: counted the same way)
                            crate::isolate::Seated::Writing(bytes) => {
                                drop(network);
                                if let Some(refused) = charging.write_volume_refused(
                                    &charged_call,
                                    charged_account.as_deref(),
                                    body_size,
                                    bytes,
                                ) {
                                    return Err(refused);
                                }
                            }
                        }
                        Ok(())
                    };
                    let _ = read.send(crate::isolate::start(
                        &bridge,
                        &call,
                        account.as_deref(),
                        &body,
                        &cancel,
                        "oxigraph",
                        Some(&seat),
                    ));
                });
            if let Err(e) = launched {
                crate::ops::warn(&format!("cannot start the reading thread: {e}"));
            }
        }
        let Ok(read) = read_result.await else {
            waiting.armed = false;
            // (nothing went to GreyCat: the throttle's share and the counted write come back, as for the refusals above)
            throttled.give_back();
            bridge.give_back_write(charged.as_ref());
            return Ok(response_of(
                bridge.close(
                    &call,
                    account.clone(),
                    Outcome {
                        architecture: "oxigraph",
                        ..Outcome::plain(
                            500,
                            "internal bridge error: the request could not be read",
                            None,
                        )
                    },
                    &[],
                ),
                budget,
                &client,
            ));
        };
        match read {
            // The reading finished the request (its form refused, its token refused, reading too costly, too many `LOAD`s
            // waiting): nothing will be written, the lock is not requested. The handling returns the response and counts it
            // like the others.
            Err(answered) => {
                waiting.armed = false;
                drop(waiting);
                started = Some(Err(answered));
                throttled_for_job = Some(throttled);
                turn_for_job = Some(turn);
                None
            }
            Ok(running) => {
                // A large body waiting for the lock keeps its large-body slot: those waiting do not take them all.
                // The waiting slot is only taken here, once the reading has succeeded: taken before the reading, it would let a
                // single client hold all four slots with documents refused in 2 s and sent again in a loop, and every
                // large upload from others would get 503. A client holds only one, since it has only one write at
                // a time (its turn).
                let big_wait = if big {
                    match Arc::clone(&shared.big_waits).try_acquire_owned() {
                        Ok(place) => Some(place),
                        // (the compute process, which has read, is stopped without writing anything)
                        Err(_) => {
                            waiting.armed = false;
                            return refused(
                                "too many writes are already waiting for their turn: come back in a moment. Writes to /sparql and /store go through one at a time (for bodies over 64 KiB: half of BRIDGE_CONCURRENT_REQUESTS).\n",
                                1,
                            );
                        }
                    }
                } else {
                    None
                };
                let left = wait.saturating_sub(spent());
                let taken = match Arc::clone(&shared.write_lock).try_acquire_owned() {
                    Ok(taken) => taken,
                    Err(_) => {
                        let taken = tokio::select! {
                            taken = tokio::time::timeout(left, Arc::clone(&shared.write_lock).acquire_owned()) => taken.ok().and_then(Result::ok),
                            _ = stopping.wait_for(|stopping| *stopping) => {
                                waiting.armed = false;
                                return refused("the bridge is shutting down\n", 5);
                            }
                        };
                        let Some(taken) = taken else {
                            waiting.armed = false;
                            return refused(&too_long(), 1);
                        };
                        taken
                    }
                };
                waiting.armed = false;
                drop(waiting);
                drop((reading, big_wait));
                started = Some(Ok(running));
                throttled_for_job = Some(throttled);
                turn_for_job = Some(turn);
                Some(taken)
            }
        }
    } else {
        None
    };
    let (reply, answer) = oneshot::channel();
    let working = Working::of(&call);
    match shared.queue.try_send(Job {
        call,
        account,
        body,
        cancel,
        reply,
        _place: place,
        _held: held,
        _open: Some(open),
        _working: working,
        _lock: lock,
        _throttled: throttled_for_job,
        _turn: turn_for_job,
        started,
        charged,
    }) {
        Ok(()) => {}
        Err(mpsc::TrySendError::Full(job)) => {
            bridge.give_back_write(job.charged.as_ref());
            let saturated = Outcome::plain(
                503,
                "the bridge is saturated: come back in a moment (BRIDGE_QUEUE_MAX)\n",
                Some(1),
            );
            return Ok(response_of(
                bridge.close(&job.call, job.account, saturated, &[]),
                budget,
                &client,
            ));
        }
        Err(mpsc::TrySendError::Disconnected(job)) => {
            bridge.give_back_write(job.charged.as_ref());
            return Ok(response_of(
                bridge.close(
                    &job.call,
                    job.account,
                    Outcome::plain(503, "the bridge is shutting down\n", Some(5)),
                    &[],
                ),
                budget,
                &client,
            ));
        }
    }
    Ok(match answer.await {
        Ok(handled) => response_of(handled, budget, &client),
        // the worker thread disappeared without answering: it wrote why in the log
        Err(_) => plain_response(500, "internal bridge error", None),
    })
}

/// True if a write that ended with this response wrote nothing, and so gives back its share of the write volume quota:
/// refused by its reading before the lock (form, token right, reading too costly), refused on rights (401, 403) or by
/// the per-client throttle (429), or refused by the quota itself with nothing written: the write that can never fit
/// (413, `WRITE_VOLUME_NEVER`) and the update whose second run needed more than its first (409, `WRITE_VOLUME_GREW`).
/// A 401 or 403 that GreyCat returns rolls back its transaction. Any other outcome keeps its share.
fn wrote_nothing(refused_in_reading: bool, response: &crate::protocol::Response) -> bool {
    let quota_said = |message: &str| response.body == message.as_bytes();
    refused_in_reading
        || matches!(response.status, 401 | 403 | 429)
        || (response.status == 413 && quota_said(crate::WRITE_VOLUME_NEVER))
        || (response.status == 409 && quota_said(crate::WRITE_VOLUME_GREW))
}

/// Asks for the connection to be closed after this response.
fn closing(mut response: Response<Sent>) -> Response<Sent> {
    response.headers_mut().insert(
        hyper::header::CONNECTION,
        hyper::header::HeaderValue::from_static("close"),
    );
    response
}

/// The work of a worker thread: take the next request, handle it, return its response.
/// An unexpected error while handling kills neither the thread nor the bridge: the client gets 500, and the log its line.
fn work(bridge: &Arc<Bridge>, waiting: &Mutex<mpsc::Receiver<Job>>) {
    loop {
        // the lock is only held while taking the next request
        let next = match waiting.lock() {
            Ok(waiting) => waiting.recv(),
            Err(_) => return,
        };
        // the queue is closed and empty: the bridge is shutting down
        let Ok(job) = next else { return };
        let Job {
            call,
            account,
            body,
            cancel,
            reply,
            _place,
            _held,
            _open,
            _working,
            _lock,
            _throttled,
            _turn,
            started,
            charged,
        } = job;
        let call = Arc::new(call);
        let handled = if reply.is_closed() {
            // the client left during the wait: nothing is computed. 499: "the client closed the connection".
            bridge.give_back_write(charged.as_ref());
            bridge.close(
                &call,
                account,
                Outcome::plain(499, "the client left before handling", None),
                &body,
            )
        } else if bridge
            .config
            .request_time
            .is_some_and(|whole| call.started.elapsed() >= whole)
        {
            // the wait in the queue counts in the request duration
            bridge.give_back_write(charged.as_ref());
            bridge.close(&call, account, Outcome::plain(504, "the request waited for a worker thread longer than its maximum duration (BRIDGE_REQUEST_TIMEOUT_SECONDS)", Some(1)), &body)
        } else {
            // (reading a write of the embedded Oxigraph architecture refused it before the lock: nothing went to GreyCat)
            let refused_in_reading = matches!(started, Some(Err(_)));
            let handling = match bridge.read_by_greycat(&call, &body) {
                Some(architecture) => {
                    match handled_aside(bridge, &call, &account, &body, &cancel, &reply) {
                        Some(handling) => handling,
                        // the client has left, GreyCat is still computing: the thread moves on to the next request.
                        // 499: "the client closed the connection".
                        None => Ok(Outcome {
                            architecture,
                            ..Outcome::plain(
                                499,
                                "the client left while GreyCat was computing, and GreyCat finishes on its side",
                                None,
                            )
                        }),
                    }
                }
                None => std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                    bridge.handle(&call, account.clone(), &body, cancel, started)
                })),
            };
            let outcome = handling.unwrap_or_else(|_| {
                crate::ops::warn(&format!(
                    "unexpected error while handling request {}: see the previous message",
                    call.id
                ));
                Outcome::plain(500, "internal bridge error", None)
            });
            if wrote_nothing(refused_in_reading, &outcome.response) {
                bridge.give_back_write(charged.as_ref());
            }
            // writing the log and compressing are protected the same way
            std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                bridge.close(&call, account, outcome, &body)
            }))
            .unwrap_or_else(|_| Handled {
                status: 500,
                headers: vec![("Content-Type", "text/plain; charset=utf-8".into())],
                body: b"internal bridge error".to_vec(),
                held: None,
            })
        };
        // The request's writes end before its response leaves, and are dated in the client's window then: dated
        // after it, a client that came back exactly a minute after the response could still find them counted.
        // A client gone while GreyCat computes (499) has its writes dated at that moment too, while GreyCat may be
        // writing on: a known limit.
        drop(charged);
        crate::ops::locked(&call.held_writes, "writes held by a request").clear();
        let _ = reply.send(handled);
    }
}

use crate::ops::LEFT_READS;

/// Handles a read that GreyCat computes (the GreyCat-native architecture), on a thread of its own, and returns its result.
/// Returns `None` if its client leaves first: the worker thread is freed, the read thread alone waits for GreyCat's
/// response, then discards it.
///
/// GreyCat does not stop a computation when its client hangs up. If the bridge waited for its response in the
/// worker thread, eight twelve-second reads abandoned after one second would hold all eight threads for twelve
/// seconds. The bridge cannot close its connection to GreyCat during a call (its HTTP client does not let it),
/// and that would not stop the computation: it frees what belongs to it.
///
/// What bounds the threads left on their own: no more than there are worker threads (beyond that, the worker thread
/// waits for the response itself), and the request keeps its place among its client's concurrent requests until
/// GreyCat's response (`BRIDGE_CLIENT_CONCURRENCY_LIMIT`): a client that abandons four reads is refused at the
/// fifth.
fn handled_aside(
    bridge: &Arc<Bridge>,
    call: &Arc<Call>,
    account: &Option<String>,
    body: &Bytes,
    cancel: &spareval::CancellationToken,
    reply: &oneshot::Sender<Handled>,
) -> Option<std::thread::Result<Outcome>> {
    // (finished, left): which of the read thread and the worker thread decided first
    let state = Arc::new(Mutex::new((false, false)));
    let (done, outcome) = mpsc::channel();
    let spawned = {
        let (bridge, call, account, body, cancel, state) = (
            Arc::clone(bridge),
            Arc::clone(call),
            account.clone(),
            body.clone(),
            cancel.clone(),
            Arc::clone(&state),
        );
        std::thread::Builder::new()
            .name("greycat-read".into())
            .stack_size(crate::WORKER_STACK)
            .spawn(move || {
                let handling = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                    bridge.handle(&call, account, &body, cancel, None)
                }));
                if let Ok(mut state) = state.lock() {
                    state.0 = true;
                    if state.1 {
                        LEFT_READS.fetch_sub(1, Ordering::Relaxed);
                    }
                }
                let _ = done.send(handling);
            })
    };
    if spawned.is_err() {
        // no extra thread: the read happens here, on the worker thread
        return Some(std::panic::catch_unwind(std::panic::AssertUnwindSafe(
            || bridge.handle(call, account.clone(), body, cancel.clone(), None),
        )));
    }
    loop {
        match outcome.recv_timeout(Duration::from_millis(50)) {
            Ok(handling) => return Some(handling),
            Err(mpsc::RecvTimeoutError::Disconnected) => {
                return Some(Err(Box::new("the read thread disappeared")));
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {}
        }
        if reply.is_closed() && LEFT_READS.load(Ordering::Relaxed) < bridge.config.workers {
            let Ok(mut state) = state.lock() else {
                continue;
            };
            if !state.0 {
                state.1 = true;
                LEFT_READS.fetch_add(1, Ordering::Relaxed);
                return None;
            }
        }
    }
}

/// The limit on open descriptors of this process.
fn descriptors_max() -> Option<usize> {
    let mut limit = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    // SAFETY: `getrlimit` writes into the given structure, which lives for the duration of the call.
    let read = unsafe { libc::getrlimit(libc::RLIMIT_NOFILE, &mut limit) };
    (read == 0).then(|| usize::try_from(limit.rlim_cur).unwrap_or(usize::MAX))
}

/// Serves requests until the shutdown signal. Returns the exit code: 0 if everything finished, 1 if requests were cut or the end of the log could not be written.
pub fn serve(bridge: Arc<Bridge>, listener: std::net::TcpListener) -> i32 {
    let config = bridge.config.clone();
    let (queue, waiting) = mpsc::sync_channel::<Job>(config.queue_max);
    let waiting = Arc::new(Mutex::new(waiting));
    for number in 0..config.workers {
        let (bridge, waiting) = (Arc::clone(&bridge), Arc::clone(&waiting));
        let spawned = std::thread::Builder::new()
            .name(format!("worker-{number}"))
            .stack_size(crate::WORKER_STACK)
            .spawn(move || work(&bridge, &waiting));
        if let Err(e) = spawned {
            crate::ops::warn(&format!("cannot start a worker thread: {e}"));
            return 1;
        }
    }
    // Connections are also counted per /48 in IPv6. Counted per /64 only, with the default settings
    // (64 per client, 1,000 connections), 16 /64s, that is a /60, would fill the connections of an open-access bridge. A
    // home subscription often gets a /56, a hosting provider a /48. The count applies to every request, with or without
    // an authentication header: it happens before the account is checked, and a false header must not exempt
    // anyone from it.
    // A /48 holds four times a client's share, under one sixteenth of the connections minus one: 32 with the default
    // settings, and it takes 32 /48s to fill 1,000 connections. With the sixteenth alone (62), seventeen /48s would fill
    // the bridge.
    // Connections are what is counted, from the first request (from accept, without a proxy) to the
    // close (see `Seat`).
    // With no limit per client (`BRIDGE_CLIENT_CONNECTIONS_MAX=0`), no limit per /48.
    let open_per_48 = if config.open_per_client == 0 {
        0
    } else {
        config
            .open_per_client
            .saturating_mul(4)
            .min((config.connections_max.saturating_sub(1) / 16).max(1) as u64)
    };
    let (stop, stopping) = watch::channel(false);
    let shared = Arc::new(Shared {
        bridge,
        queue,
        big_bodies: Arc::new(Semaphore::new(config.workers)),
        big_by_client: Arc::default(),
        open_by_client: Arc::default(),
        open_per_48,
        tokens_by_client: Arc::default(),
        token_admissions: Arc::new(Semaphore::new((config.workers.max(4) / 2).max(1))),
        write_lock: Arc::new(Semaphore::new(1)),
        big_waits: Arc::new(Semaphore::new((config.workers / 2).max(1))),
        readings: Arc::new(Semaphore::new(config.workers)),
        loads: Arc::new(Semaphore::new((config.workers / 2).max(1))),
        turns: Arc::default(),
        stopping,
    });
    // The connection ceiling fits under the process's descriptor limit, keeping enough to start the
    // compute processes, talk to GreyCat and write the log.
    let reserve = config.workers * 8 + 64;
    let connections_max = match descriptors_max() {
        Some(most) if config.connections_max + reserve > most => {
            let lowered = most.saturating_sub(reserve).max(16);
            crate::ops::warn(&format!(
                "WARNING: BRIDGE_CONNECTIONS_MAX ({}) does not fit under the process limit of {most} descriptors: lowered to {lowered}",
                config.connections_max
            ));
            lowered
        }
        _ => config.connections_max,
    };
    // One thread for the connections, a few threads for admission (which may wait for GreyCat) and for reading the graphs
    // an update writes. These threads parse SPARQL: they have the stack of the worker threads, reserved in
    // address space only.
    let runtime = match tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .max_blocking_threads(config.workers.max(4))
        .thread_stack_size(crate::WORKER_STACK)
        .build()
    {
        Ok(runtime) => runtime,
        Err(e) => {
            crate::ops::warn(&format!("cannot start the HTTP layer: {e}"));
            return 1;
        }
    };
    let code = runtime.block_on(async move {
        let listener = match listener
            .set_nonblocking(true)
            .and_then(|()| tokio::net::TcpListener::from_std(listener))
        {
            Ok(listener) => listener,
            Err(e) => {
                crate::ops::warn(&format!("cannot listen: {e}"));
                return 1;
            }
        };
        let signal = |kind| tokio::signal::unix::signal(kind);
        // SIGHUP also shuts down cleanly: without this it would kill the bridge outright, losing the requests in progress
        let (mut terminate, mut interrupt, mut hangup) = match (
            signal(tokio::signal::unix::SignalKind::terminate()),
            signal(tokio::signal::unix::SignalKind::interrupt()),
            signal(tokio::signal::unix::SignalKind::hangup()),
        ) {
            (Ok(terminate), Ok(interrupt), Ok(hangup)) => (terminate, interrupt, hangup),
            (Err(e), _, _) | (_, Err(e), _) | (_, _, Err(e)) => {
                crate::ops::warn(&format!("cannot catch the shutdown signal: {e}"));
                return 1;
            }
        };
        let places = Arc::new(Semaphore::new(connections_max));
        let graceful = hyper_util::server::graceful::GracefulShutdown::new();
        let mut builder = hyper::server::conn::http1::Builder::new();
        builder
            .timer(TokioTimer::new())
            .header_read_timeout(config.head_time)
            .max_buf_size(HEAD_MAX)
            .max_headers(100);
        loop {
            let accepted = tokio::select! {
                accepted = listener.accept() => accepted,
                _ = terminate.recv() => break,
                _ = interrupt.recv() => break,
                _ = hangup.recv() => break,
            };
            let (stream, peer) = match accepted {
                Ok(accepted) => accepted,
                Err(e) => {
                    // No free descriptor left, for example: the bridge listens again a little later, it does not
                    // exit. Retries with no bound on their number, on purpose: each failed attempt has its log line, at most one
                    // every `ACCEPT_RETRY` (docs: operations.md, "Fallbacks"; test:
                    // `operations_limits.rs`, `a_connection_the_system_refuses_is_retried_and_told`).
                    crate::ops::warn(&format!(
                        "connection not accepted, retrying in {} ms: {e}",
                        ACCEPT_RETRY.as_millis()
                    ));
                    tokio::time::sleep(ACCEPT_RETRY).await;
                    continue;
                }
            };
            // beyond the ceiling, the connection is closed at once: the number of descriptors stays bounded
            let Ok(place) = Arc::clone(&places).try_acquire_owned() else {
                shared
                    .bridge
                    .metrics
                    .refused_connections
                    .fetch_add(1, Ordering::Relaxed);
                continue;
            };
            // A connection that does not come from an admitted proxy (no proxy, or an address outside the
            // list of load balancers) is its own client: its slot is taken right now, and a connection
            // beyond its client's ceiling is closed at once (see `Seat`). Coming from an admitted proxy, the slot
            // is taken at the first request. The private network reaches the same port as the load balancer: without this
            // rule, one of its members would choose through `X-Forwarded-For` under which address it is counted.
            let seat: Seat = Arc::default();
            if !config.comes_from_proxy(peer.ip()) {
                let address = peer.ip().to_canonical().to_string();
                let Some(open) = shared.enter_open(&address) else {
                    shared
                        .bridge
                        .metrics
                        .refused_connections
                        .fetch_add(1, Ordering::Relaxed);
                    continue;
                };
                *crate::ops::locked(&seat, "client connection slot") =
                    Some((crate::guess_scope(&address), Arc::new(open)));
            }
            let _ = stream.set_nodelay(true);
            let busy = Arc::new(AtomicBool::new(false));
            let line = Arc::new(Line::default());
            noted(&line);
            let io = Guarded {
                inner: TokioIo::new(stream),
                busy: Arc::clone(&busy),
                idle_time: config.head_time,
                idle: None,
                line: Arc::clone(&line),
                budget: Arc::clone(&shared.bridge.bytes),
                write_time: config.write_time,
                send_time: config.send_time,
                send: None,
                tick: None,
            };
            let refusing = Arc::clone(&shared);
            let shared = Arc::clone(&shared);
            let address = peer.ip();
            let noted = Arc::clone(&line);
            let service = service_fn(move |request| {
                let (received, noted) = (
                    receive(
                        request,
                        address,
                        Arc::clone(&busy),
                        Arc::clone(&seat),
                        Arc::clone(&shared),
                    ),
                    Arc::clone(&noted),
                );
                async move {
                    let response = received.await;
                    // the connection watch learns what goes out: the response size, its room on the
                    // budget, and its identifier for the log if the send is cut
                    if let Ok(response) = &response {
                        let size = response.body().size;
                        noted.size.fetch_max(size, Ordering::Relaxed);
                        if response.body().held {
                            noted.held.fetch_add(size, Ordering::Relaxed);
                        }
                        if let Ok(mut last) = noted.last.lock() {
                            *last = (
                                response
                                    .headers()
                                    .get("X-Request-Id")
                                    .and_then(|id| id.to_str().ok())
                                    .map(str::to_owned),
                                response.body().client.clone(),
                            );
                        }
                    }
                    response
                }
            });
            let connection = graceful.watch(builder.serve_connection(io, service));
            tokio::spawn(async move {
                let ended = connection.await;
                // The connection ends with a large response not fully sent, whose send was behind
                // the required rate: its client held it without reading, or the bridge cut its send. The client
                // is set aside for a while (see `Budget`).
                // A client that was reading its response and cancels it is not set aside: it would be for ten to
                // eighty seconds, and every user of its address with it. Whoever leaves while their response
                // moves at the required rate held nothing a reading client would not have held.
                if line.held.load(Ordering::Relaxed) > 0
                    && line.behind.load(Ordering::Relaxed)
                    && let Some(client) = line.last.lock().ok().and_then(|last| last.1.clone())
                {
                    refusing.bridge.bytes.left_unread(&client);
                }
                // A response whose send the bridge cut: its log line says 200, this one says it did not
                // arrive. The cause comes from the watched connection itself.
                if let Some((reason, sent)) = line.cut.lock().ok().and_then(|mut cut| cut.take()) {
                    refusing
                        .bridge
                        .metrics
                        .cut_sends
                        .fetch_add(1, Ordering::Relaxed);
                    let now = std::time::SystemTime::now()
                        .duration_since(std::time::UNIX_EPOCH)
                        .unwrap_or_default();
                    let (id, client) = line
                        .last
                        .lock()
                        .map(|last| last.clone())
                        .unwrap_or_default();
                    let client = client.unwrap_or_else(|| address.to_string());
                    let event = serde_json::json!({
                        "timestamp": crate::ops::iso(now.as_secs()),
                        "event": "send_cut",
                        "id": id,
                        "client": client,
                        "bytes_sent": sent,
                        "reason": reason,
                    });
                    crate::ops::say(&event.to_string());
                }
                if let Err(e) = ended {
                    // A request hyper could not read (unreadable line, headers too large or too many) gets
                    // a 400 or a 431 from it: it has its log line and its count like the others.
                    if e.is_parse() || e.is_parse_too_large() {
                        // the status hyper returned: 431 for headers too large, 400 for the rest
                        let status = if e.is_parse_too_large() { 431 } else { 400 };
                        refusing.bridge.metrics.record("bridge", status, 0, 0, 0, 0);
                        let now = std::time::SystemTime::now()
                            .duration_since(std::time::UNIX_EPOCH)
                            .unwrap_or_default();
                        let event = serde_json::json!({
                            "timestamp": crate::ops::iso(now.as_secs()),
                            "event": "request_unreadable",
                            "id": format!("i{:x}", now.as_nanos()),
                            "status": status,
                            "client": address.to_string(),
                            "reason": e.to_string(),
                        });
                        crate::ops::say(&event.to_string());
                    }
                }
                drop(place);
            });
        }
        // clean shutdown: the bridge accepts nothing more, abandons the bodies still being received, and lets
        // what is being handled finish
        drop(listener);
        let _ = stop.send(true);
        // A request in progress is a request received without a response, or handed to a worker thread, or whose
        // response has not fully gone out: a write whose client has left still counts.
        let running = shared
            .bridge
            .metrics
            .open_requests
            .load(Ordering::Relaxed)
            .max(working().len() as u64)
            + sending().len() as u64;
        crate::ops::say(&format!(
            "shutdown requested: {running} requests in progress, {} s to finish",
            config.stop_time.as_secs()
        ));
        // The connections finish first, then the requests the worker threads still hold: a request
        // whose client has left has no connection any more, but it runs, and may be writing.
        let last = Instant::now() + config.stop_time;
        let connections_done = tokio::select! {
            biased;
            () = graceful.shutdown() => true,
            () = tokio::time::sleep(config.stop_time) => false,
        };
        while !working().is_empty() && Instant::now() < last {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        let cut = working();
        if connections_done && cut.is_empty() {
            crate::ops::say("shutdown: all requests in progress have finished");
            // a log whose end is lost is also reported through the exit code
            i32::from(!crate::ops::log_flushed(Duration::from_secs(10)))
        } else {
            // requests are cut: the log says which, and the exit code tells whoever asked for the shutdown
            // Each cut request has its line in the request log, with its identifier: a write cut here
            // may have gone out, and GreyCat may still apply it. Each response not fully sent has its
            // `send_cut` line.
            let open = shared.bridge.metrics.open_requests.load(Ordering::Relaxed);
            let unsent = sending();
            // those the HTTP layer still holds without a worker thread having received them
            let waiting: Vec<(String, String)> = received()
                .into_iter()
                .filter(|(id, _)| !cut.iter().any(|(working, _)| working == id))
                .collect();
            crate::ops::warn(&format!(
                "shutdown: {} requests did not finish in time, they are cut",
                open.max((cut.len() + unsent.len()) as u64)
                    .max((cut.len() + waiting.len()) as u64)
            ));
            let now = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap_or_default();
            for (id, what) in waiting.iter().take(100) {
                crate::ops::warn(&format!(
                    "shutdown: request {id} cut before handling ({what})"
                ));
                let event = serde_json::json!({
                    "timestamp": crate::ops::iso(now.as_secs()),
                    "event": "request_cut",
                    "id": id,
                    "request": what,
                    "reason": "bridge shutdown: the request had not reached a worker thread yet \
                               (admission waiting for GreyCat, body being received). \
                               Nothing was written.",
                });
                crate::ops::say(&event.to_string());
            }
            for (id, what) in cut.iter().take(100) {
                crate::ops::warn(&format!(
                    "shutdown: request {id} cut while being handled ({what})"
                ));
                let event = serde_json::json!({
                    "timestamp": crate::ops::iso(now.as_secs()),
                    "event": "request_cut",
                    "id": id,
                    "request": what,
                    "reason": "bridge shutdown: the handling did not finish in time. \
                               If the request was writing, the write may have gone out, \
                               and GreyCat may still apply it.",
                });
                crate::ops::say(&event.to_string());
            }
            for (id, client, size, sent) in unsent.iter().take(100) {
                shared
                    .bridge
                    .metrics
                    .cut_sends
                    .fetch_add(1, Ordering::Relaxed);
                let event = serde_json::json!({
                    "timestamp": crate::ops::iso(now.as_secs()),
                    "event": "send_cut",
                    "id": id,
                    "client": client,
                    "bytes": size,
                    "bytes_sent": sent,
                    "reason": "bridge shutdown: the response had not fully gone out",
                });
                crate::ops::say(&event.to_string());
            }
            crate::ops::log_flushed(Duration::from_secs(10));
            1
        }
    });
    // The executor, when dropped, would wait for its blocking tasks to end. An admission waiting for GreyCat
    // (health check, reading a token) would therefore hold back the bridge's exit until its call ends, well past a
    // one-second shutdown timeout. The shutdown timeout has passed: nothing is waited for any more.
    runtime.shutdown_background();
    code
}
