//! The HTTP client of the integration tests, built on ureq 3. A 4xx or 5xx status comes back as `Error::Status`,
//! response included: the tests read the status, the headers and the text of a refusal.
#![allow(dead_code)]

use std::sync::OnceLock;
use std::time::Duration;
use ureq::http;

/// The longest a test waits for one step: a condition to hold (`until`), a response, a read. It stays below the
/// nextest timeout of the profile that runs the test (.config/nextest.toml), whatever the build: 30 s under the
/// default profile; under the debug profile 90 s, or 60 s for the shortest override. A step that never happens
/// then fails with its own message ("never happened: …"), not with a silent timeout of the whole test. nextest
/// gives the profile in NEXTEST_PROFILE; without it (cargo test), the default bound. A test whose single step lasts
/// longer by design (a 30 s cut-off) has its own bound, written next to it, below its own timeout.
pub fn patience() -> Duration {
    match std::env::var("NEXTEST_PROFILE").as_deref() {
        Ok("debug") => Duration::from_secs(50),
        _ => Duration::from_secs(25),
    }
}

pub fn get(url: &str) -> Request {
    request("GET", url)
}

pub fn post(url: &str) -> Request {
    request("POST", url)
}

pub fn put(url: &str) -> Request {
    request("PUT", url)
}

pub fn delete(url: &str) -> Request {
    request("DELETE", url)
}

pub fn request(method: &str, url: &str) -> Request {
    Request {
        method: method.to_owned(),
        url: url.to_owned(),
        headers: Vec::new(),
        query: Vec::new(),
        timeout: None,
    }
}

/// The shared client: five redirects, no proxy read from the environment. The connection
/// and the whole request take `patience()` at most.
fn agent() -> &'static ureq::Agent {
    static AGENT: OnceLock<ureq::Agent> = OnceLock::new();
    AGENT.get_or_init(|| {
        ureq::Agent::config_builder()
            .http_status_as_error(false)
            .timeout_connect(Some(patience()))
            .max_redirects(5)
            .proxy(None)
            .build()
            .into()
    })
}

pub struct Request {
    method: String,
    url: String,
    headers: Vec<(String, String)>,
    query: Vec<(String, String)>,
    timeout: Option<Duration>,
}

// `Error::Status` carries the whole response: boxing it would change every test that reads a refusal, for nothing.
#[allow(clippy::result_large_err)]
impl Request {
    pub fn set(mut self, name: &str, value: &str) -> Self {
        self.headers.push((name.to_owned(), value.to_owned()));
        self
    }

    /// Maximum duration of the whole call, reading the response included.
    pub fn timeout(mut self, time: Duration) -> Self {
        self.timeout = Some(time);
        self
    }

    pub fn query(mut self, name: &str, value: &str) -> Self {
        self.query.push((name.to_owned(), value.to_owned()));
        self
    }

    pub fn call(self) -> Result<Response, Error> {
        self.send_bytes(&[])
    }

    pub fn send_string(self, body: &str) -> Result<Response, Error> {
        self.send_bytes(body.as_bytes())
    }

    /// A form, encoded and announced as `application/x-www-form-urlencoded`.
    pub fn send_form(self, pairs: &[(&str, &str)]) -> Result<Response, Error> {
        let body = form_urlencoded::Serializer::new(String::new())
            .extend_pairs(pairs)
            .finish();
        self.set("Content-Type", "application/x-www-form-urlencoded")
            .send_string(&body)
    }

    pub fn send_bytes(self, body: &[u8]) -> Result<Response, Error> {
        let mut url = self.url;
        if !self.query.is_empty() {
            url.push(if url.contains('?') { '&' } else { '?' });
            url.push_str(
                &form_urlencoded::Serializer::new(String::new())
                    .extend_pairs(&self.query)
                    .finish(),
            );
        }
        let mut builder = http::Request::builder()
            .method(self.method.as_str())
            .uri(url);
        for (name, value) in &self.headers {
            builder = builder.header(name, value);
        }
        let answer = if body.is_empty() && !matches!(self.method.as_str(), "POST" | "PUT" | "PATCH")
        {
            run(builder.body(()), self.timeout)
        } else {
            run(builder.body(body.to_vec()), self.timeout)
        }?;
        let status = answer.status().as_u16();
        let answer = Response(answer);
        if status >= 400 {
            Err(Error::Status(status, answer))
        } else {
            Ok(answer)
        }
    }
}

// the error of `Request` (see there)
#[allow(clippy::result_large_err)]
fn run<S: ureq::AsSendBody>(
    request: Result<http::Request<S>, http::Error>,
    timeout: Option<Duration>,
) -> Result<http::Response<ureq::Body>, Error> {
    let request = request.map_err(|e| Error::Transport(ureq::Error::Http(e)))?;
    let request = agent()
        .configure_request(request)
        // without its own timeout, a request waits `patience()` at most: a bridge that never answers fails the test
        // with the error of the request, not with the silent timeout of the whole test
        .timeout_global(Some(timeout.unwrap_or_else(patience)))
        .build();
    agent().run(request).map_err(Error::Transport)
}

#[derive(Debug)]
pub struct Response(http::Response<ureq::Body>);

impl Response {
    pub fn status(&self) -> u16 {
        self.0.status().as_u16()
    }

    /// The first value of the header, if it reads as text.
    pub fn header(&self, name: &str) -> Option<&str> {
        self.0
            .headers()
            .get(name)
            .and_then(|value| value.to_str().ok())
    }

    /// The text of the response, 10 MB at most.
    pub fn into_string(self) -> std::io::Result<String> {
        self.0
            .into_body()
            .with_config()
            .limit(10 << 20)
            .read_to_string()
            .map_err(std::io::Error::other)
    }

    pub fn into_reader(self) -> impl std::io::Read + Send + 'static {
        self.0.into_body().into_reader()
    }
}

#[derive(Debug)]
pub enum Error {
    /// A 4xx or 5xx response.
    Status(u16, Response),
    /// No response: connection, timeout, protocol.
    Transport(ureq::Error),
}

impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Error::Status(status, _) => write!(f, "status {status}"),
            Error::Transport(e) => write!(f, "{e}"),
        }
    }
}

impl std::error::Error for Error {}
