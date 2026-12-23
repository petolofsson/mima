//! Optional, offline BGE Small English v1.5 inference. No automatic downloads.
use crate::{Error, Result, Vector};
use ort::{session::Session, value::Tensor};
use std::path::Path;
use tokenizers::{Tokenizer, TruncationParams};
pub struct Local {
    session: Session,
    tokenizer: Tokenizer,
}
fn failure(e: impl std::fmt::Display) -> Error {
    Error::Invalid(format!("local encoder: {e}"))
}
impl Local {
    pub fn load(runtime: &Path, model: &Path) -> Result<Self> {
        if !runtime.is_absolute() || !runtime.is_file() {
            return Err(Error::Invalid(
                "require absolute ONNX runtime library path".into(),
            ));
        }
        ort::init_from(runtime).map_err(failure)?.commit();
        let session = Session::builder()
            .map_err(failure)?
            .commit_from_file(model.join("model_optimized.onnx"))
            .map_err(failure)?;
        let mut tokenizer = Tokenizer::from_file(model.join("tokenizer.json")).map_err(failure)?;
        tokenizer
            .with_padding(None)
            .with_truncation(Some(TruncationParams {
                max_length: 512,
                ..Default::default()
            }))
            .map_err(failure)?;
        Ok(Self { session, tokenizer })
    }
    pub fn encode(&mut self, text: &str) -> Result<Vector> {
        let enc = self
            .tokenizer
            .encode(text.chars().take(4000).collect::<String>(), true)
            .map_err(failure)?;
        let tensor = |v: &[u32]| {
            Tensor::from_array((
                [1, v.len()],
                v.iter().map(|&x| i64::from(x)).collect::<Vec<_>>(),
            ))
            .map_err(failure)
        };
        let output = self
            .session
            .run(ort::inputs! {
            "input_ids"=>tensor(enc.get_ids())?,
            "attention_mask"=>tensor(enc.get_attention_mask())?,
            "token_type_ids"=>tensor(enc.get_type_ids())?
            })
            .map_err(failure)?;
        let (shape, data) = output[0].try_extract_tensor::<f32>().map_err(failure)?;
        if shape.last() != Some(&384) || data.len() < 384 {
            return Err(failure("unexpected BGE output dimensions"));
        }
        let cls = &data[..384];
        let norm = cls.iter().map(|x| x * x).sum::<f32>().sqrt();
        if norm == 0. || !norm.is_finite() {
            return Err(failure("invalid norm"));
        }
        Ok(Vector {
            model: "BAAI/bge-small-en-v1.5".into(),
            values: cls.iter().map(|x| x / norm).collect(),
        })
    }
}
