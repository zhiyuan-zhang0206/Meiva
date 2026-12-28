//! Minimal synchronous HTTP/1.1 client for the services of this machine.
//! Zero TLS, zero DNS, zero proxy env vars, zero redirects.

use std::fmt::Write as _;
use std::io::{BufRead, BufReader, ErrorKind, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::time::Duration;

pub const DEFAULT_TIMEOUT: Duration = Duration::from_secs(10);
const MAX_RESPONSE_BYTES: usize = 64 * 1024 * 1024;
const MAX_LINE_BYTES: usize = 64 * 1024;
const MAX_HEADER_COUNT: usize = 256;
const MAX_TRAILER_BYTES: usize = 64 * 1024;

#[derive(Debug)]
pub struct HttpResponse {
    pub status: u16,
    pub body: Vec<u8>,
}

impl HttpResponse {
    pub fn is_success(&self) -> bool {
        (200..300).contains(&self.status)
    }
}

#[derive(Debug)]
pub enum HttpError {
    Timeout,
    Unreachable,
    Protocol(String),
}

impl HttpError {
    pub fn display(&self, timeout: Duration) -> String {
        match self {
            Self::Timeout => format!("host did not answer in time ({} s)", timeout.as_secs_f64()),
            Self::Unreachable => "host is unreachable".to_string(),
            Self::Protocol(msg) => format!("invalid host HTTP response: {msg}"),
        }
    }
}

pub fn percent_encode(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    for byte in input.bytes() {
        if byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_' | b'.' | b'~') {
            out.push(byte as char);
        } else {
            let _ = write!(&mut out, "%{byte:02X}");
        }
    }
    out
}

fn is_timeout(err: &std::io::Error) -> bool {
    matches!(err.kind(), ErrorKind::TimedOut | ErrorKind::WouldBlock)
}

fn read_error(err: std::io::Error) -> HttpError {
    if is_timeout(&err) {
        HttpError::Timeout
    } else {
        HttpError::Protocol(err.to_string())
    }
}

fn read_bounded_crlf_line(reader: &mut impl BufRead, max_len: usize) -> Result<Vec<u8>, HttpError> {
    let mut line = Vec::new();
    loop {
        let available = match reader.fill_buf() {
            // Linux ends a read that has a timeout when the process is stopped and continued.
            Err(e) if e.kind() == ErrorKind::Interrupted => continue,
            filled => filled.map_err(read_error)?,
        };
        if available.is_empty() {
            return Err(HttpError::Protocol(
                "unexpected EOF before CRLF".to_string(),
            ));
        }
        if let Some(pos) = available.iter().position(|&b| b == b'\n') {
            let take = pos + 1;
            if line.len().saturating_add(take) > max_len {
                return Err(HttpError::Protocol("HTTP line exceeded limit".to_string()));
            }
            line.extend_from_slice(&available[..take]);
            reader.consume(take);
            if line.len() < 2 || line[line.len() - 2] != b'\r' {
                return Err(HttpError::Protocol(
                    "HTTP line missing CRLF terminator".to_string(),
                ));
            }
            line.truncate(line.len() - 2);
            return Ok(line);
        }
        let take = available.len();
        if line.len().saturating_add(take) > max_len {
            return Err(HttpError::Protocol("HTTP line exceeded limit".to_string()));
        }
        line.extend_from_slice(available);
        reader.consume(take);
    }
}

fn parse_chunk_size(line: &[u8]) -> Result<u64, HttpError> {
    let size_and_ws = line.split(|&b| b == b';').next().unwrap_or(&[]);
    let size_bytes = size_and_ws
        .iter()
        .rposition(|&b| b != b' ' && b != b'\t')
        .map_or(&[][..], |idx| &size_and_ws[..=idx]);
    if size_bytes.is_empty() || !size_bytes.iter().all(u8::is_ascii_hexdigit) {
        return Err(HttpError::Protocol(format!(
            "bad chunk size: {:?}",
            String::from_utf8_lossy(size_bytes)
        )));
    }
    let hex = std::str::from_utf8(size_bytes)
        .map_err(|_| HttpError::Protocol("non-UTF-8 chunk size".to_string()))?;
    u64::from_str_radix(hex, 16)
        .map_err(|_| HttpError::Protocol(format!("chunk size overflow: {hex:?}")))
}

