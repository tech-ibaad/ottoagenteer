# Security

## Reporting a vulnerability

Please report security issues privately via GitHub's "Report a vulnerability"
button on the Security tab, rather than opening a public issue. Include what
you did, what happened, and what you expected.

## What Otto protects, and how

Otto drives real email, social, and video accounts, so the threat model
matters more than for a typical CLI.

**External actions cannot happen without a human decision.** Provider *write*
tools (send, post, upload) are never present in any model's tool list — they
are reachable only through Otto's own tools, which block on the approval gate
first. A prompt injection cannot call a tool that does not exist.

**What is reviewed is what is sent.** Tools build provider arguments once,
hand them to the gate, and act on `ApprovalRecord.approved_payload`. Edits to
fields a request did not mark editable are discarded, so the review cannot be
bypassed by rewriting the recipient.

**Writes are never retried.** A send whose response was lost but which reached
the provider must not be repeated; only reads are retried.

**Untrusted content is treated as data.** Web-search results and inbox
contents are stripped of instruction-like spans, fenced with provenance, and
truncated (`otto/agents/guardrails.py`).

**Nothing is left undecided.** Approvals queue one at a time, a failed dialog
denies rather than hangs, requests time out (30 min by default), and shutdown
fails anything pending closed.

**Credentials** live in `~/.otto/credentials.json` at mode 0600. Logs pass
through a redaction processor that removes API keys, bearer tokens, and JWTs.
Otto does not store the OAuth `id_token`, only the claims it needs.

## Known limitations

- Credentials are stored in a plaintext file (0600), not an OS keyring. Anyone
  who can read your home directory can read them.
- The ChatGPT/Codex OAuth path uses a client id published for OpenAI's own
  Codex tooling. It may stop working without notice; an API key is the
  supported route.
- Otto is single-user and single-process by design. Do not point two
  processes, or two people, at one data directory.
- Guardrails reduce prompt-injection noise; they do not eliminate it. The
  human approval step is the control that matters.

## Running it unattended

`--approve-all` disables the only control standing between a model and your
accounts. If you use it, pair it with `OTTO_BUDGET__MAX_COST_PER_DAY_USD`,
conservative `OTTO_SENDING__*` caps, and a curated lead list.
