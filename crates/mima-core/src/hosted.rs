//! Bounded batch adapters for explicitly selected embedding providers.
use crate::{Error, Result, Vector};
use serde_json::{Value, json};
use std::{
    io::Write,
    process::{Command, Stdio},
};

// Keep even full-width Gemini vectors within a bounded response.
pub(super) const BATCH_SIZE: usize = 32;

pub(super) fn clip(text: &str) -> &str {
    if text.len() <= 4000 {
        return text;
    }
    match text.char_indices().nth(4000) {
        Some((offset, _)) => &text[..offset],
        None => text,
    }
}

struct Request {
    timeout: u8,
    max_bytes: usize,
    url: String,
    auth: Option<String>,
    body: Value,
    model: String,
}

fn request(
    provider: &str,
    texts: &[&str],
    env: impl Fn(&str) -> Option<String>,
) -> Result<Request> {
    let get = |key: &str| {
        env(key)
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty())
    };
    let required = |key: &str| get(key).ok_or_else(|| Error::Invalid(format!("missing {key}")));
    if get("MIMA_NO_EMBED").as_deref() == Some("1")
        || get("MIMA_EMBED_PROVIDER").is_some_and(|p| !p.eq_ignore_ascii_case(provider))
    {
        return Err(Error::Conflict(
            "embeddings disabled or provider conflict".into(),
        ));
    }
    if !(1..=BATCH_SIZE).contains(&texts.len()) {
        return Err(Error::Invalid("invalid embedding batch size".into()));
    }
    let texts: Vec<_> = texts.iter().map(|text| clip(text)).collect();
    let max_bytes = if texts.len() > 1 {
        4 * 1024 * 1024
    } else {
        1024 * 1024
    };
    if provider == "gemini" {
        let model = get("MIMA_GEMINI_EMBED_MODEL").unwrap_or_else(|| "gemini-embedding-001".into());
        let requests: Vec<_> = texts
            .iter()
            .map(|text| {
                json!({
                    "model": format!("models/{model}"),
                    "content": {"parts":[{"text":text}]}
                })
            })
            .collect();
        return Ok(Request {
            timeout: if texts.len() > 1 { 15 } else { 4 },
            max_bytes,
            url: format!(
                "https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents"
            ),
            auth: Some(format!("x-goog-api-key: {}", required("GEMINI_API_KEY")?)),
            body: json!({"requests":requests}),
            model,
        });
    }
    let (url, key, default_model) = match provider {
        "openai" => (
            "https://api.openai.com/v1/embeddings".into(),
            Some(required("OPENAI_API_KEY")?),
            "text-embedding-3-small",
        ),
        "compatible" => (
            required("MIMA_EMBED_URL")?,
            get("MIMA_EMBED_API_KEY"),
            "text-embedding-3-small",
        ),
        "ollama" => (required("MIMA_EMBED_URL")?, None, "nomic-embed-text"),
        _ => return Err(Error::Invalid("unsupported embedding provider".into())),
    };
    let model = get("MIMA_EMBED_MODEL").unwrap_or_else(|| default_model.into());
    Ok(Request {
        timeout: 4,
        max_bytes,
        url,
        auth: key.map(|k| format!("Authorization: Bearer {k}")),
        body: json!({"model":model,"input":texts}),
        model,
    })
}

fn quoted(s: &str) -> Result<String> {
    if s.chars().any(char::is_control) {
        return Err(Error::Invalid("invalid embedding configuration".into()));
    }
    Ok(format!(
        "\"{}\"",
        s.replace('\\', "\\\\").replace('"', "\\\"")
    ))
}
fn failure() -> Error {
    Error::Conflict("embedding request failed".into())
}

impl Request {
    fn config(&self) -> Result<String> {
        if !self.url.starts_with("https://") && !self.url.starts_with("http://") {
            return Err(Error::Invalid("expected an HTTP(S) embedding URL".into()));
        }
        let mut cfg = format!(
            "url = {}\nheader = \"Content-Type: application/json\"\n",
            quoted(&self.url)?
        );
        if let Some(auth) = &self.auth {
            cfg.push_str(&format!("header = {}\n", quoted(auth)?));
        }
        cfg.push_str(&format!("data-raw = {}\n", quoted(&self.body.to_string())?));
        Ok(cfg)
    }

