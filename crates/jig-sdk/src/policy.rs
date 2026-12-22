//! Exact, case-sensitive grants for host-defined logical resources.
use crate::Error;
use std::collections::{BTreeMap, btree_map::Entry};

/// The only two ways to permit an action. A missing grant denies the request.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Access {
    /// The host may dispatch the validated action immediately.
    Allow,
    /// The action requires a separate decision by the trusted host.
    Review,
}

type ResourceGrants = BTreeMap<String, Access>;

/// Grants are scoped to an exact (role, tool, resource) triple.
///
/// Resource names are opaque labels. The host must map each label to its
/// intended object and prevent arguments from selecting a different target.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Policy {
    grants: BTreeMap<String, BTreeMap<String, ResourceGrants>>,
}

pub(crate) fn valid_name(value: &str) -> bool {
    (1..=64).contains(&value.len())
        && value.as_bytes()[0].is_ascii_alphanumeric()
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
}

pub(crate) fn valid_resource(value: &str) -> bool {
    (1..=256).contains(&value.len()) && value.split('/').all(valid_name)
}

impl Policy {
    /// Start with no permitted actions.
    pub fn new() -> Self {
        Self::default()
    }

    /// Grant access to one exact resource. Duplicate grants are rejected
    /// without changing the existing rule, even when the access level matches.
    ///
    /// Names are 1–64 ASCII letters, digits, dots, dashes or underscores and
    /// start with a letter or digit. Resources are slash-separated names of
    /// at most 256 bytes in total. Parent names grant no access to descendants.
    pub fn grant(
        &mut self,
        role: &str,
        tool: &str,
        resource: &str,
        access: Access,
    ) -> Result<(), Error> {
        if !valid_name(role) || !valid_name(tool) {
            return Err(Error::InvalidName);
        }
        if !valid_resource(resource) {
            return Err(Error::InvalidResource);
        }
        let resources = self
            .grants
            .entry(role.to_owned())
            .or_default()
            .entry(tool.to_owned())
            .or_default();
        match resources.entry(resource.to_owned()) {
            Entry::Occupied(_) => Err(Error::DuplicateGrant),
            Entry::Vacant(entry) => {
                entry.insert(access);
                Ok(())
            }
        }
    }

    pub(crate) fn validate(
        &self,
        role_exists: impl Fn(&str) -> bool,
        tool_exists: impl Fn(&str) -> bool,
    ) -> Result<(), Error> {
        for (role, tools) in &self.grants {
            if !role_exists(role) {
                return Err(Error::UnknownRole);
            }
            if tools.keys().any(|tool| !tool_exists(tool)) {
                return Err(Error::UnknownTool);
            }
        }
        Ok(())
    }

    pub(crate) fn access(&self, role: &str, tool: &str, resource: &str) -> Option<Access> {
        self.grants.get(role)?.get(tool)?.get(resource).copied()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_dimension_matches_exactly_and_case_sensitively() {
        let mut policy = Policy::new();
        assert_eq!(policy.access("writer", "send", "team/A"), None);
        policy
            .grant("writer", "send", "team/A", Access::Review)
            .unwrap();
        assert_eq!(
            policy.access("writer", "send", "team/A"),
            Some(Access::Review)
        );
        for (role, tool, resource) in [
            ("Writer", "send", "team/A"),
            ("writer", "Send", "team/A"),
            ("writer", "send", "team/a"),
            ("writer", "send", "team"),
            ("writer", "send", "team/A/private"),
            ("writer", "send", "team/B"),
        ] {
            assert_eq!(policy.access(role, tool, resource), None);
        }
    }

    #[test]
    fn malformed_grants_do_not_mutate_the_policy() {
        let mut policy = Policy::new();
        for bad in [
            "",
            ".x",
            "-x",
            "_x",
            "a/b",
            "x ",
            "a\n",
            "é",
            &"x".repeat(65),
        ] {
            assert!(matches!(
                policy.grant(bad, "read", "box", Access::Allow),
                Err(Error::InvalidName)
            ));
            assert!(matches!(
                policy.grant("dev", bad, "box", Access::Allow),
                Err(Error::InvalidName)
            ));
        }
        for bad in [
            "",
            "/",
            "/a",
            "a/",
            "a//b",
            ".",
            "..",
            "a/../b",
            "a/./b",
            "a/*",
            "a/%2e%2e/b",
            "a\\b",
            "file:stream",
            "https://site",
            "a/\0b",
            &format!("a/{}", "x".repeat(65)),
        ] {
            assert!(matches!(
                policy.grant("dev", "read", bad, Access::Allow),
                Err(Error::InvalidResource)
            ));
        }
        assert_eq!(policy, Policy::new());
    }

    #[test]
    fn valid_names_and_resources_include_the_exact_length_limits() {
        assert!(valid_name("1"));
        assert!(valid_name("tenant-1.key_2"));
        let longest = "a".repeat(64);
        let resource = format!("{longest}/{longest}/{longest}/{}", "x".repeat(61));
        assert_eq!(resource.len(), 256);
        let mut policy = Policy::new();
        policy
            .grant(&longest, "read", &resource, Access::Allow)
            .unwrap();
        assert_eq!(
            policy.access(&longest, "read", &resource),
            Some(Access::Allow)
        );
        assert!(!valid_resource(&format!("{resource}x")));
    }

    #[test]
    fn duplicate_grants_cannot_replace_or_weaken_review() {
        let mut policy = Policy::new();
        policy.grant("dev", "send", "mail", Access::Review).unwrap();
        let original = policy.clone();
        for access in [Access::Review, Access::Allow] {
            assert!(matches!(
                policy.grant("dev", "send", "mail", access),
                Err(Error::DuplicateGrant)
            ));
            assert_eq!(policy, original);
        }
    }

    #[test]
    fn unknown_roles_or_tools_in_any_grant_invalidate_the_policy() {
        let mut policy = Policy::new();
        assert!(policy.validate(|_| false, |_| false).is_ok());
        policy.grant("dev", "read", "spec", Access::Allow).unwrap();
        policy.grant("ops", "send", "mail", Access::Review).unwrap();
        assert!(matches!(
            policy.validate(|r| r == "dev", |_| true),
            Err(Error::UnknownRole)
        ));
        assert!(matches!(
            policy.validate(|_| true, |t| t == "read"),
            Err(Error::UnknownTool)
        ));
        assert!(
            policy
                .validate(
                    |r| matches!(r, "dev" | "ops"),
                    |t| matches!(t, "read" | "send")
                )
                .is_ok()
        );
    }
}
