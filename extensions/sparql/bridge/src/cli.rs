//! The `oxigraph-bridge token …` command: make keys, issue a token, attenuate it, read it.
//!
//! ```text
//! oxigraph-bridge token keys
//! oxigraph-bridge token public-key
//! oxigraph-bridge token issue --user alice --right read --days 30
//!     [--read-graph <graph>]… [--write-graph <graph>]… [--predicate <predicate>]… [--hide-predicate <predicate>]…
//!     [--limit name=value]… [--rule 'check if …']…
//! BRIDGE_BISCUIT_TOKEN="$TOKEN" oxigraph-bridge token attenuate [--read-only] [--days 1]
//!     [--close-graph <graph>]… [--hide-predicate <predicate>]… [--limit name=value]… [--instance <name>]… [--rule '…']…
//! BRIDGE_BISCUIT_TOKEN="$TOKEN" oxigraph-bridge token inspect
//! ```
//!
//! The token to attenuate or read is taken from `BRIDGE_BISCUIT_TOKEN`, never from the command line: any account on
//! the machine can read the arguments in the process list, and they stay in the shell history. `--token` is refused.
//!
//! `--instance triplestore-b` limits the token to the database whose `BRIDGE_INSTANCE_NAME` is `triplestore-b`. Given
//! several times, it limits the token to one of those databases. `inspect` shows the instances each block targets.
//!
//! The issuer's private key is read from `BRIDGE_BISCUIT_PRIVATE_KEY`, never from the command line: it would stay in
//! the shell history. The public key is read from `BRIDGE_BISCUIT_PUBLIC_KEY`.
//! Issuing needs the private key. Attenuating and reading need only the public key: a token's holder can
//! attenuate it alone.
//!
//! The rate (`--limit requests_per_minute=…`) can only be set when issuing: attenuating a token cannot set one, and
//! the bridge refuses a token whose added block carries one.

use crate::tokens::{self, Issue, Narrowing};

const DAY: u64 = 86_400;

/// The refusal of `--token`.
const TOKEN_ARGUMENT: &str = "--token: a token never goes on the command line, where the process list and the shell history show it. Set BRIDGE_BISCUIT_TOKEN instead.";

/// A word that can be repeated in a message: lower-case letters and hyphens, at most 32. A token is never one.
fn option_name(name: &str) -> bool {
    (1..=32).contains(&name.len())
        && name.starts_with(|c: char| c.is_ascii_lowercase())
        && name.chars().all(|c| c.is_ascii_lowercase() || c == '-')
}

struct Options {
    single: Vec<(String, String)>,
    flags: Vec<String>,
}

impl Options {
    /// Reads `--name value` pairs, and the options without a value listed in `flags`.
    ///
    /// No message repeats an argument: a token given by mistake, as a value or glued to an option, would reach the
    /// error output, and from there a CI or script log. A message names the position, or an option name already
    /// checked to be a short lower-case word.
    fn read(arguments: &[String], flags: &[&str]) -> Result<Self, String> {
        let mut options = Options {
            single: Vec::new(),
            flags: Vec::new(),
        };
        let mut rest = arguments.iter().enumerate();
        while let Some((index, argument)) = rest.next() {
            let position = index + 1;
            let Some(name) = argument.strip_prefix("--") else {
                return Err(format!(
                    "unexpected argument at position {position} after the action: options start with --"
                ));
            };
            // `--token`, `--token=…`, `--tokens`: every spelling is refused before its value is read
            if name.starts_with("token") {
                return Err(TOKEN_ARGUMENT.into());
            }
            if !option_name(name) {
                return Err(format!(
                    "argument at position {position} after the action is not an option: an option is -- then a \
                     lower-case word, and its value is the next argument, never after ="
                ));
            }
            if flags.contains(&name) {
                options.flags.push(name.to_owned());
            } else {
                let (_, value) = rest
                    .next()
                    .ok_or_else(|| format!("--{name} expects a value"))?;
                // `--user --token=…`: the value missing, the next option would be taken as the value, and written
                // into the token issued
                if value.starts_with("--") {
                    return Err(format!(
                        "--{name} expects a value, and the argument at position {} after the action is an option",
                        position + 1
                    ));
                }
                options.single.push((name.to_owned(), value.clone()));
            }
        }
        Ok(options)
    }

    fn all(&self, name: &str) -> Vec<String> {
        self.single
            .iter()
            .filter(|(key, _)| key == name)
            .map(|(_, value)| value.clone())
            .collect()
    }

