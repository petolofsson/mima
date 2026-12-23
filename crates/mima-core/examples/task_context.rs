//! Example harness boundary. The expected project comes from trusted configuration.
use mima_core::{Engine, Error, Mima, Result, Search, evidence};
use serde_json::json;
use std::path::Path;

fn main() -> Result<()> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let [path, cwd, expected, query] = args.as_slice() else {
        return Err(Error::Invalid("expected DB CWD PROJECT QUERY".into()));
    };
    let db = Mima::open(path)?;
    let project = db.resolve_project(Path::new(cwd))?;
    if &project != expected {
        return Err(Error::Conflict("unexpected project".into()));
    }
    let status = db.next(&project, true)?;
    let choices = Engine::default().search(
        &db,
        &Search {
            project: Some(project.clone()),
            query: query.clone(),
            choices: true,
            ..Search::default()
        },
    )?;
    println!(
        "{}",
        evidence(json!({"project":project,"status":status,"choices":choices}))
    );
    Ok(())
}
