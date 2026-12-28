/// FT8/FT4 full decode pipeline orchestrator.
/// Integrates sync → demod → LDPC → CRC → unpack → subtract → re-scan.

pub mod ap;
pub mod baseband;
pub mod buffer;
pub mod crc14;
pub mod fft_cache;
pub mod ldpc;
pub mod osd;
pub mod params;
pub mod rx_loop;
pub mod subtract;
pub mod sync;
pub mod unpack;

use params::{FT8, FT4, Params};
use sync::{compute_spectrogram, find_candidates_ft8, find_candidates_ft4, Candidate, Spectrogram};
use crc14::check_crc;
use unpack::unpack77;
use subtract::{bits_to_symbols_ft8, bits_to_symbols_ft4, estimate_ft8, estimate_ft4, apply_estimate};
use serde::Serialize;
use rayon::prelude::*;

/// Per-pass phase timing, reported alongside that pass's results via
/// on_pass_results - see decode_ft8's doc comment. Four fixes in a row
/// (streaming delivery, FFT-plan caching, LDPC-graph caching, tokio
/// blocking-pool keep-alive) each targeted a DIFFERENT plausible mechanism
/// and NONE moved the live-measured pass_elapsed_s number at all (stayed
/// ~1.08s across all of them, regardless of n_results 0-26). That flatness
/// pattern plus zero response to four independent fixes means guessing
/// again isn't productive - this struct exists to make the NEXT live log
/// show the exact phase breakdown directly instead of another single
/// ambiguous total, so whatever is actually slow becomes visible by name.
#[derive(Debug, Clone, Copy, Default)]
pub struct PassTiming {
    pub spec_ms:        f64,
    pub find_cand_ms:   f64,
    pub par_decode_ms:  f64,
    pub n_cand:         usize,
    // Sum of per-candidate CPU time (across ALL rayon worker threads, so
    // these are CPU-seconds, not wall-clock - will each exceed par_decode_ms
    // once parallelism kicks in). Added after cutting LDPC max_iters 50->30
    // had ZERO measurable effect on live par_decode_ms (still ~1038ms,
    // unchanged from ~1050-1070ms baseline) - that result rules out LDPC
    // iteration count as the dominant cost and points at something in
    // refine/demod/LLR instead, but guessing again isn't warranted until
    // that's actually confirmed by name. These two sums split par_decode_ms's
    // single closure into "refine+extract_tone_power+LLR build" vs "bp_decode
    // itself" so the next live log shows which one is really eating the CPU.
    pub demod_ms_sum:   f64,
    pub ldpc_ms_sum:    f64,
    // CPU-seconds spent in OSD (osd.rs), summed across rayon threads, same
    // accounting convention as ldpc_ms_sum. Only non-zero for candidates
    // where BP itself failed to converge - see the OSD fallback at the
    // bp_decode call site below.
    pub osd_ms_sum:     f64,
    // Same accounting, for AP (ap.rs) - only non-zero when ap_hints is
    // non-empty AND BP itself failed to converge. AP retries a FULL
    // bp_decode per hypothesis (much more expensive per-attempt than
    // OSD's re-encode), so this is worth watching separately if the
    // budget ever gets tight with AP enabled.
    pub ap_ms_sum:      f64,
}

#[derive(Debug, Clone, Serialize)]
pub struct DecodeResult {
    pub freq_hz:        f32,
    pub time_offset_s:  f32,
    pub snr_db:         f32,
    pub message:        String,
    pub call_to:        String,
    pub call_de:        String,
    pub report_or_grid: String,
    pub mode:           String,
    // patrz Ft8Message::is_dxpedition/sender_call w unpack.rs
    pub is_dxpedition:  bool,
    pub sender_call:    String,
    pub msg_type:       &'static str,
}

// Passes over the window after subtracting each pass's successful decodes:
// pass 1 finds whatever is cleanly visible, subtracting those signals can
// reveal weaker ones that were masked by/overlapping with them in
// frequency. Diminishing returns after a few passes, so capped low to
// bound CPU cost (each pass re-runs the full candidate search + LDPC over
// every candidate).
const MAX_SUBTRACT_PASSES: usize = 4;

