// LLM Proxy: app de bandeja (menu bar no macOS) que controla o llm-proxy.
// Janela em Slint: estado do proxy, iniciar/parar, e login de cada CLI no Terminal.
//
// Fechar a janela so esconde: o app continua na bandeja. Sair de verdade
// pelo item "Sair" do menu da bandeja (o proxy, se estiver no ar, continua).

use std::fs::OpenOptions;
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use slint::ComponentHandle;
use tray_icon::menu::Menu;
use tray_icon::{Icon, MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};

slint::include_modules!();

const PORT: u16 = 8787;
const COMPRESS_PORT: u16 = 8788;
const AGENT_DIR: &str = "/Users/flaviojussie/Documents";

type SharedPid = Arc<Mutex<Option<u32>>>;


fn api_key_path() -> PathBuf {
    if let Ok(f) = std::env::var("MUSE_PROXY_KEY_FILE") {
        let f = f.trim();
        if let Some(rest) = f.strip_prefix("~/") {
            let home = std::env::var("HOME").unwrap_or_default();
            return PathBuf::from(home).join(rest);
        }
        if !f.is_empty() {
            return PathBuf::from(f);
        }
    }
    let home = std::env::var("HOME").unwrap_or_default();
    PathBuf::from(home).join(".config/cli-proxy/api-key")
}

fn base64url_no_pad(data: &[u8]) -> String {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    let mut out = String::new();
    for chunk in data.chunks(3) {
        let b = [chunk[0], *chunk.get(1).unwrap_or(&0), *chunk.get(2).unwrap_or(&0)];
        let n = ((b[0] as u32) << 16) | ((b[1] as u32) << 8) | b[2] as u32;
        out.push(ALPHABET[(n >> 18) as usize & 63] as char);
        out.push(ALPHABET[(n >> 12) as usize & 63] as char);
        if chunk.len() > 1 {
            out.push(ALPHABET[(n >> 6) as usize & 63] as char);
        }
        if chunk.len() > 2 {
            out.push(ALPHABET[n as usize & 63] as char);
        }
    }
    out
}

/// Chave da API do proxy: env MUSE_PROXY_KEY tem precedencia; senao le/cria
/// ~/.config/cli-proxy/api-key (dir 0700, arquivo 0600) — mesmo arquivo que
/// o proxy.py usa, para os dois processos concordarem sobre a chave.
/// Devolve "" so no modo desligado (MUSE_PROXY_KEY_FILE=off).
fn proxy_api_key() -> String {
    if let Ok(k) = std::env::var("MUSE_PROXY_KEY") {
        let k = k.trim().to_string();
        if !k.is_empty() {
            return k;
        }
    }
    if matches!(
        std::env::var("MUSE_PROXY_KEY_FILE").map(|v| v.trim().to_ascii_lowercase()).as_deref(),
        Ok("off" | "none" | "0")
    ) {
        return String::new();
    }
    let path = api_key_path();
    if let Ok(content) = std::fs::read_to_string(&path) {
        let k = content.trim().to_string();
        if !k.is_empty() {
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let _ = std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600));
            }
            return k;
        }
    }
    let mut bytes = [0u8; 32];
    let urandom_ok = std::fs::File::open("/dev/urandom")
        .and_then(|mut f| { use std::io::Read; f.read_exact(&mut bytes) })
        .is_ok();
    if !urandom_ok {
            // fallback raro: mistura tempo+pid (ainda imprevisivel o bastante p/ uso local)
            let seed = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos() as u64)
                .unwrap_or(0)
                ^ (std::process::id() as u64) << 32;
            let mut x = seed;
            for b in bytes.iter_mut() {
                x ^= x << 13;
                x ^= x >> 7;
                x ^= x << 17;
                *b = x as u8;
            }
    }
    let key = format!("sk-cli-proxy-{}", base64url_no_pad(&bytes));
    if let Some(parent) = path.parent() {
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            let _ = std::fs::DirBuilder::new().recursive(true).mode(0o700).create(parent);
        }
        #[cfg(not(unix))]
        let _ = std::fs::create_dir_all(parent);
    }
    let mut opts = std::fs::OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    match opts.open(&path) {
        Ok(mut fh) => {
            use std::io::Write;
            let _ = writeln!(fh, "{key}");
            eprintln!("proxy-tray: chave de API gerada em {}", path.display());
            key
        }
        Err(_) => std::fs::read_to_string(&path)
            .map(|c| c.trim().to_string())
            .ok()
            .filter(|c| !c.is_empty())
            .unwrap_or(key),
    }
}

fn health_body() -> Option<String> {
    let mut stream = TcpStream::connect(("127.0.0.1", PORT)).ok()?;
    stream.set_read_timeout(Some(Duration::from_secs(2))).ok()?;
    stream.write_all(b"GET /health HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n").ok()?;
    let mut body = String::new();
    stream.read_to_string(&mut body).ok()?;
    if body.contains("\"status\": \"ok\"") || body.contains("\"status\":\"ok\"") {
        Some(body)
    } else {
        None
    }
}

fn stat_int(body: &str, key: &str) -> i64 {
    body.split(&format!("\"{key}\": "))
        .nth(1)
        .and_then(|rest| rest.trim_start().split(|c: char| !c.is_ascii_digit() && c != '-').next())
        .and_then(|n| n.parse().ok())
        .unwrap_or(0)
}

fn stat_str(body: &str, key: &str) -> String {
    body.split(&format!("\"{key}\": \""))
        .nth(1)
        .and_then(|rest| rest.split('"').next())
        .unwrap_or("")
        .to_string()
}

// ---- Servico de compressao de prompt (Headroom, dentro do binario) ------------
// POST /compress  body: JSON de /v1/chat/completions
// devolve {"modified":bool,"tokens_before":n,"tokens_after":n,"tokens_saved":n,
//          "estimator":"<rotulo>","blocks":[...],"body":<json>}
// Regras de seguranca desta integracao:
//  - por padrao so estrategias LOSSLESS sao aceitas (json_minifier, csv_schema,
//    line_runs, path_heading, search_heading, terminal_cleanup);
//  - log/search/diff (lossy estrutural) so com PROXY_COMPRESS_LOSSY=1 no
//    ambiente do tray ou header "X-Headroom-Lossy: 1" da requisicao;
//  - code_compressor NUNCA e aceito: ele reescreve corpos de funcao (o braco
//    source_code tambem e desligado via HEADROOM_LIVE_ZONE_DISABLE_ARMS);
//  - bloco comprimido contendo marcador <<ccr:...>> e rejeitado: nao ha
//    retrieval/CCR neste proxy, entao o marcador seria perda silenciosa;
//  - bloco rejeitado volta ao conteudo original no corpo devolvido.
// "tokens" sao sempre ESTIMATIVA do upstream para a familia do modelo
// (tiktoken real p/ familias OpenAI; chars/token p/ as demais) — ver "estimator".
const COMPRESS_MAX_BODY: usize = 16 * 1024 * 1024;
const LOSSLESS_STRATEGIES: &[&str] = &[
    "json_minifier", "csv_schema", "line_runs", "path_heading", "search_heading", "terminal_cleanup",
];
const LOSSY_STRUCTURAL_STRATEGIES: &[&str] = &["log_compressor", "search_compressor", "diff_compressor", "smart_crusher"];

fn env_lossy_default() -> bool {
    matches!(
        std::env::var("PROXY_COMPRESS_LOSSY").map(|v| v.trim().to_ascii_lowercase()).as_deref(),
        Ok("1" | "true" | "yes" | "on")
    ) || matches!(
        std::env::var("PROXY_ECONOMY_LEVEL").map(|v| v.trim().to_ascii_lowercase()).as_deref(),
        Ok("maxima" | "máxima" | "max")
    )
}

fn is_tiktoken_family(lower: &str) -> bool {
    ["gpt-4o", "gpt-4", "gpt-3.5", "o1", "o3", "text-embedding", "text-davinci", "davinci", "curie", "babbage", "ada", "code-"]
        .iter()
        .any(|p| lower.starts_with(p))
}

/// Modelo passado ao upstream + rotulo honesto da estimativa usada.
/// Familias que o upstream estima de verdade (claude-* 3.5 chars/tok,
/// gemini/palm/command 4.0) vao com o nome real; muse-* e desconhecidos
/// viram "claude-local" (3.5 chars/tok) como antes — o rotulo diz isso.
fn upstream_model_and_estimator(body: &[u8]) -> (String, String) {
    let model = serde_json::from_slice::<serde_json::Value>(body)
        .ok()
        .and_then(|v| v.get("model").and_then(|m| m.as_str()).map(|s| s.to_string()))
        .unwrap_or_else(|| "claude-local".to_string());
    let lower = model.to_ascii_lowercase();
    if is_tiktoken_family(&lower) {
        return (model.clone(), format!("tiktoken:{model}"));
    }
    if lower.starts_with("claude-") {
        return (model.clone(), "chars/3.5".to_string());
    }
    if lower.starts_with("gemini") || lower.starts_with("palm") || lower.starts_with("command") {
        return (model.clone(), "chars/4.0".to_string());
    }
    ("claude-local".to_string(), "chars/3.5".to_string())
}

fn block_text<'a>(v: &'a serde_json::Value, msg_idx: usize, block_idx: Option<usize>) -> Option<&'a str> {
    let content = v.get("messages")?.get(msg_idx)?.get("content")?;
    match block_idx {
        None => content.as_str(),
        Some(i) => content.get(i)?.get("text")?.as_str(),
    }
}

fn set_block_text(v: &mut serde_json::Value, msg_idx: usize, block_idx: Option<usize>, text: &str) -> bool {
    let content = match v
        .get_mut("messages")
        .and_then(|m| m.get_mut(msg_idx))
        .and_then(|m| m.get_mut("content"))
    {
        Some(c) => c,
        None => return false,
    };
    match block_idx {
        None => {
            *content = serde_json::Value::String(text.to_string());
            true
        }
        Some(i) => match content.get_mut(i).and_then(|p| p.get_mut("text")) {
            Some(t) => {
                *t = serde_json::Value::String(text.to_string());
                true
            }
            None => false,
        },
    }
}


/// True quando `new` e a tabela csv-schema que decodifica de volta,
/// item a item, ao array JSON de `orig`. E assim que distinguimos a
/// tabela SEM perda (rotulada "smart_crusher" pelo upstream) da
/// amostragem com perda do mesmo compressor: so a primeira passa.
fn is_verified_lossless_table(orig: &str, new: &str) -> bool {
    use headroom_core::transforms::smart_crusher::compaction::CompactionStage;
    let Ok(v) = serde_json::from_str::<serde_json::Value>(orig) else { return false };
    let Some(items) = v.as_array() else { return false };
    if items.is_empty() {
        return false;
    }
    CompactionStage::default_csv_schema().round_trips(new, items)
}

fn json_str(s: &str) -> String {
    serde_json::to_string(s).unwrap_or_else(|_| "\"\"".to_string())
}

#[allow(clippy::too_many_arguments)]
fn block_json(
    message_index: usize,
    block_index: Option<usize>,
    block_type: &str,
    action: &str,
    strategy: &str,
    content_type: &str,
    reason: &str,
    original_tokens: usize,
    compressed_tokens: usize,
) -> String {
    let bi = block_index.map(|i| i.to_string()).unwrap_or_else(|| "null".to_string());
    format!(
        "{{\"message_index\":{message_index},\"block_index\":{bi},\"block_type\":{},\"action\":{},\"strategy\":{},\"content_type\":{},\"reason\":{},\"original_tokens\":{original_tokens},\"compressed_tokens\":{compressed_tokens}}}",
        json_str(block_type), json_str(action), json_str(strategy), json_str(content_type), json_str(reason)
    )
}

fn summarize_block(b: &headroom_core::transforms::BlockOutcome) -> String {
    use headroom_core::transforms::BlockAction::*;
    match &b.action {
        Compressed { strategy, original_tokens, compressed_tokens, .. } => block_json(
            b.message_index, b.block_index, &b.block_type, "compressed", strategy, "", "", *original_tokens, *compressed_tokens,
        ),
        NoCompressionApplied { content_type } => block_json(
            b.message_index, b.block_index, &b.block_type, "no_compression", "", content_type, "", 0, 0,
        ),
        BelowByteThreshold { content_type, .. } => block_json(
            b.message_index, b.block_index, &b.block_type, "below_threshold", "", content_type, "", 0, 0,
        ),
        RejectedNotSmaller { strategy, original_tokens, compressed_tokens, .. } => block_json(
            b.message_index, b.block_index, &b.block_type, "rejected_not_smaller", strategy, "", "", *original_tokens, *compressed_tokens,
        ),
        CompressorError { strategy, error } => block_json(
            b.message_index, b.block_index, &b.block_type, "error", strategy, "", error, 0, 0,
        ),
        Excluded { reason } => block_json(
            b.message_index, b.block_index, &b.block_type, "excluded", "", "", &format!("{reason:?}"), 0, 0,
        ),
    }
}

fn write_json(stream: &mut TcpStream, status: &str, reason: &str, payload: &str) {
    let resp = format!(
        "HTTP/1.0 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{payload}",
        payload.len()
    );
    let _ = stream.write_all(resp.as_bytes());
    let _ = stream.flush();
}

fn handle_compress(mut stream: TcpStream) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(30)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(30)));
    let mut buf: Vec<u8> = Vec::new();
    let mut tmp = [0u8; 16384];
    let header_end = loop {
        let n = match stream.read(&mut tmp) { Ok(0) | Err(_) => return, Ok(n) => n };
        buf.extend_from_slice(&tmp[..n]);
        if let Some(pos) = find_subsequence(&buf, b"\r\n\r\n") { break pos + 4; }
        if buf.len() > 64 * 1024 {
            write_json(&mut stream, "413", "Payload Too Large", "{\"error\":\"headers too large\"}");
            return;
        }
    };
    let head = String::from_utf8_lossy(&buf[..header_end]).to_lowercase();
    let req_line = head.lines().next().unwrap_or("");
    let mut parts = req_line.split_whitespace();
    let method = parts.next().unwrap_or("");
    let path = parts.next().unwrap_or("");
    if method != "post" || !(path == "/compress" || path.starts_with("/compress?")) {
        write_json(&mut stream, "404", "Not Found", "{\"error\":\"rota nao encontrada\"}");
        return;
    }
    let length: Option<usize> = head
        .split("content-length:")
        .nth(1)
        .and_then(|r| r.trim_start().split(|c: char| !c.is_ascii_digit()).next())
        .and_then(|n| n.parse().ok());
    let Some(length) = length else {
        write_json(&mut stream, "400", "Bad Request", "{\"error\":\"Content-Length ausente\"}");
        return;
    };
    if length > COMPRESS_MAX_BODY {
        write_json(&mut stream, "413", "Payload Too Large", "{\"error\":\"corpo maior que o limite de compressao\"}");
        return;
    }
    if head.contains("expect: 100-continue") {
        let _ = stream.write_all(b"HTTP/1.0 100 Continue\r\n\r\n");
    }
    while buf.len() < header_end + length {
        match stream.read(&mut tmp) {
            Ok(0) | Err(_) => {
                write_json(&mut stream, "400", "Bad Request", "{\"error\":\"corpo truncado\"}");
                return;
            }
            Ok(n) => buf.extend_from_slice(&tmp[..n]),
        }
    }
    let body = &buf[header_end..header_end + length];
    let lossy = env_lossy_default() || head.contains("x-headroom-lossy: 1") || head.contains("x-headroom-lossy:1");
    let (status, reason, payload) = compress_chat_body(body, lossy);
    write_json(&mut stream, status, reason, &payload);
}

