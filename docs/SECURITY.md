# Security

## Threat model

The reviewer handles untrusted input: source code (and comments) written by others, pull requests from forks, and
text returned by models. Threats: code execution on the host, secret theft, prompt injection through code
comments, forged webhooks, resource exhaustion, and wrong claims reaching a pull request.

## Controls in place

| Threat | Control | Where |
| --- | --- | --- |
| Generated tests or reviewed code run on the host | Docker-only by default; no fallback to host execution. `SANDBOX_MODE=local` is an explicit opt-in for trusted code | `core/sandbox.py` |
| Container escape / privilege | `--user 65534:65534`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--read-only` root, writable `/tmp` tmpfs only, no Docker socket, Docker's default seccomp profile (never disabled; `SANDBOX_SECCOMP` may point to a stricter profile, `unconfined` is refused) | `core/sandbox.py` |
| Network access from tests | `--network none` | `core/sandbox.py` |
| Resource exhaustion | `--memory 512m --memory-swap 512m --cpus 1 --pids-limit 256` (`SANDBOX_MEMORY`, `SANDBOX_CPUS`), per-test 3 s limit, overall timeout, `--ulimit nofile=256:256` | sandbox + harnesses |
| Large artifacts / disk filling | `/tmp` tmpfs capped at `SANDBOX_TMPFS` (256m), single file capped by `--ulimit fsize` (`SANDBOX_MAX_FILE_MB`, 50), captured output capped at `SANDBOX_MAX_OUTPUT_KB` (200 KB, truncation recorded in the run stats), container removed after the run (`--rm`, forced removal on timeout) | `core/sandbox.py` |
| Secrets in test environment | Docker: only a fixed set of variables is passed in (no host environment); local mode strips `GITHUB_*`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `AWS_*`, `AZURE_*` | `core/sandbox.py` |
| Forged webhooks | HMAC-SHA256 signature check with constant-time compare | `app/security.py` |
| Over-privileged GitHub access | App needs Pull requests: read/write, Contents: read | README |
| Wrong claims posted to PRs | evidence verifier, quote anchoring, protected facts, severity policy | `core/verify.py`, `core/policy.py` |
| Prompt injection via reviewed code | models only produce schema-validated JSON; every claim is checked against the code; models cannot run tools or change files | `core/llm.py`, `core/verify.py` |
| XSS in the web UI | all model and code text is escaped before rendering | `web/app.js` (`esc`) |
| Secrets committed | `.env` and `*.pem` are git-ignored | `.gitignore` |
| Code sent to a hosted model without consent | `LLM_PROVIDER` must name a hosted provider or `auto`; a key in the environment or a `.codereview.yml` of the reviewed repository is not enough, and `ALLOW_HOSTED_CODE=false` forbids it; checked before a review and on every client creation | `core/llm.py`, `core/graph.py` |
| API keys leaking | keys only in headers (Gemini key never in the URL), redacted from errors and logs, health shows booleans only, keys stripped from local test runs | `core/llm.py`, `app/main.py`, `core/sandbox.py` |
| Secrets read into prompts | secret-file deny-list and private-key content check before indexing | `core/repo_index.py` |
| Prompt injection via repository context | retrieved code is labeled as untrusted data in every prompt | `core/prompts.py` |
| Fix approval changing user code | approval only records a decision; patches are applied to in-memory copies and temp folders | `core/fixes.py`, `app/main.py` |

## Sandbox threat model

**Assets:** the host machine and its files, credentials in the environment (API keys, GitHub tokens), the local
network, and the reviewer's own availability.

**Adversary:** the author of the reviewed code (for example a pull request from a fork) and, indirectly, the model
that writes the tests: both can produce arbitrary code that runs in the sandbox.

**Trust boundary:** the Docker container. Everything inside it (reviewed file, generated tests, harness) is untrusted.
The host only receives the container's stdout/stderr (capped) and exit code.

| Attack | Mitigation | Residual risk |
| --- | --- | --- |
| Read host files or secrets | **nothing from the host is mounted**: the test files (and, if given, the repository's source files, without secret files, dependency folders or files over 1 MB, at most 20 MB) are streamed in as a tar archive on stdin and unpacked into the container's tmpfs; no host env passed | source files of a repository you point the review at are readable inside the container |
| Network exfiltration or attacks | `--network none` | none known for TCP/UDP; covert channels via timing remain theoretical |
| Privilege escalation in the container | non-root user 65534, all capabilities dropped, `no-new-privileges`, read-only root | kernel bugs |
| Container escape via syscalls | Docker's default seccomp profile (blocks ~44 dangerous syscalls such as `mount`, `kexec_load`, `bpf`, `ptrace` on older kernels); optional stricter profile | kernel vulnerabilities reachable through allowed syscalls |
| Fork bomb, memory or CPU exhaustion | pids, memory (no swap) and CPU limits; timeouts | the host can still be slowed for up to the timeout |
| Disk filling / huge artifacts | tmpfs size limit, per-file size limit, output cap, `--rm` | none known |
| Hanging forever | per-test 3 s, per-run timeout, forced `docker rm -f` | none known |
| Poisoning the result | results are parsed from one marker line; the harness, not the tests, decides pass/fail; only `source_bug` failures count as evidence | a test can print a fake marker line; the last one wins, and it can only affect its own review |

**Run statistics** (`review.sandbox_stats`): duration, written / collected / executed / passed / failed / skipped
tests, exit code, failed phase, output size and truncation, the limits in force, repair attempts and outcome counts.
CPU time and peak memory are measured only in local mode on POSIX systems (from the OS); inside Docker they are
reported as `null` ("not measured inside Docker") rather than guessed.

**No host fallback:** if Docker is not running, tests are turned off. `SANDBOX_MODE=local` is an explicit opt-in for
code you trust and has no memory, file or network isolation.

## Limitations (honest)

- Docker is a strong boundary but not a guarantee: kernel vulnerabilities can allow escapes. Use a dedicated machine
  or VM, or gVisor/Kata (`--runtime=runsc`), for hostile code at scale. On Windows, Docker Desktop adds the WSL2 VM
  as an extra boundary.
- Local mode (`SANDBOX_MODE=local`) is **not isolated**. It exists for reviewing your own code without Docker.
- The web UI and API have no authentication yet: run them on localhost only (Phase 6 adds auth and rate limits).
- Code sent to a hosted provider leaves the machine. The default (Ollama) keeps code local.
- RAG and the repository index read the repo folder you point it at. They skip `.git`, dependency/build folders,
  files larger than 200 KB, and a secret-file deny-list: `.env*`, `*.pem/.key/.crt/.p12/.pfx/.jks/.keystore/.kdbx/
  .tfstate/.tfvars/.gpg/.asc`, `id_rsa`-style keys, `.npmrc`, `.pypirc`, `.netrc`, `.htpasswd`, `.git-credentials`,
  `credentials*`, `*secret*`/`*secrets*` files, service-account JSON, and any file containing a
  `-----BEGIN ... PRIVATE KEY-----` block. A secret stored in an ordinary source file (for example a hardcoded token in
  `settings.py`) is still read: the static rules report it, but it may appear in prompt context.

## Reporting

Open a private security advisory on the GitHub repository.
