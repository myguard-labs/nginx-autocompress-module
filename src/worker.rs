// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

//! The load controller of this worker, for all of its locations with `autocompress on`.
//! src/load.rs has the rules, and this gives them the clocks and the time to look.
//!
//! There is no timer: a response looks if the last look is old enough. So an idle worker
//! does nothing, and the time without responses counts as rest, which it was.
//!
//! A worker runs all filters on one thread, so a thread-local controller is one for each
//! worker without a lock. Each decides for itself.

use core::cell::RefCell;
use core::mem::ManuallyDrop;
use core::time::Duration;
use std::path::Path;
use std::time::Instant;

use nginx_sys::{NGX_LOG_INFO, NGX_LOG_NOTICE, ngx_log_t, ngx_msec_t};
use ngx::ngx_log_error;

use crate::choose::{STEPS, Settings, Table};
use crate::load::{Controller, EVERY, Limits, Meter, SCHEDSTAT, Sample, Shares};

// src/request.c
unsafe extern "C" {
    pub safe fn autocompress_cpu_time() -> u64;
}

struct Worker {
    meter: Meter,
    controller: Controller<STEPS>,
    step: usize,
    /// nginx's clock at the last look, and the other one.
    looked: ngx_msec_t,
    time: Instant,
    /// The time in the compressors since then.
    own: Duration,
}

thread_local! {
    // ManuallyDrop, because a thread-local destructor would keep the module loaded after
    // nginx unloads it. The end of the process closes the file.
    static WORKER: ManuallyDrop<RefCell<Option<Worker>>> =
        const { ManuallyDrop::new(RefCell::new(None)) };
}

/// Starts to look at the load. In the worker itself, see `SCHEDSTAT`.
///
/// # Safety
/// `log` must be live.
pub unsafe fn start(clock: ngx_msec_t, log: *mut ngx_log_t) {
    let now = Instant::now();
    let cpu_time = || autocompress_cpu_time();
    let meter = Meter::new(Path::new(SCHEDSTAT), cpu_time, now);
    if !meter.sees_waiting() {
        ngx_log_error!(
            NGX_LOG_NOTICE,
            log,
            "autocompress: no {SCHEDSTAT}, so only the work of nginx itself counts as load, \
             not that of other processes"
        );
    }
    // The look ahead takes these costs for all locations. With other codings or preferences
    // it is somewhat off, which costs a few more changes.
    let costs = Table::new(&Settings::default()).costs();
    let worker = Worker {
        meter,
        controller: Controller::new(Limits::default(), costs, now),
        step: 0,
        looked: clock,
        time: now,
        own: Duration::ZERO,
    };
    WORKER.with(|place| place.replace(Some(worker)));
}

/// The step of the load, for a response that begins now by nginx's clock.
///
/// # Safety
/// `log` must be live.
pub unsafe fn step(clock: ngx_msec_t, log: *mut ngx_log_t) -> usize {
    WORKER.with(|worker| {
        let mut worker = worker.borrow_mut();
        let Some(worker) = worker.as_mut() else {
            return 0;
        };
        if clock.wrapping_sub(worker.looked) >= EVERY.as_millis() as ngx_msec_t {
            worker.looked = clock;
            // SAFETY: see above.
            unsafe { worker.look(log) };
        }
        worker.step
    })
}

/// Adds time that a compressor took. Only the look ahead of a step back needs it, so
/// responses that began at step 0 can leave it out.
pub fn spent(time: Duration) {
    WORKER.with(|worker| {
        if let Some(worker) = worker.borrow_mut().as_mut() {
            worker.own += time;
        }
    });
}

impl Worker {
    /// # Safety
    /// `log` must be live.
    #[cold]
    unsafe fn look(&mut self, log: *mut ngx_log_t) {
        let now = Instant::now();
        let Some(Shares { running, waiting }) = self.meter.sample(now) else {
            return;
        };
        let passed = now.saturating_duration_since(self.time).as_secs_f64();
        let step = self.controller.step(Sample {
            time: now,
            demand: running + waiting,
            own: self.own.as_secs_f64() / passed,
        });
        (self.time, self.own) = (now, Duration::ZERO);
        if step != self.step {
            self.step = step;
            ngx_log_error!(
                NGX_LOG_INFO,
                log,
                "autocompress: load step {step}, running {:.0}%, waiting {:.0}%",
                running * 100.0,
                waiting * 100.0
            );
        }
    }
}