fn compress_chat_body(body: &[u8], lossy: bool) -> (&'static str, &'static str, String) {
    use headroom_core::transforms::{compress_openai_chat_live_zone, AuthMode, BlockAction, LiveZoneOutcome};
    let (model, estimator) = upstream_model_and_estimator(body);
    match compress_openai_chat_live_zone(body, AuthMode::Payg, &model) {
        Ok(LiveZoneOutcome::NoChange { manifest }) => {
            let blocks: Vec<String> = manifest.block_outcomes.iter().map(summarize_block).collect();
            (
                "200",
                "OK",
                format!(
                    "{{\"modified\":false,\"tokens_before\":0,\"tokens_after\":0,\"tokens_saved\":0,\"estimator\":{},\"blocks\":[{}]}}",
                    json_str(&estimator),
                    blocks.join(",")
                ),
            )
        }
        Ok(LiveZoneOutcome::Modified { new_body, manifest }) => {
            let mut before = 0usize;
            let mut after = 0usize;
            let mut any_accepted = false;
            let mut any_rejected = false;
            let mut blocks: Vec<String> = Vec::new();
            // Copias parseadas so sao necessarias se algum bloco for rejeitado.
            let orig_val: Option<serde_json::Value> = serde_json::from_slice(body).ok();
            let mut new_val: Option<serde_json::Value> = serde_json::from_str(new_body.get()).ok();
            for b in &manifest.block_outcomes {
                if let BlockAction::Compressed { strategy, original_tokens, compressed_tokens, .. } = &b.action {
                    let verified = *strategy == "smart_crusher" && {
                        let orig_t = orig_val
                            .as_ref()
                            .and_then(|v| block_text(v, b.message_index, b.block_index));
                        let new_t = new_val
                            .as_ref()
                            .and_then(|v| block_text(v, b.message_index, b.block_index));
                        match (orig_t, new_t) {
                            (Some(o), Some(n)) => is_verified_lossless_table(o, n),
                            _ => false,
                        }
                    };
                    let allowed = LOSSLESS_STRATEGIES.contains(strategy)
                        || verified
                        || (lossy && LOSSY_STRUCTURAL_STRATEGIES.contains(strategy));
                    let has_marker = new_val
                        .as_ref()
                        .and_then(|v| block_text(v, b.message_index, b.block_index))
                        .map(|t| t.contains("<<ccr:"))
                        .unwrap_or(false);
                    if allowed && !has_marker {
                        before += original_tokens;
                        after += compressed_tokens;
                        any_accepted = true;
                        blocks.push(summarize_block(b));
                    } else {
                        any_rejected = true;
                        let reason = if has_marker {
                            "ccr_marker"
                        } else if *strategy == "code_compressor" {
                            "code_protected"
                        } else if *strategy == "smart_crusher" {
                            "smart_crusher_unverified"
                        } else {
                            "lossy_disabled"
                        };
                        blocks.push(block_json(
                            b.message_index, b.block_index, &b.block_type, "rejected", strategy, "", reason,
                            *original_tokens, *compressed_tokens,
                        ));
                        if let (Some(ov), Some(nv)) = (&orig_val, &mut new_val) {
                            if let Some(orig_text) = block_text(ov, b.message_index, b.block_index).map(|s| s.to_string()) {
                                let _ = set_block_text(nv, b.message_index, b.block_index, &orig_text);
                            }
                        }
                    }
                } else {
                    blocks.push(summarize_block(b));
                }
            }
            let body_json = if any_rejected {
                match &new_val {
                    Some(v) => serde_json::to_string(v).unwrap_or_else(|_| new_body.get().to_string()),
                    None => new_body.get().to_string(),
                }
            } else {
                new_body.get().to_string()
            };
            if any_accepted {
                (
                    "200",
                    "OK",
                    format!(
                        "{{\"modified\":true,\"tokens_before\":{before},\"tokens_after\":{after},\"tokens_saved\":{},\"estimator\":{},\"blocks\":[{}],\"body\":{body_json}}}",
                        before.saturating_sub(after),
                        json_str(&estimator),
                        blocks.join(",")
                    ),
                )
            } else {
                (
                    "200",
                    "OK",
                    format!(
                        "{{\"modified\":false,\"tokens_before\":0,\"tokens_after\":0,\"tokens_saved\":0,\"estimator\":{},\"blocks\":[{}]}}",
                        json_str(&estimator),
                        blocks.join(",")
                    ),
                )
            }
        }
        Err(e) => (
            "500",
            "Internal Server Error",
            format!("{{\"error\":{}}}", json_str(&format!("compressao falhou: {e}"))),
        ),
    }
}

fn start_compress_server() {
    // O upstream trava o conjunto de arms no primeiro dispatch; desligar o
    // braco de codigo aqui garante que o compressor de codigo (que reescreve
    // funcoes) nunca rode, mesmo que uma versao futura mude o filtro acima.
    if std::env::var_os("HEADROOM_LIVE_ZONE_DISABLE_ARMS").is_none() {
        std::env::set_var("HEADROOM_LIVE_ZONE_DISABLE_ARMS", "source_code");
    }
    std::thread::spawn(move || {
        let listener = match TcpListener::bind(("127.0.0.1", COMPRESS_PORT)) {
            Ok(l) => l,
            Err(e) => {
                eprintln!("proxy-tray: FALHA ao subir compressao em 127.0.0.1:{COMPRESS_PORT}: {e} (o proxy seguira sem compressao)");
                return;
            }
        };
        eprintln!("proxy-tray: compressao de prompt em 127.0.0.1:{COMPRESS_PORT}");
        for stream in listener.incoming().flatten() {
            std::thread::spawn(move || handle_compress(stream));
        }
    });
}

fn find_subsequence(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}

// ---- Parser JSON minimo (so o que os endpoints do proxy devolvem) ----
#[derive(Clone, Debug)]
enum Json {
    Null,
    Bool(bool),
    Num(f64),
    Str(String),
    Arr(Vec<Json>),
    Obj(Vec<(String, Json)>),
}

impl Json {
    fn parse(text: &str) -> Option<Json> {
        let mut p = Parser { s: text.as_bytes(), i: 0 };
        p.ws();
        let v = p.value()?;
        p.ws();
        Some(v)
    }
    fn get(&self, key: &str) -> Option<&Json> {
        match self {
            Json::Obj(items) => items.iter().find(|(k, _)| k == key).map(|(_, v)| v),
            _ => None,
        }
    }
    fn as_str(&self) -> String {
        match self {
            Json::Str(s) => s.clone(),
            _ => String::new(),
        }
    }
    fn as_f64(&self) -> f64 {
        match self {
            Json::Num(n) => *n,
            _ => 0.0,
        }
    }
    fn as_bool(&self) -> bool {
        matches!(self, Json::Bool(true))
    }
    fn as_arr(&self) -> &[Json] {
        match self {
            Json::Arr(a) => a,
            _ => &[],
        }
    }
}

struct Parser<'a> {
    s: &'a [u8],
    i: usize,
}

impl<'a> Parser<'a> {
    fn ws(&mut self) {
        while self.i < self.s.len() && self.s[self.i].is_ascii_whitespace() {
            self.i += 1;
        }
    }
    fn eat(&mut self, b: u8) -> bool {
        if self.i < self.s.len() && self.s[self.i] == b {
            self.i += 1;
            true
        } else {
            false
        }
    }
    fn value(&mut self) -> Option<Json> {
        self.ws();
        match *self.s.get(self.i)? {
            b'{' => self.object(),
            b'[' => self.array(),
            b'"' => self.string().map(Json::Str),
            b't' => self.lit("true").then_some(Json::Bool(true)),
            b'f' => self.lit("false").then_some(Json::Bool(false)),
            b'n' => self.lit("null").then_some(Json::Null),
            _ => self.number(),
        }
    }
    fn lit(&mut self, word: &str) -> bool {
        if self.s[self.i..].starts_with(word.as_bytes()) {
            self.i += word.len();
            true
        } else {
            false
        }
    }
    fn number(&mut self) -> Option<Json> {
        let start = self.i;
        if self.s.get(self.i) == Some(&b'-') {
            self.i += 1;
        }
        while self.i < self.s.len() && matches!(self.s[self.i], b'0'..=b'9' | b'.' | b'e' | b'E' | b'+' | b'-') {
            self.i += 1;
        }
        std::str::from_utf8(&self.s[start..self.i]).ok()?.parse::<f64>().ok().map(Json::Num)
    }
    fn string(&mut self) -> Option<String> {
        if !self.eat(b'"') {
            return None;
        }
        let mut out = String::new();
        let mut bytes = Vec::new();
        while self.i < self.s.len() {
            let c = self.s[self.i];
            self.i += 1;
            match c {
                b'"' => {
                    out.push_str(&String::from_utf8_lossy(&bytes));
                    return Some(out);
                }
                b'\\' => {
                    if self.i >= self.s.len() {
                        return None;
                    }
                    let e = self.s[self.i];
                    self.i += 1;
                    out.push_str(&String::from_utf8_lossy(&bytes));
                    bytes.clear();
                    match e {
                        b'n' => out.push('\n'),
                        b't' => out.push('\t'),
                        b'r' => out.push('\r'),
                        b'u' => {
                            let hex = std::str::from_utf8(self.s.get(self.i..self.i + 4)?).ok()?;
                            self.i += 4;
                            if let Some(ch) = u32::from_str_radix(hex, 16).ok().and_then(char::from_u32) {
                                out.push(ch);
                            }
                        }
                        other => out.push(other as char),
                    }
                }
                other => bytes.push(other),
            }
        }
        None
    }
    fn array(&mut self) -> Option<Json> {
        self.eat(b'[');
        let mut items = Vec::new();
        loop {
            self.ws();
            if self.eat(b']') {
                return Some(Json::Arr(items));
            }
            items.push(self.value()?);
            self.ws();
            if !self.eat(b',') {
                self.ws();
                return self.eat(b']').then_some(Json::Arr(items));
            }
        }
    }
    fn object(&mut self) -> Option<Json> {
        self.eat(b'{');
        let mut items = Vec::new();
        loop {
            self.ws();
            if self.eat(b'}') {
                return Some(Json::Obj(items));
            }
            let key = self.string()?;
            self.ws();
            if !self.eat(b':') {
                return None;
            }
            let val = self.value()?;
            items.push((key, val));
            self.ws();
            if !self.eat(b',') {
                self.ws();
                return self.eat(b'}').then_some(Json::Obj(items));
            }
        }
    }
}

// GET simples; devolve so o corpo (corta os cabecalhos)
fn http_get(path: &str) -> Option<String> {
    let mut stream = TcpStream::connect(("127.0.0.1", PORT)).ok()?;
    stream.set_read_timeout(Some(Duration::from_secs(3))).ok()?;
    stream.write_all(format!("GET {path} HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n").as_bytes()).ok()?;
    let mut raw = String::new();
    stream.read_to_string(&mut raw).ok()?;
    raw.split("\r\n\r\n").nth(1).map(|b| b.trim().to_string())
}

// HH:MM no fuso local, sem dependencia de data/hora
fn fmt_local_time(epoch: f64) -> String {
    unsafe {
        let t: libc::time_t = epoch as libc::time_t;
        let mut tm: libc::tm = std::mem::zeroed();
        if libc::localtime_r(&t, &mut tm).is_null() {
            return "—".to_string();
        }
        format!("{:02}:{:02}", tm.tm_hour, tm.tm_min)
    }
}

fn fmt_tokens(n: i64) -> String {
    if n >= 1_000_000 {
        let v = n as f64 / 1_000_000.0;
        if v.fract() == 0.0 { format!("{v:.0}M") } else { format!("{v:.1}M") }
    } else if n >= 1_000 {
        let v = n as f64 / 1_000.0;
        if v.fract() == 0.0 { format!("{v:.0}K") } else { format!("{v:.1}K") }
    } else {
        n.to_string()
    }
}

/// Atualiza o popover da bandeja (cartao estilo FreeLLMAPI) a partir do proxy.
fn refresh_popover(app: &AppWindow) {
    match health_body() {
        Some(body) => {
            app.set_running(true);
            let req = stat_int(&body, "requests_today");
            app.set_requests_text(req.to_string().into());
            app.set_success_text(if req > 0 {
                format!("{}% de sucesso", stat_int(&body, "success_pct")).into()
            } else {
                "sem uso hoje".into()
            });
            app.set_tokens_text(fmt_tokens(stat_int(&body, "tokens_today")).into());
            let peak = stat_int(&body, "peak_hour");
            app.set_peak_text(if peak > 0 { format!("pico {peak}/h").into() } else { "pico —/h".into() });
            let last = stat_str(&body, "last_model");
            app.set_last_model(if last.is_empty() { "—".into() } else { last.into() });
            // Graficos (com falhas) vem do snapshot aninhado em /health,
            // pelo mesmo parser do /v1/stats — nada de fatiar JSON na mao,
            // que zerava a serie de falhas a cada refresh.
            if let Some(stats) = Json::parse(&body)
                .and_then(|j| j.get("stats").cloned())
                .and_then(|j| stats_from_json(&j))
            {
                apply_stats_popover(app, &stats);
            }
        }
        None => {
            app.set_running(false);
            app.set_requests_text("0".into());
            app.set_success_text("sem uso hoje".into());
            app.set_tokens_text("0".into());
            app.set_peak_text("pico —/h".into());
            app.set_last_model("—".into());
            let flat = vec![0.06f32; 24];
            app.set_hourly(flat.as_slice().into());
            app.set_hourly_fail(vec![0.0f32; 24].as_slice().into());
        }
    }
    app.set_auto_start(auto_start_path().is_file());
}

