use std::io::{self, BufRead, BufReader, Read};

use flate2::bufread::GzDecoder;

/// Reads every member of a concatenated gzip stream, skipping the zero padding
/// BSD tar can add to round the compressed stream to a record boundary.
pub struct GzipMembers<R: Read> {
    member: Option<GzDecoder<BufReader<R>>>,
}

impl<R: Read> GzipMembers<R> {
    pub fn new(source: R) -> Self {
        Self {
            member: Some(GzDecoder::new(BufReader::new(source))),
        }
    }
}

impl<R: Read> Read for GzipMembers<R> {
    fn read(&mut self, output: &mut [u8]) -> io::Result<usize> {
        if output.is_empty() {
            return Ok(0);
        }
        while let Some(member) = &mut self.member {
            let count = member.read(output)?;
            if count > 0 {
                return Ok(count);
            }
            let mut input = self
                .member
                .take()
                .expect("current gzip member")
                .into_inner();
            loop {
                let chunk = input.fill_buf()?;
                if chunk.is_empty() {
                    return Ok(0);
                }
                let skipped = chunk.iter().take_while(|byte| **byte == 0).count();
                let padding_only = skipped == chunk.len();
                input.consume(skipped);
                if !padding_only {
                    self.member = Some(GzDecoder::new(input));
                    break;
                }
            }
        }
        Ok(0)
    }
}

#[cfg(test)]
mod tests {
    use std::io::{Read, Write};

    use flate2::{Compression, write::GzEncoder};

    use super::GzipMembers;

    fn member(text: &[u8]) -> Vec<u8> {
        let mut encoder = GzEncoder::new(Vec::new(), Compression::default());
        encoder.write_all(text).unwrap();
        encoder.finish().unwrap()
    }

    #[test]
    fn reads_every_member_and_skips_record_padding() {
        let mut stream = member(b"first ");
        stream.extend(member(b"second"));
        stream.extend([0_u8; 512]);
        let mut text = String::new();
        GzipMembers::new(stream.as_slice())
            .read_to_string(&mut text)
            .unwrap();
        assert_eq!(text, "first second");
    }
}
