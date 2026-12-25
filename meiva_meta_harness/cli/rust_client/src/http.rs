//! Minimal synchronous loopback HTTP/1.1 client (`127.0.0.1` only).
//! Zero TLS, zero DNS, zero proxy env vars, zero redirects.

use std::fmt::Write as _;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{Ipv4Addr, SocketAddr, SocketAddrV4, TcpStream};
use std::time::Duration;

pub const DEFAULT_TIMEOUT: Duration = Duration::from_secs(10);
const MAX_RESPONSE_BYTES: usize = 64 * 1024 * 1024;

#[derive(Debug)]
pub struct HttpResponse {
    pub status: u16,
    pub body: Vec<u8>,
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
    matches!(
        err.kind(),
        std::io::ErrorKind::TimedOut | std::io::ErrorKind::WouldBlock
    )
}

fn read_chunked_body(reader: &mut impl BufRead) -> Result<Vec<u8>, HttpError> {
    let mut out = Vec::new();
    let mut line = String::new();
    loop {
        line.clear();
        let n = reader.read_line(&mut line).map_err(|e| {
            if is_timeout(&e) {
                HttpError::Timeout
            } else {
                HttpError::Protocol(e.to_string())
            }
        })?;
        if n == 0 {
            return Err(HttpError::Protocol(
                "unexpected EOF in chunk size".to_string(),
            ));
        }
        let size_token = line.split(';').next().unwrap_or("").trim();
        let chunk_len = usize::from_str_radix(size_token, 16)
            .map_err(|_| HttpError::Protocol(format!("bad chunk size: {size_token:?}")))?;
        if chunk_len == 0 {
            // Drain optional trailer lines until blank line.
            loop {
                line.clear();
                let tn = reader.read_line(&mut line).map_err(|e| {
                    if is_timeout(&e) {
                        HttpError::Timeout
                    } else {
                        HttpError::Protocol(e.to_string())
                    }
                })?;
                if tn == 0 || line == "\r\n" || line == "\n" {
                    break;
                }
            }
            break;
        }
        if out.len().saturating_add(chunk_len) > MAX_RESPONSE_BYTES {
            return Err(HttpError::Protocol(
                "response body exceeded limit".to_string(),
            ));
        }
        let start = out.len();
        out.resize(start + chunk_len, 0);
        reader.read_exact(&mut out[start..]).map_err(|e| {
            if is_timeout(&e) {
                HttpError::Timeout
            } else {
                HttpError::Protocol(e.to_string())
            }
        })?;
        let mut crlf = [0u8; 2];
        reader.read_exact(&mut crlf).map_err(|e| {
            if is_timeout(&e) {
                HttpError::Timeout
            } else {
                HttpError::Protocol(e.to_string())
            }
        })?;
        if &crlf != b"\r\n" {
            return Err(HttpError::Protocol("missing CRLF after chunk".to_string()));
        }
    }
    Ok(out)
}

fn read_response(stream: TcpStream) -> Result<HttpResponse, HttpError> {
    let mut reader = BufReader::new(stream);
    let mut status_line = String::new();
    let n = reader.read_line(&mut status_line).map_err(|e| {
        if is_timeout(&e) {
            HttpError::Timeout
        } else {
            HttpError::Unreachable
        }
    })?;
    if n == 0 {
        return Err(HttpError::Protocol("empty HTTP response".to_string()));
    }
    let mut parts = status_line.split_whitespace();
    let _version = parts
        .next()
        .ok_or_else(|| HttpError::Protocol("missing HTTP version".to_string()))?;
    let status: u16 = parts
        .next()
        .ok_or_else(|| HttpError::Protocol("missing HTTP status".to_string()))?
        .parse()
        .map_err(|_| HttpError::Protocol(format!("invalid status line: {status_line:?}")))?;

    let mut content_length: Option<usize> = None;
    let mut is_chunked = false;
    let mut header_line = String::new();
    loop {
        header_line.clear();
        let hn = reader.read_line(&mut header_line).map_err(|e| {
            if is_timeout(&e) {
                HttpError::Timeout
            } else {
                HttpError::Protocol(e.to_string())
            }
        })?;
        if hn == 0 || header_line == "\r\n" || header_line == "\n" {
            break;
        }
        if let Some((name, value)) = header_line.split_once(':') {
            let key = name.trim().to_ascii_lowercase();
            let val = value.trim();
            if key == "content-length" {
                content_length = val.parse::<usize>().ok();
            } else if key == "transfer-encoding" && val.to_ascii_lowercase().contains("chunked") {
                is_chunked = true;
            }
        }
    }

    let body = if is_chunked {
        read_chunked_body(&mut reader)?
    } else if let Some(len) = content_length {
        if len > MAX_RESPONSE_BYTES {
            return Err(HttpError::Protocol(
                "response body exceeded limit".to_string(),
            ));
        }
        let mut buf = vec![0u8; len];
        reader.read_exact(&mut buf).map_err(|e| {
            if is_timeout(&e) {
                HttpError::Timeout
            } else {
                HttpError::Protocol(e.to_string())
            }
        })?;
        buf
    } else {
        let mut buf = Vec::new();
        reader
            .by_ref()
            .take((MAX_RESPONSE_BYTES + 1) as u64)
            .read_to_end(&mut buf)
            .map_err(|e| {
                if is_timeout(&e) {
                    HttpError::Timeout
                } else {
                    HttpError::Protocol(e.to_string())
                }
            })?;
        if buf.len() > MAX_RESPONSE_BYTES {
            return Err(HttpError::Protocol(
                "response body exceeded limit".to_string(),
            ));
        }
        buf
    };
    Ok(HttpResponse { status, body })
}

pub fn loopback_request(
    port: u16,
    method: &str,
    path_and_query: &str,
    bearer_token: Option<&str>,
    json_body: Option<&[u8]>,
    timeout: Duration,
) -> Result<HttpResponse, HttpError> {
    let addr = SocketAddr::V4(SocketAddrV4::new(Ipv4Addr::LOCALHOST, port));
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

    let mut req = format!(
        "{method} {path_and_query} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n"
    );
    if let Some(token) = bearer_token {
        let _ = write!(&mut req, "Authorization: Bearer {token}\r\n");
    }
    if let Some(body) = json_body {
        let _ = write!(
            &mut req,
            "Content-Type: application/json\r\nContent-Length: {}\r\n",
            body.len()
        );
    }
    req.push_str("\r\n");
    stream.write_all(req.as_bytes()).map_err(|e| {
        if is_timeout(&e) {
            HttpError::Timeout
        } else {
            HttpError::Unreachable
        }
    })?;
    if let Some(body) = json_body {
        stream.write_all(body).map_err(|e| {
            if is_timeout(&e) {
                HttpError::Timeout
            } else {
                HttpError::Unreachable
            }
        })?;
    }
    read_response(stream)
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
}