// ---- Estatisticas ao vivo (/v1/stats + SSE /v1/events) ----------------------

#[derive(Clone, Default)]
struct StatsData {
    requests: i64,
    failures: i64,
    success_pct: i64,
    tokens: i64,
    saved: i64,
    last_model: String,
    peak_hour: i64,
    avg_ms: i64,
    p95_ms: i64,
    requests_last_hour: i64,
    hourly: Vec<i64>,
    hourly_failures: Vec<i64>,
    hourly_labels: Vec<String>,
    hourly_tokens: Vec<i64>,
    minutely: Vec<i64>,
    minutely_failures: Vec<i64>,
    minutely_labels: Vec<String>,
    minutely_tokens: Vec<i64>,
}

fn stats_from_json(j: &Json) -> Option<StatsData> {
    let arr = |key: &str| -> Vec<i64> {
        j.get(key).map(|v| v.as_arr().iter().map(|x| x.as_f64() as i64).collect()).unwrap_or_default()
    };
    let hourly = arr("hourly");
    if hourly.len() != 24 {
        return None; // proxy antigo (sem /v1/stats): quem chamou usa o fallback
    }
    let mut minutely = arr("minutely");
    minutely.resize(60, 0);
    let mut minutely_failures = arr("minutely_failures");
    minutely_failures.resize(60, 0);
    let mut hourly_failures = arr("hourly_failures");
    hourly_failures.resize(24, 0);
    let detail_tokens = |key: &str, n: usize| -> Vec<i64> {
        let mut v: Vec<i64> = j.get(key).map(|d| d.as_arr().iter()
            .map(|o| o.get("tokens").map(|t| t.as_f64() as i64).unwrap_or(0)).collect())
            .unwrap_or_default();
        v.resize(n, 0);
        v
    };
    Some(StatsData {
        requests: j.get("requests_today").map(|v| v.as_f64() as i64).unwrap_or(0),
        failures: j.get("failures_today").map(|v| v.as_f64() as i64).unwrap_or(0),
        success_pct: j.get("success_pct").map(|v| v.as_f64() as i64).unwrap_or(0),
        tokens: j.get("tokens_today").map(|v| v.as_f64() as i64).unwrap_or(0),
        saved: j.get("tokens_saved_today").map(|v| v.as_f64() as i64).unwrap_or(0),
        last_model: j.get("last_model").map(|v| v.as_str()).unwrap_or_default(),
        peak_hour: j.get("peak_hour").map(|v| v.as_f64() as i64).unwrap_or(0),
        avg_ms: j.get("avg_ms_today").map(|v| v.as_f64() as i64).unwrap_or(0),
        p95_ms: j.get("p95_ms_today").map(|v| v.as_f64() as i64).unwrap_or(0),
        requests_last_hour: j.get("requests_last_hour").map(|v| v.as_f64() as i64).unwrap_or(0),
        hourly,
        hourly_failures,
        hourly_labels: j.get("hourly_labels").map(|v| v.as_arr().iter().map(|x| x.as_str()).collect()).unwrap_or_default(),
        hourly_tokens: detail_tokens("hourly_detail", 24),
        minutely,
        minutely_failures,
        minutely_labels: j.get("minutely_labels").map(|v| v.as_arr().iter().map(|x| x.as_str()).collect()).unwrap_or_default(),
        minutely_tokens: detail_tokens("minutely_detail", 60),
    })
}

fn fracs(values: &[i64], peak: i64) -> Vec<f32> {
    let p = peak.max(1) as f32;
    values.iter().map(|v| *v as f32 / p).collect()
}

fn peak_idx_of(values: &[i64]) -> i32 {
    values.iter().enumerate().filter(|(_, v)| **v > 0)
        .max_by_key(|(_, v)| **v).map(|(i, _)| i as i32).unwrap_or(-1)
}

/// Aplica so KPIs + graficos (SSE e refresh completo). Nao toca em
/// `live`: quem chama decide — polling nao pode fingir conexao ao vivo.
fn apply_stats_panel(panel: &PanelWindow, s: &StatsData) {
    panel.set_requests_text(s.requests.to_string().into());
    panel.set_failures_text(s.failures.to_string().into());
    panel.set_success_text(if s.requests > 0 {
        format!("{}% de sucesso", s.success_pct).into()
    } else { "sem uso hoje".into() });
    panel.set_tokens_text(fmt_tokens(s.tokens).into());
    panel.set_saved_text(if s.saved > 0 {
        format!("{} tokens economizados (estimativa)", fmt_tokens(s.saved)).into()
    } else { "compressão de prompt ativa".into() });
    panel.set_peak_text(if s.peak_hour > 0 { format!("pico {}/h", s.peak_hour).into() } else { "pico —/h".into() });
    panel.set_last_model(if s.last_model.is_empty() { "—".into() } else { s.last_model.clone().into() });
    panel.set_latency_text(if s.avg_ms > 0 {
        format!("latência média {} ms · p95 {} ms · {} req na última hora", s.avg_ms, s.p95_ms, s.requests_last_hour).into()
    } else { "sem latência registrada hoje".into() });
    let peak = s.hourly.iter().copied().max().unwrap_or(0);
    panel.set_peak_idx(peak_idx_of(&s.hourly));
    panel.set_peak_count(peak as i32);
    panel.set_hourly(fracs(&s.hourly, peak).as_slice().into());
    panel.set_hourly_fail(fracs(&s.hourly_failures, peak).as_slice().into());
    panel.set_hourly_counts(s.hourly.iter().map(|v| *v as i32).collect::<Vec<i32>>().as_slice().into());
    panel.set_hourly_fail_counts(s.hourly_failures.iter().map(|v| *v as i32).collect::<Vec<i32>>().as_slice().into());
    panel.set_hourly_labels(s.hourly_labels.iter().map(|v| v.as_str().into()).collect::<Vec<slint::SharedString>>().as_slice().into());
    let mpeak = s.minutely.iter().copied().max().unwrap_or(0);
    panel.set_peak_min_idx(peak_idx_of(&s.minutely));
    panel.set_peak_min_count(mpeak as i32);
    panel.set_minutely(fracs(&s.minutely, mpeak).as_slice().into());
    panel.set_minutely_fail(fracs(&s.minutely_failures, mpeak).as_slice().into());
    panel.set_minutely_counts(s.minutely.iter().map(|v| *v as i32).collect::<Vec<i32>>().as_slice().into());
    panel.set_minutely_fail_counts(s.minutely_failures.iter().map(|v| *v as i32).collect::<Vec<i32>>().as_slice().into());
    panel.set_hourly_tokens(s.hourly_tokens.iter().map(|v| *v as i32).collect::<Vec<i32>>().as_slice().into());
    panel.set_minutely_tokens(s.minutely_tokens.iter().map(|v| *v as i32).collect::<Vec<i32>>().as_slice().into());
    panel.set_minutely_labels(s.minutely_labels.iter().map(|v| v.as_str().into()).collect::<Vec<slint::SharedString>>().as_slice().into());
}

fn apply_stats_popover(app: &AppWindow, s: &StatsData) {
    app.set_requests_text(s.requests.to_string().into());
    app.set_success_text(if s.requests > 0 {
        format!("{}% de sucesso", s.success_pct).into()
    } else { "sem uso hoje".into() });
    app.set_tokens_text(fmt_tokens(s.tokens).into());
    app.set_peak_text(if s.peak_hour > 0 { format!("pico {}/h", s.peak_hour).into() } else { "pico —/h".into() });
    app.set_last_model(if s.last_model.is_empty() { "—".into() } else { s.last_model.clone().into() });
    let peak = s.hourly.iter().copied().max().unwrap_or(0);
    app.set_hourly(fracs(&s.hourly, peak).as_slice().into());
    app.set_hourly_fail(fracs(&s.hourly_failures, peak).as_slice().into());
}

/// Corpos crus das respostas (Send): buscar fora da thread da UI e aplicar nela.
#[derive(Default)]
struct PanelBodies {
    health: Option<String>,
    models: Option<String>,
    settings: Option<String>,
    requests: Option<String>,
    providers: Option<String>,
    stats: Option<String>,
}

fn fetch_panel_bodies() -> PanelBodies {
    PanelBodies {
        health: health_body(),
        models: models_body(),
        settings: http_get("/v1/settings"),
        requests: http_get("/v1/requests"),
        providers: http_get("/v1/providers"),
        stats: http_get("/v1/stats"),
    }
}

static PANEL_REFRESH_IN_FLIGHT: AtomicBool = AtomicBool::new(false);

/// Refresh completo sem travar a interface: HTTP numa thread, aplicacao na UI.
fn refresh_panel_async(weak: slint::Weak<PanelWindow>) {
    if PANEL_REFRESH_IN_FLIGHT.swap(true, Ordering::SeqCst) {
        return;
    }
    std::thread::spawn(move || {
        let bodies = fetch_panel_bodies();
        if weak.upgrade_in_event_loop(move |panel| {
            apply_panel_bodies(&panel, &bodies);
            PANEL_REFRESH_IN_FLIGHT.store(false, Ordering::SeqCst);
        }).is_err() {
            PANEL_REFRESH_IN_FLIGHT.store(false, Ordering::SeqCst);
        }
    });
}

static POPOVER_REFRESH_IN_FLIGHT: AtomicBool = AtomicBool::new(false);

fn refresh_popover_async(weak: slint::Weak<AppWindow>) {
    if POPOVER_REFRESH_IN_FLIGHT.swap(true, Ordering::SeqCst) {
        return;
    }
    std::thread::spawn(move || {
        // fetch numa thread: health_body/http_get nao podem travar a UI
        let health = health_body();
        let stats = http_get("/v1/stats")
            .and_then(|b| Json::parse(&b))
            .and_then(|j| stats_from_json(&j));
        if weak.upgrade_in_event_loop(move |app| {
            // reaplica o basico do popover a partir do health ja buscado
            match &health {
                Some(body) => {
                    app.set_running(true);
                    let req = stat_int(body, "requests_today");
                    app.set_requests_text(req.to_string().into());
                    app.set_success_text(if req > 0 {
                        format!("{}% de sucesso", stat_int(body, "success_pct")).into()
                    } else { "sem uso hoje".into() });
                    app.set_tokens_text(fmt_tokens(stat_int(body, "tokens_today")).into());
                    let peak = stat_int(body, "peak_hour");
                    app.set_peak_text(if peak > 0 { format!("pico {peak}/h").into() } else { "pico —/h".into() });
                    let last = stat_str(body, "last_model");
                    app.set_last_model(if last.is_empty() { "—".into() } else { last.into() });
                }
                None => { app.set_running(false); }
            }
            if let Some(s) = &stats {
                apply_stats_popover(&app, s);
            }
            app.set_auto_start(auto_start_path().is_file());
            POPOVER_REFRESH_IN_FLIGHT.store(false, Ordering::SeqCst);
        }).is_err() {
            POPOVER_REFRESH_IN_FLIGHT.store(false, Ordering::SeqCst);
        }
    });
}

/// Cliente SSE: reconecta sozinho e empurra KPIs/graficos a cada requisicao.
fn start_stats_stream(weak_panel: slint::Weak<PanelWindow>, weak_popover: slint::Weak<AppWindow>) {
    std::thread::spawn(move || {
        use std::io::{BufRead, BufReader};
        loop {
            let connected = (|| -> Option<()> {
                let mut stream = TcpStream::connect(("127.0.0.1", PORT)).ok()?;
                stream.set_read_timeout(Some(Duration::from_secs(20))).ok()?;
                stream.write_all(b"GET /v1/events HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n").ok()?;
                let mut reader = BufReader::new(stream);
                let mut line = String::new();
                loop {
                    line.clear();
                    match reader.read_line(&mut line) {
                        Ok(0) => return None,
                        Ok(_) => {
                            let Some(data) = line.trim_end().strip_prefix("data: ") else { continue };
                            let Some(stats) = Json::parse(data).and_then(|j| stats_from_json(&j)) else { continue };
                            let s2 = stats.clone();
                            let wp = weak_panel.clone();
                            let _ = wp.upgrade_in_event_loop(move |panel| { panel.set_live(true); apply_stats_panel(&panel, &stats); });
                            let wo = weak_popover.clone();
                            let _ = wo.upgrade_in_event_loop(move |app| { app.set_live(true); apply_stats_popover(&app, &s2); });
                        }
                        Err(_) => return None,
                    }
                }
            })();
            let _ = connected;
            // Stream caiu: a UI deixa de dizer "ao vivo" ate reconectar.
            let wp = weak_panel.clone();
            let _ = wp.upgrade_in_event_loop(|panel| panel.set_live(false));
            let wo = weak_popover.clone();
            let _ = wo.upgrade_in_event_loop(|app| app.set_live(false));
            std::thread::sleep(Duration::from_secs(2));
        }
    });
}

fn models_body() -> Option<String> {
    models_body_refresh(false)
}

fn models_body_refresh(refresh: bool) -> Option<String> {
    let mut stream = TcpStream::connect(("127.0.0.1", PORT)).ok()?;
    stream.set_read_timeout(Some(Duration::from_secs(if refresh { 30 } else { 2 }))).ok()?;
    let key = proxy_api_key();
    let auth = if key.is_empty() { String::new() } else { format!("Authorization: Bearer {key}\r\n") };
    let path = if refresh { "/v1/models?refresh=1" } else { "/v1/models" };
    stream.write_all(format!("GET {path} HTTP/1.0\r\nHost: 127.0.0.1\r\n{auth}\r\n").as_bytes()).ok()?;
    let mut body = String::new();
    stream.read_to_string(&mut body).ok()?;
    Some(body)
}

fn parse_models(body: &str) -> Vec<String> {
    // shortcut: parser simples de "id": "..." (o proxy devolve JSON compacto)
    let mut out = Vec::new();
    let mut rest = body;
    while let Some(idx) = rest.find("\"id\"") {
        rest = &rest[idx + 4..];
        let Some(q) = rest.find('"') else { break };
        rest = &rest[q + 1..];
        let Some(end) = rest.find('"') else { break };
        out.push(rest[..end].to_string());
        rest = &rest[end + 1..];
    }
    out
}

fn _next_quoted(s: &str, from: usize) -> Option<(String, usize)> {
    let rest = &s[from..];
    let start = rest.find('"')? + 1;
    let end = rest[start..].find('"')? + start;
    Some((rest[start..end].to_string(), from + end + 1))
}

