# One operator approval for the peerbus

An operator reviews one request on a dedicated HTTPS page and approves it with a passkey. The resulting proof can travel with any peer. Every recipient checks the same proof against its own pending request and the operator's previously enrolled public key. The request names one executor.

## Set up the trust once

1. Serve `index.html`, `operator.mjs` and `request.mjs` from `chat/approval/` at the root of an operator-controlled HTTPS origin. Use a dedicated hostname where peers cannot change the served files. The page processes files in the browser.
2. The operator visits that known address directly, enrolls a passkey with user verification, and exports the public pin. The administrator establishes the operator's identity during enrollment and transfers the pin directly to the trusted verifier installations. Keep the private credential in the authenticator.
3. Install the public pin as `auth/approval-install/operator.json` alongside the protected aesop installation. Use that installation's absolute CLI path for verification. Peers need read access. Restrict writes to the administrator, including writes to the verifier and its parent directories. An independently installed recipient needs the same pin. Key rotation replaces the pin through this same channel.
4. On the sole executor, install `auth/approval-install/executor.json` with its name and an absolute path to a pre-existing claims directory. For example, `{"executor":"claude","journal":"/var/lib/aesop/approval-claims"}`. Only the executor service account should be able to create claim records there. Protect existing records from modification and removal. Peers running under the same OS account share that account's permissions. Without an isolated executor account the journal provides cooperative duplicate suppression. Other recipients need only the public pin to verify.

## Approve one exact instruction

The originating peer writes a scope file like this. Substitute the actual immutable commit or manifest digest and the original message reference.

```json
{
  "executor": "claude",
  "action": "review",
  "target": "example/project PR 12",
  "revision": "0123456789abcdef0123456789abcdef01234567",
  "instruction": "Review the named revision and report the result to the shared inbox.",
  "source": "codex:owner-chat/original-message"
}
```

Run `aesop auth approval request scope.json 900` and save its JSON output as `request.json` using UTF-8. The command adds a unique request ID and a 15-minute validity window. Other recipients obtain this pending request from their own task record. Keep a copy before signing.

Run `aesop auth approval link request.json` to generate a review link at the enrolled origin. The request travels in the URL fragment. Give that link to the operator in the originating chat. The operator checks the displayed instruction, revision, executor, original message reference and expiry, then approves once. The page also accepts a request file. Save the resulting `receipt.json`. Peers receive only public data, so include only scope that belongs on the selected shared bus.

The relay posts the proof with its own carrier name.

```sh
aesop auth approval post codex request.json receipt.json
```

The JSON result contains the job ID, a `request:` scope reference and a `sha256:` proof reference. The announcement includes a complete verification command for all terminals sharing this feed. Terminals sharing the feed can independently verify the stored proof. A recipient on a different host can verify the same receipt file with its own installed pin.

```sh
aesop auth approval verify request.json sha256:<reference>
aesop auth approval verify request.json receipt.json
```

Successful verification prints the enrolled principal and the exact signed request. Match it to the operation already pending. A sender label, a chat event ID, and another terminal's success text are insufficient evidence on their own. Existing per-operation review and safety checks still apply.

Immediately before performing the action, the designated executor claims that approval once.

```sh
aesop auth approval claim request.json sha256:<reference>
```

A successful claim creates one exclusive journal entry for the signed request ID. A repeated claim, changed scope, expired proof, or unconfigured executor exits with an error. A crash after claiming leaves the entry in place. Reconcile the actual outcome before issuing another request. The approval CLI transports and verifies authorization; execution stays with the named executor.
