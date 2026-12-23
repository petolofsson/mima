#[cfg(feature = "local")]
fn main() -> Result<(), Box<dyn std::error::Error>> {
    use std::{
        env,
        io::{BufRead, stdin},
        path::Path,
    };
    let mut local = mima_core::local::Local::load(
        Path::new(&env::var("ORT_DYLIB_PATH")?),
        Path::new(&env::var("MIMA_RS_MODEL")?),
    )?;
    for line in stdin().lock().lines() {
        println!("{}", serde_json::to_string(&local.encode(&line?)?.values)?);
    }
    Ok(())
}
#[cfg(not(feature = "local"))]
fn main() {
    eprintln!("requires --features local")
}
