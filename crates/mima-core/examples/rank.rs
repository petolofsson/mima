use mima_core::{Mima, Search, Vector};
use std::io::{BufRead, stdin};
#[derive(serde::Deserialize)]
struct Case {
    request: Search,
    vector: Option<Vector>,
}
fn main() -> Result<(), Box<dyn std::error::Error>> {
    let db = Mima::open(std::env::args().nth(1).ok_or("missing fixture")?)?;
    for line in stdin().lock().lines() {
        let case: Case = serde_json::from_str(&line?)?;
        if std::env::args().nth(2).as_deref() == Some("--response") {
            println!("{}", db.search(&case.request, case.vector.as_ref())?);
            continue;
        }
        println!(
            "{}",
            serde_json::to_string(&db.rank(&case.request, case.vector.as_ref())?)?
        );
    }
    Ok(())
}
