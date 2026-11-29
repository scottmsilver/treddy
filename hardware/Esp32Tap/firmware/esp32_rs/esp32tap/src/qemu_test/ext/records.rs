//! Records, time and profile verbs (WP-E). Test image only.
//!
//! The scenarios in `test_records_parity.py` / `test_profiles_multi.py` need
//! three things HTTP cannot give them: a clock (QEMU's user-mode network
//! reaches no time server), a hook that stands in for the session recorder's
//! write-back (`records::write_back_program` has no HTTP caller), and a way to
//! fill the run set without running fifty real sessions.

use crate::net::store::{self, Which};
use crate::qt;
use program_core::record::{self, Run};

/// NEVER INLINED, and neither is any arm that holds an `Entry`. The `qemu_test`
/// task has a 6 KB stack and `shim_task::dispatch` runs on it for EVERY verb:
/// an inlined arm with a ~1 KB `Entry` (and the `Option` copies around it)
/// inflates that one frame for all of them, which overflowed the task on boot.
/// The heavy arms get their own frames, paid only by the verb that needs them.
#[inline(never)]
pub fn dispatch(verb: &str, args: &str) -> bool {
    match verb {
        // `QT time_set <epoch>` acts as if SNTP had synced to that time; `0`
        // un-syncs.
        "time_set" => {
            crate::net::time::set_for_test(args.trim().parse().unwrap_or(0));
            qt!("QTOK time_set now={}", crate::net::time::now_epoch().unwrap_or(0));
        }
        // `QT rec_wb <history id> <new program name>`: the write-back the
        // session recorder will call, with the program renamed so the effect
        // is visible through the history list.
        "rec_wb" => on_big_stack(args, rec_wb),
        // `QT rec_progress <history id> <elapsed_s> <last_interval>`: what a
        // stopped session leaves behind, without running one.
        "rec_progress" => on_big_stack(args, rec_progress),
        // `QT rec_load_saved <name>`: the coach's `load_workout` hook.
        "rec_load_saved" => {
            on_big_stack(args, |a| {
                qt!(
                    "QTOK rec_load_saved ok={}",
                    crate::net::records::load_saved_workout(a.trim()) as u32
                );
            });
        }
        // `QT run_fill <n>`: append `n` finished runs, each with its own program
        // fingerprint, so the run index is as wide as it gets.
        "run_fill" => {
            let n: u32 = args.trim().parse().unwrap_or(0);
            let Ok(mut lease) = reqbudget::admit(reqbudget::SLOT_BYTES) else {
                qt!("QTERR run_fill busy");
                return true;
            };
            let mut wrote = 0u32;
            for i in 0..n {
                let ok = store::with(|st| {
                    let mut r = Run::new("", "Filler", true);
                    r.id = st.next_run_id();
                    r.fp = 0x1000 + i as u64;
                    r.elapsed_s = 60 + i;
                    r.end_reason = record::EndReason::UserStop;
                    st.put_run(None, &r, lease.buf())
                });
                if ok == Some(true) {
                    wrote += 1;
                }
            }
            qt!("QTOK run_fill wrote={}", wrote);
        }
        // `QT export_count`: how many records `export_all`/`export_runs` visit.
        "export_count" => {
            let (mut h, mut w, mut r) = (0u32, 0u32, 0u32);
            store::export_all(&mut |which, _| match which {
                Which::History => h += 1,
                Which::Workouts => w += 1,
            });
            store::export_runs(&mut |_| r += 1);
            qt!("QTOK export_count history={} workouts={} runs={}", h, w, r);
        }
        _ => return false,
    }
    true
}

/// The heavy verbs run on the `qemu_test` task itself, whose stack is sized in
/// `main.rs` for exactly them (a few `Entry` values, ~1 KB each, plus what the
/// store's decode adds). Spawning a private thread here instead is refused by
/// `check_wdt_chain.py`: `spawn_pinned` is the only spawn path.
fn on_big_stack(args: &str, f: fn(&str)) {
    f(args);
}

#[inline(never)]
fn rec_wb(args: &str) {
    let (id, name) = args.split_once(' ').unwrap_or((args, ""));
    let Ok(mut lease) = reqbudget::admit(reqbudget::SLOT_BYTES) else {
        qt!("QTERR rec_wb busy");
        return;
    };
    let found = store::with(|st| st.find(Which::History, id, lease.buf())).flatten();
    let Some((_, mut e)) = found else {
        qt!("QTERR rec_wb not_found");
        return;
    };
    e.program.name = safety_core::FixedStr::from_str_truncating(name.trim());
    qt!("QTOK rec_wb ok={}", crate::net::records::write_back_program(id, &e.program) as u32);
}

#[inline(never)]
fn rec_progress(args: &str) {
    let mut it = args.split_whitespace();
    let (Some(id), Some(el), Some(iv)) = (it.next(), it.next(), it.next()) else {
        qt!("QTERR rec_progress args");
        return;
    };
    let Ok(mut lease) = reqbudget::admit(reqbudget::SLOT_BYTES) else {
        qt!("QTERR rec_progress busy");
        return;
    };
    let ok = store::with(|st| {
        let buf = lease.buf();
        let (pos, mut e) = st.find(Which::History, id, buf)?;
        e.last_elapsed_s = el.parse().ok()?;
        e.last_interval = iv.parse().ok()?;
        Some(st.put(Which::History, Some(pos), &e, buf))
    })
    .flatten();
    qt!("QTOK rec_progress ok={}", ok.unwrap_or(false) as u32);
}
