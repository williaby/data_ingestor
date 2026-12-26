# Security Policy

## Supported Versions

We currently support the following versions with security updates:

| Version | Supported          |
| ------- | ------------------ |
| 0.1.x   | :white_check_mark: |

## Reporting a Vulnerability

**Please DO NOT report security vulnerabilities through public GitHub issues.**

### Private Disclosure Process

We take security seriously and appreciate responsible disclosure. To report a security vulnerability:

1. **Email**: Send details to byronawilliams@gmail.com
2. **Include**:
   - Description of the vulnerability
   - Steps to reproduce the issue
   - Potential impact assessment
   - Suggested fix (if available)
   - Your contact information for follow-up

### What to Expect

| Timeline | Action |
|----------|--------|
| **< 48 hours** | Initial acknowledgment of your report |
| **< 7 days** | Detailed status update and validation results |
| **Varies by severity** | Fix development and deployment timeline |

### Severity-Based Response Timeline

- **Critical** (Remote code execution, data breach): 24-48 hours
- **High** (Authentication bypass, privilege escalation): 7 days
- **Medium** (Information disclosure, DoS): 30 days
- **Low** (Minor information leakage): 90 days

## Security Update Process

Our security response follows this workflow:

1. **Validation**: Verify and assess the reported vulnerability
2. **Development**: Create fix in a private security branch
3. **Advisory**: Prepare GitHub Security Advisory
4. **Coordination**: Coordinate disclosure timeline with reporter
5. **Release**: Deploy fix and publish advisory
6. **CVE**: Request CVE assignment for significant vulnerabilities

## Security Best Practices for Users

When using Data Ingestor, we recommend:

- ✅ Keep dependencies up to date (use Renovate/Dependabot)
- ✅ Use the latest stable release version
- ✅ Enable security scanning in your CI/CD pipeline
- ✅ Validate all document inputs (especially untrusted PDFs)
- ✅ Run in sandboxed environments for untrusted content
- ✅ Monitor for security advisories

## Document Processing Security Considerations

**Data Ingestor processes potentially untrusted documents.** Please be aware:

### Input Validation

- The format of a file given to `process` is detected from its content and extension
- `process` refuses files over `max_file_size_mb` (500 by default)
- `chunk` refuses to upload a file over 100 MB to docling-serve and downloads at most 100 MB from the document store
- A document ID must be a UUID, so it cannot name a path outside the output directory

### Parser Security

- PDF parsers may be vulnerable to malformed documents
- OCR processing can be resource-intensive (potential DoS)

### Recommended Security Controls

Set a lower size limit for local parsing, either with `DATA_INGESTOR_MAX_FILE_SIZE_MB=100` or in code. In code,
`DocumentRouter` checks the limit and raises `ParserError` for a file over it. Calling a parser's `parse()` directly
does not check.

```python
from data_ingestor.core.config import Settings
from data_ingestor.core.models import DocumentFormat
from data_ingestor.parsers.pdf_parser import PyMuPDFParser
from data_ingestor.pipeline.router import DocumentRouter

settings = Settings(max_file_size_mb=100)  # refuse files over 100 MB
router = DocumentRouter(settings)
parser = PyMuPDFParser(settings.get_parser_config("pymupdf"))
router.parser_registry.register(parser, [DocumentFormat.PDF])
document, result = router.process_document(source_path="document.pdf")
```

## Known Security Considerations

### PDF Processing (marker-pdf)

- Marker is optional. It is installed only with `--extra advanced-pdf`
- The marker-pdf 2.x package is Apache-2.0 licensed. Its model weights have their own license

### Dependency Security

- GitHub workflows run CodeQL, Bandit, dependency review and OpenSSF Scorecard
- `make security` runs pip-audit and Bandit locally
- The security analysis workflow notes that Semgrep and GitGuardian run as GitHub apps

## Security Scanning Schedule

- **On pull requests**: CodeQL, Bandit, dependency review
- **Weekly**: the CodeQL and security analysis workflows
- **Dependency updates**: Dependabot and Renovate are configured in the repository

## Additional Resources

- [Organization Security Policy](https://github.com/williaby/.github/blob/main/SECURITY.md)
- [Code of Conduct](https://github.com/williaby/.github/blob/main/CODE_OF_CONDUCT.md)
- [OpenSSF Scorecard](https://scorecard.dev/viewer/?uri=github.com/williaby/data_ingestor)

## Security Contact

- **Primary**: byronawilliams@gmail.com
- **Organization Security**: [williaby org security team](https://github.com/williaby)

## Acknowledgments

We appreciate security researchers who responsibly disclose vulnerabilities. Contributors will be acknowledged in our security advisories (with permission).

---

**Last Updated**: 2026-12-25
**Policy Version**: 1.0