fn parse_strict_content_length(raw: &str) -> Result<usize, HttpError> {
    if raw.is_empty() || !raw.bytes().all(|b| b.is_ascii_digit()) {
        return Err(HttpError::Protocol(format!(
            "invalid Content-Length: {raw:?}"
        )));
    }
    raw.parse::<usize>()
        .map_err(|_| HttpError::Protocol(format!("Content-Length overflow: {raw:?}")))
}

fn read_chunked_body(reader: &mut impl BufRead) -> Result<Vec<u8>, HttpError> {
    let mut out = Vec::new();
    loop {
        let line = read_bounded_crlf_line(reader, MAX_LINE_BYTES)?;
        let chunk_len_u64 = parse_chunk_size(&line)?;
        if chunk_len_u64 == 0 {
            let mut trailer_lines = 0usize;
            let mut trailer_bytes = 0usize;
            loop {
                let trailer = read_bounded_crlf_line(reader, MAX_LINE_BYTES)?;
                if trailer.is_empty() {
                    break;
                }
                trailer_lines += 1;
                trailer_bytes = trailer_bytes.saturating_add(trailer.len() + 2);
                if trailer_lines > MAX_HEADER_COUNT || trailer_bytes > MAX_TRAILER_BYTES {
                    return Err(HttpError::Protocol(
                        "HTTP chunk trailers exceeded limit".to_string(),
                    ));
                }
            }
            break;
        }
        let remaining = (MAX_RESPONSE_BYTES.saturating_sub(out.len())) as u64;
        if chunk_len_u64 > remaining {
            return Err(HttpError::Protocol(
                "response body exceeded limit".to_string(),
            ));
        }
        let chunk_len = chunk_len_u64 as usize;
        let start = out.len();
        out.resize(start + chunk_len, 0);
        reader.read_exact(&mut out[start..]).map_err(read_error)?;
        let mut crlf = [0u8; 2];
        reader.read_exact(&mut crlf).map_err(read_error)?;
        if &crlf != b"\r\n" {
            return Err(HttpError::Protocol("missing CRLF after chunk".to_string()));
        }
    }
    Ok(out)
}