// Wall-clock budget for the ENTIRE decode_ft8/decode_ft4 call (all passes +
// subtraction combined), measured from when the window's audio snapshot is
// handed in. Each subtraction is an FFT over close to the whole window
// buffer (subtract.rs's nfft is ~audio.len()), done once per successfully
// decoded signal - on a busy band (measured live: 20-25+ decodes per FT8
// window) that cost stacked up enough to blow past the 15s/7.5s window
// itself, confirmed by a receive-side timestamp diagnostic in webapp.py
// showing decode results landing 14.5-14.7s into their own 15s window
// (should be ~0-3s). That left the operator's correct reply window already
// expired by the time a decode was even visible to click - every reply
// then had to wait a full extra ~15s cycle. Once this budget is exceeded,
// already-decoded signals are kept (no lost QSOs) but further subtraction/
// extra passes are skipped, trading the multi-pass masked-signal recovery
// for staying inside the real-time deadline - see the deadline checks below.
//
// Budget is tight ON PURPOSE: an FT8 window is 15s and one transmission is
// 12.64s long, so the operator's OWN reply window only has 15-12.64=2.36s
// of slack total between "the reply window starts" and "there's no longer
// enough room left in it to fit our transmission" - and that whole 2.36s
// budget has to cover RX settle+decode, TCP/JSON, Python-side processing,
// AND the human noticing/clicking the decode. A first attempt at 6.0s
// still left decodes landing 10s into their window (measured live) -
// pass 0's OWN end-of-pass subtractions alone (one FFT-heavy call per
// decoded signal) were eating most of that before the "start pass 2?"
// check even ran. Tightened hard so subtraction only gets whatever time is
// left after the base candidate-search+LDPC decode (which was already
// real-time-safe before SIC was added) - full multi-pass benefit survives
// on quiet bands where that finishes fast, degrades gracefully toward
// "no subtraction, decode only" (the pre-SIC baseline) as band activity
// (and thus decode cost) rises, instead of blowing the deadline outright.
//
// Tightened further (1.0s -> 0.5s) after parallelizing candidate decoding
// (see decode_and_subtract's rayon par_iter phase below): parallelism
// alone recovered full pre-parallel decode quality at 1.0s, so a live test
// after that change measured pos_in_win at a MUCH better ~1.4s (was
// 10-14s) - but even so, a manual "click a fresh CQ" reply still missed
// its immediate reply window almost every time. The reason: the window's
// total slack is only 2.36s (15-12.64s), and 1.0s of RX alone was already
// eating most of it, leaving under a second for TCP/Python/UI/human
// reaction - nowhere near enough margin for a human to reliably click in
// time.
// Measured against the WSJT-X reference file: 0.5s costs only 1 signal
// out of 67 vs 1.0s (parallelism had already made the budget nearly
// irrelevant to quality - the real cost only shows up below ~0.3s).
const FT8_TIME_BUDGET_S: f64 = 0.5;

// Pelny OSD (osd::osd_full) gdy BP nie zbiegl: na ilu zestawach LLR z
// baseband::demod_ft8 probowac i na ilu najmniej pewnych bitach bazy robic
// rzad 2 (pary bitow, width*(width-1)/2 prob).
// SNR w skali WSJT-X (pasmo 2500 Hz) z tonow zdekodowanego komunikatu:
// przesuniecie = 10*log10(2500 / szerokosc binu) + poprawka kalibracyjna
// wzgledem jt9 na probkach referencyjnych.
const SNR_OFFSET_FT8: f32 = -13.5;
const SNR_OFFSET_FT4: f32 = -13.7;

const OSD_LLR_SETS: usize = 4;
const OSD_ORDER2_WIDTH: usize = 40;
// OSD (wiele prob na kandydata) moze "trafic" CRC na samym szumie. Zmierzone
// na 600 plikach szumu (ft8sim -40 dB): wszystkie takie fantomy mialy nsync
// 7..9, prawdziwe dekody z OSD na probkach referencyjnych 11+ (jeden FT4: 9).
const OSD_MIN_NSYNC: usize = 10;
// Akceptacja wynikow AP (czesciowe "MOJ ???"/"MOJ PARTNER ???", pelne
// komunikaty od partnera, CQ): wzgledna niezgodnosc z sygnalem (ap_rel)
// ponizej progu. Zmierzone: prawdziwe dekody AP glownie 0.10-0.19; jedyne
// wyniki AP na 1000 przebiegach szumu (FT8+FT4) mialy 0.195 i 0.212.
const AP_MAX_REL: f32 = 0.18;
// W poblizu czestotliwosci RX (+-AP_RX_WIN_HZ): AP z partnerem i luzniejszy prog.
const AP_RX_WIN_HZ: f32 = 50.0;
// Zmierzone w oknie +-50 Hz: najlepsze dopasowanie szumu na 500 plikach 0.28,
// prawdziwe sygnaly -22..-26 dB: 25% ponizej 0.21. Zapas celowy - fantom
// "MOJ PARTNER RR73" moglby zakonczyc i zalogowac QSO, ktorego nie bylo.
const AP_NEAR_MAX_REL: f32 = 0.24;
// Pelne komunikaty od partnera (ap::try_ap_full, miara usredniona po zestawach
// LLR): najlepsze dopasowanie szumu w oknie RX na 600 plikach 0.313,
// prawdziwe sygnaly -22..-26 dB: 25% ponizej 0.25, 40% ponizej 0.31.
const AP_FULL_MAX_REL: f32 = 0.28;
// Jednoznacznosc: najlepsza hipoteza musi byc lepsza od drugiej o co najmniej
// tyle. Gdy partner nadaje komunikat SPOZA listy (np. lokator), wszystkie
// hipotezy dziela z nim bity obu znakow i najlepsza potrafi miec niska
// niezgodnosc (zmierzone: do 0.15), ale przewage nad druga najwyzej 0.020;
// prawdziwe trafienia zwykle 0.04-0.13.
const AP_FULL_MIN_GAP: f32 = 0.035;
// FT4 has fewer sync tones and shorter symbols: when the partner sent something
// outside the list, the lead of the best guess reached 0.053 (500 weak signals).
const AP_FULL_MIN_GAP_FT4: f32 = 0.055;