    fn one(&self, name: &str) -> Result<Option<String>, String> {
        let mut found = self.all(name);
        if found.len() > 1 {
            return Err(format!("--{name} is given more than once"));
        }
        Ok(found.pop())
    }

    fn known(&self, names: &[&str]) -> Result<(), String> {
        match self
            .single
            .iter()
            .find(|(key, _)| !names.contains(&key.as_str()))
        {
            // a token on the command line can be read by any account in the process list, and stays in the shell history
            Some((key, _)) if key.starts_with("token") => Err(TOKEN_ARGUMENT.into()),
            Some((key, _)) => Err(format!("unknown option: --{key}")),
            None => Ok(()),
        }
    }

    fn until(&self, now: u64) -> Result<Option<u64>, String> {
        match self.one("days")? {
            None => Ok(None),
            Some(days) => match days.parse::<u64>() {
                Ok(days) if days > 0 => Ok(Some(now + days * DAY)),
                // the value is not repeated: see `read`
                _ => Err("--days expects a whole number of days, at least 1".into()),
            },
        }
    }

    fn limits(&self) -> Result<Vec<(String, u64)>, String> {
        self.all("limit")
            .into_iter()
            .map(|pair| {
                match pair
                    .split_once('=')
                    .map(|(name, value)| (name.to_owned(), value.parse::<u64>()))
                {
                    Some((name, Ok(value))) if value > 0 => Ok((name, value)),
                    // the value is not repeated: see `read`
                    _ => Err(
                        "--limit expects name=value, with a whole number of at least 1 as the value".into(),
                    ),
                }
            })
            .collect()
    }
}

