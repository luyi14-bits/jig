//! Public role definitions shipped in the executable. A skill never grants permissions.
use serde::Serialize;
use std::sync::LazyLock;

#[derive(Clone, Copy, Debug, Serialize)]
pub struct Skill {
    pub name: &'static str,
    pub description: &'static str,
    #[serde(skip)]
    pub body: &'static str,
}

impl Skill {
    fn bundled(name: &'static str, source: &'static str) -> Self {
        // Only the two quoted scalar fields in our own checked-in front matter.
        let mut lines = source.lines();
        assert_eq!(lines.next(), Some("---"));
        let mut description = None;
        let mut declared = None;
        for line in lines.take_while(|line| *line != "---") {
            if let Some((key, value)) = line.split_once(": ") {
                let value = value.trim_matches('"');
                match key {
                    "name" => declared = Some(value),
                    "description" => description = Some(value),
                    _ => {}
                }
            }
        }
        assert_eq!(declared, Some(name));
        Self {
            name,
            description: description.expect("missing bundled skill description"),
            body: source,
        }
    }
}

macro_rules! skill {
    ($name:literal) => {
        Skill::bundled(
            $name,
            include_str!(concat!("../skills/", $name, "/SKILL.md")),
        )
    };
}

static BUNDLED: LazyLock<[Skill; 11]> = LazyLock::new(|| {
    [
        skill!("Luyi14-acceptance-testing"),
        skill!("Luyi14-code-review"),
        skill!("Luyi14-coding-ethics"),
        skill!("Luyi14-devops"),
        skill!("Luyi14-loop-sop"),
        skill!("Luyi14-pm-mentor"),
        skill!("Luyi14-project-secretary"),
        skill!("Luyi14-security-academy"),
        skill!("Luyi14-spec-pipeline"),
        skill!("Luyi14-test-driven-development"),
        skill!("Luyi14-trinity-mentors"),
    ]
});

pub fn all() -> &'static [Skill] {
    &*BUNDLED
}

pub fn find(name: &str) -> Option<&'static Skill> {
    all().iter().find(|skill| skill.name == name)
}