/// AP "to jest CQ" zgaduje caly znak z bardzo malej liczby znanych bitow, wiec
/// na zatloczonym pasmie (wielu kandydatow z dobra synchronizacja od
/// nakladajacych sie stacji) potrafi "trafic" w nieistniejacy znak. Zmierzone
/// na godzinie nagrania z 40 m: fantomy AP-CQ to byly znaki z "/R" (rover -
/// na KF w FT8 praktycznie nie wystepuje) albo bez budowy prefiks+cyfra+sufiks
/// (np. "492OBI"), wszystkie prawdziwe dekody AP-CQ te reguly spelnialy.
fn cq_result_plausible(cw: &[u8; 174], scramble: Option<&[u8; 77]>) -> bool {
    let mut d77 = [0u8; 77];
    for i in 0..77 { d77[i] = cw[i] ^ scramble.map_or(0, |r| r[i]); }
    if d77[57] == 1 { return false; } // /R przy znaku nadawcy
    let Some(msg) = unpack77(&d77) else { return false };
    plausible_callsign(&msg.call_de)
}

/// Prosta budowa znaku: prefiks 1-2 znaki (litera; litera+znak; cyfra+litera),
/// cyfra, sufiks 1-4 liter (np. K1ABC, SQ3MZM, 9A2AA, 3D2XX, A60FD). Podzial
/// na ostatniej cyfrze w pierwszych trzech znakach.
fn plausible_callsign(call: &str) -> bool {
    let c: Vec<char> = call.chars().collect();
    let Some(d) = (1..=2).rev().find(|&i| c.get(i).map_or(false, |ch| ch.is_ascii_digit())) else { return false };
    let prefix_ok = match &c[..d] {
        [a] => a.is_ascii_uppercase(),
        [a, b] => (a.is_ascii_uppercase() && b.is_ascii_alphanumeric()) || (a.is_ascii_digit() && b.is_ascii_uppercase()),
        _ => false,
    };
    let suffix = &c[d + 1..];
    prefix_ok && (1..=4).contains(&suffix.len()) && suffix.iter().all(|ch| ch.is_ascii_uppercase())
}

/// Suma |LLR| na bitach niezgodnych ze slowem kodowym, wzgledem sumy |LLR|.
fn ap_rel(llr: &[f32; 174], cw: &[u8; 174]) -> f32 {
    let d: f32 = (0..174).filter(|&i| ((llr[i] < 0.0) as u8) != cw[i]).map(|i| llr[i].abs()).sum();
    let t: f32 = llr.iter().map(|v| v.abs()).sum();
    if t > 0.0 { d / t } else { 1.0 }
}

/// Gdy trwa QSO (znana czestotliwosc RX partnera), a wyszukiwanie zgrubne nie
/// wystawilo kandydata w jej poblizu (+-10 Hz) - dokladamy najlepszy kandydat
/// z tej okolicy bez progu. Przy bardzo slabym sygnale partnera to jedyna
/// szansa, zeby AP (pelne komunikaty RR73/73/raporty) w ogole go sprawdzilo.
fn add_rx_candidate(cands: &mut Vec<Candidate>, hints: &ap::ApHints, search_all: impl Fn(usize) -> Vec<Candidate>) {
    let (Some(f), true) = (hints.rx_freq, hints.partner_call.is_some()) else { return };
    if cands.iter().any(|c| (c.freq_hz - f).abs() <= 10.0) { return; }
    if let Some(c) = search_all(2000).into_iter().find(|c| (c.freq_hz - f).abs() <= 10.0) {
        cands.push(c);
    }
}

/// Akceptacja slowa kodowego z OSD: <=36 bitow niezgodnych z twarda decyzja,
/// albo niezgodnosci tylko na bitach prawie bez informacji (waga <1% sumy
/// |LLR| - np. symbole zagluszone przez sasiada; zywy przyklad: stacja z
/// nsync 15 i 39 "bledami" o lacznej wadze 1.3).
fn osd_accept(llr: &[f32; 174], cw: &[u8; 174]) -> bool {
    if baseband::hard_errors(llr, cw) <= 36 { return true; }
    let dch: f32 = (0..174).filter(|&i| ((llr[i] < 0.0) as u8) != cw[i]).map(|i| llr[i].abs()).sum();
    let tot: f32 = llr.iter().map(|v| v.abs()).sum();
    tot > 0.0 && dch / tot < 0.01
}
const FT4_TIME_BUDGET_S: f64 = 0.25;

// Stations heard 30 and 60 s ago (FT4: 15 and 30 s) but not found in this window (see
// decode_heard). Measured on 1 h of a crowded 40 m band: about 1 more decode
// per window (+4 %), half of them confirmed by jt9; with callsigns swapped
// between the stations (every hit false) 1 hit in 240 windows.
const HEARD_MIN_NSYNC: usize = 10;
const HEARD_MIN_NSYNC_FT4: usize = 8;    // of 16 sync tones
const HEARD_MAX_REL: f32 = 0.28;
const HEARD_MIN_GAP: f32 = 0.05;
const HEARD_MAX_REL_SINGLE: f32 = 0.24;   // repeated CQ: nothing to compare with
const HEARD_MAX_DF: f32 = 2.0;