/// Runs `token <action> …`. `variable` reads the environment, `now` is the time in seconds since 1970.
/// Returns what is printed, or the reason for the failure.
pub fn run(
    arguments: &[String],
    variable: impl Fn(&str) -> Option<String>,
    now: u64,
) -> Result<String, String> {
    let usage = "actions: keys, public-key, issue, attenuate, inspect (see src/cli.rs)";
    let Some((action, rest)) = arguments.split_first() else {
        return Err(usage.into());
    };
    let private = || {
        variable("BRIDGE_BISCUIT_PRIVATE_KEY").ok_or_else(|| {
            "BRIDGE_BISCUIT_PRIVATE_KEY is missing: issuing needs the private key".to_owned()
        })
    };
    let public = || {
        variable("BRIDGE_BISCUIT_PUBLIC_KEY")
            .ok_or_else(|| "BRIDGE_BISCUIT_PUBLIC_KEY is missing".to_owned())
    };
    let token = || {
        variable("BRIDGE_BISCUIT_TOKEN").ok_or_else(|| {
            "BRIDGE_BISCUIT_TOKEN is missing: set it to the token to attenuate or read".to_owned()
        })
    };
    match action.as_str() {
        "keys" => {
            let (private, public) = tokens::new_keys();
            Ok(format!(
                "BRIDGE_BISCUIT_PRIVATE_KEY={private}\nBRIDGE_BISCUIT_PUBLIC_KEY={public}\n\
                 The private key issues the tokens: it goes neither on the bridge nor into the repository.\n\
                 The public key goes on the bridge, which uses it to verify tokens.\n"
            ))
        }
        // the public key of an existing private key, to set on a bridge
        "public-key" => Ok(format!(
            "BRIDGE_BISCUIT_PUBLIC_KEY={}\n",
            tokens::public_of(&private()?)?
        )),
        "issue" => {
            let options = Options::read(rest, &[])?;
            options.known(&[
                "user",
                "right",
                "days",
                "read-graph",
                "write-graph",
                "predicate",
                "hide-predicate",
                "limit",
                "rule",
            ])?;
            let wanted = Issue {
                user: options.one("user")?.ok_or("--user is missing")?,
                right: options
                    .one("right")?
                    .ok_or("--right is missing: read or write")?,
                until: options.until(now)?,
                read_graphs: options.all("read-graph"),
                write_graphs: options.all("write-graph"),
                predicates: options.all("predicate"),
                hidden: options.all("hide-predicate"),
                limits: options.limits()?,
                rules: options.all("rule"),
            };
            Ok(format!("{}\n", tokens::issue(&private()?, &wanted)?))
        }
        "attenuate" => {
            let options = Options::read(rest, &["read-only"])?;
            options.known(&[
                "days",
                "close-graph",
                "hide-predicate",
                "limit",
                "instance",
                "rule",
            ])?;
            let narrowing = Narrowing {
                read_only: options.flags.iter().any(|flag| flag == "read-only"),
                until: options.until(now)?,
                closed: options.all("close-graph"),
                hidden: options.all("hide-predicate"),
                limits: options.limits()?,
                instances: options.all("instance"),
                rules: options.all("rule"),
            };
            Ok(format!(
                "{}\n",
                tokens::attenuate(&public()?, &token()?, &narrowing)?
            ))
        }
        "inspect" => {
            let options = Options::read(rest, &[])?;
            options.known(&[])?;
            tokens::describe(&public()?, &token()?)
        }
        // a token given in place of the action is not repeated
        other if option_name(other) => Err(format!("unknown action: {other}. {usage}")),
        _ => Err(format!("unknown action. {usage}")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tokens::{Context, Tokens};

    const NOW: u64 = 1_800_000_000;

    fn call(arguments: &[&str], environment: &[(&str, &str)]) -> Result<String, String> {
        let arguments: Vec<String> = arguments.iter().map(|a| (*a).to_owned()).collect();
        run(
            &arguments,
            |name| {
                environment
                    .iter()
                    .find(|(key, _)| *key == name)
                    .map(|(_, value)| (*value).to_owned())
            },
            NOW,
        )
    }

    fn keys() -> (String, String) {
        let printed = call(&["keys"], &[]).unwrap();
        let value = |name: &str| {
            printed
                .lines()
                .find_map(|line| line.strip_prefix(name))
                .unwrap()
                .to_owned()
        };
        (
            value("BRIDGE_BISCUIT_PRIVATE_KEY="),
            value("BRIDGE_BISCUIT_PUBLIC_KEY="),
        )
    }

    fn reading(now: u64) -> Context {
        Context {
            operation: "read".into(),
            point: "sparql".into(),
            architecture: "oxigraph".into(),
            method: "GET".into(),
            form: Some("select".into()),
            now,
            ..Context::default()
        }
    }

    #[test]
    fn keys_are_made_then_a_token_is_issued_and_accepted_by_the_bridge() {
        let (private, public) = keys();
        assert_eq!(
            call(&["public-key"], &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)]).unwrap(),
            format!("BRIDGE_BISCUIT_PUBLIC_KEY={public}\n")
        );
        let token = call(
            &[
                "issue",
                "--user",
                "alice",
                "--right",
                "read",
                "--days",
                "30",
                "--read-graph",
                "http://example.org/g",
                "--read-graph",
                "default",
                "--hide-predicate",
                "http://example.org/salary",
                "--limit",
                "duration_seconds=20",
            ],
            &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)],
        )
        .unwrap();
        let grant = Tokens::new(&public, "")
            .unwrap()
            .check(token.trim(), &reading(NOW))
            .unwrap();
        assert_eq!(grant.user.as_deref(), Some("alice"));
        assert!(
            grant.reads(Some("http://example.org/g"))
                && grant.reads(None)
                && !grant.reads(Some("http://example.org/other"))
        );
        assert!(!grant.shows("<http://example.org/salary>"));
        assert_eq!(grant.limit("duration_seconds", 300), 20);
        // thirty days, not one more
        let tokens = Tokens::new(&public, "").unwrap();
        assert!(tokens.check(token.trim(), &reading(NOW + 29 * DAY)).is_ok());
        assert!(
            tokens
                .check(token.trim(), &reading(NOW + 30 * DAY))
                .is_err()
        );
    }

    #[test]
    fn the_holder_narrows_and_reads_a_token_with_the_public_key_only() {
        let (private, public) = keys();
        let token = call(
            &["issue", "--user", "bob", "--right", "write"],
            &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)],
        )
        .unwrap();
        let public_only = [
            ("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str()),
            ("BRIDGE_BISCUIT_TOKEN", token.trim()),
        ];
        let narrowed = call(
            &[
                "attenuate",
                "--read-only",
                "--days",
                "1",
                "--close-graph",
                "http://example.org/hr",
                "--rule",
                r#"check if form("select")"#,
            ],
            &public_only,
        )
        .unwrap();
        let tokens = Tokens::new(&public, "").unwrap();
        let grant = tokens.check(narrowed.trim(), &reading(NOW)).unwrap();
        assert!(!grant.reads(Some("http://example.org/hr")));
        assert!(
            tokens
                .check(
                    narrowed.trim(),
                    &Context {
                        operation: "write".into(),
                        ..reading(NOW)
                    }
                )
                .is_err()
        );
        assert!(
            tokens
                .check(
                    narrowed.trim(),
                    &Context {
                        form: Some("construct".into()),
                        ..reading(NOW)
                    }
                )
                .is_err()
        );
        assert!(tokens.check(narrowed.trim(), &reading(NOW + DAY)).is_err());
        // reading a token: its content, and the identifiers that revoke it
        let described = call(
            &["inspect"],
            &[
                ("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str()),
                ("BRIDGE_BISCUIT_TOKEN", narrowed.trim()),
            ],
        )
        .unwrap();
        assert!(
            described.contains(r#"user("bob")"#)
                && described.contains(r#"closed_graph("http://example.org/hr")"#)
        );
        assert!(described.contains("revocation identifiers"));
        assert_eq!(described.lines().last().unwrap().len(), 128);
    }

    /// `attenuate --instance` limits the token to one database, without the private key; `inspect` shows the target.
    #[test]
    fn the_holder_aims_a_token_at_one_instance() {
        let (private, public) = keys();
        let token = call(
            &["issue", "--user", "alice", "--right", "read"],
            &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)],
        )
        .unwrap();
        let public_only = [
            ("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str()),
            ("BRIDGE_BISCUIT_TOKEN", token.trim()),
        ];
        let for_b = call(&["attenuate", "--instance", "triplestore-b"], &public_only).unwrap();
        let on = |name: &str| Tokens::new(&public, "").unwrap().on_instance(name).unwrap();
        assert!(
            on("triplestore-b")
                .check(for_b.trim(), &reading(NOW))
                .is_ok()
        );
        assert!(
            on("triplestore-a")
                .check(for_b.trim(), &reading(NOW))
                .is_err()
        );
        let described = call(
            &["inspect"],
            &[
                ("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str()),
                ("BRIDGE_BISCUIT_TOKEN", for_b.trim()),
            ],
        )
        .unwrap();
        assert!(
            described.contains("targeted instances")
                && described.contains("block 1: triplestore-b"),
            "{described}"
        );
        // a name outside the form is refused, with the expected form
        let refused =
            call(&["attenuate", "--instance", "Triplestore B"], &public_only).unwrap_err();
        assert!(
            refused.contains("is not an instance name") && refused.contains("lower-case"),
            "{refused}"
        );
    }

    #[test]
    fn what_is_missing_or_wrong_is_said_and_the_private_key_never_shown() {
        let (private, public) = keys();
        let with_private = [("BRIDGE_BISCUIT_PRIVATE_KEY", private.as_str())];
        assert_eq!(
            call(&["issue", "--user", "a", "--right", "read"], &[]).unwrap_err(),
            "BRIDGE_BISCUIT_PRIVATE_KEY is missing: issuing needs the private key"
        );
        assert_eq!(
            call(&["issue", "--right", "read"], &with_private).unwrap_err(),
            "--user is missing"
        );
        assert!(
            call(
                &["issue", "--user", "a", "--right", "everything"],
                &with_private
            )
            .unwrap_err()
            .contains("neither read nor write")
        );
        assert!(
            call(
                &[
                    "issue", "--user", "a", "--right", "read", "--days", "tomorrow"
                ],
                &with_private
            )
            .unwrap_err()
            .contains("--days")
        );
        assert!(
            call(
                &[
                    "issue",
                    "--user",
                    "a",
                    "--right",
                    "read",
                    "--limit",
                    "duration_seconds"
                ],
                &with_private
            )
            .unwrap_err()
            .contains("name=value")
        );
        assert!(
            call(
                &[
                    "issue", "--user", "a", "--right", "read", "--limit", "speed=3"
                ],
                &with_private
            )
            .unwrap_err()
            .contains("unknown limit")
        );
        assert_eq!(
            call(
                &[
                    "issue", "--user", "a", "--right", "read", "--colour", "blue"
                ],
                &with_private
            )
            .unwrap_err(),
            "unknown option: --colour"
        );
        assert_eq!(
            call(&["issue", "--user"], &with_private).unwrap_err(),
            "--user expects a value"
        );
        // an option is never taken as the value of the one before it: `--token=…` would end up in the token issued,
        // and the message names neither the next option nor its value
        for next in ["--token=secret-value", "--right", "--"] {
            let refused =
                call(&["issue", "--user", next, "--right", "read"], &with_private).unwrap_err();
            assert_eq!(
                refused,
                "--user expects a value, and the argument at position 2 after the action is an option",
                "{next}"
            );
        }
        assert!(
            call(&["fly"], &[])
                .unwrap_err()
                .starts_with("unknown action")
        );
        assert!(call(&[], &[]).is_err());
        // attenuating does not need the private key, and refuses a token from another issuer
        let (other_private, _) = keys();
        let foreign = call(
            &["issue", "--user", "a", "--right", "read"],
            &[("BRIDGE_BISCUIT_PRIVATE_KEY", &other_private)],
        )
        .unwrap();
        assert!(
            call(
                &["attenuate", "--read-only"],
                &[
                    ("BRIDGE_BISCUIT_PUBLIC_KEY", &public),
                    ("BRIDGE_BISCUIT_TOKEN", foreign.trim())
                ]
            )
            .is_err()
        );
        // A token is never taken from the command line, where the process list and the shell history
        // show it. `--token` is refused, with what to do instead, and nothing is printed
        let token = call(
            &["issue", "--user", "a", "--right", "read"],
            &[("BRIDGE_BISCUIT_PRIVATE_KEY", &private)],
        )
        .unwrap();
        let public_only = [("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str())];
        for action in ["attenuate", "inspect"] {
            assert_eq!(
                call(&[action, "--token", token.trim()], &public_only).unwrap_err(),
                TOKEN_ARGUMENT
            );
            assert_eq!(
                call(&[action], &public_only).unwrap_err(),
                "BRIDGE_BISCUIT_TOKEN is missing: set it to the token to attenuate or read"
            );
        }
        // A token given as a lone argument, glued to `--token=`, as an option value, under another
        // spelling or in place of the action is refused, and no message repeats it
        let token = token.trim();
        let glued = format!("--token={token}");
        let dashed = format!("--{token}");
        for (arguments, refusal) in [
            (vec!["inspect", token], None),
            (vec!["attenuate", glued.as_str()], Some(TOKEN_ARGUMENT)),
            (
                vec!["attenuate", glued.as_str(), "--read-only"],
                Some(TOKEN_ARGUMENT),
            ),
            (vec!["inspect", "--tokens", token], Some(TOKEN_ARGUMENT)),
            (vec!["attenuate", "--read-only", token], None),
            (vec!["attenuate", dashed.as_str(), "x"], None),
            (vec!["attenuate", "--days", token], None),
            (vec!["attenuate", "--limit", token], None),
            (vec![token], None),
        ] {
            let message = call(&arguments, &public_only).unwrap_err();
            assert!(!message.contains(token), "{arguments:?} repeats the token");
            if let Some(refusal) = refusal {
                assert_eq!(message, refusal, "{arguments:?}");
            }
        }
        assert_eq!(
            call(&["inspect", "loose"], &public_only).unwrap_err(),
            "unexpected argument at position 1 after the action: options start with --"
        );
        // A token given by mistake as the value of any option, with everything else the command needs set: refused,
        // naming the option and its rank, never the value
        let limit = format!("{token}=1");
        let issuing = ["issue", "--user", "a", "--right", "read"];
        for (option, value) in [
            ("--right", token),
            ("--read-graph", token),
            ("--write-graph", token),
            ("--predicate", token),
            ("--hide-predicate", token),
            ("--limit", limit.as_str()),
            ("--rule", token),
        ] {
            let mut arguments: Vec<&str> = if option == "--right" {
                vec!["issue", "--user", "a"]
            } else {
                issuing.to_vec()
            };
            arguments.extend([option, value]);
            let message = call(&arguments, &with_private).unwrap_err();
            assert!(
                !message.contains(token) && message.starts_with(option),
                "{option}: {message}"
            );
        }
        let holding = [
            ("BRIDGE_BISCUIT_PUBLIC_KEY", public.as_str()),
            ("BRIDGE_BISCUIT_TOKEN", token),
        ];
        let secret = "Z".repeat(200);
        let limit = format!("{secret}=1");
        for (option, value) in [
            ("--close-graph", secret.as_str()),
            ("--hide-predicate", secret.as_str()),
            ("--instance", secret.as_str()),
            ("--limit", limit.as_str()),
            ("--rule", secret.as_str()),
        ] {
            let message = call(&["attenuate", option, value], &holding).unwrap_err();
            assert!(
                !message.contains(&secret) && message.starts_with(option),
                "{option}: {message}"
            );
        }
        // no error message repeats the private key
        for arguments in [
            &["issue", "--right", "read"][..],
            &["issue", "--user", "a", "--right", "everything"],
        ] {
            assert!(
                !call(arguments, &with_private)
                    .unwrap_err()
                    .contains(&private)
            );
        }
    }
}
