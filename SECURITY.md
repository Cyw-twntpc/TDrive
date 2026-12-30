# Security Policy

## Supported Versions

Only the latest stable release receives security fixes and updates:

| Version | Supported |
| :--- | :--- |
| `2.13.x` | Yes |
| `< 2.13` | No |

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Instead, report suspected vulnerabilities privately through:

- **GitHub Private Vulnerability Reporting:** [Open a security advisory](https://github.com/Cyw-twntpc/TDrive/security/advisories/new)

Please include:

1. Affected version (`VERSION` / installer filename).
2. Clear reproduction steps or proof-of-concept.
3. Potential impact and any suggested mitigation.

### Response Timeline

- **Initial acknowledgment:** within 72 hours.
- **Triage & status update:** within 7 days.
- **Fix & advisory publication:** coordinated privately before public disclosure.

## Security Architecture

For technical details on TDrive's threat model, PBKDF2 + AES-256-GCM encryption hierarchy, `tdrive://s/` share cryptography, and supply-chain verification, see [`docs/SECURITY.md`](docs/SECURITY.md) or the [public security documentation](https://www.tdriveapp.workers.dev/reference/security/).