fn read_response_from(reader: &mut impl BufRead) -> Result<HttpResponse, HttpError> {
    let status_bytes = read_bounded_crlf_line(reader, MAX_LINE_BYTES).map_err(|e| match e {
        HttpError::Protocol(msg) if msg.contains("unexpected EOF") => {
            HttpError::Protocol("empty HTTP response".to_string())
        }
        other => other,
    })?;
    let status_line = std::str::from_utf8(&status_bytes)
        .map_err(|_| HttpError::Protocol("non-UTF-8 status line".to_string()))?;
    let mut parts = status_line.split_whitespace();
    let version = parts
        .next()
        .ok_or_else(|| HttpError::Protocol("missing HTTP version".to_string()))?;
    if !matches!(version, "HTTP/1.0" | "HTTP/1.1") {
        return Err(HttpError::Protocol(format!(
            "unsupported HTTP version: {version:?}"
        )));
    }
    let status_str = parts
        .next()
        .ok_or_else(|| HttpError::Protocol("missing HTTP status".to_string()))?;
    if status_str.len() != 3 || !status_str.bytes().all(|b| b.is_ascii_digit()) {
        return Err(HttpError::Protocol(format!(
            "invalid status line: {status_line:?}"
        )));
    }
    let status: u16 = status_str
        .parse()
        .map_err(|_| HttpError::Protocol(format!("invalid status line: {status_line:?}")))?;
    if !(100..=599).contains(&status) {
        return Err(HttpError::Protocol(format!(
            "status code out of range: {status}"
        )));
    }

    let mut content_length: Option<usize> = None;
    let mut is_chunked = false;
    let mut header_count = 0usize;
    loop {
        let header_bytes = read_bounded_crlf_line(reader, MAX_LINE_BYTES)?;
        if header_bytes.is_empty() {
            break;
        }
        header_count += 1;
        if header_count > MAX_HEADER_COUNT {
            return Err(HttpError::Protocol(
                "too many HTTP response headers".to_string(),
            ));
        }
        if let Ok(header_line) = std::str::from_utf8(&header_bytes) {
            if let Some((name, value)) = header_line.split_once(':') {
                let key = name
                    .trim_matches(|c| c == ' ' || c == '\t')
                    .to_ascii_lowercase();
                let val = value.trim_matches(|c| c == ' ' || c == '\t');
                if key == "content-length" {
                    if content_length.is_some() {
                        return Err(HttpError::Protocol(
                            "duplicate Content-Length header".to_string(),
                        ));
                    }
                    content_length = Some(parse_strict_content_length(val)?);
                } else if key == "transfer-encoding" {
                    if is_chunked || !val.eq_ignore_ascii_case("chunked") {
                        return Err(HttpError::Protocol(format!(
                            "unsupported Transfer-Encoding: {val:?}"
                        )));
                    }
                    is_chunked = true;
                }
            }
        }
    }
    if is_chunked && content_length.is_some() {
        return Err(HttpError::Protocol(
            "conflicting Content-Length and Transfer-Encoding headers".to_string(),
        ));
    }

    let body = if is_chunked {
        read_chunked_body(reader)?
    } else if let Some(len) = content_length {
        if len > MAX_RESPONSE_BYTES {
            return Err(HttpError::Protocol(
                "response body exceeded limit".to_string(),
            ));
        }
        let mut buf = vec![0u8; len];
        reader.read_exact(&mut buf).map_err(read_error)?;
        buf
    } else {
        let mut buf = Vec::new();
        reader
            .by_ref()
            .take((MAX_RESPONSE_BYTES + 1) as u64)
            .read_to_end(&mut buf)
            .map_err(read_error)?;
        if buf.len() > MAX_RESPONSE_BYTES {
            return Err(HttpError::Protocol(
                "response body exceeded limit".to_string(),
            ));
        }
        buf
    };
    Ok(HttpResponse { status, body })
}

fn read_response(stream: TcpStream) -> Result<HttpResponse, HttpError> {
    let mut reader = BufReader::new(stream);
    read_response_from(&mut reader)
}