    fn send(&self) -> Result<Value> {
        let cfg = self.config()?;
        // Never put credentials or input in argv, diagnostics or curl's environment.
        // Disable curlrc, URL expansion and redirects. A 3xx must also fail.
        let mut child = Command::new("/usr/bin/curl")
            .env_clear()
            .args([
                "-q",
                "--silent",
                "--fail",
                "--globoff",
                "--proto",
                "=http,https",
                "--max-time",
                &self.timeout.to_string(),
                "--max-filesize",
                &self.max_bytes.to_string(),
                "--write-out",
                "%{response_code}",
                "--config",
                "-",
            ])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|_| failure())?;
        let sent = child
            .stdin
            .take()
            .ok_or_else(failure)?
            .write_all(cfg.as_bytes());
        let reply = child.wait_with_output().map_err(|_| failure())?;
        // Surface only numeric transport details. Response bodies may contain private text.
        if reply.status.code() == Some(28) {
            return Err(Error::Conflict(format!(
                "embedding request timed out after {}s",
                self.timeout
            )));
        }
        let (body, status) = reply.stdout.split_at(reply.stdout.len().saturating_sub(3));
        if status.len() == 3
            && status.iter().all(u8::is_ascii_digit)
            && status != b"000"
            && status[0] != b'2'
        {
            return Err(Error::Conflict(format!(
                "embedding request failed (HTTP {})",
                String::from_utf8_lossy(status)
            )));
        }
        if sent.is_err() || !reply.status.success() || status.first() != Some(&b'2') {
            return Err(failure());
        }
        serde_json::from_slice(body).map_err(|_| failure())
    }
}

fn decode(provider: &str, model: &str, reply: &Value, count: usize) -> Result<Vec<Vector>> {
    let list = match provider {
        "openai" | "compatible" => &reply["data"],
        "ollama" | "gemini" => &reply["embeddings"],
        _ => return Err(failure()),
    };
    let items = list
        .as_array()
        .filter(|v| v.len() == count && count > 0)
        .ok_or_else(failure)?;
    let mut ordered: Vec<_> = items.iter().collect();
    // Compatible servers may omit all indices and return results in input order.
    if matches!(provider, "openai" | "compatible") && items.iter().any(|v| v.get("index").is_some())
    {
        ordered.sort_unstable_by_key(|v| v["index"].as_u64());
        if ordered
            .iter()
            .enumerate()
            .any(|(i, v)| v["index"].as_u64() != Some(i as u64))
        {
            return Err(failure());
        }
    }
    ordered
        .into_iter()
        .map(|item| decode_vector(provider, model, item))
        .collect()
}

fn decode_vector(provider: &str, model: &str, item: &Value) -> Result<Vector> {
    let raw = match provider {
        "gemini" => &item["values"],
        "ollama" => item,
        _ => &item["embedding"],
    };
    let values: Vec<f32> = raw
        .as_array()
        .ok_or_else(failure)?
        .iter()
        .map(|x| {
            x.as_f64()
                .map(|n| n as f32)
                .filter(|n| n.is_finite())
                .ok_or_else(failure)
        })
        .collect::<Result<_>>()?;
    if !values.iter().any(|&v| v != 0.) {
        return Err(failure());
    }
    Ok(Vector {
        model: model.to_owned(),
        values,
    })
}

