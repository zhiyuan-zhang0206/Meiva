//! Minimal loopback HTTP/1.1 client with zero TLS/proxy dependencies.

use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{IpAddr, Ipv4Addr, SocketAddr, TcpStream};
use std::time::Duration;

const MAX_RESPONSE_BYTES: usize = 1024 * 1024;
const MAX_LINE_BYTES: usize = 64 * 1024;
const MAX_HEADER_COUNT: usize = 256;
const MAX_TRAILER_BYTES: usize = 64 * 1024;

#[derive(Debug, Clone)]
pub struct HttpResponse {
    pub status: u16,
    pub body: Vec<u8>,
}

fn connect_loopback(port: u16, timeout: Duration) -> io::Result<TcpStream> {
    let addr = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), port);
    let stream = TcpStream::connect_timeout(&addr, timeout)?;
    stream.set_read_timeout(Some(timeout))?;
    stream.set_write_timeout(Some(timeout))?;
    Ok(stream)
}

fn read_bounded_crlf_line<R: BufRead>(reader: &mut R, max_len: usize) -> io::Result<Vec<u8>> {
    let mut line = Vec::new();
    loop {
        let available = reader.fill_buf()?;
        if available.is_empty() {
            return Err(io::Error::new(
                io::ErrorKind::UnexpectedEof,
                "truncated HTTP line before CRLF",
            ));
        }
        if let Some(pos) = available.iter().position(|&b| b == b'\n') {
            let take = pos + 1;
            if line.len().saturating_add(take) > max_len {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "HTTP line exceeds limit",
                ));
            }
            line.extend_from_slice(&available[..take]);
            reader.consume(take);
            if line.len() < 2 || line[line.len() - 2] != b'\r' {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "HTTP line missing CRLF terminator",
                ));
            }
            line.truncate(line.len() - 2);
            return Ok(line);
        }
        let take = available.len();
        if line.len().saturating_add(take) > max_len {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "HTTP line exceeds limit",
            ));
        }
        line.extend_from_slice(available);
        reader.consume(take);
    }
}

fn read_bounded_to_end<R: Read>(reader: &mut R, limit: usize) -> io::Result<Vec<u8>> {
    let mut out = Vec::new();
    let mut buf = [0u8; 8192];
    loop {
        let n = reader.read(&mut buf)?;
        if n == 0 {
            break;
        }
        if out.len().saturating_add(n) > limit {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "HTTP response exceeds size limit",
            ));
        }
        out.extend_from_slice(&buf[..n]);
    }
    Ok(out)
}

fn parse_chunk_size(line: &[u8]) -> io::Result<u64> {
    let size_and_ws = line.split(|&b| b == b';').next().unwrap_or(&[]);
    let size_bytes = size_and_ws
        .iter()
        .rposition(|&b| b != b' ' && b != b'\t')
        .map_or(&[][..], |idx| &size_and_ws[..=idx]);
    if size_bytes.is_empty() || !size_bytes.iter().all(u8::is_ascii_hexdigit) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid chunk size header",
        ));
    }
    let hex = std::str::from_utf8(size_bytes)
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "non-UTF-8 chunk size"))?;
    u64::from_str_radix(hex, 16)
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "chunk size overflow"))
}

fn parse_strict_content_length(raw: &str) -> io::Result<usize> {
    if raw.is_empty() || !raw.bytes().all(|b| b.is_ascii_digit()) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid Content-Length header",
        ));
    }
    raw.parse::<usize>()
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "Content-Length overflow"))
}

fn read_chunked<R: BufRead>(reader: &mut R, limit: usize) -> io::Result<Vec<u8>> {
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
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidData,
                        "chunk trailers exceed limit",
                    ));
                }
            }
            break;
        }
        let remaining = (limit.saturating_sub(out.len())) as u64;
        if chunk_len_u64 > remaining {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "chunked HTTP response exceeds size limit",
            ));
        }
        let chunk_len = chunk_len_u64 as usize;
        let start = out.len();
        out.resize(start + chunk_len, 0);
        reader.read_exact(&mut out[start..])?;
        let mut crlf = [0u8; 2];
        reader.read_exact(&mut crlf)?;
        if &crlf != b"\r\n" {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "missing CRLF after chunk",
            ));
        }
    }
    Ok(out)
}