fn parse_models_with_owner(body: &str) -> Vec<(String, String)> {
    let mut out: Vec<(String, String)> = Vec::new();
    let mut rest = body;
    let mut offset = 0usize;
    loop {
        let id_idx = rest.find("\"id\"");
        let own_idx = rest.find("\"owned_by\"");
        match (id_idx, own_idx) {
            (Some(i), Some(o)) if i < o => {
                match _next_quoted(rest, i + 4) {
                    Some((id, consumed)) => {
                        out.push((id, String::new()));
                        offset += consumed;
                        rest = &body[offset..];
                    }
                    None => break,
                }
            }
            (Some(i), None) => {
                match _next_quoted(rest, i + 4) {
                    Some((id, consumed)) => {
                        out.push((id, String::new()));
                        offset += consumed;
                        rest = &body[offset..];
                    }
                    None => break,
                }
            }
            (_, Some(o)) => {
                match _next_quoted(rest, o + 10) {
                    Some((owner, consumed)) => {
                        if let Some(last) = out.last_mut() {
                            last.1 = owner;
                        }
                        offset += consumed;
                        rest = &body[offset..];
                    }
                    None => break,
                }
            }
            (None, None) => break,
        }
    }
    out
}

fn model_group_for(id: &str, owner: &str) -> String {
    if !owner.is_empty() && owner != "llm-proxy" {
        return owner.to_string();
    }
    if id == "antigravity" || id.starts_with("antigravity/") { return "antigravity".to_string(); }
    if id == "opencode" || id.starts_with("opencode/") { return "opencode".to_string(); }
    if id == "codex" || id.starts_with("codex/") { return "codex".to_string(); }
    if id.starts_with("claude") { return "claude".to_string(); }
    if id.starts_with("muse") { return "muse".to_string(); }
    if let Some((prov, _)) = id.split_once('/') {
        if !prov.is_empty() { return prov.to_string(); }
    }
    "muse".to_string()
}

fn refresh_panel(panel: &PanelWindow) {
    // Nunca buscar HTTP na thread da UI (6 GETs sequenciais congelavam o
    // grafico por segundos a cada clique): sempre via refresh assincrono.
    refresh_panel_async(panel.as_weak());
}

fn apply_panel_bodies(panel: &PanelWindow, bodies: &PanelBodies) {
    match &bodies.health {
        Some(body) => {
            panel.set_running(true);
            let req = stat_int(&body, "requests_today");
            panel.set_requests_text(req.to_string().into());
            panel.set_failures_text(stat_int(&body, "failures_today").to_string().into());
            panel.set_success_text(if req > 0 {
                format!("{}% de sucesso", stat_int(&body, "success_pct")).into()
            } else {
                "sem uso hoje".into()
            });
            panel.set_tokens_text(fmt_tokens(stat_int(&body, "tokens_today")).into());
            let saved = stat_int(&body, "tokens_saved_today");
            panel.set_saved_text(if saved > 0 {
                format!("{} tokens economizados (estimativa)", fmt_tokens(saved)).into()
            } else {
                "compressão de prompt ativa".into()
            });
            let peak = stat_int(&body, "peak_hour");
            panel.set_peak_text(if peak > 0 {
                format!("pico {peak}/h").into()
            } else {
                "pico —/h".into()
            });
            let last = stat_str(&body, "last_model");
            panel.set_last_model(if last.is_empty() { "—".into() } else { last.into() });
            // Idem ao popover: snapshot aninhado de /health pelo parser
            // JSON (com falhas/minutely); fatiar na mao zerava as falhas.
            if let Some(stats) = Json::parse(&body)
                .and_then(|j| j.get("stats").cloned())
                .and_then(|j| stats_from_json(&j))
            {
                apply_stats_panel(panel, &stats);
            }
        }
        None => {
            panel.set_running(false);
            panel.set_live(false);
            panel.set_requests_text("0".into());
            panel.set_failures_text("0".into());
            panel.set_success_text("sem uso hoje".into());
            panel.set_tokens_text("0".into());
            panel.set_peak_text("pico —/h".into());
            panel.set_last_model("—".into());
            let flat = vec![0.0f32; 24];
            panel.set_peak_idx(-1);
            panel.set_peak_count(0);
            panel.set_hourly(flat.as_slice().into());
            panel.set_hourly_fail(flat.as_slice().into());
            panel.set_minutely(vec![0.0f32; 60].as_slice().into());
            panel.set_minutely_fail(vec![0.0f32; 60].as_slice().into());
            panel.set_latency_text("proxy parado".into());
        }
    }
    if let Some(body) = &bodies.stats {
        if let Some(stats) = Json::parse(body).and_then(|j| stats_from_json(&j)) {
            panel.set_running(true);
            apply_stats_panel(panel, &stats);
        }
    }
    if let Some(body) = &bodies.models {
        let parsed = parse_models_with_owner(&body);
        let mut seen = std::collections::HashSet::new();
        let mut list: Vec<ModelInfo> = Vec::new();
        let mut last_group = String::new();
        let mut real_count: i32 = 0;
        for (id, owner) in &parsed {
            if !seen.insert(id.clone()) { continue; }
            let group = model_group_for(id, owner);
            if group != last_group {
                list.push(ModelInfo {
                    id: "".into(), name: "".into(), group: group.clone().into(), is_header: true,
                    count: 0, collapsed: false,
                });
                last_group = group.clone();
            }
            let display = if group == "auto" { id.clone() } else { id.strip_prefix(&format!("{group}/")).unwrap_or(id.as_str()).to_string() };
            list.push(ModelInfo {
                id: id.clone().into(), name: display.into(), group: group.into(), is_header: false,
                count: 0, collapsed: false,
            });
            real_count += 1;
        }
        {
            let mut counts: std::collections::HashMap<String, i32> = std::collections::HashMap::new();
            for item in list.iter().filter(|m| !m.is_header) {
                *counts.entry(item.group.to_string()).or_insert(0) += 1;
            }
            for item in list.iter_mut().filter(|m| m.is_header) {
                item.count = counts.get(item.group.as_str()).copied().unwrap_or(0);
            }
        }
        panel.set_models_count(real_count);
        panel.set_models(list.as_slice().into());
        MODEL_FILTER.with(|f| apply_model_filter(&panel, &list, &f.borrow()));
        ALL_MODELS.with(|all| *all.borrow_mut() = list.clone());
    }
    panel.set_key_hint({
        let k = proxy_api_key();
        if k.is_empty() { "local (nenhuma chave exigida)".to_string().into() } else { k.into() }
    });
    panel.set_auto_start(auto_start_path().is_file());
    if let Some(body) = &bodies.settings {
        {
            let settings = Json::parse(&body);
            let lvl_name = settings.as_ref().and_then(|j| j.get("economy_level")).map(|v| v.as_str()).unwrap_or_default();
            let lvl = match lvl_name.as_ref() {
                "original" => 0,
                "essencial" => 1,
                "maxima" => 3,
                _ => {
                    let g = |k: &str| settings.as_ref().and_then(|j| j.get(k)).map(|v| v.as_bool()).unwrap_or(false);
                    if !g("compress") && settings.as_ref().and_then(|j| j.get("compress")).is_some() { 0 }
                    else if g("compress_lossy") { 3 }
                    else if g("compact_history") { 2 }
                    else { 3 }
                }
            };
            panel.set_economy_level(lvl);
        }
        panel.set_anthropic_on(Json::parse(&body).and_then(|j| j.get("anthropic").map(|v| v.as_bool())).unwrap_or(true));
        {
            let settings = Json::parse(&body);
            let wm = settings.as_ref().and_then(|j| j.get("write_mode")).map(|v| v.as_str()).unwrap_or_default();
            panel.set_write_on(wm != "readonly");
            let ws = settings.as_ref().and_then(|j| j.get("workspace")).map(|v| v.as_str()).unwrap_or_default();
            panel.set_workspace_text(ws.into());
        }
        {
            let settings = Json::parse(&body);
            let jev = settings.as_ref().and_then(|j| j.get("jev").cloned());
            let mode = jev.as_ref().and_then(|v| v.get("mode")).map(|v| v.as_str()).unwrap_or_else(|| "off".to_string());
            panel.set_jev_mode(mode.into());
            let configured = jev.as_ref().and_then(|v| v.get("key_configured")).map(|v| v.as_bool()).unwrap_or(false);
            panel.set_jev_key_configured(configured);
            let source = jev.as_ref().and_then(|v| v.get("key_source")).map(|v| v.as_str()).unwrap_or_default();
            let key_env = jev.as_ref().and_then(|v| v.get("key_env")).map(|v| v.as_str()).filter(|s| !s.is_empty()).unwrap_or_else(|| "TYPESAFE_API_KEY".to_string());
            let source_text = match source.as_str() {
                "env" => format!("Chave: variável {key_env}"),
                "file" => "Chave: arquivo typesafe-key".to_string(),
                "settings" => "Chave: salva pelo painel".to_string(),
                _ => "Chave: nenhuma".to_string(),
            };
            panel.set_jev_key_source_text(source_text.into());
            let stats = jev.as_ref().and_then(|v| v.get("stats").cloned());
            let num = |k: &str| stats.as_ref().and_then(|s| s.get(k)).map(|v| v.as_f64() as i64).unwrap_or(0);
            let (calls, ok_n, failed, shadow, applied) = (num("calls"), num("ok"), num("failed"), num("shadow"), num("applied"));
            let stats_text = if calls == 0 {
                "Nenhuma chamada ao roteador ainda.".to_string()
            } else {
                format!("{calls} chamadas · {ok_n} ok · {failed} falhas · {shadow} shadow · {applied} aplicadas")
            };
            panel.set_jev_stats_text(stats_text.into());
        }
    }
    if let Some(body) = &bodies.requests {
        let requests: Vec<RequestInfo> = Json::parse(&body)
            .and_then(|j| j.get("requests").map(|r| r.as_arr().to_vec()))
            .unwrap_or_default()
            .iter()
            .filter_map(|r| {
                let ok = r.get("ok").map(|v| v.as_bool()).unwrap_or(false);
                Some(RequestInfo {
                    time: fmt_local_time(r.get("ts").map(|v| v.as_f64()).unwrap_or(0.0)).into(),
                    model: r.get("model").map(|v| v.as_str()).unwrap_or_default().into(),
                    backend: r.get("backend").map(|v| v.as_str()).unwrap_or_default().into(),
                    ok,
                    ms: r.get("ms").map(|v| v.as_f64() as i32).unwrap_or(0),
                    tokens: r.get("tokens").map(|v| v.as_f64() as i32).unwrap_or(0),
                    error: r.get("error").map(|v| v.as_str()).unwrap_or_default().into(),
                    saved: r.get("saved").map(|v| v.as_f64() as i32).unwrap_or(0),
                })
            })
            .collect();
        panel.set_requests(requests.as_slice().into());
    }
    if let Some(body) = &bodies.providers {
        let labels = [("muse", "Muse"), ("antigravity", "Antigravity"), ("opencode", "OpenCode"), ("codex", "Codex"), ("claude", "Claude"), ("auto", "Auto Router")];
        let providers: Vec<ProviderInfo> = Json::parse(&body)
            .and_then(|j| j.get("providers").map(|p| match p {
                Json::Obj(items) => items.clone(),
                _ => Vec::new(),
            }))
            .unwrap_or_default()
            .iter()
            .filter_map(|(id, v)| {
                let fallback = id.clone();
                let label = v.get("label").map(|x| x.as_str()).filter(|s| !s.is_empty())
                    .map(|s| s.to_string())
                    .or_else(|| labels.iter().find(|(k, _)| *k == id.as_str()).map(|(_, l)| l.to_string()))
                    .unwrap_or(fallback);
                let known_cli = matches!(id.as_str(), "muse" | "antigravity" | "opencode" | "codex" | "claude");
                let kind = v.get("kind").map(|x| x.as_str()).filter(|s| !s.is_empty())
                    .map(|s| s.to_string())
                    .unwrap_or_else(|| if known_cli { "cli".to_string() } else { "http".to_string() });
                let installed = v.get("installed").map(|x| x.as_bool()).unwrap_or(false);
                let logged = v.get("logged_in").map(|x| x.as_bool()).unwrap_or(false);
                let state = if !installed { "missing" } else if logged { "ok" } else { "no-login" };
                Some(ProviderInfo {
                    kind: kind.into(),
                    id: id.clone().into(),
                    label: label.into(),
                    state: state.into(),
                    detail: v.get("bin").map(|b| b.as_str()).unwrap_or_default().into(),
                    models: v.get("models").map(|m| m.as_f64() as i32).unwrap_or(0),
                    has_config: known_cli,
                    version: v.get("version").map(|x| x.as_str()).unwrap_or_default().into(),
                    can_update: v.get("update_supported").map(|x| x.as_bool()).unwrap_or(false),
                })
            })
            .collect();
        {
            let cli: Vec<&ProviderInfo> = providers.iter().filter(|p| p.kind.as_str() == "cli").collect();
            let cli_ok = cli.iter().filter(|p| p.state.as_str() == "ok").count();
            let pending: Vec<String> = cli.iter().filter(|p| p.state.as_str() != "ok").map(|p| p.label.to_string()).collect();
            panel.set_providers_cli(cli.len() as i32);
            panel.set_cli_summary_text(format!("{cli_ok} / {}", cli.len()).into());
            panel.set_cli_summary_sub(if pending.is_empty() {
                "todas as CLIs conectadas".to_string()
            } else if pending.len() == 1 {
                format!("{} aguarda login", pending[0])
            } else {
                format!("{} aguardam login", pending.join(", "))
            }.into());
            let http: Vec<&ProviderInfo> = providers.iter().filter(|p| p.kind.as_str() == "http").collect();
            let http_ok: Vec<&ProviderInfo> = http.iter().filter(|p| p.state.as_str() == "ok").copied().collect();
            panel.set_providers_http(http.len() as i32);
            panel.set_providers_router(providers.iter().filter(|p| p.kind.as_str() == "auto").count() as i32);
            panel.set_providers_total(providers.len() as i32);
            panel.set_http_summary_text(format!("{} ativos", http_ok.len()).into());
            {
                let names: Vec<String> = http_ok.iter().map(|p| p.label.to_string()).collect();
                let sub = if names.len() > 3 {
                    format!("{} +{} mais", names[..3].join(", "), names.len() - 3)
                } else {
                    names.join(", ")
                };
                panel.set_http_summary_sub(sub.into());
            }
        }
        panel.set_providers(providers.as_slice().into());
        ALL_PROVIDERS.with(|all| *all.borrow_mut() = providers.clone());
        TOOL_FILTER.with(|f| apply_tool_filter(panel, &providers, &f.borrow()));
    }
}

