use clap::Parser;
use mima_core::Error;
fn main() {
    match mima_cli::Cli::parse().run() {
        Ok(Some(v)) => println!("{v}"),
        Ok(None) => {}
        Err(e) => {
            eprintln!("{}", serde_json::json!({"ok":false,"error":e.to_string()}));
            std::process::exit(match e {
                Error::Conflict(_) | Error::PossibleReplacement { .. } => 4,
                Error::Missing(_) => 3,
                _ => 1,
            })
        }
    }
}
