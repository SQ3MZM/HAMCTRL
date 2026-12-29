//! ham_audio v0.2 — Audio server + FT8/FT4 decoder
//! WSS bezposrednio z przegladarki + FT8 decode przez TCP do Pythona

use std::sync::Arc;
use std::path::Path;
use tokio::sync::{broadcast, RwLock};
use tokio::net::{TcpListener, TcpStream};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use futures_util::{SinkExt, StreamExt};
use tokio_tungstenite::{accept_async, tungstenite::Message};
use tokio_rustls::rustls;
use serde::{Deserialize, Serialize};
use bytes::Bytes;
use tracing::{info, warn};

mod audio;
mod config;
mod decode;
mod mixer;

use config::Config;
use decode::buffer::Ft8Buffer;
use decode::rx_loop::run_decode_loop;
use mixer::Mixer;

#[derive(Clone)]
pub struct AudioFrame {
    pub opus: Bytes,
    pub seq:  u32,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "cmd")]
pub enum CtrlCmd {
    SetRxDevice  { name: String },
    SetTxDevice  { name: String },
    SetBitrate   { bps: u32 },
    SetVolume    { vol: f32 },
    SetFt8Mode   { mode: String },   // "FT8" or "FT4"
    SetFt8Rx     { enabled: bool },  // enable/disable FT8 decode
    // AP (a priori) decode hints - operator's own callsign, current QSO
    // partner (if any), and the Call-1st queue. See decode::ap.
    // rx_freq: czestotliwosc audio RX (marker podaza za partnerem) - AP z
    // partnerem dziala tylko w jej poblizu. Opcjonalne (starszy Python go nie wysyla).
    SetApHints   { own_call: String, partner_call: Option<String>, queue: Vec<String>, #[serde(default)] rx_freq: Option<f32> },
    GetStatus,
    ListDevices,
    Shutdown,
}

#[derive(Debug, Serialize)]
pub struct Status {
    pub rx_device:      String,
    pub tx_device:      String,
    pub rx_running:     bool,
    pub tx_running:     bool,
    pub subscribers:    usize,
    pub opus_bitrate:   u32,
    pub latency_ms:     f32,
    pub ft8_mode:       String,
    pub ft8_rx_enabled: bool,
    pub decode_port:    u16,
}

pub type SharedConfig = Arc<RwLock<Config>>;
pub type SharedMixer  = Arc<Mixer>;
pub type AudioTx      = broadcast::Sender<AudioFrame>;
pub type AudioRx      = broadcast::Receiver<AudioFrame>;

// FIX: a bare TcpListener::bind(...).expect(...) used to panic the whole
// process immediately if the port was still in TIME_WAIT - exactly the
// situation right after audio_rust_bridge.py's watchdog kills and restarts
// this same exe on a crash. That turned one crash into a crash-restart-crash
// loop until the OS released the port on its own. Retry with a short backoff
// before giving up for real (a persistently-busy port, e.g. wrong config or
// another process holding it, still panics - just not on the very first try).
async fn bind_with_retry(addr: &str, label: &str) -> TcpListener {
    const ATTEMPTS: u32 = 10;
    const DELAY: std::time::Duration = std::time::Duration::from_millis(500);
    for attempt in 1..=ATTEMPTS {
        match TcpListener::bind(addr).await {
            Ok(listener) => return listener,
            Err(e) if attempt < ATTEMPTS => {
                warn!("bind {} ({}) failed, retry {}/{}: {}", label, addr, attempt, ATTEMPTS, e);
                tokio::time::sleep(DELAY).await;
            }
            Err(e) => panic!("bind {} ({}) failed after {} attempts: {}", label, addr, ATTEMPTS, e),
        }
    }
    unreachable!()
}

fn main() {
    // Manual runtime build instead of #[tokio::main] to raise
    // thread_keep_alive above tokio's default 10s. The FT8 decode window is
    // 15s (FT4: 7.5s) and each decode's spawn_blocking call (rx_loop.rs)
    // only occupies its blocking-pool thread for ~1s, so with the 10s
    // default that thread sits idle for ~14s between windows - LONGER than
    // the keep-alive - and gets reaped. The next window then has to spin up
    // a brand new OS thread from scratch before decoding can even start.
    // Live diagnostics (pass_elapsed_s) showed a suspiciously constant
    // ~1.08-1.09s cost on EVERY window regardless of candidate count (even
    // n=0, zero work) - a fixed per-window overhead independent of
    // workload points at exactly this kind of "always pay thread-creation
    // cost" pattern rather than anything in the decode math itself (which
    // offline profiling, run without spawn_blocking/tokio at all, showed
    // taking ~130-200ms of actual work). 60s keep-alive comfortably covers
    // both window periods so the SAME blocking thread gets reused window
    // after window instead of being torn down and recreated every time.
    let rt = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .thread_keep_alive(std::time::Duration::from_secs(60))
        .build()
        .expect("tokio runtime build");
    rt.block_on(async_main());
}

async fn async_main() {
    tracing_subscriber::fmt()
        .with_env_filter("ham_audio=info")
        .init();

    // Znacznik wersji — potwierdza ktora wersja kodu jest w EXE, analogicznie
    // do "[build] webapp.py wersja BUILD-..." w webapp.py. Bez tego, po
    // rebuildzie, nie ma jak z logu stwierdzic czy zmiana w Rust faktycznie
    // dotarla do dzialajacego procesu (ham_audio.exe biegnie jako osobny
    // proces w OSOBNEJ konsoli od hamctrl.exe - latwo przetestowac stara
    // binarke myslac ze to nowa). Podbijac przy kazdej istotnej zmianie w
    // decode/*, zwlaszcza timingowej (patrz FT8_TIME_BUDGET_S w decode/mod.rs).
    println!("[build] ham_audio.exe wersja BUILD-2026-08-16-ADAPTIVE-BITRATE");

    let cfg: SharedConfig = Arc::new(RwLock::new(Config::from_env()));
    let (audio_tx, _)     = broadcast::channel::<AudioFrame>(256);
    let audio_tx          = Arc::new(audio_tx);
    // Drugi strumien, niski bitrate — dla klientow ze slabym lączem. Ten sam
    // PCM, kodowany rownolegle (patrz run_audio_loop w audio.rs). Kazdy
    // klient WS subskrybuje jeden z dwoch niezaleznie od innych (patrz
    // handle_ws) — jeden slaby link nie obniza jakosci u nikogo innego.
    let (audio_tx_lo, _)  = broadcast::channel::<AudioFrame>(256);
    let audio_tx_lo       = Arc::new(audio_tx_lo);
    let mixer             = Arc::new(Mixer::new());

    // FT8 audio ring buffer
    let ft8_buf = Ft8Buffer::new();

    // Kanał PCM 48kHz dla FT8 buffer (osobny od Opus encoder).
    // WIEKSZY bufor (256 = ~5s) — ten kanal NIE wplywa na latencje odsluchu
    // (dekoder pracuje na oknach 15s). Duzy zapas chroni dekoder przed dziurami
    // w audio gdy buffer dekodera chwilowo przystanie przy obciazeniu I/O.
    let (ft8_pcm_tx, ft8_pcm_rx) = std::sync::mpsc::sync_channel::<Vec<f32>>(256);

    // Audio RX loop — oryginalne audio bez zmian + nowy kanał PCM dla FT8
    {
        let cfg2     = cfg.clone();
        let atx2     = audio_tx.clone();
        let atx_lo2  = audio_tx_lo.clone();
        let mix2     = mixer.clone();
        tokio::spawn(audio::run_audio_loop(cfg2, atx2, atx_lo2, mix2, ft8_pcm_tx));
    }

    // Osobny task: czyta PCM z kanału i zasila FT8 ring buffer
    {
        let ft8_buf2 = ft8_buf.clone();
        tokio::task::spawn_blocking(move || {
            while let Ok(pcm) = ft8_pcm_rx.recv() {
                ft8_buf2.push_pcm_f32(&pcm);
            }
        });
    }

    // FT8 decode loop — connects to Python on decode_port
    {
        let ft8_buf3 = ft8_buf.clone();
        let cfg3     = cfg.clone();
        let dport    = { cfg.read().await.decode_port() };
        tokio::spawn(async move {
            run_decode_loop(ft8_buf3, cfg3, dport).await;
        });
    }

    let (ctrl_addr, ws_addr, wss_addr) = {
        let c = cfg.read().await;
        (
            // Control port: only the Python server on this same machine
            // talks to it (audio_rust_bridge.py -> 127.0.0.1). It has no
            // login and can shut this process down or switch sound cards,
            // so it must not be reachable from the network.
            format!("127.0.0.1:{}", c.ctrl_port),
            format!("0.0.0.0:{}", c.ws_port),
            format!("0.0.0.0:{}", c.wss_port()),
        )
    };

    let ctrl_listener = bind_with_retry(&ctrl_addr, "ctrl").await;
    let ws_listener   = bind_with_retry(&ws_addr, "ws").await;

    info!("Control TCP  : {}", ctrl_addr);
    info!("Audio WS     : {}", ws_addr);
    info!("FT8 decode   → Python port {}", { cfg.read().await.decode_port() });

    // WSS (SSL) listener
    let ssl_ctx = load_ssl_ctx(&cfg).await;
    if let Some(ref _tls) = ssl_ctx {
        info!("Audio WSS    : {} (SSL)", wss_addr);
    }

    if let Some(mut tls_acceptor) = ssl_ctx {
        let wss_listener = bind_with_retry(&wss_addr, "wss").await;
        let atx3    = audio_tx.clone();
        let atx_lo3 = audio_tx_lo.clone();
        let mix3 = mixer.clone();
        let cfg3 = cfg.clone();
        tokio::spawn(async move {
            let mut loaded = ssl_stamp(&cfg3).await;
            loop {
                if let Ok((stream, addr)) = wss_listener.accept().await {
                    info!("WSS: {}", addr);
                    // A renewed certificate is used from the next connection on
                    let now = ssl_stamp(&cfg3).await;
                    if now != loaded {
                        if let Some(new) = load_ssl_ctx(&cfg3).await {
                            tls_acceptor = new;
                            loaded = now;
                        }
                    }
                    let ahi  = atx3.clone();
                    let alo  = atx_lo3.clone();
                    let mix4 = mix3.clone();
                    let cfg4 = cfg3.clone();
                    let acc  = tls_acceptor.clone();
                    tokio::spawn(async move {
                        match tokio_rustls::TlsAcceptor::from(acc).accept(stream).await {
                            Ok(tls_stream) => handle_ws_stream(tls_stream, ahi, alo, mix4, cfg4, addr.ip().is_loopback()).await,
                            Err(e) => warn!("TLS accept: {}", e),
                        }
                    });
                }
            }
        });
    }

    loop {
        tokio::select! {
            Ok((stream, addr)) = ctrl_listener.accept() => {
                info!("Ctrl: {}", addr);
                let cfg2    = cfg.clone();
                let atx2    = audio_tx.clone();
                let atx_lo2 = audio_tx_lo.clone();
                let mix2    = mixer.clone();
                tokio::spawn(handle_ctrl(stream, cfg2, atx2, atx_lo2, mix2));
            }
            Ok((stream, addr)) = ws_listener.accept() => {
                info!("WS: {}", addr);
                let ahi  = audio_tx.clone();
                let alo  = audio_tx_lo.clone();
                let mix2 = mixer.clone();
                let cfg2 = cfg.clone();
                tokio::spawn(handle_ws_plain(stream, ahi, alo, mix2, cfg2, addr.ip().is_loopback()));
            }
        }
    }
}

/// Modification times of the certificate and key files. Both, because they are
/// written one after the other.
async fn ssl_stamp(cfg: &SharedConfig) -> [Option<std::time::SystemTime>; 2] {
    let c = cfg.read().await;
    [c.ssl_cert(), c.ssl_key()].map(|p| std::fs::metadata(p).and_then(|m| m.modified()).ok())
}

async fn load_ssl_ctx(cfg: &SharedConfig) -> Option<Arc<rustls::ServerConfig>> {
    let (cert_path, key_path) = {
        let c = cfg.read().await;
        (c.ssl_cert().to_string(), c.ssl_key().to_string())
    };
    if !Path::new(&cert_path).exists() || !Path::new(&key_path).exists() {
        info!("SSL cert not found — WSS disabled");
        return None;
    }
    use rustls_pemfile::{certs, pkcs8_private_keys};
    let cert_data = std::fs::read(&cert_path).ok()?;
    let key_data  = std::fs::read(&key_path).ok()?;
    let certs: Vec<_> = certs(&mut cert_data.as_slice())
        .filter_map(|c| c.ok())
        .map(|c| rustls::pki_types::CertificateDer::from(c.to_vec()))
        .collect();
    let keys: Vec<_> = pkcs8_private_keys(&mut key_data.as_slice())
        .filter_map(|k| k.ok())
        .collect();
    if certs.is_empty() || keys.is_empty() { return None; }
    let key = rustls::pki_types::PrivateKeyDer::Pkcs8(
        rustls::pki_types::PrivatePkcs8KeyDer::from(keys[0].secret_pkcs8_der().to_vec())
    );
    let config = rustls::ServerConfig::builder()
        .with_no_client_auth()
        .with_single_cert(certs, key)
        .ok()?;
    info!("SSL loaded: {}", cert_path);
    Some(Arc::new(config))
}

async fn handle_ctrl(
    mut stream: TcpStream,
    cfg:    SharedConfig,
    atx:    Arc<AudioTx>,
    atx_lo: Arc<AudioTx>,
    mixer:  SharedMixer,
) {
    let mut buf = [0u8; 4096];
    loop {
        let n = match stream.read(&mut buf).await {
            Ok(0) | Err(_) => break,
            Ok(n) => n,
        };
        let line = match std::str::from_utf8(&buf[..n]) {
            Ok(s) => s.trim().to_string(),
            Err(_) => continue,
        };
        let cmd: CtrlCmd = match serde_json::from_str(&line) {
            Ok(c)  => c,
            Err(e) => {
                let _ = stream.write_all(format!("{{\"error\":\"{}\"}}\n", e).as_bytes()).await;
                continue;
            }
        };
        let resp = match cmd {
            CtrlCmd::GetStatus => {
                let c = cfg.read().await;
                serde_json::to_string(&Status {
                    rx_device:      c.rx_device.clone(),
                    tx_device:      c.tx_device.clone(),
                    rx_running:     true,
                    tx_running:     mixer.has_clients(),
                    subscribers:    atx.receiver_count() + atx_lo.receiver_count(),
                    opus_bitrate:   c.bitrate,
                    latency_ms:     c.latency_ms,
                    ft8_mode:       c.ft8_decode_mode.clone(),
                    ft8_rx_enabled: c.ft8_rx_enabled,
                    decode_port:    c.decode_port(),
                }).unwrap()
            }
            CtrlCmd::SetRxDevice { name } => {
                // HOT-SWAP karty RX bez restartu procesu: zapisz nazwe i obudz
                // watek RX (bump generacji). Watek zamknie stary stream (czyste
                // WASAPI, bez fantomow) a run_audio_loop przeladuje z nowa karta.
                {
                    let mut c = cfg.write().await;
                    if c.rx_device != name {
                        c.rx_device = name;
                        drop(c);
                        crate::audio::bump_rx_device_gen();
                        info!("[audio] SetRxDevice: hot-swap karty RX (bez restartu)");
                    }
                }
                r#"{"ok":true}"#.into()
            }
            CtrlCmd::SetTxDevice { name } => { cfg.write().await.tx_device = name; r#"{"ok":true}"#.into() }
            CtrlCmd::SetBitrate  { bps  } => { cfg.write().await.bitrate   = bps;  r#"{"ok":true}"#.into() }
            CtrlCmd::SetVolume   { vol  } => { cfg.write().await.rx_volume = vol;  r#"{"ok":true}"#.into() }
            CtrlCmd::SetFt8Mode  { mode } => {
                info!("[ft8dec] Mode: {}", mode);
                cfg.write().await.ft8_decode_mode = mode;
                r#"{"ok":true}"#.into()
            }
            CtrlCmd::SetFt8Rx    { enabled } => {
                info!("[ft8dec] RX enabled: {}", enabled);
                cfg.write().await.ft8_rx_enabled = enabled;
                r#"{"ok":true}"#.into()
            }
            CtrlCmd::SetApHints  { own_call, partner_call, queue, rx_freq } => {
                info!("[ap] hints: own={} partner={:?} rx_freq={:?} queue_len={}", own_call, partner_call, rx_freq, queue.len());
                let mut c = cfg.write().await;
                c.ap_own_call = own_call;
                c.ap_partner_call = partner_call;
                c.ap_queue = queue;
                c.ap_rx_freq = rx_freq;
                r#"{"ok":true}"#.into()
            }
            CtrlCmd::ListDevices => serde_json::to_string(&audio::list_devices()).unwrap(),
            CtrlCmd::Shutdown    => { std::process::exit(0); }
        };
        let _ = stream.write_all(format!("{}\n", resp).as_bytes()).await;
    }
}

async fn handle_ws_plain(stream: TcpStream, atx_hi: Arc<AudioTx>, atx_lo: Arc<AudioTx>, mixer: SharedMixer, cfg: SharedConfig, tx_allowed: bool) {
    match accept_async(stream).await {
        Ok(ws) => handle_ws(ws, atx_hi, atx_lo, mixer, cfg, tx_allowed).await,
        Err(e) => warn!("WS plain handshake: {}", e),
    }
}

async fn handle_ws_stream<S>(stream: S, atx_hi: Arc<AudioTx>, atx_lo: Arc<AudioTx>, mixer: SharedMixer, cfg: SharedConfig, tx_allowed: bool)
where S: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin + Send + 'static
{
    match accept_async(stream).await {
        Ok(ws) => handle_ws(ws, atx_hi, atx_lo, mixer, cfg, tx_allowed).await,
        Err(e) => warn!("WS TLS handshake: {}", e),
    }
}

#[derive(PartialEq, Clone, Copy)]
enum Quality { Hi, Lo }

// Ile sekund bez kolejnego zdarzenia Lagged na strumieniu LOW, zanim wracamy
// na HI. Duzo dluzsze niz reakcja na pogorszenie (natychmiastowa) — łacze
// musi sie realnie ustabilizowac, inaczej klient migałby HI/LO w kolko.
const RECOVERY_CLEAN_SECS: u64 = 30;

async fn handle_ws<S>(
    ws:      tokio_tungstenite::WebSocketStream<S>,
    atx_hi:  Arc<AudioTx>,
    atx_lo:  Arc<AudioTx>,
    mixer:   SharedMixer,
    _cfg:    SharedConfig,
    // Audio sent BY a client goes into the radio's TX input. These ports
    // have no login, so TX audio is accepted only from this machine;
    // remote clients can still listen (RX), they just can't inject audio.
    tx_allowed: bool,
)
where S: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin + Send + 'static
{
    let (mut ws_tx, mut ws_rx) = ws.split();
    let (local_tx, mut local_rx) = tokio::sync::mpsc::channel::<Vec<u8>>(64);

    tokio::spawn(async move {
        while let Some(data) = local_rx.recv().await {
            if ws_tx.send(Message::Binary(data)).await.is_err() { break; }
        }
    });

    let client_id = mixer.add_client();

    // Adaptacyjny bitrate: kazdy klient zaczyna na HI (dobra jakosc domyslnie).
    // Zdarzenie Lagged na WLASNYM kanale broadcast (256 slotow = ~5.12s
    // zaległosci) oznacza ze TEN klient realnie nie nadaza — przelaczamy go
    // na strumien LOW, bez wplywu na innych (kazdy ma wlasny Receiver).
    // Powrot na HI dopiero po dluzszym czystym okresie (histereza przeciw
    // ciaglemu przeskakiwaniu jakosci przy granicznym łaczu).
    let mut quality: Quality = Quality::Hi;
    let mut arx: AudioRx = atx_hi.subscribe();
    let mut lagged_recently = false;
    let mut lo_since: Option<tokio::time::Instant> = None;
    let mut recovery_tick = tokio::time::interval(tokio::time::Duration::from_secs(5));
    recovery_tick.tick().await; // pierwszy tick jest natychmiastowy — pomin go

    loop {
        tokio::select! {
            frame = arx.recv() => {
                match frame {
                    Ok(f) => {
                        let mut pkt = Vec::with_capacity(5 + f.opus.len());
                        pkt.push(0xA1);
                        pkt.extend_from_slice(&f.seq.to_le_bytes());
                        pkt.extend_from_slice(&f.opus);
                        let _ = local_tx.send(pkt).await;
                    }
                    Err(broadcast::error::RecvError::Lagged(n)) => {
                        warn!("WS client={} lagged {} (quality={})", client_id, n,
                              if quality == Quality::Hi { "HI" } else { "LO" });
                        lagged_recently = true;
                        if quality == Quality::Hi {
                            quality = Quality::Lo;
                            arx = atx_lo.subscribe();
                            lo_since = Some(tokio::time::Instant::now());
                            warn!("[audio] client={} -> LOW bitrate (slabe lacze)", client_id);
                        }
                    }
                    Err(_) => break,
                }
            }
            _ = recovery_tick.tick() => {
                if quality == Quality::Lo && !lagged_recently {
                    if lo_since.map_or(false, |t| t.elapsed().as_secs() >= RECOVERY_CLEAN_SECS) {
                        quality = Quality::Hi;
                        arx = atx_hi.subscribe();
                        lo_since = None;
                        info!("[audio] client={} -> HIGH bitrate (lacze ustabilizowane)", client_id);
                    }
                }
                lagged_recently = false;
            }
            msg = ws_rx.next() => {
                match msg {
                    Some(Ok(Message::Binary(data))) if !data.is_empty() => {
                        if data[0] == 0xA2 && tx_allowed {
                            mixer.push_tx(client_id, Bytes::from(data[1..].to_vec()));
                        }
                    }
                    Some(Ok(Message::Close(_))) | None => break,
                    _ => {}
                }
            }
        }
    }
    mixer.remove_client(client_id);
}
