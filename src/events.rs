//! One wakeup channel per CLI process. Signal handlers only touch atomics and write(2).
use std::{
    ffi::c_void,
    io::{self, Read},
    os::{
        fd::{AsRawFd, IntoRawFd},
        unix::net::UnixStream,
    },
    ptr,
    sync::atomic::{AtomicI32, Ordering},
};

static CANCEL: AtomicI32 = AtomicI32::new(0);
static WRITER: AtomicI32 = AtomicI32::new(-1);

fn notify() {
    // The write end is nonblocking and retained until process exit. A full
    // buffer already wakes poll. Preserve errno across asynchronous delivery.
    unsafe {
        let saved = *libc::__error();
        libc::write(WRITER.load(Ordering::Relaxed), b"x".as_ptr().cast(), 1);
        *libc::__error() = saved;
    }
}

extern "C" fn signal(sig: i32) {
    if sig != libc::SIGCHLD {
        let _ = CANCEL.compare_exchange(0, sig, Ordering::Relaxed, Ordering::Relaxed);
    }
    notify();
}

extern "C" fn memory_changed(_: *mut c_void) {
    notify();
}

unsafe extern "C" {
    static _dispatch_source_type_memorypressure: u8;
    fn dispatch_source_create(
        kind: *const u8,
        handle: usize,
        mask: usize,
        queue: *mut c_void,
    ) -> *mut c_void;
    fn dispatch_source_set_event_handler_f(
        source: *mut c_void,
        callback: extern "C" fn(*mut c_void),
    );
    fn dispatch_resume(source: *mut c_void);
}

pub struct Events {
    reader: UnixStream,
    monitoring: bool,
}

impl Events {
    pub fn install() -> io::Result<Self> {
        let (reader, writer) = UnixStream::pair()?;
        reader.set_nonblocking(true)?;
        writer.set_nonblocking(true)?;
        WRITER.store(writer.into_raw_fd(), Ordering::Relaxed);
        for sig in [libc::SIGINT, libc::SIGHUP, libc::SIGTERM, libc::SIGCHLD] {
            // sigaction resets caught handlers on exec. Don't ignore SIGCHLD:
            // waitpid must still deliver the command's real exit status.
            unsafe {
                let mut action: libc::sigaction = std::mem::zeroed();
                action.sa_sigaction = signal as *const () as usize;
                action.sa_flags = libc::SA_RESTART;
                libc::sigemptyset(&mut action.sa_mask);
                if libc::sigaction(sig, &action, ptr::null_mut()) < 0 {
                    return Err(io::Error::last_os_error());
                }
            }
        }
        Ok(Self {
            reader,
            monitoring: false,
        })
    }

    pub fn cancel(&self) -> Option<i32> {
        match CANCEL.load(Ordering::Relaxed) {
            0 => None,
            sig => Some(sig),
        }
    }

    pub fn monitor_memory(&mut self) {
        if !self.monitoring {
            self.monitoring = true;
            // DISPATCH_MEMORYPRESSURE_NORMAL. Lazily retain this single source
            // for the lifetime of this run. No borrowed Rust data in callbacks.
            unsafe {
                let source = dispatch_source_create(
                    &raw const _dispatch_source_type_memorypressure,
                    0,
                    1,
                    ptr::null_mut(),
                );
                if !source.is_null() {
                    dispatch_source_set_event_handler_f(source, memory_changed);
                    dispatch_resume(source);
                }
            }
        }
    }

    pub fn wait(&mut self, seconds: f64) -> io::Result<()> {
        let mut fd = libc::pollfd {
            fd: self.reader.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        let millis = (seconds.max(0.0) * 1000.0).ceil() as i32;
        // fd points to exactly one valid, live pollfd.
        let result = unsafe { libc::poll(&mut fd, 1, millis) };
        if result < 0 {
            let err = io::Error::last_os_error();
            if err.kind() != io::ErrorKind::Interrupted {
                return Err(err);
            }
        } else if result > 0 {
            // One byte suffices. Pending bytes simply cause another state check.
            if self.reader.read(&mut [0; 128])? == 0 {
                return Err(io::Error::from(io::ErrorKind::UnexpectedEof));
            }
        }
        Ok(())
    }
}
