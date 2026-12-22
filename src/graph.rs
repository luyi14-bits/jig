//! Directed acyclic workflows. Every active node gets a fresh guarded engine session.
use crate::engine::{Engine, RunResult};
use crate::skills;
use serde::Serialize;
use serde_json::json;
use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Arc, mpsc};
use std::thread;
use std::time::{Duration, Instant};
use tokio::sync::{OwnedSemaphorePermit, Semaphore};

/// A declaration-ordered plan. A mutable run prevents overlapping schedules on the same plan.
pub struct Graph {
    engine: Engine,
    width: usize,
    nodes: Vec<Node>,
    timed_slots: Arc<Semaphore>,
}

struct Node {
    name: String,
    skill: String,
    edges: Vec<(usize, Route)>,
}

enum Route {
    Default,
    Condition(Box<dyn Fn(&RunResult) -> bool + Send + Sync>),
    Timeout(Duration),
}

impl Node {
    fn timeout(&self) -> Option<(usize, Duration)> {
        self.edges.iter().find_map(|(index, route)| match route {
            Route::Timeout(duration) => Some((*index, *duration)),
            _ => None,
        })
    }

    fn next(&self, result: &RunResult) -> Vec<usize> {
        for (target, route) in &self.edges {
            if let Route::Condition(test) = route
                && test(result)
            {
                return vec![*target];
            }
        }
        self.edges
            .iter()
            .filter(|(_, route)| matches!(route, Route::Default))
            .map(|(index, _)| *index)
            .collect()
    }
}

#[derive(Debug, Serialize)]
pub struct GraphResult {
    pub status: String,
    pub steps: Vec<GraphStep>,
    pub outputs: BTreeMap<String, String>,
    pub timed_out: Vec<String>,
    pub stopped_at: Option<String>,
    /// The first halted node in declaration order. Other started nodes retain their own sessions.
    pub session_id: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct GraphStep {
    pub name: String,
    pub status: String,
    pub result: Option<RunResult>,
    pub error: Option<String>,
}

// Pass predecessor indices across edges. Large outputs stay in the report and
// are materialized only once for each node that actually runs.
type Inputs = BTreeSet<usize>;
type Response = (Instant, Result<RunResult, String>);

struct Worker {
    rx: mpsc::Receiver<Response>,
    deadline: Option<Instant>,
}

impl Worker {
    fn spawn(
        engine: Engine,
        skill: String,
        prompt: String,
        timer: Option<(Duration, OwnedSemaphorePermit)>,
    ) -> Self {
        let (tx, rx) = mpsc::channel();
        let deadline = timer
            .as_ref()
            .map(|(duration, _)| Instant::now() + *duration);
        // The permit stays in the worker, even if the scheduler has already taken a fallback.
        let task = thread::Builder::new()
            .name("jig-graph".into())
            .spawn(move || {
                if deadline.is_some_and(|end| Instant::now() >= end) {
                    let _ = tx.send((
                        Instant::now(),
                        Err("Deadline elapsed before dispatch".into()),
                    ));
                    return;
                }
                let result = engine.run_skill(&skill, &prompt);
                drop(timer);
                let _ = tx.send((Instant::now(), result));
            });
        // A failed spawn drops the sender. The receiver reports a failed node.
        drop(task);
        Self { rx, deadline }
    }