thread_local! {
    static MODEL_FILTER: std::cell::RefCell<String> = const { std::cell::RefCell::new(String::new()) };
    static ALL_MODELS: std::cell::RefCell<Vec<ModelInfo>> = const { std::cell::RefCell::new(Vec::new()) };
    static COLLAPSED_GROUPS: std::cell::RefCell<std::collections::HashSet<String>> =
        std::cell::RefCell::new(std::collections::HashSet::new());
    static TOOL_FILTER: std::cell::RefCell<String> = const { std::cell::RefCell::new(String::new()) };
    static ALL_PROVIDERS: std::cell::RefCell<Vec<ProviderInfo>> = const { std::cell::RefCell::new(Vec::new()) };
}

fn apply_model_filter(panel: &PanelWindow, models: &[ModelInfo], filter: &str) {
    let needle = filter.trim().to_lowercase();
    // Com busca ativa, os grupos aparecem expandidos com os resultados.
    let collapsed: std::collections::HashSet<String> = if needle.is_empty() {
        COLLAPSED_GROUPS.with(|c| c.borrow().clone())
    } else {
        std::collections::HashSet::new()
    };
    let mut shown: Vec<ModelInfo> = Vec::new();
    for m in models {
        if m.is_header {
            let mut h = m.clone();
            h.collapsed = collapsed.contains(m.group.as_str());
            shown.push(h);
            continue;
        }
        if !needle.is_empty()
            && !m.id.to_lowercase().contains(&needle)
            && !m.name.to_lowercase().contains(&needle)
            && !m.group.to_lowercase().contains(&needle)
        {
            continue;
        }
        if collapsed.contains(m.group.as_str()) { continue; }
        shown.push(m.clone());
    }
    panel.set_models_shown(shown.as_slice().into());
}

fn apply_tool_filter(panel: &PanelWindow, providers: &[ProviderInfo], filter: &str) {
    let want = |p: &ProviderInfo| match filter {
        "cli" => p.kind.as_str() == "cli",
        "http" => p.kind.as_str() == "http",
        "router" => p.kind.as_str() == "auto",
        _ => true,
    };
    let filtered: Vec<ProviderInfo> = providers.iter().filter(|p| want(p)).cloned().collect();
    panel.set_providers_shown(filtered.as_slice().into());
    let (mut a, mut b): (Vec<ProviderInfo>, Vec<ProviderInfo>) = (Vec::new(), Vec::new());
    for (i, p) in filtered.iter().enumerate() {
        if i % 2 == 0 { a.push(p.clone()); } else { b.push(p.clone()); }
    }
    panel.set_providers_col_a(a.as_slice().into());
    panel.set_providers_col_b(b.as_slice().into());
    let (mut a3, mut b3, mut c3): (Vec<ProviderInfo>, Vec<ProviderInfo>, Vec<ProviderInfo>) =
        (Vec::new(), Vec::new(), Vec::new());
    for (i, p) in filtered.iter().enumerate() {
        match i % 3 {
            0 => a3.push(p.clone()),
            1 => b3.push(p.clone()),
            _ => c3.push(p.clone()),
        }
    }
    panel.set_providers_col3_a(a3.as_slice().into());
    panel.set_providers_col3_b(b3.as_slice().into());
    panel.set_providers_col3_c(c3.as_slice().into());
}

// Snippets prontos por ferramenta (aba Como usar / cartao da ferramenta)
fn config_snippet(kind: &str) -> String {
    let key = { let k = proxy_api_key(); if k.is_empty() { "local".to_string() } else { k } };
    match kind {
        "curl" => "curl http://127.0.0.1:8787/v1/chat/completions -H \"Content-Type: application/json\" -d '{\"model\":\"muse-ember-1.1\",\"messages\":[{\"role\":\"user\",\"content\":\"olá\"}]}'".to_string(),
        "env" => format!("export OPENAI_BASE_URL=http://127.0.0.1:{PORT}/v1\nexport OPENAI_API_KEY={key}"),
        "codex" | "codex-config" => "model = \"muse-ember-1.1\"\nmodel_provider = \"cliproxy\"\n\n[model_providers.cliproxy]\nname = \"CLI Proxy\"\nbase_url = \"http://127.0.0.1:8787/v1\"\nwire_api = \"chat\"".to_string(),
        "opencode" | "opencode-config" => "{\n  \"provider\": {\n    \"cliproxy\": {\n      \"npm\": \"@ai-sdk/openai-compatible\",\n      \"name\": \"CLI Proxy\",\n      \"options\": { \"baseURL\": \"http://127.0.0.1:8787/v1\" },\n      \"models\": { \"muse-ember-1.1\": { \"name\": \"Muse Ember\" } }\n    }\n  }\n}".to_string(),
"antigravity" => format!("# Antigravity nao e uma CLI de prompt: o proxy fala com o app aberto\n# (agentapi new-conversation). Modelos publicos no proxy:\n#   antigravity            -> flash (padrao)\n#   antigravity/flash-lite | flash | pro | <id do catalogo>\n# Base URL OpenAI: http://127.0.0.1:{PORT}/v1   chave: {key}"),
        "claude" => format!("# Claude Code (API Anthropic nativa /v1/messages):\nexport ANTHROPIC_BASE_URL=http://127.0.0.1:{PORT}\nexport ANTHROPIC_AUTH_TOKEN={key}"),
        "muse" => format!("# Muse usa o proxy pela propia CLI; base URL:\nhttp://127.0.0.1:{PORT}/v1\nchave: {key}"),
        _ => String::new(),
    }
}

fn copy_text(text: &str) -> String {
    let mut cmd = Command::new("/usr/bin/pbcopy");
    cmd.stdin(Stdio::piped());
    match cmd.spawn() {
        Ok(mut child) => {
            if let Some(stdin) = child.stdin.as_mut() {
                let _ = stdin.write_all(text.as_bytes());
            }
            let _ = child.wait();
            "Copiado.".to_string()
        }
        Err(_) => "Não consegui copiar.".to_string(),
    }
}

fn copy_kind(kind: &str) -> String {
    match kind {
        "key" => {
            let key = proxy_api_key();
            copy_text(if key.is_empty() { "local" } else { &key })
        }
        "openai" => copy_text("http://127.0.0.1:8787/v1"),
        "claude-url" => copy_text(&format!("http://127.0.0.1:{PORT}")),
        other => {
            let snippet = config_snippet(other);
            if snippet.is_empty() { String::new() } else { copy_text(&snippet) }
        }
    }
}

fn auto_start_path() -> PathBuf {
    let home = std::env::var("HOME").unwrap_or_default();
    PathBuf::from(format!("{home}/Library/LaunchAgents/com.cliproxy.tray.plist"))
}

fn set_auto_start(on: bool) -> String {
    let path = auto_start_path();
    if on {
        let exe = std::env::current_exe()
            .map(|p| p.to_string_lossy().into_owned())
            .unwrap_or_else(|_| "proxy-tray".to_string());
        let plist = format!(
            "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n<plist version=\"1.0\"><dict><key>Label</key><string>com.cliproxy.tray</string><key>ProgramArguments</key><array><string>{exe}</string></array><key>RunAtLoad</key><true/></dict></plist>\n"
        );
        match std::fs::write(&path, plist) {
            Ok(()) => "Iniciar ao fazer login: ligado.".to_string(),
            Err(e) => format!("Não consegui ligar: {e}"),
        }
    } else {
        let _ = std::fs::remove_file(&path);
        "Iniciar ao fazer login: desligado.".to_string()
    }
}

fn proxy_dir() -> Option<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Ok(dir) = std::env::var("LLM_PROXY_DIR") {
        candidates.push(PathBuf::from(dir));
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            candidates.push(parent.join("../Resources")); // bundle .app: Contents/Resources/proxy.py
            candidates.push(parent.join("../../..")); // cli-proxy/proxy-tray/target/debug/ -> cli-proxy/
            candidates.push(parent.join("../llm-proxy")); // layout antigo, por compatibilidade
        }
    }
    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd.clone());
        candidates.push(cwd.join("cli-proxy"));
        candidates.push(cwd.join("../cli-proxy"));
        candidates.push(cwd.join("llm-proxy"));
    }
    // shortcut: caminho desta maquina, usado quando o app abre pelo Finder
    candidates.push(PathBuf::from(AGENT_DIR).join("cli-proxy"));
    candidates.push(PathBuf::from(AGENT_DIR).join("llm-proxy"));
    candidates
        .into_iter()
        .find(|dir| dir.join("proxy.py").is_file())
        .map(|dir| dir.canonicalize().unwrap_or(dir))
}

fn pid_on_port() -> Option<u32> {
    let out = Command::new("/usr/sbin/lsof")
        .args(["-tiTCP:8787", "-sTCP:LISTEN"])
        .output()
        .ok()?;
    String::from_utf8_lossy(&out.stdout)
        .split_whitespace()
        .next()
        .and_then(|s| s.parse().ok())
}

fn start_proxy(state: &SharedPid) -> String {
    if health_body().is_some() {
        return "O proxy ja esta no ar.".to_string();
    }
    let Some(dir) = proxy_dir() else {
        return "Nao achei a pasta cli-proxy (proxy.py). Defina LLM_PROXY_DIR.".to_string();
    };
    let log = OpenOptions::new()
        .create(true)
        .append(true)
        .open(dir.join("proxy-tray.log"));
    let (out, err) = match &log {
        Ok(file) => match (file.try_clone(), file.try_clone()) {
            (Ok(o), Ok(e)) => (Stdio::from(o), Stdio::from(e)),
            _ => (Stdio::null(), Stdio::null()),
        },
        Err(_) => (Stdio::null(), Stdio::null()),
    };
    let python = if PathBuf::from("/usr/bin/python3").exists() {
        "/usr/bin/python3"
    } else {
        "python3"
    };
    // Workspace padrao das sessoes: a pasta do repo (nunca o bundle .app,
    // onde o proxy.py embutido mora). LLM_PROXY_WORKSPACE vence se definido.
    let workspace = std::env::var("LLM_PROXY_WORKSPACE")
        .ok()
        .filter(|v| !v.trim().is_empty())
        .map(PathBuf::from)
        .filter(|p| p.is_dir())
        .unwrap_or_else(|| {
            let repo = PathBuf::from(AGENT_DIR).join("cli-proxy");
            if repo.is_dir() { repo } else { dir.clone() }
        });
    match Command::new(python)
        .env("MUSE_PROXY_KEY", proxy_api_key())
        .env("MUSE_PROXY_WORKSPACE", &workspace)
        .arg("proxy.py")
        .current_dir(&dir)
        .stdin(Stdio::null())
        .stdout(out)
        .stderr(err)
        .spawn()
    {
        Ok(child) => {
            *state.lock().unwrap() = Some(child.id());
            format!("Proxy iniciado (processo {}).", child.id())
        }
        Err(e) => format!("Nao consegui iniciar: {e}"),
    }
}

fn stop_proxy(state: &SharedPid) -> String {
    let pid = state.lock().unwrap().take().or_else(pid_on_port);
    let Some(pid) = pid else {
        return "Nenhum proxy para parar.".to_string();
    };
    match Command::new("/bin/kill").arg(pid.to_string()).status() {
        Ok(s) if s.success() => format!("Proxy parado (processo {pid})."),
        _ => format!("Nao consegui parar o processo {pid}."),
    }
}

// POST simples; devolve o corpo da resposta
fn http_post(path: &str, body: &str) -> Option<String> {
    let mut stream = TcpStream::connect(("127.0.0.1", PORT)).ok()?;
    stream.set_read_timeout(Some(Duration::from_secs(3))).ok()?;
    let key = proxy_api_key();
    let auth = if key.is_empty() { String::new() } else { format!("Authorization: Bearer {key}\r\n") };
    stream.write_all(format!("POST {path} HTTP/1.0\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n{auth}Content-Length: {}\r\n\r\n{body}", body.len()).as_bytes()).ok()?;
    let mut raw = String::new();
    stream.read_to_string(&mut raw).ok()?;
    raw.split("\r\n\r\n").nth(1).map(|b| b.trim().to_string())
}

fn set_anthropic(on: bool) -> bool {
    http_post("/v1/settings", if on { "{\"anthropic\":true}" } else { "{\"anthropic\":false}" }).is_some()
}

fn set_write(on: bool) -> bool {
    http_post("/v1/settings", if on { "{\"write_mode\":\"workspace\"}" } else { "{\"write_mode\":\"readonly\"}" }).is_some()
}

fn set_jev_mode(mode: &str) -> bool {
    let body = serde_json::json!({ "jev_mode": mode }).to_string();
    http_post("/v1/settings", &body).is_some()
}

fn set_jev_key(key: &str, clear: bool) -> bool {
    let value = if clear { "" } else { key.trim() };
    let body = serde_json::json!({ "jev_key": value }).to_string();
    http_post("/v1/settings", &body).is_some()
}

fn provider_post(action: &str, payload: serde_json::Value) -> (bool, String) {
    let mut body = serde_json::json!({"action": action});
    if let Some(obj) = body.as_object_mut() {
        obj.insert("provider".to_string(), payload);
    }
    match http_post("/v1/providers", &body.to_string()) {
        Some(resp) => {
            if let Some(j) = Json::parse(&resp) {
                if let Some(msg) = j.get("error").and_then(|e| e.get("message")).map(|x| x.as_str()) {
                    return (false, msg.to_string());
                }
            }
            (true, "Provedor salvo.".to_string())
        }
        None => (false, "Nao consegui falar com o proxy.".to_string()),
    }
}

fn add_provider(name: &str, label: &str, base_url: &str, key_env: &str, api_key: &str, models_csv: &str) -> (bool, String) {
    let models: Vec<serde_json::Value> = models_csv
        .split(',')
        .map(|m| m.trim())
        .filter(|m| !m.is_empty())
        .map(|m| serde_json::Value::String(m.to_string()))
        .collect();
    let payload = serde_json::json!({
        "name": name, "label": label, "base_url": base_url,
        "key_env": key_env, "api_key": api_key, "models": models,
    });
    provider_post("upsert", payload)
}

fn remove_provider(name: &str) -> (bool, String) {
    provider_post("delete", serde_json::json!({"name": name}))
}

