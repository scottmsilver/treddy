//! The board's JSON output for programs. No allocation, no recursion, no panic.
//!
//! Names are emitted verbatim: whatever stores a name (`ble::treddy` for a
//! program loaded over Bluetooth) replaces control bytes, `"` and `\` first, so
//! there is no escape path here to get wrong.

use crate::model::Program;
use crate::state::{Encouragement, ProgramState, CHEER_MESSAGES, MILESTONE_MESSAGES};
use core::fmt::Write;
use safety_core::units::Micros;

// --- serialisation --------------------------------------------------------

/// tenths of mph -> `12.0`. No float, so no locale, no `%f`, no NaN.
fn write_tenths<W: Write>(w: &mut W, tenths: i32) -> core::fmt::Result {
    write!(w, "{}.{}", tenths / 10, (tenths % 10).abs())
}

/// half-percent -> `15.0` / `2.5`.
fn write_half_pct<W: Write>(w: &mut W, half: i32) -> core::fmt::Result {
    write!(w, "{}.{}", half / 2, if half % 2 == 0 { 0 } else { 5 })
}

/// The `program` object. Names are already sanitised, so they are emitted
/// verbatim.
pub fn write_program<W: Write>(w: &mut W, p: &Program) -> core::fmt::Result {
    write!(
        w,
        r#"{{"name":"{}","manual":{},"intervals":["#,
        p.name.as_str(),
        p.manual
    )?;
    for (n, iv) in p.intervals().iter().enumerate() {
        if n > 0 {
            w.write_char(',')?;
        }
        write!(w, r#"{{"name":"{}","duration":{},"speed":"#, iv.name.as_str(), iv.duration_s())?;
        write_tenths(w, iv.speed.get())?;
        w.write_str(r#","incline":"#)?;
        write_half_pct(w, iv.incline.get())?;
        w.write_char('}')?;
    }
    w.write_str("]}")
}

/// `f"{x:g}"` for a value in tenths: `2`, `2.5`.
fn write_tenths_g<W: Write>(w: &mut W, tenths: i32) -> core::fmt::Result {
    if tenths % 10 == 0 {
        write!(w, "{}", tenths / 10)
    } else {
        write!(w, "{}.{}", tenths / 10, (tenths % 10).abs())
    }
}

/// `f"{x:g}"` for a value in half-percent: `3`, `2.5`.
fn write_half_g<W: Write>(w: &mut W, half: i32) -> core::fmt::Result {
    if half % 2 == 0 {
        write!(w, "{}", half / 2)
    } else {
        write!(w, "{}.5", half / 2)
    }
}

/// The text of an encouragement, exactly as `_check_encouragement` builds it.
pub fn write_encouragement<W: Write>(w: &mut W, e: Encouragement) -> core::fmt::Result {
    match e {
        Encouragement::Milestone(pct) => {
            let text = MILESTONE_MESSAGES
                .iter()
                .find(|(p, _)| *p == pct)
                .map_or("", |(_, t)| *t);
            w.write_str(text)
        }
        Encouragement::Cheer(i) => {
            w.write_str(CHEER_MESSAGES[i as usize % CHEER_MESSAGES.len()])
        }
        Encouragement::Countdown {
            value,
            minutes,
            next,
        } => {
            if minutes {
                let unit = if value == 1 { "minute" } else { "minutes" };
                write!(w, "<<{}>> {} ", value, unit)?;
            } else {
                write!(w, "<<{}>>s ", value)?;
            }
            match next {
                None => w.write_str("til the end"),
                Some((None, None)) => w.write_str("til next section"),
                Some((speed, incline)) => {
                    w.write_str("til ")?;
                    if let Some(sp) = speed {
                        write_tenths_g(w, sp.get())?;
                        w.write_str("mph")?;
                        if incline.is_some() {
                            w.write_str(" and ")?;
                        }
                    }
                    if let Some(inc) = incline {
                        write_half_g(w, inc.get())?;
                        w.write_char('%')?;
                    }
                    Ok(())
                }
            }
        }
    }
}

/// The board's program state, with elapsed seconds live at `now`
/// ([`ProgramState::live_elapsed`]) so a report never repeats a stale second
/// between `interval_executor` ticks. `encouragement` appears only while one is
/// pending.
pub fn write_state<W: Write>(w: &mut W, s: &ProgramState, now: Micros) -> core::fmt::Result {
    let (interval_elapsed, total_elapsed) = s.live_elapsed(now);
    w.write_char('{')?;
    w.write_str(r#""type":"program","program":"#)?;
    match s.program() {
        Some(p) => write_program(w, p)?,
        None => w.write_str("null")?,
    }
    write!(
        w,
        r#","running":{},"paused":{},"completed":{},"current_interval":{},"interval_elapsed":{},"total_elapsed":{},"total_duration":{}"#,
        s.running(),
        s.paused(),
        s.completed(),
        s.current_interval(),
        interval_elapsed,
        total_elapsed,
        s.total_duration()
    )?;
    if let Some(e) = s.encouragement() {
        // Every text is fixed ASCII/UTF-8 with no quote or backslash, so it
        // is emitted verbatim (the bound test below checks all of them).
        w.write_str(r#","encouragement":""#)?;
        write_encouragement(w, e)?;
        w.write_char('"')?;
    }
    w.write_char('}')
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::Interval;
    use safety_core::units::{InclineHalfPct, SpeedTenths};

    fn one_interval() -> Program {
        let mut p = Program::new("T", false);
        p.push(Interval::new("A", 60, SpeedTenths::new(20), InclineHalfPct::ZERO));
        p
    }

    #[test]
    fn every_encouragement_needs_no_escaping() {
        // The text is emitted verbatim, so check every one that can be produced.
        let mut all = Vec::new();
        for (pct, _) in crate::state::MILESTONE_MESSAGES {
            all.push(Encouragement::Milestone(pct));
        }
        for i in 0..CHEER_MESSAGES.len() as u8 {
            all.push(Encouragement::Cheer(i));
        }
        let wide = (Some(SpeedTenths::new(115)), Some(InclineHalfPct::new(29)));
        for next in [None, Some((None, None)), Some(wide)] {
            all.push(Encouragement::Countdown { value: 30, minutes: false, next });
            all.push(Encouragement::Countdown { value: 10, minutes: true, next });
        }
        for e in all {
            let mut t = String::new();
            write_encouragement(&mut t, e).unwrap();
            assert!(!t.is_empty(), "{e:?}");
            assert!(!t.contains('"') && !t.contains('\\'), "{t}");
        }
    }

    #[test]
    fn g_formatting() {
        let mut t = String::new();
        write_encouragement(
            &mut t,
            Encouragement::Countdown {
                value: 5,
                minutes: false,
                next: Some((Some(SpeedTenths::new(65)), Some(InclineHalfPct::new(5)))),
            },
        )
        .unwrap();
        assert_eq!(t, "<<5>>s til 6.5mph and 2.5%");
        t.clear();
        write_encouragement(
            &mut t,
            Encouragement::Countdown {
                value: 2,
                minutes: true,
                next: Some((None, Some(InclineHalfPct::new(6)))),
            },
        )
        .unwrap();
        assert_eq!(t, "<<2>> minutes til 3%");
    }

    #[test]
    fn write_state_has_the_shape_the_app_reads() {
        let mut st = ProgramState::new();
        let mut out = String::new();
        write_state(&mut out, &st, Micros::ZERO).unwrap();
        assert_eq!(
            out,
            r#"{"type":"program","program":null,"running":false,"paused":false,"completed":false,"current_interval":0,"interval_elapsed":0,"total_elapsed":0,"total_duration":0}"#
        );

        st.load(one_interval());
        st.start(Micros::ZERO, 0, 0);
        out.clear();
        write_state(&mut out, &st, Micros::ZERO).unwrap();
        assert!(out.contains(r#""running":true"#), "{out}");
        assert!(out.contains(r#""total_duration":60"#), "{out}");
        assert!(
            out.contains(r#""program":{"name":"T","manual":false,"intervals":[{"name":"A","duration":60,"speed":2.0,"incline":0.0}]}"#),
            "{out}"
        );
    }

    #[test]
    fn numbers_render_with_one_decimal_like_every_ui_in_this_project() {
        let mut s = String::new();
        write_tenths(&mut s, 120).unwrap();
        assert_eq!(s, "12.0");
        s.clear();
        write_tenths(&mut s, 5).unwrap();
        assert_eq!(s, "0.5");
        s.clear();
        write_half_pct(&mut s, 11).unwrap();
        assert_eq!(s, "5.5");
        s.clear();
        write_half_pct(&mut s, 30).unwrap();
        assert_eq!(s, "15.0");
    }

    #[test]
    fn write_state_renders_live_elapsed_without_mutating_state() {
        let mut st = ProgramState::new();
        st.load(one_interval());
        st.start(Micros::ZERO, 0, 0);
        st.tick(Micros::from_secs(3));
        let mut out = String::new();
        write_state(&mut out, &st, Micros::new(4_100_000)).unwrap();
        assert!(out.contains(r#""interval_elapsed":4,"total_elapsed":4"#), "{out}");
        assert_eq!(st.interval_elapsed(), 3);
        assert_eq!(st.total_elapsed(), 3);
    }
}