    fn collect(self, name: &str) -> GraphStep {
        let result = match self.deadline {
            None => self.rx.recv().ok().map(|(_, value)| value),
            Some(end) => match self
                .rx
                .recv_timeout(end.saturating_duration_since(Instant::now()))
            {
                Ok((t, value)) if t < end => Some(value),
                Ok(_) | Err(mpsc::RecvTimeoutError::Timeout) => {
                    return GraphStep {
                        name: name.into(),
                        status: "timed_out".into(),
                        result: None,
                        error: None,
                    };
                }
                Err(mpsc::RecvTimeoutError::Disconnected) => None,
            },
        };
        match result.unwrap_or_else(|| Err("Graph worker unavailable".into())) {
            Ok(run) => GraphStep {
                name: name.into(),
                status: run.status.clone(),
                result: Some(run),
                error: None,
            },
            Err(error) => GraphStep {
                name: name.into(),
                status: "failed".into(),
                result: None,
                error: Some(error),
            },
        }
    }
}

impl Graph {
    pub fn new(engine: Engine, max_concurrency: usize) -> Result<Self, String> {
        if !(1..=32).contains(&max_concurrency) {
            return Err("Graph concurrency must be in 1..=32".into());
        }
        Ok(Self {
            engine,
            width: max_concurrency,
            nodes: vec![],
            timed_slots: Arc::new(Semaphore::new(max_concurrency)),
        })
    }

    fn index(&self, name: &str) -> Result<usize, String> {
        self.nodes
            .iter()
            .position(|n| n.name == name)
            .ok_or_else(|| format!("Unknown graph node: {name}"))
    }

    pub fn add_node(&mut self, name: &str, skill: &str) -> Result<(), String> {
        if name.trim().is_empty()
            || name.len() > 128
            || name.trim() != name
            || name.contains(char::is_control)
            || self.index(name).is_ok()
            || self.nodes.len() >= 256
        {
            return Err("Invalid or duplicate node name, or more than 256 nodes".into());
        }
        skills::find(skill).ok_or("Unknown bundled skill")?;
        self.nodes.push(Node {
            name: name.into(),
            skill: skill.into(),
            edges: vec![],
        });
        Ok(())
    }

    fn connect(&mut self, from: &str, to: &str, route: Route) -> Result<(), String> {
        let from = self.index(from)?;
        let to = self.index(to)?;
        if from == to
            || self.nodes[from]
                .edges
                .iter()
                .any(|(target, _)| *target == to)
        {
            return Err("Self or duplicate graph edge".into());
        }
        self.nodes[from].edges.push((to, route));
        Ok(())
    }

    /// Fan out to every default target if no condition matches.
    pub fn add_edge(&mut self, from: &str, to: &str) -> Result<(), String> {
        self.connect(from, to, Route::Default)
    }

    /// First true condition wins, in edge insertion order. Predicates execute in the host.
    pub fn add_condition(
        &mut self,
        from: &str,
        to: &str,
        test: impl Fn(&RunResult) -> bool + Send + Sync + 'static,
    ) -> Result<(), String> {
        self.connect(from, to, Route::Condition(Box::new(test)))
    }

    pub fn add_timeout(&mut self, from: &str, to: &str, duration: Duration) -> Result<(), String> {
        let source = &self.nodes[self.index(from)?];
        if duration.is_zero() || duration > Duration::from_secs(600) || source.timeout().is_some() {
            return Err("Expected a single deadline in (0, 600] seconds".into());
        }
        self.engine.validate_timed_skill(&source.skill)?;
        self.connect(from, to, Route::Timeout(duration))
    }

    // Validate all paths, including inactive conditions and timeout branches, before dispatch.
    fn waves(&self) -> Result<Vec<Vec<usize>>, String> {
        let mut degree = vec![0usize; self.nodes.len()];
        for node in &self.nodes {
            for (target, _) in &node.edges {
                degree[*target] += 1;
            }
        }
        let mut ready: Vec<_> = (0..degree.len()).filter(|i| degree[*i] == 0).collect();
        let mut waves = vec![];
        let mut visited = 0;
        while !ready.is_empty() {
            let mut next = vec![];
            for &index in &ready {
                visited += 1;
                for (target, _) in &self.nodes[index].edges {
                    degree[*target] -= 1;
                    if degree[*target] == 0 {
                        next.push(*target);
                    }
                }
            }
            waves.push(ready);
            next.sort_unstable();
            ready = next;
        }
        if visited != self.nodes.len() {
            return Err("Graph contains a cycle".into());
        }
        Ok(waves)
    }

