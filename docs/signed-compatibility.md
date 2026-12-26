# Delivering a reviewed FL host binding

This is a private, opt-in path for changing which exact installations can use an already shipped adapter. It cannot teach the engine a new layout or install a plugin. Run the [compatibility lab](adaptive-compatibility.md) and verify the target on a disposable live host before issuing a binding.

## Trust boundary

An ordinary build has **no feed**. It keeps the packaged profiles and performs no catalog I/O. A release operator must pin the initial `Root` in the engine build, verify and distribute that build independently. The root contains one fixed HTTPS URL, the 32 raw bytes of the Ed25519 public key, a minimum generation, the refresh interval and request timeout in seconds and a maximum response size in bytes. Choose these limits from the deployment’s measured cadence, latency and catalog size. Key rotation requires a new trusted engine. No public key, signer, production endpoint or default refresh policy is included here.

In a configured build, a missing or invalid cached snapshot blocks live operations. Setup and doctor can refresh the snapshot. Concurrent probes share a durable request timestamp. No background service runs. Only the fixed object is requested, with no query, account, project or host identifier. The request never follows redirects. A manual `python -m fl_mcp.catalog` forces one refresh. It prints a JSON status and exits successfully only after a fresh readback.

## Issuing a snapshot

Produce one complete allowlist for the exact target. Calculate `target_sha256` with `catalog.target_digest(profile.packaged_profiles())` in the reviewed engine. This binds the version, controller bytes and packaged profile templates. It does not authenticate the wheel, dependencies or installed Bridge. Use a separately authenticated release channel for those artifacts.

The envelope has two keys, `snapshot` and `signature`. The snapshot has only the following fields.

| Field | Required value |
| --- | --- |
| `generation` | Positive monotonically increasing integer below 2⁶³ |
| `target_sha256` | Lowercase hexadecimal target digest |
| `issued_at`, `expires_at` | Unix seconds, inclusive start and exclusive end |
| `approved` | Complete list of binding objects, possibly empty |

Each binding contains a packaged `template` filename, `fl_version` with three decimal components, positive `fl_build`, exact `engine_sha256` and the digest of the independent compatibility report in `evidence_sha256`. Windows requires the paired `launcher_sha256`. Mac omits that field or uses null. All digests are lowercase hex. The signer is responsible for checking the evidence. The reader never executes or downloads it.

A packaged identity must match its original template and bytes. A new identity can bind only to a template with no learned getters, push events or enabled live capabilities. Platform and architecture come from that template. New native layouts or capabilities require another reviewed deployment. Duplicate identities, reassignment of a binary pair and arbitrary permission fields invalidate the whole response.

Serialize both the snapshot and the full envelope with Python’s `json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()`, with no trailing whitespace. Use an established Ed25519 signing implementation on the byte sequence `b"fl-studio-agent/host-catalog/v1\0"` followed by the canonical snapshot bytes. Store the signature in lowercase hexadecimal. The private key stays outside the client.

## Rollout and recovery

1. Withhold one known build and verify that the doctor refuses it. Include all other intended identities explicitly. Omission withdraws permission, even for a packaged profile.
2. Serve a higher generation including the build. Open a fresh engine session. A previously rejected session cannot recover authority in place.
3. Withdraw the build in a higher generation. Once received, the next live gate refuses it. Repeat the older approval and verify that access stays blocked. Re-authorizing earlier data requires another higher generation.
4. Run `python -m pytest tests/test_catalog.py` from `mcp-server` for the synthetic matrix. The symbolic build gate separately checks every single withdrawal from the packaged set after signature verification.

A SQLite transaction stores the highest accepted generation and its signed payload together in the user’s FLMCP compatibility directory, scoped to the release key and target. Staging another target does not replace the active target’s data. A failed transfer leaves the last valid snapshot usable until expiry. The gate revalidates the signature and time and requires a consistent view across host detection.

An offline machine cannot learn about new withdrawals. Publish a withdrawal for each affected release key and target. The store assumes a trustworthy local clock and local application-data protection. Replacement or deletion of the entire store by a privileged writer can defeat its high-water mark. A command already dispatched to FL cannot be recalled. Never treat these checks as permission to bypass controller, license, song or checkpoint verification.