/// Decode one FT8 window (nominally 15s, at least 12.5s, 12000 Hz float32).
///
/// `on_pass_results` is called once per pass, with that pass's newly
/// decoded (deduped, NOT-yet-subtracted) results, as soon as they're known -
/// see decode_and_subtract's doc comment for why this doesn't wait on
/// subtraction. This is what lets rx_loop.rs stream pass 0's results (the
/// overwhelming majority on a busy band - subtraction/later passes mostly
/// recover a handful of extra masked signals) to Python within roughly
/// spectrogram+candidate-search+parallel-LDPC time (~150-200ms measured
/// offline), instead of after the full multi-pass+subtraction budget
/// (~500ms-1s+ measured live) - see FT8_TIME_BUDGET_S's comment for the
/// full history of why that gap mattered.
///
/// `heard` are decodes of the previous windows with the same parity.
pub fn decode_ft8(audio: &[f32], ap_hints: &ap::ApHints, heard: &[DecodeResult], on_pass_results: &mut dyn FnMut(&[DecodeResult], &PassTiming)) -> Vec<DecodeResult> {
    let p = &FT8;
    let min_samples = (12.5 * p.sample_rate as f64) as usize;
    if audio.len() < min_samples { return vec![]; }

    let deadline = std::time::Instant::now() + std::time::Duration::from_secs_f64(FT8_TIME_BUDGET_S);
    let mut residual = audio.to_vec();
    let mut all_decoded: Vec<DecodeResult> = Vec::new();

    for _pass in 0..MAX_SUBTRACT_PASSES {
        if _pass > 0 && std::time::Instant::now() >= deadline { break; }
        let t_spec = std::time::Instant::now();
        let spec = compute_spectrogram(&residual, p, 2, 2);
        let spec_ms = t_spec.elapsed().as_secs_f64() * 1000.0;
        let t_cand = std::time::Instant::now();
        // prog 0.4 dla nowego scoringu (ton-srednia)/srednia; stary log-scoring mial 0.15
        let mut candidates = find_candidates_ft8(&spec, p, 100, 0.4);
        add_rx_candidate(&mut candidates, ap_hints, |m| find_candidates_ft8(&spec, p, m, -10.0));
        let find_cand_ms = t_cand.elapsed().as_secs_f64() * 1000.0;
        let ws = baseband::window_spectrum(&residual);
        let new = decode_and_subtract(&mut residual, &candidates, p, true, &ws, &spec, &all_decoded, deadline, spec_ms, find_cand_ms, ap_hints, on_pass_results);
        if new.is_empty() { break; }
        all_decoded.extend(new);
    }

    let more = decode_heard(&residual, heard, &all_decoded, ap_hints, true);
    if !more.is_empty() {
        on_pass_results(&more, &PassTiming::default());
        all_decoded.extend(more);
    }

    all_decoded.sort_by(|a, b| a.freq_hz.partial_cmp(&b.freq_hz).unwrap_or(std::cmp::Ordering::Equal));
    all_decoded
}

/// Stations that were transmitting a moment ago stay on their frequency and
/// time, and what they may send next is known, so it is enough to check which
/// of those messages fits the signal. Finds signals too weak for a normal
/// decode. Messages to us or from the QSO partner are left to the regular
/// AP: a guess must never complete a contact.
fn decode_heard(residual: &[f32], heard: &[DecodeResult], found: &[DecodeResult], hints: &ap::ApHints, is_ft8: bool) -> Vec<DecodeResult> {
    let mut todo: Vec<&DecodeResult> = Vec::new();
    for h in heard {
        if h.call_de.is_empty() || h.call_to == hints.own_call || h.call_de == hints.own_call
            || hints.partner_call.as_deref() == Some(h.call_de.as_str())
            || found.iter().any(|x| x.call_de == h.call_de || (x.freq_hz - h.freq_hz).abs() < 4.0)
            || todo.iter().any(|x| x.call_de == h.call_de) { continue; }
        todo.push(h);
    }
    if todo.is_empty() { return vec![]; }
    let p = if is_ft8 { &FT8 } else { &FT4 };
    let min_nsync = if is_ft8 { HEARD_MIN_NSYNC } else { HEARD_MIN_NSYNC_FT4 };
    let ws = if is_ft8 { baseband::window_spectrum(residual) } else { baseband::window_spectrum_ft4(residual) };
    let spec = compute_spectrogram(residual, p, 2, 2);
    let psd = sync::avg_psd(&spec);
    todo.par_iter().filter_map(|h| {
        let hyps = ap::build_heard_hypotheses(&h.call_to, &h.call_de, &h.report_or_grid);
        let start = Candidate { freq_hz: h.freq_hz, time_offset_s: h.time_offset_s, score: 0.0 };
        if hyps.len() == 0 { return None; }
        let dm = if is_ft8 { baseband::demod_ft8(&ws, &start)? } else { baseband::demod_ft4(&ws, &start)? };
        if dm.nsync < min_nsync || (dm.cand.freq_hz - h.freq_hz).abs() > HEARD_MAX_DF { return None; }
        let (cw, rel, second) = ap::try_ap_full(&dm.llrs, &hyps, is_ft8)?;
        let ok = if hyps.len() == 1 { rel < HEARD_MAX_REL_SINGLE } else { rel < HEARD_MAX_REL && second - rel > HEARD_MIN_GAP };
        if !ok { return None; }
        let data77: Vec<u8> = if is_ft8 { cw[..77].to_vec() } else { (0..77).map(|i| cw[i] ^ FT4_RVEC[i]).collect() };
        let msg = unpack77(&data77)?;
        let snr_db = if is_ft8 {
            baseband::snr_from_tones(&dm.mag, &bits_to_symbols_ft8(&cw), 8, sync::local_noise(&psd, &spec, dm.cand.freq_hz + 22.0), SNR_OFFSET_FT8)
        } else {
            baseband::snr_from_tones(&dm.mag, &bits_to_symbols_ft4(&cw), 4, sync::local_noise(&psd, &spec, dm.cand.freq_hz + 31.0), SNR_OFFSET_FT4)
        };
        Some(DecodeResult {
            freq_hz: dm.cand.freq_hz,
            time_offset_s: dm.cand.time_offset_s,
            snr_db,
            message: msg.message,
            call_to: msg.call_to,
            call_de: msg.call_de,
            report_or_grid: msg.report_or_grid,
            mode: if is_ft8 { "FT8" } else { "FT4" }.to_string(),
            is_dxpedition: msg.is_dxpedition,
            sender_call: msg.sender_call,
            msg_type: msg.msg_type,
        })
    }).collect()
}