    fn input(
        &self,
        prompt: &str,
        parents: &Inputs,
        outputs: &BTreeMap<String, String>,
    ) -> Result<String, String> {
        if parents.is_empty() {
            return Ok(prompt.to_string());
        }
        let mut handover = Vec::with_capacity(parents.len());
        let mut length = prompt.chars().count();
        for &i in parents {
            let name = &self.nodes[i].name;
            let output = &outputs[name];
            length += output.chars().count();
            if length > 102400 {
                return Err("Graph handover exceeds 102400 characters".into());
            }
            handover.push(json!({"node":name,"output":output}));
        }
        let text = json!({"request":prompt,"handover":handover}).to_string();
        if text.chars().count() > 102400 {
            return Err("Graph handover exceeds 102400 characters".into());
        }
        Ok(text)
    }

    /// Execute reachable nodes once. Decisions outside the graph require a local operator.
    pub fn run(&mut self, start: &str, prompt: &str) -> Result<GraphResult, String> {
        let start = self.index(start)?;
        if prompt.trim().is_empty() || prompt.chars().count() > 102400 {
            return Err("Invalid graph prompt".into());
        }
        let waves = self.waves()?;
        let mut active: Vec<Option<Inputs>> = vec![None; self.nodes.len()];
        active[start] = Some(Inputs::new());
        let mut report = GraphResult {
            status: "completed".into(),
            steps: vec![],
            outputs: BTreeMap::new(),
            timed_out: vec![],
            stopped_at: None,
            session_id: None,
        };
        for wave in waves {
            let ready: Vec<_> = wave.into_iter().filter(|i| active[*i].is_some()).collect();
            for batch in ready.chunks(self.width) {
                // Prepare the complete batch before starting any of its work.
                let mut tasks = vec![];
                for &index in batch {
                    let node = &self.nodes[index];
                    let inputs = active[index]
                        .take()
                        .expect("only active nodes are scheduled");
                    let prompt = self.input(prompt, &inputs, &report.outputs)?;
                    let timer = if let Some((_, duration)) = node.timeout() {
                        let permit = self
                            .timed_slots
                            .clone()
                            .try_acquire_owned()
                            .map_err(|_| "A previous timed call is still running")?;
                        Some((duration, permit))
                    } else {
                        None
                    };
                    tasks.push((index, inputs, prompt, timer));
                }
                let workers: Vec<_> = tasks
                    .into_iter()
                    .map(|(i, inputs, prompt, timer)| {
                        let worker = Worker::spawn(
                            self.engine.clone(),
                            self.nodes[i].skill.clone(),
                            prompt,
                            timer,
                        );
                        (i, inputs, worker)
                    })
                    .collect();
                let mut finished = vec![];
                for (index, inputs, worker) in workers {
                    let node = &self.nodes[index];
                    let step = worker.collect(&node.name);
                    match step.status.as_str() {
                        "completed" | "mock" => {
                            let run = step.result.as_ref().unwrap();
                            report.outputs.insert(node.name.clone(), run.output.clone());
                            if step.status == "mock" && report.stopped_at.is_none() {
                                report.status = "mock".into();
                            }
                        }
                        "timed_out" => report.timed_out.push(node.name.clone()),
                        _ if report.stopped_at.is_none() => {
                            report.stopped_at = Some(node.name.clone());
                            report.session_id = step.result.as_ref().map(|r| r.session_id.clone());
                            report.status = step.status.clone();
                        }
                        _ => {}
                    }
                    finished.push((index, inputs, report.steps.len()));
                    report.steps.push(step);
                }
                if report.stopped_at.is_some() {
                    return Ok(report);
                }
                for (index, inputs, step) in finished {
                    let node = &self.nodes[index];
                    if let Some(run) = &report.steps[step].result {
                        for next in node.next(run) {
                            active[next].get_or_insert_with(Inputs::new).insert(index);
                        }
                    } else if let Some((next, _)) = node.timeout() {
                        active[next].get_or_insert_with(Inputs::new).extend(inputs);
                    }
                }
            }
        }
        Ok(report)
    }
}