fn fetch_provider(name: &str) -> (bool, String) {
    let body = serde_json::json!({"action": "fetch", "provider": {"name": name}});
    match http_post("/v1/providers", &body.to_string()) {
        Some(resp) => {
            let parsed = Json::parse(&resp);
            if let Some(j) = &parsed {
                if let Some(msg) = j.get("error").and_then(|e| e.get("message")).map(|x| x.as_str()) {
                    return (false, msg.to_string());
                }
            }
            let provider = parsed.as_ref().and_then(|j| j.get("provider"));
            let ok = provider.and_then(|v| v.get("ok")).map(|v| v.as_bool()).unwrap_or(false);
            let count = provider.and_then(|v| v.get("count")).map(|v| v.as_f64() as i32).unwrap_or(0);
            if ok {
                (true, format!("{name}: {count} modelos atualizados."))
            } else {
                (false, format!("{name} nao respondeu (cache/estaticos: {count} modelos)."))
            }
        }
        None => (false, "Nao consegui falar com o proxy.".to_string()),
    }
}

fn strip_ansi(text: &str) -> String {
    let mut out = String::new();
    let mut chars = text.chars().peekable();
    while let Some(c) = chars.next() {
        if c == '\x1b' {
            match chars.next() {
                Some('[') => {
                    for n in chars.by_ref() {
                        if ('\x40'..='\x7e').contains(&n) { break; }
                    }
                }
                Some(']') => {
                    let mut prev = '\0';
                    for n in chars.by_ref() {
                        if n == '\x07' || (prev == '\x1b' && n == '\\') { break; }
                        prev = n;
                    }
                }
                _ => {}
            }
        } else if c == '\r' {
        } else if c.is_control() && c != '\n' && c != '\t' {
        } else {
            out.push(c);
        }
    }
    out
}

fn first_line(text: &str) -> String {
    strip_ansi(text).lines().map(|l| l.trim()).find(|l| !l.is_empty()).unwrap_or("").to_string()
}

fn run_capture(cmd: &mut Command, timeout: Duration) -> (bool, String) {
    cmd.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => return (false, e.to_string()),
    };
    let deadline = std::time::Instant::now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => {
                if std::time::Instant::now() >= deadline {
                    let _ = child.kill();
                    break;
                }
                std::thread::sleep(Duration::from_millis(100));
            }
            Err(e) => return (false, e.to_string()),
        }
    }
    match child.wait_with_output() {
        Ok(out) => {
            let text = format!("{}{}", String::from_utf8_lossy(&out.stdout), String::from_utf8_lossy(&out.stderr));
            (out.status.success(), strip_ansi(&text))
        }
        Err(e) => (false, e.to_string()),
    }
}

fn find_in_path(name: &str) -> String {
    if let Ok(path) = std::env::var("PATH") {
        for dir in path.split(':') {
            let cand = PathBuf::from(dir).join(name);
            if cand.is_file() {
                return cand.to_string_lossy().into_owned();
            }
        }
    }
    String::new()
}

fn resolve_cli_bin(id: &str) -> String {
    let home = std::env::var("HOME").unwrap_or_default();
    let env_name = match id {
        "muse" => "MUSE_BIN",
        "opencode" => "OPENCODE_BIN",
        "claude" => "CLAUDE_BIN",
        "codex" => "CODEX_BIN",
        _ => "",
    };
    if !env_name.is_empty() {
        if let Ok(v) = std::env::var(env_name) {
            if !v.trim().is_empty() && PathBuf::from(v.trim()).is_file() {
                return v.trim().to_string();
            }
        }
    }
    match id {
        "muse" => {
            let cand = format!("{home}/.local/bin/muse");
            if PathBuf::from(&cand).is_file() { cand } else { find_in_path("muse") }
        }
        "opencode" => {
            for cand in [format!("{home}/.opencode/bin/opencode"), format!("{home}/.local/bin/opencode")] {
                if PathBuf::from(&cand).is_file() { return cand; }
            }
            find_in_path("opencode")
        }
        "claude" => {
            let cand = format!("{home}/.local/bin/claude");
            if PathBuf::from(&cand).is_file() { cand } else { find_in_path("claude") }
        }
        "codex" => find_codex_bin(),
        "antigravity" => "/Applications/Antigravity.app".to_string(),
        _ => String::new(),
    }
}

fn cli_version_for(id: &str, bin: &str) -> String {
    if bin.is_empty() || !PathBuf::from(bin).exists() {
        return String::new();
    }
    if id == "muse" {
        let state = PathBuf::from(bin).parent().map(|p| p.join(".muse-version"));
        if let Some(state) = state {
            if let Ok(v) = std::fs::read_to_string(state) {
                let v = v.trim().to_string();
                if !v.is_empty() { return v; }
            }
        }
    }
    if id == "antigravity" {
        let (_ok, out) = run_capture(
            Command::new("/usr/libexec/PlistBuddy").args(["-c", "Print :CFBundleShortVersionString", &format!("{bin}/Contents/Info.plist")]),
            Duration::from_secs(5),
        );
        let v = first_line(&out);
        if !v.is_empty() { return v; }
    }
    let (_ok, out) = run_capture(Command::new(bin).arg("--version"), Duration::from_secs(10));
    first_line(&out)
}

static CLI_UPDATE_IN_PROGRESS: AtomicBool = AtomicBool::new(false);

fn update_cli(id: &str) -> (bool, String) {
    let label = match id {
        "muse" => "Muse",
        "opencode" => "OpenCode",
        "claude" => "Claude Code",
        "codex" => "Codex",
        "antigravity" => "Antigravity",
        _ => return (false, format!("Ferramenta desconhecida: {id}")),
    };
    let bin = resolve_cli_bin(id);
    if bin.is_empty() || !PathBuf::from(&bin).exists() {
        return (false, format!("{label} nao encontrado nesta maquina."));
    }
    if id == "codex" && bin.contains("/OpenBot/provider-runtimes/") {
        let ver = cli_version_for(id, &bin);
        let ver_txt = if ver.is_empty() { String::new() } else { format!(" ({ver})") };
        return (false, format!("Codex{ver_txt} e gerido pelo runtime do OpenBot; atualize pelo OpenBot — o CLI Proxy nao troca esse binario."));
    }
    if id == "antigravity" {
        let (_ok, _out) = run_capture(Command::new("/usr/bin/open").arg("-a").arg("Antigravity"), Duration::from_secs(15));
        return (true, "Antigravity aberto; o updater dele verifica atualizacoes na inicializacao.".to_string());
    }
    let before = cli_version_for(id, &bin);
    let mut cmd = Command::new(&bin);
    match id {
        "muse" => { cmd.env("MUSE_SYNC_UPDATE", "1").arg("--version"); }
        "opencode" => { cmd.arg("upgrade"); }
        "claude" => { cmd.arg("update"); }
        "codex" => { cmd.arg("update"); }
        _ => return (false, format!("{label} nao tem comando de atualizacao automatica.")),
    }
    let (ok, output) = run_capture(&mut cmd, Duration::from_secs(600));
    let after = cli_version_for(id, &bin);
    if !ok {
        let tail: Vec<&str> = output.lines().filter(|l| !l.trim().is_empty()).rev().take(3).collect();
        let mut tail: Vec<&str> = tail.into_iter().rev().collect();
        tail.reverse();
        let detail = tail.join(" | ");
        let detail = if detail.is_empty() { "sem detalhes".to_string() } else { detail.chars().take(300).collect::<String>() };
        return (false, format!("{label} nao atualizou: {detail}"));
    }
    if !before.is_empty() && !after.is_empty() && before != after {
        (true, format!("{label} atualizado: {before} -> {after}."))
    } else if !after.is_empty() {
        (true, format!("{label} ja esta na versao atual ({after})."))
    } else {
        (true, format!("{label} atualizado."))
    }
}

fn set_economy_level(level: i32) -> bool {
    let name = match level { 0 => "original", 1 => "essencial", 3 => "maxima", _ => "equilibrada" };
    http_post("/v1/settings", &format!("{{\"economy_level\":\"{name}\"}}")).is_some()
}

fn restart_proxy(state: &SharedPid) -> String {
    let stopped = stop_proxy(state);
    if health_body().is_some() {
        return format!("{stopped} Ainda responde na porta; tente de novo.");
    }
    // da um instante para a porta liberar
    std::thread::sleep(Duration::from_millis(400));
    let started = start_proxy(state);
    format!("{started}")
}

fn open_log() -> String {
    let Some(dir) = proxy_dir() else {
        return "Nao achei a pasta do proxy.".to_string();
    };
    let log = dir.join("proxy-tray.log");
    match Command::new("/usr/bin/open").arg("-a").arg("Console").arg(&log).status() {
        Ok(s) if s.success() => "Log aberto no Console.".to_string(),
        _ => format!("Nao consegui abrir {}. Caminho: {}", log.display(), log.display()),
    }
}