pub fn send_request(
    addr: SocketAddr,
    method: &str,
    path_and_query: &str,
    bearer_token: Option<&str>,
    json_body: Option<&[u8]>,
    timeout: Duration,
) -> Result<HttpResponse, HttpError> {
    let mut stream = TcpStream::connect_timeout(&addr, timeout).map_err(|e| {
        if is_timeout(&e) {
            HttpError::Timeout
        } else {
            HttpError::Unreachable
        }
    })?;
    stream
        .set_read_timeout(Some(timeout))
        .map_err(|_| HttpError::Unreachable)?;
    stream
        .set_write_timeout(Some(timeout))
        .map_err(|_| HttpError::Unreachable)?;

    let mut head =
        format!("{method} {path_and_query} HTTP/1.1\r\nHost: {addr}\r\nConnection: close\r\n");
    if let Some(token) = bearer_token {
        let _ = write!(&mut head, "Authorization: Bearer {token}\r\n");
    }
    if let Some(body) = json_body {
        let _ = write!(
            &mut head,
            "Content-Type: application/json\r\nContent-Length: {}\r\n",
            body.len()
        );
    }
    head.push_str("\r\n");
    let mut request = head.into_bytes();
    request.extend_from_slice(json_body.unwrap_or_default());
    match stream.write_all(&request) {
        Ok(()) => read_response(stream),
        Err(e) if is_timeout(&e) => Err(HttpError::Timeout),
        // A server may refuse a request before it has read all of it, and close: its answer
        // says why.
        Err(_) => read_response(stream).map_err(|_| HttpError::Unreachable),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[test]
    fn decodes_chunked_encoding_with_extensions_and_trailers() {
        let raw = b"5;ext=1\r\nhello\r\n6\r\n world\r\n0\r\nX-Trailer: 1\r\n\r\n";
        let mut cursor = Cursor::new(raw);
        let decoded = read_chunked_body(&mut cursor).unwrap();
        assert_eq!(decoded, b"hello world");
    }

    #[test]
    fn percent_encodes_query_values() {
        assert_eq!(percent_encode("a b/c&d=1"), "a%20b%2Fc%26d%3D1");
    }

    #[test]
    fn rejects_malformed_chunked_and_header_smuggling() {
        for bad in [
            &b"+5\r\nhello\r\n0\r\n\r\n"[..],
            &b"-1\r\n\r\n0\r\n\r\n"[..],
            &b" 5\r\nhello\r\n0\r\n\r\n"[..],
            &b"0x5\r\nhello\r\n0\r\n\r\n"[..],
            &b"5\nhello\r\n0\r\n\r\n"[..],
            &b"5\r\nhello\n0\r\n\r\n"[..],
            &b"5\r\nhell\r\n0\r\n\r\n"[..],
            &b"0\r\n"[..],
            &b"0\r\nX-Trailer: 1\r\n"[..],
            &b"ffffffffffffffff\r\n"[..],
            &b"ffffffffffffffffffffffff\r\n"[..],
            &b"zzzz\r\n"[..],
            &b"\r\n"[..],
        ] {
            let mut cur = Cursor::new(bad);
            assert!(
                read_chunked_body(&mut cur).is_err(),
                "expected error for {:?}",
                String::from_utf8_lossy(bad)
            );
        }

        for bad_resp in [
            &b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\nx"[..],
            &b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n"[..],
            &b"HTTP/1.1 200 OK\r\nContent-Length: -1\r\n\r\n"[..],
            &b"HTTP/1.1 200 OK\r\nContent-Length: +5\r\n\r\nhello"[..],
            &b"HTTP/1.1 200 OK\r\nContent-Length: abc\r\n\r\n"[..],
            &b"HTTP/1.1 200 OK\r\nTransfer-Encoding: not-chunked\r\n\r\n"[..],
            &b"HTTP/1.1 999 BAD\r\nContent-Length: 0\r\n\r\n"[..],
            &b"HTTP/1.1 200 OK\r\n\r\n"[..], // wait handled below
        ] {
            let mut cur = Cursor::new(bad_resp);
            let res = read_response_from(&mut cur);
            if bad_resp.starts_with(b"HTTP/1.1 200 OK\r\n\r\n") {
                assert!(res.is_ok());
            } else {
                assert!(res.is_err(), "expected error for {:?}", String::from_utf8_lossy(bad_resp));
            }
        }
        // Oversized header line without CRLF must fail boundedly.
        let huge = vec![b'A'; MAX_LINE_BYTES + 16];
        assert!(read_response_from(&mut Cursor::new(huge)).is_err());
    }

    #[test]
    fn refuses_answers_that_are_cut_or_over_a_limit() {
        let chunked = "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n";
        for (answer, reason) in [
            (
                "HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhell".into(),
                "buffer",
            ),
            (format!("{chunked}5\r\nhell"), "buffer"),
            (format!("{chunked}5\r\nhello\r\n"), "unexpected EOF"),
            (format!("{chunked}4000001\r\n"), "body exceeded limit"),
            (
                "HTTP/1.1 200 OK\r\nContent-Length: 67108865\r\n\r\n".into(),
                "body exceeded limit",
            ),
            (
                format!("HTTP/1.1 200 OK\r\n{}\r\n", "A: b\r\n".repeat(257)),
                "too many HTTP response headers",
            ),
            ("HTTP/1.1 20 OK\r\n\r\n".into(), "invalid status line"),
            ("HTTP/1.1\r\n\r\n".into(), "missing HTTP status"),
            ("HTTP/2 200\r\n\r\n".into(), "unsupported HTTP version"),
            (String::new(), "empty HTTP response"),
        ] {
            match read_response_from(&mut Cursor::new(&answer)) {
                Err(HttpError::Protocol(said)) => assert!(said.contains(reason), "{said}"),
                other => panic!("{answer:?} gave {other:?}"),
            }
        }
        let no_reason_phrase = read_response_from(&mut Cursor::new("HTTP/1.0 204\r\n\r\n"));
        assert_eq!(no_reason_phrase.unwrap().status, 204);
    }

    /// Ends every second read as a stopped and continued process sees it.
    struct Interrupted<R> {
        inner: R,
        interrupt: bool,
    }

    impl<R: Read> Read for Interrupted<R> {
        fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
            self.interrupt = !self.interrupt;
            if self.interrupt {
                return Err(ErrorKind::Interrupted.into());
            }
            self.inner.read(buf)
        }
    }

    #[test]
    fn an_interrupted_read_goes_on() {
        let chunked = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\n\r\n";
        for answer in [
            &chunked[..],
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok",
            b"HTTP/1.1 200 OK\r\n\r\nok",
        ] {
            // A small buffer makes the lines span several reads.
            let reader = Interrupted {
                inner: Cursor::new(answer),
                interrupt: false,
            };
            let response = read_response_from(&mut BufReader::with_capacity(3, reader)).unwrap();
            assert_eq!(response.body, b"ok");
        }
    }

    #[test]
    fn the_answer_to_a_request_that_was_not_read_to_the_end_is_used() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let _ = stream.read(&mut [0; 16]).unwrap();
            stream
                .write_all(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 2\r\n\r\n{}")
                .unwrap();
        });
        // More than the socket buffers hold, so the write is still going on when the server closes.
        let body = vec![b'x'; 32 << 20];
        // As under `main`, where a broken connection must not end the process.
        // Safety: the default action is always a valid one, and so is what was there before.
        let before = unsafe { libc::signal(libc::SIGPIPE, libc::SIG_DFL) };
        let response = send_request(addr, "POST", "/", None, Some(&body), DEFAULT_TIMEOUT);
        unsafe { libc::signal(libc::SIGPIPE, before) };
        server.join().unwrap();
        let response = response.unwrap();
        assert_eq!((response.status, &response.body[..]), (401, &b"{}"[..]));
        assert!(!response.is_success());
    }

    mod proptests {
        use super::*;
        use proptest::prelude::*;

        struct OneByteReader<'a> {
            data: &'a [u8],
            pos: usize,
        }
        impl Read for OneByteReader<'_> {
            fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
                if self.pos >= self.data.len() || buf.is_empty() {
                    return Ok(0);
                }
                buf[0] = self.data[self.pos];
                self.pos += 1;
                Ok(1)
            }
        }

        proptest! {
            #![proptest_config(ProptestConfig::with_cases(256))]

            #[test]
            fn arbitrary_chunked_bytes_never_panic(raw in prop::collection::vec(any::<u8>(), 0..512)) {
                let mut reader = std::io::BufReader::new(OneByteReader { data: &raw, pos: 0 });
                let _ = read_chunked_body(&mut reader);
            }

            #[test]
            fn valid_chunks_roundtrip_across_one_byte_reads(
                chunks in prop::collection::vec(prop::collection::vec(any::<u8>(), 0..64), 0..10),
                upper_hex in any::<bool>(),
                with_ext in any::<bool>(),
                with_trailer in any::<bool>(),
            ) {
                let mut wire = Vec::new();
                let mut expected = Vec::new();
                for chunk in chunks {
                    if chunk.is_empty() {
                        continue;
                    }
                    let sz = if upper_hex {
                        format!("{:X}", chunk.len())
                    } else {
                        format!("{:x}", chunk.len())
                    };
                    wire.extend_from_slice(sz.as_bytes());
                    if with_ext {
                        wire.extend_from_slice(b";ext=1");
                    }
                    wire.extend_from_slice(b"\r\n");
                    wire.extend_from_slice(&chunk);
                    wire.extend_from_slice(b"\r\n");
                    expected.extend_from_slice(&chunk);
                }
                wire.extend_from_slice(b"0");
                if with_ext {
                    wire.extend_from_slice(b";last=true");
                }
                wire.extend_from_slice(b"\r\n");
                if with_trailer {
                    wire.extend_from_slice(b"X-Trailer: val\r\n");
                }
                wire.extend_from_slice(b"\r\n");

                let mut reader = std::io::BufReader::new(OneByteReader { data: &wire, pos: 0 });
                let decoded = read_chunked_body(&mut reader).unwrap();
                prop_assert_eq!(decoded, expected);
            }
        }
    }
}
