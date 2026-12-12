"""Bounded process for untrusted PDF text. This module never executes PDF content."""
import io
import resource
import sys


def main():
    resource.setrlimit(resource.RLIMIT_CPU, (3, 3))
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
    from pypdf import PdfReader
    data = sys.stdin.buffer.read(2 * 1024 * 1024 + 1)
    if len(data) > 2 * 1024 * 1024:
        return 1
    pdf = PdfReader(io.BytesIO(data), strict=True)
    if pdf.is_encrypted or len(pdf.pages) > 20:
        return 1
    result = []
    for page in pdf.pages:
        stream = page.get_contents()
        if stream and len(stream.get_data()) > 256_000:
            return 1
        result.append(page.extract_text() or "")
        if sum(map(len, result)) > 40_000:
            return 1
    print("\n".join(result))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        raise SystemExit(1) from None
