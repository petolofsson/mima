//! Single-input adapters for explicitly selected embedding providers.
use crate::{Error, Result, Vector};
use serde_json::{Value, json};
use std::{
    io::Write,
    process::{Command, Stdio},
};

struct Request {
    url: String,
    auth: Option<String>,
    body: Value,
    model: String,
}

fn request(provider: &str, text: &str, env: impl Fn(&str) -> Option<String>) -> Result<Request> {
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
    let text: String = text.chars().take(4000).collect();
    if provider == "gemini" {
        let model = get("MIMA_GEMINI_EMBED_MODEL").unwrap_or_else(|| "gemini-embedding-001".into());
        return Ok(Request {
            url: format!(
                "https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents"
            ),
            auth: Some(format!("x-goog-api-key: {}", required("GEMINI_API_KEY")?)),
            body: json!({"requests":[{"model":format!("models/{model}"),"content":{"parts":[{"text":text}]}}]}),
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
        url,
        auth: key.map(|k| format!("Authorization: Bearer {k}")),
        body: json!({"model":model,"input":[text]}),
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
                "4",
                "--max-filesize",
                "1048576",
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
        if sent.is_err() || !reply.status.success() || reply.stdout.len() < 3 {
            return Err(failure());
        }
        let (body, status) = reply.stdout.split_at(reply.stdout.len() - 3);
        if status[0] != b'2' {
            return Err(failure());
        }
        serde_json::from_slice(body).map_err(|_| failure())
    }
}

fn decode(provider: &str, model: String, reply: &Value) -> Result<Vector> {
    let list = match provider {
        "openai" | "compatible" => &reply["data"],
        "ollama" | "gemini" => &reply["embeddings"],
        _ => return Err(failure()),
    };
    let [item] = list.as_array().ok_or_else(failure)?.as_slice() else {
        return Err(failure());
    };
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
    if values.is_empty() {
        return Err(failure());
    }
    Ok(Vector { model, values })
}

pub(super) fn encode(provider: &str, text: &str) -> Result<Vector> {
    let request = request(provider, text, |key| std::env::var(key).ok())?;
    let reply = request.send()?;
    decode(provider, request.model, &reply)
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
        assert!(request("", "query", vars).is_err());
        let openai = request("openai", "query", vars).unwrap();
        assert_eq!(openai.url, "https://api.openai.com/v1/embeddings");
        assert_eq!(openai.auth.unwrap(), "Authorization: Bearer openai-token");
        assert_eq!(
            request("compatible", "q", vars).unwrap().auth.unwrap(),
            "Authorization: Bearer custom-token"
        );
        assert!(request("ollama", "q", vars).unwrap().auth.is_none());
        let gemini = request("gemini", &"é".repeat(5000), vars).unwrap();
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
        assert!(request("compatible", "q", |_| Some("bad".into())).is_err());
    }

    #[test]
    fn response_shape() {
        for (provider, body) in [
            ("openai", json!({"data":[{"embedding":[1,2]}]})),
            ("gemini", json!({"embeddings":[{"values":[1,2]}]})),
            ("ollama", json!({"embeddings":[[1,2]]})),
        ] {
            assert_eq!(
                decode(provider, "test".into(), &body).unwrap().values,
                vec![1., 2.]
            );
        }
        for body in [
            json!({"embeddings":[[],[]]}),
            json!({"embeddings":[["1"]]}),
            json!({"embeddings":[[1e50]]}),
        ] {
            assert!(decode("ollama", "test".into(), &body).is_err());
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
        for status in [200, 307] {
            let socket = TcpListener::bind("127.0.0.1:0").unwrap();
            let url = format!("http://{}/embeddings", socket.local_addr().unwrap());
            let text = "line 1\n\"quoted\" \\ opaque\nurl = fake";
            let req = request("compatible", text, |key| match key {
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
            assert_eq!(client.join().unwrap().is_ok(), status == 200);
        }
    }
}