pub(super) fn encode(provider: &str, texts: &[&str]) -> Result<Vec<Vector>> {
    let request = request(provider, texts, |key| std::env::var(key).ok())?;
    let reply = request.send()?;
    decode(provider, &request.model, &reply, texts.len())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn provider_is_explicit_and_credentials_stay_separate() {
        let vars = |k: &str| {
            Some(
                match k {
                    "OPENAI_API_KEY" => "openai-token",
                    "MIMA_EMBED_API_KEY" => "custom-token",
                    "GEMINI_API_KEY" => "gemini-token",
                    "MIMA_EMBED_URL" => "http://localhost/embeddings",
                    _ => return None,
                }
                .into(),
            )
        };
        assert!(request("", &["query"], vars).is_err());
        let openai = request("openai", &["query"], vars).unwrap();
        assert_eq!(openai.url, "https://api.openai.com/v1/embeddings");
        assert_eq!(openai.auth.unwrap(), "Authorization: Bearer openai-token");
        assert_eq!(
            request("compatible", &["q"], vars).unwrap().auth.unwrap(),
            "Authorization: Bearer custom-token"
        );
        assert!(request("ollama", &["q"], vars).unwrap().auth.is_none());
        let gemini = request("gemini", &[&"é".repeat(5000)], vars).unwrap();
        assert_eq!(gemini.auth.unwrap(), "x-goog-api-key: gemini-token");
        assert_eq!(
            gemini.body["requests"][0]["content"]["parts"][0]["text"]
                .as_str()
                .unwrap()
                .chars()
                .count(),
            4000
        );
        assert!(quoted("a\nheader = foo").is_err());
        assert!(request("compatible", &["q"], |_| Some("bad".into())).is_err());
    }

    #[test]
    fn gemini_batches_clip_each_input_and_keep_the_interactive_timeout() {
        let vars = |key: &str| (key == "GEMINI_API_KEY").then(|| "dummy".to_owned());
        let long = "é".repeat(4001);
        let batch = request("gemini", &["first", &long], vars).unwrap();
        assert_eq!(batch.timeout, 15);
        assert_eq!(request("gemini", &["query"], vars).unwrap().timeout, 4);
        let items = batch.body["requests"].as_array().unwrap();
        assert_eq!(items.len(), 2);
        assert_eq!(items[0]["content"]["parts"][0]["text"], "first");
        assert_eq!(items[1]["content"]["parts"][0]["text"], "é".repeat(4000));
        assert!(request("gemini", &[], vars).is_err());
        assert!(request("gemini", &["x"; BATCH_SIZE + 1], vars).is_err());
        let reply = json!({"embeddings":[{"values":[1,2]},{"values":[3,4]}]});
        let vectors = decode("gemini", "m", &reply, 2).unwrap();
        assert_eq!(vectors[0].values, [1., 2.]);
        assert_eq!(vectors[1].values, [3., 4.]);
        let zero = json!({"embeddings":[{"values":[1,2]},{"values":[0,-0.0]}]});
        assert!(decode("gemini", "m", &zero, 2).is_err());
        for n in [1, 3] {
            assert!(decode("gemini", "m", &reply, n).is_err());
        }
    }

    #[test]
    fn batches_preserve_input_order_and_reject_ambiguous_indices() {
        let reply = json!({"data":[{"index":1,"embedding":[2]},{"index":0,"embedding":[1]}]});
        for provider in ["openai", "compatible"] {
            let vectors = decode(provider, "m", &reply, 2).unwrap();
            assert_eq!(vectors[0].values, [1.]);
            assert_eq!(vectors[1].values, [2.]);
            for index in [json!(0), json!(2), json!(null), json!("1")] {
                let mut bad = reply.clone();
                bad["data"][0]["index"] = index;
                assert!(decode(provider, "m", &bad, 2).is_err());
            }
        }
        let v = decode("ollama", "m", &json!({"embeddings":[[1],[2]]}), 2).unwrap();
        assert_eq!(v[1].values, [2.]);
    }

    #[test]
    fn response_shape() {
        for (provider, body) in [
            ("openai", json!({"data":[{"embedding":[1,2]}]})),
            ("gemini", json!({"embeddings":[{"values":[1,2]}]})),
            ("ollama", json!({"embeddings":[[1,2]]})),
        ] {
            assert_eq!(
                decode(provider, "test", &body, 1).unwrap()[0].values,
                vec![1., 2.]
            );
        }
        for body in [
            json!({"embeddings":[[],[]]}),
            json!({"embeddings":[["1"]]}),
            json!({"embeddings":[[1e50]]}),
        ] {
            assert!(decode("ollama", "test", &body, 1).is_err());
        }
    }
    #[test]
    #[ignore = "requires loopback sockets and /usr/bin/curl"]
    fn loopback_embedding_transport() {
        use std::{
            io::{BufRead, BufReader, Read},
            net::TcpListener,
            thread,
        };
        for status in [200, 307, 429, 503] {
            let socket = TcpListener::bind("127.0.0.1:0").unwrap();
            let url = format!("http://{}/embeddings", socket.local_addr().unwrap());
            let text = "line 1\n\"quoted\" \\ opaque\nurl = fake";
            let req = request("compatible", &[text], |key| match key {
                "MIMA_EMBED_URL" => Some(url.clone()),
                "MIMA_EMBED_API_KEY" => Some("dummy".into()),
                _ => None,
            })
            .unwrap();
            let client = thread::spawn(move || req.send());
            let (mut stream, _) = socket.accept().unwrap();
            let mut reader = BufReader::new(&stream);
            let mut headers = String::new();
            while !headers.ends_with("\r\n\r\n") {
                assert_ne!(reader.read_line(&mut headers).unwrap(), 0);
            }
            assert!(headers.starts_with("POST /embeddings "));
            assert!(headers.contains("Authorization: Bearer dummy\r\n"));
            let size = headers
                .lines()
                .find_map(|s| s.strip_prefix("Content-Length: "))
                .unwrap()
                .parse()
                .unwrap();
            let mut body = vec![0; size];
            reader.read_exact(&mut body).unwrap();
            assert_eq!(
                serde_json::from_slice::<Value>(&body).unwrap()["input"][0],
                text
            );
            let reply = r#"{"data":[{"embedding":[1,2]}]}"#;
            write!(stream,"HTTP/1.1 {status} Test\r\nLocation: /other\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{reply}",reply.len()).unwrap();
            let result = client.join().unwrap();
            if status == 200 {
                assert!(result.is_ok());
            } else {
                assert_eq!(
                    result.unwrap_err().to_string(),
                    format!("embedding request failed (HTTP {status})")
                );
            }
        }
    }
}
