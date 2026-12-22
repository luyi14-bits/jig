//! One private session per process. A malformed reply permanently breaks the channel.
use jig_sdk::{Action, Value};
use serde_json::json;
use std::{
    io::{self, BufRead, BufReader, BufWriter, Read, Write},
    sync::{Arc, Mutex},
};

const INPUT_LIMIT: u64 = 1024 * 1024;
const OUTPUT_LIMIT: usize = 16 * 1024 * 1024;

#[derive(serde::Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Reply {
    Validated { ok: bool },
    Completed { ok: bool, output: Value },
}

pub type Channel = Arc<Mutex<Wire>>;
pub struct Wire {
    input: BufReader<io::Stdin>,
    output: BufWriter<io::Stdout>,
    seq: u64,
    broken: bool,
}
impl Wire {
    pub fn open() -> Channel {
        Arc::new(Mutex::new(Self {
            input: BufReader::new(io::stdin()),
            output: BufWriter::new(io::stdout()),
            seq: 0,
            broken: false,
        }))
    }
    pub fn next(&mut self) -> Result<Option<Value>, ()> {
        self.seq = self.seq.checked_add(1).ok_or(())?;
        self.read()
    }
    fn read(&mut self) -> Result<Option<Value>, ()> {
        let mut line = Vec::new();
        let size = self
            .input
            .by_ref()
            .take(INPUT_LIMIT + 1)
            .read_until(b'\n', &mut line)
            .map_err(|_| ())?;
        if size == 0 {
            return Ok(None);
        }
        if size as u64 > INPUT_LIMIT || !line.ends_with(b"\n") {
            return Err(());
        }
        let mut frame = jig_sdk::sandbox::decode_frame(&line).map_err(|_| ())?;
        let fields = frame.as_object_mut().ok_or(())?;
        if fields.remove("v").and_then(|v| v.as_u64()) != Some(1)
            || fields.remove("seq").and_then(|s| s.as_u64()) != Some(self.seq)
        {
            return Err(());
        }
        Ok(Some(frame))
    }
    pub fn emit(&mut self, mut frame: Value) -> Result<(), ()> {
        if self.broken {
            return Err(());
        }
        frame["v"] = 1.into();
        frame["seq"] = self.seq.into();
        let mut bytes = serde_json::to_vec(&frame).map_err(|_| ())?;
        bytes.push(b'\n');
        if bytes.len() > OUTPUT_LIMIT {
            return Err(());
        }
        self.output
            .write_all(&bytes)
            .and_then(|()| self.output.flush())
            .map_err(|_| ())
    }
    fn exchange(&mut self, event: &str, action: &Action) -> Result<Option<Value>, ()> {
        self.emit(json!({"event":event,"action":action_json(action)}))?;
        let reply = serde_json::from_value(self.read()?.ok_or(())?).map_err(|_| ())?;
        match (event, reply) {
            ("validate", Reply::Validated { ok }) => Ok(ok.then_some(Value::Null)),
            ("execute", Reply::Completed { ok, output }) => Ok(ok.then_some(output)),
            _ => Err(()),
        }
    }
}

pub fn action_json(a: &Action) -> Value {
    json!({"tool":a.tool,"resource":a.resource,"args":a.args})
}

pub fn callback(channel: &Channel, event: &str, action: &Action) -> Result<Value, String> {
    let mut wire = channel.lock().map_err(|_| String::new())?;
    match wire.exchange(event, action) {
        Ok(Some(v)) => Ok(v),
        Ok(None) => Err(String::new()),
        Err(()) => {
            wire.broken = true;
            Err(String::new())
        }
    }
}
