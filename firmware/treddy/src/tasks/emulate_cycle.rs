//! The 14-key emulate burst loop.
//!
//! Reads directly from `SafetyController` through `safety_core::cycle::EmulationCycle`,
//! which owns both PLAN entry step 6 (the FIRST transmitted burst after emulate
//! entry encodes hmph=0/inc=0 even if the owner commanded motion during the
//! entry window) and the 3-hour no-change timeout.

use crate::context::{lock, FirmwareContext};
use crate::hal::wdt;
use crate::logi;
use crate::tasks::{delay_ms, EMULATE_BURST_GAP_MS};
use safety_core::cycle::EmulationCycle;

pub fn run(ctx: &'static FirmwareContext) -> ! {
    if !wdt::subscribe_current_task() {
        wdt::abort(c"emulate_cycle: task WDT subscribe failed");
    }
    logi!("emulate_cycle task started (WDT-supervised)");

    let mut cycle = EmulationCycle::new();

    loop {
        wdt::feed();

        // PLAN NORMAL EXIT, STEP 1: "transmit and finish a complete zero
        // frame", before step 2 waits for the gap and step 3 opens K1.
        //
        // This task owns the motor writer, so this is the only place the
        // obligation can be discharged. The controller records the obligation
        // (`take_exit_zero_frame` hands out an unforgeable token exactly once)
        // and the serial engine refuses to qualify the exit gap while it is
        // outstanding — which is what makes step 1 actually precede step 3
        // rather than racing it.
        //
        // FAIL-SAFE, NOT FAIL-BLOCKING: nothing here can hold the relay
        // closed. The controller's own 1 s exit-gap deadline fires regardless
        // and opens K1 immediately (N19), and every emergency path is
        // untouched, so a wedged writer costs at most that deadline.
        let owed = {
            let mut g = lock(&ctx.guarded);
            g.controller.take_exit_zero_frame()
        };
        if let Some(proof) = owed {
            let mut burst = crate::tasks::burst_buffer::BurstBuffer::new();
            EmulationCycle::write_zero_frame(&mut burst);
            // TX with the SAFETY LOCK RELEASED (as the burst path does): the
            // writer waits for tx-done, which is what "and FINISH" means.
            let tx_ok = {
                let mut w = lock(&ctx.writer);
                burst.replay(&mut *w)
            };
            // ONLY NOW is step 1 complete. Discharging before tx-done (or on a
            // failed TX) would let the serial engine qualify the exit gap
            // without a finished zero frame at the motor. On failure, requeue
            // so the next tick retries while the 1 s exit-gap deadline stays
            // authoritative.
            if tx_ok {
                lock(&ctx.guarded).controller.discharge_exit_zero_frame(proof);
            } else {
                lock(&ctx.guarded).controller.requeue_exit_zero_frame(proof);
            }
        }

        // (a) Run the cycle under the safety lock, but RECORD the burst
        // instead of transmitting it. `uart_wait_tx_done` waits up to
        // 100 ms per write and a burst is up to 4 writes, so transmitting
        // here would exclude the serial engine from the safety lock for
        // ~400 ms — delaying TREAD_OK, relay feedback, console freshness
        // and every deadline. TX stays outside the safety lock for exactly
        // this reason.
        let (sent, burst) = {
            let mut g = lock(&ctx.guarded);
            let now = ctx.clock.now();
            let mut burst = crate::tasks::burst_buffer::BurstBuffer::new();
            let sent = cycle.tick(now, &mut g.controller, &mut burst);
            (sent, burst)
        };

        // (b) Transmit with the SAFETY LOCK RELEASED, holding only the
        // writer lock. Only once every frame of the burst has actually been
        // transmitted is the entry-zero gate lifted.
        if sent {
            let tx_ok = {
                let mut w = lock(&ctx.writer);
                burst.replay(&mut *w)
            };
            if tx_ok {
                cycle.on_burst_sent();
            }
        }
        delay_ms(EMULATE_BURST_GAP_MS);
    }
}