fn open_login(provider: &str) -> String {
    // Login de CLI e interativo: abre o Terminal, onde a pessoa aprova no navegador.
    let (cmd, name): (String, &str) = match provider {
        "muse" => ("muse login".to_string(), "Muse"),
        "antigravity" => ("open -a Antigravity".to_string(), "Antigravity (faça login dentro do app)"),
        "opencode" => ("opencode providers login".to_string(), "OpenCode"),
        "codex" => (format!("'{}' login", find_codex_bin()), "Codex"),
        "claude" => ("claude auth login".to_string(), "Claude"),
        _ => return String::new(),
    };
    let script = format!(r#"tell application "Terminal" to do script "{cmd}""#);
    match Command::new("/usr/bin/osascript")
        .args(["-e", &script, "-e", r#"tell application "Terminal" to activate"#])
        .status()
    {
        Ok(s) if s.success() => {
            format!("Terminal aberto com o login do {name}. Siga os passos na janela que abriu.")
        }
        _ => "Nao consegui abrir o Terminal. Se o macOS perguntar, autorize o app a controlar o Terminal.".to_string(),
    }
}

fn find_codex_bin() -> String {
    // codex standalone no PATH; senao o binario que o OpenBot ja baixou (mesma regra do proxy.py)
    let home = std::env::var("HOME").unwrap_or_default();
    if let Ok(path) = std::env::var("PATH") {
        for dir in path.split(':') {
            let cand = PathBuf::from(dir).join("codex");
            if cand.is_file() {
                return cand.to_string_lossy().into_owned();
            }
        }
    }
    for cand in [format!("{home}/.npm-global/bin/codex"), format!("{home}/.local/bin/codex")] {
        if PathBuf::from(&cand).is_file() {
            return cand;
        }
    }
    let runtimes = format!("{home}/Library/Application Support/OpenBot/provider-runtimes/codex");
    // layout: codex/<arch>/<versao>/bin/codex (e, por compatibilidade, codex/<versao>/bin/codex)
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Ok(entries) = std::fs::read_dir(&runtimes) {
        for arch in entries.flatten().map(|e| e.path()).filter(|p| p.is_dir()) {
            candidates.push(arch.join("bin/codex"));
            if let Ok(subs) = std::fs::read_dir(&arch) {
                for version in subs.flatten().map(|e| e.path()).filter(|p| p.is_dir()) {
                    candidates.push(version.join("bin/codex"));
                }
            }
        }
    }
    candidates.sort();
    for cand in candidates.iter().rev() {
        if cand.is_file() {
            return cand.to_string_lossy().into_owned();
        }
    }
    "codex".to_string()
}

fn screen_bounds() -> (i32, i32) {
    // Sem subprocesso aqui: a versao anterior chamava `osascript` na thread
    // da UI e podia travar esperando permissao de Automacao do Finder no
    // app empacotado (o clique em "Abrir o painel" nunca chegava ao show()).
    // Fallback fixo basta: o painel e limitado a 1040x700 via clamp.
    static BOUNDS: std::sync::OnceLock<(i32, i32)> = std::sync::OnceLock::new();
    *BOUNDS.get_or_init(|| (1440, 900))
}


/// Mantem o app como Regular (0) via NSApp.activationPolicy: icone
/// sempre visivel na Dock, mesmo com o painel fechado. (O bundle nao
/// usa mais LSUIElement; esta chamada e a garantia em runtime.)
#[cfg(target_os = "macos")]
fn set_app_activation_policy(panel_open: bool) {
    unsafe extern "C" {
        fn objc_getClass(name: *const std::ffi::c_char) -> *mut std::ffi::c_void;
        fn objc_msgSend(target: *mut std::ffi::c_void, sel: *mut std::ffi::c_void, ...) -> *mut std::ffi::c_void;
        fn sel_registerName(name: *const std::ffi::c_char) -> *mut std::ffi::c_void;
    }
    unsafe {
        let app_cls = objc_getClass(b"NSApplication\0".as_ptr() as *const std::ffi::c_char);
        if app_cls.is_null() { return; }
        let sel_shared = sel_registerName(b"sharedApplication\0".as_ptr() as *const std::ffi::c_char);
        let ns_app = objc_msgSend(app_cls, sel_shared);
        if ns_app.is_null() { return; }
        let sel_set = sel_registerName(b"setActivationPolicy:\0".as_ptr() as *const std::ffi::c_char);
        let _ = panel_open; // sempre Regular: icone na Dock com ou sem painel
        objc_msgSend(ns_app, sel_set, 0usize as *mut std::ffi::c_void); // 0 = Regular
        eprintln!("proxy-tray: activationPolicy -> Regular (Dock)");
    }
}

#[cfg(not(target_os = "macos"))]
fn set_app_activation_policy(_panel_open: bool) {}

/// Ativa o app e traz a janela para frente via AppKit: sem ativar o
/// NSApp, o show() do Slint pode nao_key/nao_front a janela.
#[cfg(target_os = "macos")]
fn activate_panel_window(_panel: &PanelWindow) {
    // Via NSApp (sem depender do handle bruto do Slint): depois do show(),
    // a janela do painel e a keyWindow / primeira janela do app.
    unsafe extern "C" {
        fn objc_getClass(name: *const std::ffi::c_char) -> *mut std::ffi::c_void;
        fn objc_msgSend(target: *mut std::ffi::c_void, sel: *mut std::ffi::c_void, ...) -> *mut std::ffi::c_void;
        fn sel_registerName(name: *const std::ffi::c_char) -> *mut std::ffi::c_void;
    }
    unsafe fn send0(target: *mut std::ffi::c_void, sel_name: &[u8]) -> *mut std::ffi::c_void {
        if target.is_null() { return std::ptr::null_mut(); }
        let sel = sel_registerName(sel_name.as_ptr() as *const std::ffi::c_char);
        objc_msgSend(target, sel)
    }
    unsafe fn send1(target: *mut std::ffi::c_void, sel_name: &[u8], arg: *mut std::ffi::c_void) {
        if target.is_null() { return; }
        let sel = sel_registerName(sel_name.as_ptr() as *const std::ffi::c_char);
        objc_msgSend(target, sel, arg);
    }
    unsafe {
        let app_cls = objc_getClass(b"NSApplication\0".as_ptr() as *const std::ffi::c_char);
        let ns_app = send0(app_cls, b"sharedApplication\0");
        if ns_app.is_null() { return; }
        send1(ns_app, b"activateIgnoringOtherApps:\0", 1usize as *mut std::ffi::c_void);
        let mut win = send0(ns_app, b"keyWindow\0");
        if win.is_null() {
            let windows = send0(ns_app, b"windows\0");
            win = send0(windows, b"firstObject\0");
        }
        if !win.is_null() {
            send1(win, b"makeKeyAndOrderFront:\0", std::ptr::null_mut());
            send0(win, b"orderFrontRegardless\0");
        }
    }
}

#[cfg(not(target_os = "macos"))]
fn activate_panel_window(_panel: &PanelWindow) {}

/// Mostra o painel centralizado e ativado; devolve o resultado do show().
fn show_panel(panel: &PanelWindow) -> bool {
    set_app_activation_policy(true);
    let ok = panel.show().is_ok();
    eprintln!("proxy-tray: painel show() -> {ok}");
    if ok { activate_panel_window(panel); }
    ok
}

/// Centraliza o painel na tela com o tamanho real dele (1320x800, limitado
/// a tela). Antes o calculo usava 760px e a janela nascia deslocada.
fn center_panel(panel: &PanelWindow) {
    let (sw, sh) = screen_bounds();
    let w = 1320.min((sw - 16).max(740));
    let h = 800.min((sh - 16).max(560));
    panel.window().set_size(slint::LogicalSize::new(w as f32, h as f32));
    let x = ((sw - w) / 2).max(8) as f32;
    let y = ((sh - h) / 2).max(8) as f32;
    panel.window().set_position(slint::LogicalPosition::new(x, y));
}

/// NSApp esta ativo? (para fechar o popover ao clicar fora: outro app
/// a frente => este app resigna ativo)
#[cfg(target_os = "macos")]
fn ns_app_is_active() -> bool {
    #[allow(clashing_extern_declarations)]
    unsafe extern "C" {
        fn objc_getClass(name: *const std::ffi::c_char) -> *mut std::ffi::c_void;
        fn sel_registerName(name: *const std::ffi::c_char) -> *mut std::ffi::c_void;
        #[link_name = "objc_msgSend"]
        fn objc_msgSend_ptr(target: *mut std::ffi::c_void, sel: *mut std::ffi::c_void) -> *mut std::ffi::c_void;
        #[link_name = "objc_msgSend"]
        fn objc_msgSend_bool(target: *mut std::ffi::c_void, sel: *mut std::ffi::c_void) -> bool;
    }
    unsafe {
        let cls = objc_getClass(b"NSApplication\0".as_ptr() as *const std::ffi::c_char);
        if cls.is_null() { return false; }
        let sel_shared = sel_registerName(b"sharedApplication\0".as_ptr() as *const std::ffi::c_char);
        let app = objc_msgSend_ptr(cls, sel_shared);
        if app.is_null() { return false; }
        let sel_active = sel_registerName(b"isActive\0".as_ptr() as *const std::ffi::c_char);
        objc_msgSend_bool(app, sel_active)
    }
}
#[cfg(not(target_os = "macos"))]
fn ns_app_is_active() -> bool { false }

/// Mostra o cartao popover logo abaixo do icone da bandeja.
fn show_popover_at(app: &AppWindow, visible: &Arc<Mutex<bool>>, icon: Option<(f64, f64)>) {
    let (sw, _sh) = screen_bounds();
    let (x, y) = match icon {
        Some((cx, bottom)) => (
            (((cx / 2.0) - 180.0).clamp(8.0, (sw - 368).max(8) as f64)) as f32,
            (bottom / 2.0) as f32 + 8.0,
        ),
        None => (((sw - 368).max(8)) as f32, 32.0),
    };
    app.window().set_size(slint::LogicalSize::new(360.0, 432.0));
    app.window().set_position(slint::LogicalPosition::new(x, y));
    let _ = app.show();
    *visible.lock().unwrap() = true;
}

fn show_popover(app: &AppWindow, visible: &Arc<Mutex<bool>>) {
    show_popover_at(app, visible, None);
}

fn hide_popover(app: &AppWindow, visible: &Arc<Mutex<bool>>) {
    let _ = app.hide();
    *visible.lock().unwrap() = false;
}

/// Pedido de reabertura vindo do Dock (applicationShouldHandleReopen).
static REOPEN_REQUESTED: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

/// Adiciona applicationShouldHandleReopen:hasVisibleWindows: ao delegate
/// que o winit ja instalou no NSApp. E esse callback que o AppKit dispara
/// quando o usuario clica no icone do app na Dock (o Slint/winit nao expoe
/// o evento, entao o clique so ativava o app com a janela escondida).
/// Metodo novo na classe existente: nao mexe nas iVars do delegate.
#[cfg(target_os = "macos")]
fn install_reopen_delegate() {
    unsafe extern "C" fn reopen_imp(
        _this: *mut std::ffi::c_void,
        _cmd: *mut std::ffi::c_void,
        _sender: *mut std::ffi::c_void,
        _has_visible: bool,
    ) -> bool {
        REOPEN_REQUESTED.store(true, std::sync::atomic::Ordering::SeqCst);
        true
    }
    unsafe extern "C" {
        fn objc_getClass(name: *const std::ffi::c_char) -> *mut std::ffi::c_void;
        fn sel_registerName(name: *const std::ffi::c_char) -> *mut std::ffi::c_void;
        fn objc_msgSend(target: *mut std::ffi::c_void, sel: *mut std::ffi::c_void, ...) -> *mut std::ffi::c_void;
        fn object_getClass(obj: *mut std::ffi::c_void) -> *mut std::ffi::c_void;
        fn class_addMethod(cls: *mut std::ffi::c_void, name: *mut std::ffi::c_void, imp: *mut std::ffi::c_void, types: *const std::ffi::c_char) -> bool;
    }
    unsafe {
        let app_cls = objc_getClass(b"NSApplication\0".as_ptr() as *const std::ffi::c_char);
        if app_cls.is_null() { return; }
        let sel_shared = sel_registerName(b"sharedApplication\0".as_ptr() as *const std::ffi::c_char);
        let ns_app = objc_msgSend(app_cls, sel_shared);
        if ns_app.is_null() { return; }
        let sel_delegate = sel_registerName(b"delegate\0".as_ptr() as *const std::ffi::c_char);
        let delegate = objc_msgSend(ns_app, sel_delegate);
        if delegate.is_null() { return; }
        let cls = object_getClass(delegate);
        if cls.is_null() { return; }
        let sel_reopen = sel_registerName(b"applicationShouldHandleReopen:hasVisibleWindows:\0".as_ptr() as *const std::ffi::c_char);
        let imp = reopen_imp as *mut std::ffi::c_void;
        let ok = class_addMethod(cls, sel_reopen, imp, b"c@:@B\0".as_ptr() as *const std::ffi::c_char);
        eprintln!("proxy-tray: reopen (Dock) instalado: {ok}");
    }
}
#[cfg(not(target_os = "macos"))]
fn install_reopen_delegate() {}

fn tray_icon_rgba() -> (Vec<u8>, u32, u32) {
    // Logo em codigo: hub central ligado a 6 nos (o mesmo desenho do
    // AppIcon). 64x64 com escala 2.0 = 32x32pt nitido na barra de menus.
    let (w, h) = (64u32, 64u32);
    let (cx, cy) = (31.5f32, 31.5f32);
    let mut nodes: Vec<(f32, f32)> = Vec::new();
    for i in 0..6 {
        let a = (i as f32) * std::f32::consts::PI / 3.0 - std::f32::consts::FRAC_PI_2;
        nodes.push((cx + 19.0 * a.cos(), cy + 19.0 * a.sin()));
    }
    let seg_dist = |px: f32, py: f32, ax: f32, ay: f32, bx: f32, by: f32| -> f32 {
        let dx = bx - ax;
        let dy = by - ay;
        let len2 = dx * dx + dy * dy;
        let tt = if len2 == 0.0 { 0.0 } else { (((px - ax) * dx + (py - ay) * dy) / len2).clamp(0.0, 1.0) };
        let x = ax + tt * dx;
        let y = ay + tt * dy;
        ((px - x) * (px - x) + (py - y) * (py - y)).sqrt()
    };
    let dark = [0u8, 0, 0, 255];
    let mut data = Vec::with_capacity((w * h * 4) as usize);
    for y in 0..h {
        for x in 0..w {
            let px = x as f32;
            let py = y as f32;
            let mut pixel = [0u8, 0, 0, 0];
            for &(nx, ny) in &nodes {
                if seg_dist(px, py, cx, cy, nx, ny) <= 2.7 {
                    pixel = [0, 0, 0, 235];
                }
            }
            for (_i, &(nx, ny)) in nodes.iter().enumerate() {
                let d = ((px - nx) * (px - nx) + (py - ny) * (py - ny)).sqrt();
                if d <= 6.4 {
                    pixel = dark;
                }
                if d <= 2.8 {
                    pixel = [0, 0, 0, 0];
                }
            }
            let dh = ((px - cx) * (px - cx) + (py - cy) * (py - cy)).sqrt();
            if dh <= 10.0 {
                pixel = dark;
            }
            if dh <= 4.3 {
                pixel = [0, 0, 0, 255];
            }
            data.extend_from_slice(&pixel);
        }
    }
    (data, w, h)
}

fn build_tray() -> Option<tray_icon::TrayIcon> {
    // Menu vazio e nunca exibido (os dois cliques desligados): a unica
    // interface do icone e o cartao popover, aberto via TrayIconEvent.
    let menu = Menu::new();
    let (rgba, w, h) = tray_icon_rgba();
    let icon = Icon::from_rgba_with_scale(rgba, w, h, 2.0).ok()?;
    let tray = TrayIconBuilder::new()
        .with_menu(Box::new(menu))
        .with_menu_on_left_click(false)
        .with_menu_on_right_click(false)
        .with_tooltip("CLI Proxy")
        .with_icon_templated(icon)
        .build()
        .ok()?;
    Some(tray)
}

fn main() {
    // Painel completo: janela nativa, aberta pelo botao "Abrir o painel".
    let panel = PanelWindow::new().expect("erro ao criar o painel");
    center_panel(&panel); // so na primeira vez: depois vale tamanho/posicao/maximizado do usuario
    let panel_visible: Arc<Mutex<bool>> = Arc::new(Mutex::new(false));
    let popover_visible: Arc<Mutex<bool>> = Arc::new(Mutex::new(false));
    let popover = AppWindow::new().expect("erro ao criar o popover");
    {
        let pv = Arc::clone(&popover_visible);
        popover.window().on_close_requested(move || {
            *pv.lock().unwrap() = false;
            slint::CloseRequestResponse::HideWindow
        });
    }
    {
        let pv = Arc::clone(&panel_visible);
        panel.window().on_close_requested(move || {
            *pv.lock().unwrap() = false;
            set_app_activation_policy(false);
            slint::CloseRequestResponse::HideWindow
        });
    }
    {
        let weak_panel = panel.as_weak();
        let pv = Arc::clone(&panel_visible);
        panel.on_close_panel(move || {
            if let Some(panel) = weak_panel.upgrade() {
                let _ = panel.hide();
            }
            *pv.lock().unwrap() = false;
            set_app_activation_policy(false);
        });
    }

    {
        let weak_panel = panel.as_weak();
        panel.on_window_minimize(move || {
            if let Some(panel) = weak_panel.upgrade() {
                panel.window().set_minimized(true);
            }
        });
    }
    {
        let weak_panel = panel.as_weak();
        panel.on_window_toggle_maximize(move || {
            if let Some(panel) = weak_panel.upgrade() {
                let w = panel.window();
                w.set_maximized(!w.is_maximized());
            }
        });
    }

    let tray = build_tray();
    eprintln!(
        "proxy-tray: bandeja {}",
        if tray.is_some() { "ativa" } else { "INDISPONIVEL" }
    );

    let state: SharedPid = Arc::new(Mutex::new(None));
    {
        let weak = popover.as_weak();
        let weak_panel = panel.as_weak();
        let pv = Arc::clone(&panel_visible);
        let pop_v = Arc::clone(&popover_visible);
        let st = Arc::clone(&state);
        popover.on_open_panel(move || {
            let Some(app) = weak.upgrade() else { return };
            hide_popover(&app, &pop_v);
            if health_body().is_none() {
                eprintln!("proxy-tray: {}", start_proxy(&st));
            }
            if let Some(panel) = weak_panel.upgrade() {
                if show_panel(&panel) {
                    *pv.lock().unwrap() = true;
                }
                refresh_panel(&panel);
            }
        });
        let weak = popover.as_weak();
        popover.on_copy(move |kind| {
            if let Some(app) = weak.upgrade() {
                app.set_notice(copy_kind(kind.as_str()).into());
            }
        });
        let weak = popover.as_weak();
        popover.on_set_auto_start(move |on| {
            if let Some(app) = weak.upgrade() {
                app.set_notice(set_auto_start(on).into());
                app.set_auto_start(auto_start_path().is_file());
            }
        });
        popover.on_quit(|| std::process::exit(0));
    }
    panel.on_copy_model(|model| {
        copy_text(model.as_str());
    });
    let weak_panel = panel.as_weak();
    let st = Arc::clone(&state);
    panel.on_toggle_proxy(move || {
        let notice = if health_body().is_some() { stop_proxy(&st) } else { start_proxy(&st) };
        if let Some(panel) = weak_panel.upgrade() {
            panel.set_notice(notice.into());
            refresh_panel(&panel);
        }
    });
    let weak_panel = panel.as_weak();
    panel.on_login(move |provider| {
        let notice = open_login(provider.as_str());
        if let Some(panel) = weak_panel.upgrade() {
            panel.set_notice(notice.into());
        }
    });
    let weak_panel = panel.as_weak();
    panel.on_copy(move |kind| {
        let notice = copy_kind(kind.as_str());
        if let Some(panel) = weak_panel.upgrade() {
            panel.set_notice(notice.into());
        }
    });
    let weak_panel = panel.as_weak();
    panel.on_copy_config(move |id| {
        let snippet = config_snippet(id.as_str());
        let notice = if snippet.is_empty() {
            "Sem configuracao pronta para essa ferramenta.".to_string()
        } else {
            copy_text(&snippet)
        };
        if let Some(panel) = weak_panel.upgrade() {
            panel.set_notice(format!("Configuracao do {id} copiada. {notice}").into());
        }
    });
    let weak_panel = panel.as_weak();
    let st = Arc::clone(&state);
    panel.on_restart_proxy(move || {
        let notice = restart_proxy(&st);
        if let Some(panel) = weak_panel.upgrade() {
            panel.set_notice(notice.into());
            refresh_panel(&panel);
        }
    });
    let weak_panel = panel.as_weak();
    panel.on_set_auto_start(move |on| {
        let notice = set_auto_start(on);
        if let Some(panel) = weak_panel.upgrade() {
            panel.set_notice(notice.into());
            panel.set_auto_start(auto_start_path().is_file());
        }
    });
    let weak_panel = panel.as_weak();
    panel.on_set_anthropic(move |on| {
        let ok = set_anthropic(on);
        if let Some(panel) = weak_panel.upgrade() {
            panel.set_notice(if ok {
                if on { "API Anthropic (/v1/messages) ligada.".into() } else { "API Anthropic desligada: so OpenAI (/v1/chat/completions).".into() }
            } else {
                "Não consegui falar com o proxy.".into()
            });
            refresh_panel(&panel);
        }
    });
    let weak_panel = panel.as_weak();
    panel.on_set_write(move |on| {
        let ok = set_write(on);
        if let Some(panel) = weak_panel.upgrade() {
            panel.set_notice(if ok {
                if on { "Escrita no workspace ligada.".into() } else { "Escrita desligada: agentes só respondem texto.".into() }
            } else {
                "Não consegui falar com o proxy.".into()
            });
            refresh_panel(&panel);
        }
    });
    let weak_panel = panel.as_weak();
    panel.on_set_jev_mode(move |mode| {
        let mode_s = mode.to_string();
        let ok = set_jev_mode(&mode_s);
        if let Some(panel) = weak_panel.upgrade() {
            panel.set_notice(if ok {
                format!("Roteador automático: {mode_s}.").into()
            } else {
                "Não consegui falar com o proxy.".into()
            });
            refresh_panel(&panel);
        }
    });
    let weak_panel = panel.as_weak();
    panel.on_set_jev_key(move |key, clear| {
        let ok = set_jev_key(key.as_str(), clear);
        if let Some(panel) = weak_panel.upgrade() {
            panel.set_notice(if ok {
                if clear { "Chave do roteador removida.".into() } else { "Chave do roteador salva (arquivo 0600).".into() }
            } else {
                "Não consegui salvar a chave do roteador.".into()
            });
            refresh_panel(&panel);
        }
    });
    let weak_panel = panel.as_weak();
    panel.on_set_economy(move |level| {
        let lvl = level.clamp(0, 3);
        let ok = set_economy_level(lvl);
        if let Some(panel) = weak_panel.upgrade() {
            let names = ["Original", "Essencial", "Equilibrada", "Máxima"];
            panel.set_notice(if ok {
                format!("Economia de tokens: {}.", names[lvl as usize]).into()
            } else {
                "Não consegui falar com o proxy.".into()
            });
            refresh_panel(&panel);
        }
    });
    let weak_panel = panel.as_weak();
    panel.on_fetch_provider(move |id| {
        let name = id.to_string();
        if let Some(panel) = weak_panel.upgrade() {
            panel.set_fetching_models(true);
            panel.set_notice(format!("Buscando modelos de {name}…").into());
        }
        let weak_thread = weak_panel.clone();
        std::thread::spawn(move || {
            let (ok, msg) = fetch_provider(&name);
            let _ = weak_thread.upgrade_in_event_loop(move |panel| {
                panel.set_fetching_models(false);
                panel.set_notice(msg.into());
                if ok {
                    refresh_panel(&panel);
                }
            });
        });
    });
    let weak_panel = panel.as_weak();
    panel.on_fetch_models(move || {
        if let Some(panel) = weak_panel.upgrade() {
            panel.set_fetching_models(true);
            panel.set_notice("Buscando modelos atualizados de todos os provedores…".into());
        }
        let weak_thread = weak_panel.clone();
        std::thread::spawn(move || {
            let result = match models_body_refresh(true) {
                Some(body) if body.contains("\"data\"") => {
                    let mut ids = parse_models(&body);
                    ids.sort();
                    ids.dedup();
                    Some(ids.len())
                }
                _ => None,
            };
            let _ = weak_thread.upgrade_in_event_loop(move |panel| {
                panel.set_fetching_models(false);
                match result {
                    Some(n) => {
                        panel.set_notice(format!("Modelos atualizados: {n} no total.").into());
                        refresh_panel(&panel);
                    }
                    None => panel.set_notice("Nao consegui atualizar os modelos (o proxy respondeu erro).".into()),
                }
            });
        });
    });
    let weak_panel = panel.as_weak();
    panel.on_update_provider(move |id| {
        let name = id.to_string();
        if CLI_UPDATE_IN_PROGRESS.swap(true, Ordering::SeqCst) {
            if let Some(panel) = weak_panel.upgrade() {
                panel.set_notice("Ja ha uma atualizacao em andamento.".into());
            }
            return;
        }
        if let Some(panel) = weak_panel.upgrade() {
            panel.set_updating_provider(name.clone().into());
            panel.set_notice(format!("Atualizando {name}…").into());
        }
        let weak_thread = weak_panel.clone();
        std::thread::spawn(move || {
            let (ok, msg) = update_cli(&name);
            CLI_UPDATE_IN_PROGRESS.store(false, Ordering::SeqCst);
            let _ = weak_thread.upgrade_in_event_loop(move |panel| {
                panel.set_updating_provider("".into());
                panel.set_notice(msg.into());
                if ok {
                    refresh_panel(&panel);
                }
            });
        });
    });
    let weak_panel = panel.as_weak();
    let weak_for_key = panel.as_weak();
    panel.on_set_provider_key(move |name, key| {
        let payload = serde_json::json!({
            "action": "upsert",
            "provider": {"name": name.as_str(), "api_key": key.as_str()},
        });
        let resp = http_post("/v1/providers", &payload.to_string());
        let parsed_ok = resp.as_deref()
            .and_then(|r| Json::parse(r))
            .and_then(|j| j.get("ok").map(|v| v.as_bool()))
            .unwrap_or(false);
        let (ok, msg) = if parsed_ok {
            (true, format!("Key de {} salva.", name.as_str()))
        } else {
            (false, format!("Falha ao salvar key de {}.", name.as_str()))
        };
        if let Some(panel) = weak_for_key.upgrade() {
            panel.set_notice(if ok { format!("✅ {}", msg).into() } else { msg.into() });
            refresh_panel(&panel);
        }
    });
    panel.on_add_provider(move |name, label, base_url, key_env, api_key, models| {
        let (ok, msg) = add_provider(name.as_str(), label.as_str(), base_url.as_str(), key_env.as_str(), api_key.as_str(), models.as_str());
        if let Some(panel) = weak_panel.upgrade() {
            panel.set_notice(if ok {
                format!("Provedor {} salvo em providers.json. {msg}", name.as_str()).into()
            } else {
                msg.into()
            });
            refresh_panel(&panel);
        }
    });
    let weak_panel = panel.as_weak();
    panel.on_remove_provider(move |id| {
        let (ok, msg) = remove_provider(id.as_str());
        if let Some(panel) = weak_panel.upgrade() {
            panel.set_notice(if ok {
                format!("Provedor {} removido.", id.as_str()).into()
            } else {
                msg.into()
            });
            refresh_panel(&panel);
        }
    });
    let weak_panel = panel.as_weak();
    panel.on_open_log(move || {
        let notice = open_log();
        if let Some(panel) = weak_panel.upgrade() {
            panel.set_notice(notice.into());
        }
    });
    let weak_panel = panel.as_weak();
    panel.on_filter_models(move |filter| {
        MODEL_FILTER.with(|f| *f.borrow_mut() = filter.as_str().to_string());
        if let Some(panel) = weak_panel.upgrade() {
            ALL_MODELS.with(|all| apply_model_filter(&panel, &all.borrow(), filter.as_str()));
        }
    });

    {
        let weak_panel = panel.as_weak();
        panel.on_toggle_model_group(move |group| {
            COLLAPSED_GROUPS.with(|c| {
                let mut set = c.borrow_mut();
                if !set.remove(group.as_str()) { set.insert(group.to_string()); }
            });
            if let Some(panel) = weak_panel.upgrade() {
                let filter = MODEL_FILTER.with(|f| f.borrow().clone());
                ALL_MODELS.with(|all| apply_model_filter(&panel, &all.borrow(), &filter));
            }
        });
    }
    {
        let weak_panel = panel.as_weak();
        panel.on_set_all_model_groups(move |collapse| {
            COLLAPSED_GROUPS.with(|c| {
                let mut set = c.borrow_mut();
                if collapse {
                    ALL_MODELS.with(|all| {
                        for m in all.borrow().iter().filter(|m| m.is_header) {
                            set.insert(m.group.to_string());
                        }
                    });
                } else {
                    set.clear();
                }
            });
            if let Some(panel) = weak_panel.upgrade() {
                let filter = MODEL_FILTER.with(|f| f.borrow().clone());
                ALL_MODELS.with(|all| apply_model_filter(&panel, &all.borrow(), &filter));
            }
        });
    }

    {
        let weak_panel = panel.as_weak();
        panel.on_set_tool_filter(move |filter| {
            TOOL_FILTER.with(|f| *f.borrow_mut() = filter.as_str().to_string());
            if let Some(panel) = weak_panel.upgrade() {
                ALL_PROVIDERS.with(|all| apply_tool_filter(&panel, &all.borrow(), filter.as_str()));
            }
        });
    }

    // Timer: alterna/atualiza o popover da bandeja. Clique no icone
    // abre/fecha; clicar fora fecha porque outro app vira o ativo
    // (NSApp resigna ativo) — o estado e conferido aqui a cada 500ms.
    let weak_popover = popover.as_weak();
    let weak_panel_timer = panel.as_weak();
    let pv_timer = Arc::clone(&panel_visible);
    let pop_v = Arc::clone(&popover_visible);
    let mut dock_was_active: Option<bool> = None;
    let tray_started = std::time::Instant::now();
    let mut delegate_installed = false;
    let mut saw_active = false;
    let mut shown_at: Option<std::time::Instant> = None;
    let timer = slint::Timer::default();
    timer.start(slint::TimerMode::Repeated, Duration::from_millis(500), move || {
        let Some(app) = weak_popover.upgrade() else { return };
        while let Ok(event) = TrayIconEvent::receiver().try_recv() {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                rect,
                ..
            } = event
            {
                if *pop_v.lock().unwrap() {
                    hide_popover(&app, &pop_v);
                    saw_active = false;
                    shown_at = None;
                } else {
                    refresh_popover_async(weak_popover.clone());
                    let cx = rect.position.x + rect.size.width as f64 / 2.0;
                    let bottom = rect.position.y + rect.size.height as f64;
                    show_popover_at(&app, &pop_v, Some((cx, bottom)));
                    saw_active = false;
                    shown_at = Some(std::time::Instant::now());
                }
            }
        }
        // Clique no icone da Dock: o AppKit dispara o reopen (delegate
        // acima); como fallback, uma transicao inativo->ativo do NSApp
        // tambem abre o painel. Suprime a ativacao do arranque (inclusive
        // autostart no login) e a do clique na bandeja que abriu o popover.
        if !delegate_installed {
            install_reopen_delegate();
            delegate_installed = true;
        }
        let active_now = ns_app_is_active();
        let rising = dock_was_active == Some(false) && active_now;
        dock_was_active = Some(active_now);
        let reopen = REOPEN_REQUESTED.swap(false, std::sync::atomic::Ordering::SeqCst);
        if reopen || rising {
            let recent_popover = *pop_v.lock().unwrap()
                && shown_at.map(|at| at.elapsed() < Duration::from_secs(2)).unwrap_or(false);
            // Ignora a ativacao/reopen do proprio arranque (inclusive o
            // autostart no login): abrir o painel so apos a fase inicial.
            // O fallback por transicao de ativacao tambem e suprimido logo
            // apos o clique na bandeja que abriu o popover.
            let suppress = tray_started.elapsed() < Duration::from_secs(5)
                || (!reopen && recent_popover);
            if !suppress {
                if let Some(panel) = weak_panel_timer.upgrade() {
                    hide_popover(&app, &pop_v);
                    saw_active = false;
                    shown_at = None;
                    eprintln!("proxy-tray: Dock/reopen -> abrindo painel");
                    if *pv_timer.lock().unwrap() {
                        activate_panel_window(&panel);
                    } else {
                        if show_panel(&panel) {
                            *pv_timer.lock().unwrap() = true;
                        }
                        refresh_panel(&panel);
                    }
                }
            }
        }
        if *pop_v.lock().unwrap() {
            match shown_at {
                None => shown_at = Some(std::time::Instant::now()),
                Some(at) => {
                    if ns_app_is_active() {
                        saw_active = true;
                    } else if saw_active && at.elapsed() > Duration::from_millis(700) {
                        hide_popover(&app, &pop_v);
                        saw_active = false;
                        shown_at = None;
                        return;
                    }
                }
            }
            refresh_popover_async(weak_popover.clone());
        }
    });

    // Timer do painel: refresh completo assincrono so com a janela aberta.
    // O SSE (start_stats_stream) empurra KPIs/graficos entre os refreshes.
    let panel_timer = slint::Timer::default();
    let weak_panel_timer2 = panel.as_weak();
    let pv_timer = Arc::clone(&panel_visible);
    panel_timer.start(slint::TimerMode::Repeated, Duration::from_secs(5), move || {
        if *pv_timer.lock().unwrap() {
            refresh_panel_async(weak_panel_timer2.clone());
        }
    });

    start_stats_stream(panel.as_weak(), popover.as_weak());
    start_compress_server();

    if std::env::var_os("PROXY_TRAY_SHOW").is_some() {
        refresh_popover(&popover);
        show_popover(&popover, &popover_visible);
    }

    // atalho de dev: PROXY_TRAY_PANEL=1 abre o painel completo para conferir o visual
    // PROXY_TRAY_PAGE=<0..5> escolhe a aba inicial (4=Como usar, 5=Ajustes)
    if std::env::var_os("PROXY_TRAY_PANEL").is_some() {
        if let Ok(p) = std::env::var("PROXY_TRAY_PAGE") {
            if let Ok(n) = p.trim().parse::<i32>() {
                if (0..=5).contains(&n) { panel.set_page(n); }
            }
        }
        {
            if show_panel(&panel) {
                *panel_visible.lock().unwrap() = true;
            }
            refresh_panel(&panel);
        }
    }
    // until_quit: o loop nao morre quando o cartao esta escondido (so o icone vive)
    slint::run_event_loop_until_quit().expect("erro na janela principal");
    drop(timer);
    drop(panel_timer);
    drop(tray); // tray vive ate aqui; sair da janela nao acontece (fechar esconde)
}