/// Decode one FT4 window (nominally 7.5s, at least 4.5s, 12000 Hz float32).
/// See decode_ft8 for `heard` and `on_pass_results`.
pub fn decode_ft4(audio: &[f32], ap_hints: &ap::ApHints, heard: &[DecodeResult], on_pass_results: &mut dyn FnMut(&[DecodeResult], &PassTiming)) -> Vec<DecodeResult> {
    let p = &FT4;
    let min_samples = (4.5 * p.sample_rate as f64) as usize;
    if audio.len() < min_samples { return vec![]; }

    let deadline = std::time::Instant::now() + std::time::Duration::from_secs_f64(FT4_TIME_BUDGET_S);
    let mut residual = audio.to_vec();
    let mut all_decoded: Vec<DecodeResult> = Vec::new();

    for _pass in 0..MAX_SUBTRACT_PASSES {
        if _pass > 0 && std::time::Instant::now() >= deadline { break; }
        let t_spec = std::time::Instant::now();
        let spec = compute_spectrogram(&residual, p, 2, 2);
        let spec_ms = t_spec.elapsed().as_secs_f64() * 1000.0;
        let t_cand = std::time::Instant::now();
        // prog 0.4 dla nowego scoringu (jak FT8)
        let mut candidates = find_candidates_ft4(&spec, p, 60, 0.4);
        add_rx_candidate(&mut candidates, ap_hints, |m| find_candidates_ft4(&spec, p, m, -10.0));
        candidates.extend(sync::find_power_ft4(&sync::avg_psd(&spec), &spec, 60));
        let find_cand_ms = t_cand.elapsed().as_secs_f64() * 1000.0;
        let ws = baseband::window_spectrum_ft4(&residual);
        let new = decode_and_subtract(&mut residual, &candidates, p, false, &ws, &spec, &all_decoded, deadline, spec_ms, find_cand_ms, ap_hints, on_pass_results);
        if new.is_empty() { break; }
        all_decoded.extend(new);
    }

    let more = decode_heard(&residual, heard, &all_decoded, ap_hints, false);
    if !more.is_empty() {
        on_pass_results(&more, &PassTiming::default());
        all_decoded.extend(more);
    }

    all_decoded.sort_by(|a, b| a.freq_hz.partial_cmp(&b.freq_hz).unwrap_or(std::cmp::Ordering::Equal));
    all_decoded
}