fn parse_response<R: Read>(stream: R) -> io::Result<HttpResponse> {
    let mut reader = BufReader::new(stream);
    let status_bytes = read_bounded_crlf_line(&mut reader, MAX_LINE_BYTES)?;
    let status_line = std::str::from_utf8(&status_bytes)
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidData, "non-UTF-8 HTTP status line"))?;
    let mut parts = status_line.split_whitespace();
    let version = parts
        .next()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "missing HTTP version"))?;
    if !matches!(version, "HTTP/1.0" | "HTTP/1.1") {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "unsupported HTTP version",
        ));
    }
    let status_str = parts
        .next()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "invalid HTTP status line"))?;
    if status_str.len() != 3 || !status_str.bytes().all(|b| b.is_ascii_digit()) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid HTTP status line",
        ));
    }
    let status = status_str
        .parse::<u16>()
        .ok()
        .filter(|&s| (100..=599).contains(&s))
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "invalid HTTP status code"))?;

    let mut content_length: Option<usize> = None;
    let mut chunked = false;
    let mut header_count = 0usize;
    loop {
        let line = read_bounded_crlf_line(&mut reader, MAX_LINE_BYTES)?;
        if line.is_empty() {
            break;
        }
        header_count += 1;
        if header_count > MAX_HEADER_COUNT {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "too many HTTP response headers",
            ));
        }
        if let Ok(trimmed) = std::str::from_utf8(&line) {
            if let Some((name, val)) = trimmed.split_once(':') {
                let key = name.trim_matches(|c| c == ' ' || c == '\t');
                let value = val.trim_matches(|c| c == ' ' || c == '\t');
                if key.eq_ignore_ascii_case("content-length") {
                    if content_length.is_some() {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidData,
                            "duplicate Content-Length header",
                        ));
                    }
                    content_length = Some(parse_strict_content_length(value)?);
                } else if key.eq_ignore_ascii_case("transfer-encoding") {
                    if chunked || !value.eq_ignore_ascii_case("chunked") {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidData,
                            "unsupported Transfer-Encoding header",
                        ));
                    }
                    chunked = true;
                }
            }
        }
    }
    if chunked && content_length.is_some() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "conflicting Content-Length and Transfer-Encoding headers",
        ));
    }

    let body = if chunked {
        read_chunked(&mut reader, MAX_RESPONSE_BYTES)?
    } else if let Some(len) = content_length {
        if len > MAX_RESPONSE_BYTES {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "HTTP Content-Length exceeds size limit",
            ));
        }
        let mut buf = vec![0u8; len];
        reader.read_exact(&mut buf)?;
        buf
    } else {
        read_bounded_to_end(&mut reader, MAX_RESPONSE_BYTES)?
    };
    Ok(HttpResponse { status, body })
}

/// Send an HTTP/1.1 GET request to `127.0.0.1:<port><path>`.
pub fn loopback_get(port: u16, path: &str, timeout: Duration) -> io::Result<HttpResponse> {
    let mut stream = connect_loopback(port, timeout)?;
    let req = format!(
        "GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n"
    );
    stream.write_all(req.as_bytes())?;
    stream.flush()?;
    parse_response(stream)
}

/// Send an HTTP/1.1 POST request with a JSON body to `127.0.0.1:<port><path>`.
pub fn loopback_post_json(
    port: u16,
    path: &str,
    body: &[u8],
    bearer_token: Option<&str>,
    timeout: Duration,
) -> io::Result<HttpResponse> {
    let mut stream = connect_loopback(port, timeout)?;
    let mut req = format!(
        "POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Type: application/json\r\nAccept-Encoding: identity\r\nContent-Length: {}\r\n",
        body.len()
    );
    if let Some(token) = bearer_token {
        req.push_str(&format!("Authorization: Bearer {token}\r\n"));
    }
    req.push_str("Connection: close\r\n\r\n");
    stream.write_all(req.as_bytes())?;
    stream.write_all(body)?;
    stream.flush()?;
    parse_response(stream)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[test]
    fn parses_content_length_and_chunked_responses() {
        let cl = b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello";
        let resp = parse_response(Cursor::new(cl)).expect("content-length parse");
        assert_eq!(resp.status, 200);
        assert_eq!(resp.body, b"hello");

        let ch = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n";
        let resp = parse_response(Cursor::new(ch)).expect("chunked parse");
        assert_eq!(resp.status, 200);
        assert_eq!(resp.body, b"hello world");
    }

    #[test]
    fn rejects_smuggled_or_malformed_http_responses() {
        for bad in [
            &b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\nx"[..],
            &b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n"[..],
            &b"HTTP/1.1 200 OK\r\nContent-Length: +5\r\n\r\nhello"[..],
            &b"HTTP/1.1 200 OK\r\nContent-Length: -1\r\n\r\n"[..],
            &b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n+5\r\nhello\r\n0\r\n\r\n"[..],
            &b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\n0\r\n\r\n"[..],
            &b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n"[..],
            &b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nffffffffffffffff\r\n"[..],
        ] {
            assert!(
                parse_response(Cursor::new(bad)).is_err(),
                "expected error for {:?}",
                String::from_utf8_lossy(bad)
            );
        }
    }
}
