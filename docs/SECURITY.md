# Security

## Threat model

The reviewer handles untrusted input: source code (and comments) written by others, pull requests from forks, and
text returned by models. Threats: code execution on the host, secret theft, prompt injection through code
comments, forged webhooks, resource exhaustion, and wrong claims reaching a pull request.

## Controls in place (Phase 1)

| Threat | Control | Where |
| --- | --- | --- |
| Generated tests or reviewed code run on the host | Docker-only by default; no fallback to host execution. `SANDBOX_MODE=local` is an explicit opt-in for trusted code | `core/sandbox.py` |
| Container escape / privilege | `--user 65534:65534`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--read-only` root, writable `/tmp` tmpfs only, no Docker socket | `core/sandbox.py` |
| Network access from tests | `--network none` | `core/sandbox.py` |
| Resource exhaustion | `--memory 1g --memory-swap 1g --cpus 2 --pids-limit 256`, per-test 3 s limit, overall timeout, output capped at 200 KB | sandbox + harnesses |
| Secrets in test environment | local mode strips `GITHUB_*`, `OPENAI_API_KEY`, `AWS_*`, `AZURE_*` | `core/sandbox.py` |
| Forged webhooks | HMAC-SHA256 signature check with constant-time compare | `app/security.py` |
| Over-privileged GitHub access | App needs Pull requests: read/write, Contents: read | README |
| Wrong claims posted to PRs | evidence verifier, quote anchoring, protected facts, severity policy | `core/verify.py`, `core/policy.py` |
| Prompt injection via reviewed code | models only produce schema-validated JSON; every claim is checked against the code; models cannot run tools or change files | `core/llm.py`, `core/verify.py` |
| XSS in the web UI | all model and code text is escaped before rendering | `web/app.js` (`esc`) |
| Secrets committed | `.env` and `*.pem` are git-ignored | `.gitignore` |
| Secrets read into prompts | secret-file deny-list and private-key content check before indexing | `core/repo_index.py` |
| Prompt injection via repository context | retrieved code is labeled as untrusted data in every prompt | `core/prompts.py` |
| Fix approval changing user code | approval only records a decision; patches are applied to in-memory copies and temp folders | `core/fixes.py`, `app/main.py` |

## Limitations (honest)

- Docker is a strong boundary but not a guarantee: kernel vulnerabilities can allow escapes. Use a dedicated machine
  or VM, or gVisor/Kata, for hostile code at scale.
- Local mode (`SANDBOX_MODE=local`) is **not isolated**. It exists for reviewing your own code without Docker.
- The web UI and API have no authentication yet: run them on localhost only (Phase 6 adds auth and rate limits).
- Code sent to a hosted provider (`LLM_PROVIDER=openai`) leaves the machine. The default (Ollama) keeps code local.
- RAG and the repository index read the repo folder you point it at. They skip `.git`, dependency/build folders,
  files larger than 200 KB, and a secret-file deny-list: `.env*`, `*.pem/.key/.crt/.p12/.pfx/.jks/.keystore/.kdbx/
  .tfstate/.tfvars/.gpg/.asc`, `id_rsa`-style keys, `.npmrc`, `.pypirc`, `.netrc`, `.htpasswd`, `.git-credentials`,
  `credentials*`, `*secret*`/`*secrets*` files, service-account JSON, and any file containing a
  `-----BEGIN ... PRIVATE KEY-----` block. A secret stored in an ordinary source file (for example a hardcoded token in
  `settings.py`) is still read: the static rules report it, but it may appear in prompt context.

## Reporting

Open a private security advisory on the GitHub repository.