/// Decode every candidate against `residual`, call `on_pass_results` with
/// this pass's newly-decoded (deduped) results, THEN subtract each of them
/// from `residual` in place (so the caller's next pass sees it removed).
/// `already` holds decodes from earlier passes, checked for dedup alongside
/// this pass's own results. Once `deadline` has passed, candidates keep
/// decoding normally (cheap) but subtraction is skipped (expensive,
/// near-full-window FFT) - see FT8_TIME_BUDGET_S above.
///
/// Three phases, mirroring how JTDX itself gets real-time FT8 decoding done:
/// its decoder.f90 splits the frequency range across N OpenMP threads for
/// the expensive sync-refine+demod+LDPC work. Candidate search/decode here
/// is likewise parallelized (rayon) - it only ever READS `residual`, so
/// there's no shared mutable state to race on.
///
/// Dedup (2nd phase) is cheap (just comparisons) and its result is what the
/// operator actually needs to see and click - it does NOT depend on
/// subtraction in any way, subtraction only prepares `residual` for a LATER
/// pass to find additional masked signals. So `on_pass_results` fires right
/// after dedup, before subtraction even starts: on a busy live band this
/// was measured to cut the delay before a decode is visible to the operator
/// from ~500ms-1s+ (full pass incl. subtraction) down to ~150-200ms
/// (spectrogram+candidate-search+parallel-decode alone) for the pass-0
/// results that make up the overwhelming majority of decodes.
///
/// Subtraction (3rd phase), which DOES mutate `residual`, stays strictly
/// sequential and runs AFTER results are already handed to the caller: SIC
/// is order-sensitive by nature (subtracting signal A can change whether a
/// nearby signal B decodes), so keeping it serial preserves the exact same
/// multi-pass recovery behavior as before - it just no longer blocks
/// delivery of this pass's own results.
fn decode_and_subtract(
    residual: &mut [f32],
    candidates: &[Candidate],
    p: &Params,
    is_ft8: bool,
    ws: &baseband::WindowSpectrum,
    spec: &Spectrogram,
    already: &[DecodeResult],
    deadline: std::time::Instant,
    spec_ms: f64,
    find_cand_ms: f64,
    ap_hints: &ap::ApHints,
    on_pass_results: &mut dyn FnMut(&[DecodeResult], &PassTiming),
) -> Vec<DecodeResult> {
    let mode = if is_ft8 { "FT8" } else { "FT4" };
    let sample_rate = p.sample_rate;
    let n_cand = candidates.len();
    // Built ONCE per pass (not per candidate) - the hypothesis list
    // doesn't depend on which candidate is being decoded, only on the
    // current QSO-engine state Python last pushed. Empty when
    // ap_hints.own_call is empty (AP effectively disabled).
    let ap_hypotheses = ap::build_hypotheses(ap_hints);
    let ap_full = ap::build_full_hypotheses(ap_hints);
    // Poza okolica czestotliwosci RX tylko "ktos wola MNIE" (bez partnera).
    let ap_hyp_own: Vec<ap::ApHypothesis> = ap_hypotheses.iter().filter(|h| h.call_de.is_none()).cloned().collect();
    let psd = sync::avg_psd(spec);

    let t_par = std::time::Instant::now();
    let demod_ns = std::sync::atomic::AtomicU64::new(0);
    let ldpc_ns = std::sync::atomic::AtomicU64::new(0);
    let osd_ns = std::sync::atomic::AtomicU64::new(0);
    let ap_ns = std::sync::atomic::AtomicU64::new(0);
    let decoded: Vec<(Candidate, [u8; 174], DecodeResult)> = candidates
        .par_iter()
        .filter_map(|coarse_cand| {
            let t_demod = std::time::Instant::now();
            // Demodulacja w pasmie podstawowym (baseband.rs) - kilka zestawow
            // LLR probowanych po kolei, pierwszy ktory przejdzie LDPC+CRC
            // wygrywa. Gdy zaden - AP (podpowiedzi), OSD, AP "CQ".
            {
                let dm = if is_ft8 { baseband::demod_ft8(ws, coarse_cand)? } else { baseband::demod_ft4(ws, coarse_cand)? };
                let scramble: Option<&[u8; 77]> = if is_ft8 { None } else { Some(&FT4_RVEC) };
                demod_ns.fetch_add(t_demod.elapsed().as_nanos() as u64, std::sync::atomic::Ordering::Relaxed);
                let t_ldpc = std::time::Instant::now();
                let mut found: Option<[u8; 174]> = None;
                // LLR po 1. i 2. iteracji BP kazdego zestawu - wejscie dla OSD.
                let mut saved = vec![[[0f32; 174]; 2]; dm.llrs.len()];
                for (k, llr) in dm.llrs.iter().enumerate() {
                    let (bits174, success, _iters) = ldpc::bp_decode_save(llr, 30, &mut saved[k]);
                    if success {
                        let mut b91 = [0u8; 91];
                        b91.copy_from_slice(&bits174[..91]);
                        if check_crc(&b91) && baseband::hard_errors(llr, &bits174) <= 36 {
                            found = Some(bits174);
                            break;
                        }
                    }
                }
                ldpc_ns.fetch_add(t_ldpc.elapsed().as_nanos() as u64, std::sync::atomic::Ordering::Relaxed);
                let bits174 = match found {
                    Some(b) => b,
                    None => {
                        if std::time::Instant::now() >= deadline { return None; }
                        // AP z partnerem (czesciowe i pelne komunikaty) tylko w poblizu
                        // czestotliwosci RX, gdzie partner nadaje - wtedy prob jest
                        // kilkadziesiat razy mniej niz na calym pasmie i mozna
                        // przyjmowac slabsze dopasowania (AP_NEAR_MAX_REL).
                        let near_rx = ap_hints.rx_freq.map_or(false, |f| (dm.cand.freq_hz - f).abs() <= AP_RX_WIN_HZ);
                        let (hyps, max_rel) = if near_rx { (&ap_hypotheses, AP_NEAR_MAX_REL) } else { (&ap_hyp_own, AP_MAX_REL) };
                        // Jak OSD: AP tylko przy wyraznej synchronizacji (fantomy AP na
                        // szumie mialy nsync 7-9).
                        let ap_result = if hyps.is_empty() || dm.nsync < OSD_MIN_NSYNC { None } else {
                            let t_ap = std::time::Instant::now();
                            let r = ap::try_ap(&dm.llrs[0], hyps, scramble, deadline)
                                .filter(|cw| ap_rel(&dm.llrs[0], cw) < max_rel);
                            ap_ns.fetch_add(t_ap.elapsed().as_nanos() as u64, std::sync::atomic::Ordering::Relaxed);
                            r
                        };
                        // Pelne komunikaty od partnera QSO (RRR/RR73/73/raporty) -
                        // patrz ap::build_full_hypotheses.
                        let ap_result = ap_result.or_else(|| {
                            if !near_rx { return None; }
                            let best = ap::try_ap_full(&dm.llrs, &ap_full, is_ft8);
                            let gap = if is_ft8 { AP_FULL_MIN_GAP } else { AP_FULL_MIN_GAP_FT4 };
                            best.filter(|(_, rel, sec)| *rel < AP_FULL_MAX_REL && sec - rel > gap).map(|(cw, _, _)| cw)
                        });
                        match ap_result {
                            Some(fixed) => fixed,
                            None => {
                                if std::time::Instant::now() >= deadline { return None; }
                                let t_osd = std::time::Instant::now();
                                let mut r = None;
                                // OSD tylko dla kandydatow z wyrazna synchronizacja -
                                // patrz OSD_MIN_NSYNC.
                                let osd_sets = if dm.nsync >= OSD_MIN_NSYNC { OSD_LLR_SETS } else { 0 };
                                'osd: for (k, llr) in dm.llrs.iter().enumerate().take(osd_sets) {
                                    for z in [llr, &saved[k][0], &saved[k][1]] {
                                        if std::time::Instant::now() >= deadline { break 'osd; }
                                        if let Some((cw, _d)) = osd::osd_full(z, OSD_ORDER2_WIDTH) {
                                            if osd_accept(llr, &cw) { r = Some(cw); break 'osd; }
                                        }
                                    }
                                }
                                // AP "to jest CQ" (bez zadnych podpowiedzi) - ostatnia
                                // proba dla kandydatow z wyrazna synchronizacja.
                                if r.is_none() && dm.nsync >= OSD_MIN_NSYNC && std::time::Instant::now() < deadline {
                                    for llr in dm.llrs.iter() {
                                        if let Some(cw) = ap::try_ap_cq(llr, scramble) {
                                            if ap_rel(llr, &cw) < AP_MAX_REL && cq_result_plausible(&cw, scramble) { r = Some(cw); break; }
                                        }
                                    }
                                }
                                osd_ns.fetch_add(t_osd.elapsed().as_nanos() as u64, std::sync::atomic::Ordering::Relaxed);
                                r?
                            }
                        }
                    }
                };
                let mut b91 = [0u8; 91];
                b91.copy_from_slice(&bits174[..91]);
                if !check_crc(&b91) { return None; }
                // FT4: CRC liczone na bitach scramblowanych - descrambling dopiero tu.
                let data77: Vec<u8> = if is_ft8 { bits174[..77].to_vec() } else { (0..77).map(|i| bits174[i] ^ FT4_RVEC[i]).collect() };
                let msg = unpack77(&data77)?;
                let cand = dm.cand;
                let snr = if is_ft8 {
                    baseband::snr_from_tones(&dm.mag, &bits_to_symbols_ft8(&bits174), 8, sync::local_noise(&psd, spec, cand.freq_hz + 22.0), SNR_OFFSET_FT8)
                } else {
                    baseband::snr_from_tones(&dm.mag, &bits_to_symbols_ft4(&bits174), 4, sync::local_noise(&psd, spec, cand.freq_hz + 31.0), SNR_OFFSET_FT4)
                };
                let result = DecodeResult {
                    freq_hz:        cand.freq_hz,
                    time_offset_s:  cand.time_offset_s,
                    snr_db:         snr,
                    message:        msg.message,
                    call_to:        msg.call_to,
                    call_de:        msg.call_de,
                    report_or_grid: msg.report_or_grid,
                    mode:           mode.to_string(),
                    is_dxpedition:  msg.is_dxpedition,
                    sender_call:    msg.sender_call,
                    msg_type:       msg.msg_type,
                };
                Some((cand, bits174, result))
            }
        })
        .collect();
    let par_decode_ms = t_par.elapsed().as_secs_f64() * 1000.0;
    let demod_ms_sum = demod_ns.load(std::sync::atomic::Ordering::Relaxed) as f64 / 1_000_000.0;
    let ldpc_ms_sum = ldpc_ns.load(std::sync::atomic::Ordering::Relaxed) as f64 / 1_000_000.0;
    let osd_ms_sum = osd_ns.load(std::sync::atomic::Ordering::Relaxed) as f64 / 1_000_000.0;
    let ap_ms_sum = ap_ns.load(std::sync::atomic::Ordering::Relaxed) as f64 / 1_000_000.0;

    // Dedup phase: cheap (just comparisons), no subtraction yet. par_iter()
    // doesn't preserve candidate order, but that's fine here - dedup is
    // symmetric (checked both ways).
    let mut new_decoded: Vec<(Candidate, [u8; 174], DecodeResult)> = Vec::new();
    for (cand, bits174, result) in decoded {
        let dup_check = |d: &DecodeResult| {
            d.message == result.message
            && (d.freq_hz - cand.freq_hz).abs() < 8.0
            && (d.time_offset_s - cand.time_offset_s).abs() < 0.1
        };
        if already.iter().any(dup_check) { continue; }
        if new_decoded.iter().any(|(_, _, d)| dup_check(d)) { continue; }
        new_decoded.push((cand, bits174, result));
    }

    // Hand results to the caller NOW - see this function's doc comment for
    // why this doesn't need to wait for subtraction below.
    let results: Vec<DecodeResult> = new_decoded.iter().map(|(_, _, r)| r.clone()).collect();
    let timing = PassTiming { spec_ms, find_cand_ms, par_decode_ms, n_cand, demod_ms_sum, ldpc_ms_sum, osd_ms_sum, ap_ms_sum };
    on_pass_results(&results, &timing);

    // Subtract each signal from the residual, so a weaker signal that was
    // overlapping it in frequency has a chance to surface on the next
    // pass's candidate search. Reconstructs the tone sequence from the bits
    // we already decoded - no separate encoder needed. Skipped once over
    // the wall-clock deadline - this decode result is kept either way, only
    // the (expensive) residual cleanup for LATER candidates/passes is what
    // gets sacrificed.
    //
    // Przebiegi do odjecia szacowane rownolegle (rayon) z residuum sprzed
    // odejmowania, potem odejmowane wszystkie naraz - sekwencyjnie (kazdy
    // sygnal = 2 FFT po ~180k punktow) przy 30+ dekodach to byla wiekszosc
    // czasu calego dekodowania okna.
    if std::time::Instant::now() < deadline {
        let residual_ro: &[f32] = residual;
        let estimates: Vec<_> = new_decoded.par_iter().map(|(cand, bits174, _)| {
            if is_ft8 {
                estimate_ft8(residual_ro, &bits_to_symbols_ft8(bits174), cand.freq_hz, cand.time_offset_s, sample_rate)
            } else {
                estimate_ft4(residual_ro, &bits_to_symbols_ft4(bits174), cand.freq_hz, cand.time_offset_s, sample_rate)
            }
        }).collect();
        for est in &estimates { apply_estimate(residual, est); }
    }

    results
}

/// FT4 scrambling mask (RVEC, 77 bits) — from params_ft4.py.
const FT4_RVEC: [u8; 77] = [
    0,1,0,0,1,0,1,0,0,1,0,1,1,1,1,0,1,0,0,0,1,0,0,1,1,0,1,1,0,
    1,0,0,1,0,1,1,0,0,0,0,1,0,0,0,1,0,1,0,0,1,1,1,1,0,0,1,0,1,
    0,1,0,1,0,1,1,0,1,1,1,1,1,0,0,0,1,0,1,
];

#[cfg(test)]
mod plausible_tests {
    use super::plausible_callsign;
    #[test]
    fn callsign_shapes() {
        for ok in ["K1ABC", "SQ3MZM", "9A2AA", "3D2XX", "GW1BSK", "A60FD", "R4PFY", "EA1CP"] {
            assert!(plausible_callsign(ok), "{ok}");
        }
        for bad in ["492OBI", "1ABC", "K1", "SQ3MZMXX", "49ABC", ""] {
            assert!(!plausible_callsign(bad), "{bad}");
        }
    }
}

#[cfg(test)]
mod ft4_tests {
    use super::*;

    /// One FT4 window with "CQ K1ABC FN42" at 1500 Hz; SNR in 2500 Hz.
    fn window(snr_db: f32, seed: u64) -> Vec<f32> {
        let cw = &ap::heard_codewords("CQ", "K1ABC", "FN42")[0][1];
        let wave = subtract::gen_ft4wave_complex(&bits_to_symbols_ft4(cw), 1500.0, 12000);
        let mut s = seed.wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1;
        let mut rnd = || { s ^= s << 13; s ^= s >> 7; s ^= s << 17; (s >> 11) as f32 / (1u64 << 53) as f32 };
        let amp = (2.0 * 10f32.powf(snr_db / 10.0) * 2500.0 / 6000.0).sqrt() * 0.01;
        (0..90000).map(|i| {
            let noise = 0.01 * (-2.0 * rnd().max(1e-9).ln()).sqrt() * (std::f32::consts::TAU * rnd()).cos();
            noise + if i >= 7200 && i - 7200 < wave.len() { amp * wave[i - 7200].re } else { 0.0 }
        }).collect()
    }

    fn count(snr_db: f32, heard: &[DecodeResult]) -> usize {
        (0..20).filter(|&k| {
            let r = decode_ft4(&window(snr_db, k + 1), &Default::default(), heard, &mut |_, _| {});
            assert!(r.iter().all(|x| x.message == "CQ K1ABC FN42"), "false decode: {:?}", r.iter().map(|x| &x.message).collect::<Vec<_>>());
            !r.is_empty()
        }).count()
    }

    #[test]
    fn weak_signals_and_memory() {
        let n = count(-15.0, &[]);
        assert!(n >= 18, "-15 dB: {n} of 20");
        let heard = decode_ft4(&window(0.0, 99), &Default::default(), &[], &mut |_, _| {});
        assert_eq!(heard.len(), 1);
        let (alone, with) = (count(-18.5, &[]), count(-18.5, &heard));
        assert!(with >= alone + 3, "-18.5 dB: {alone} alone, {with} with the memory");
        assert_eq!(count(-60.0, &heard), 0, "noise only");
    }
}
