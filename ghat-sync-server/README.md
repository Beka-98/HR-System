# Ghat encrypted synchronization service

This directory is independent of the repository's original Node application.
It serves opaque `GHATBKP2` ciphertext for the Windows desktop application.
It contains no employee records, account passwords, or vault decryption key.

Deploy the Blueprint in this directory on branch `ghat-encrypted-sync`.
The service requires HTTPS at ingress, one persistent disk at `/var/data`, and
one Gunicorn worker. Writes require a matching ETag or first-create condition;
the condition is checked again after streaming the upload. Interrupted uploads
do not replace the current vault. Four preceding encrypted versions are kept.

Set `GHAT_VAULT_CREDENTIAL_SHA256` to the SHA-256 verifier of the UTF-8 bytes
`transportUsername:transportPassword`. Generate a random 256-bit password and
retain it only in protected client configuration. The all-zero initial verifier
does not grant access; provision the real verifier before enrolling clients.
The office encryption key is held only by desktop clients, never by this service.

`GET /healthz` exposes protocol readiness without office data.
Authenticated `GET/PUT /vault` implement desktop synchronization protocol v1.
Authenticated `GET /devices` exposes only opaque enrollment IDs and last activity.
Authenticated `GET/PUT /probe` tests the same storage protocol in a separate
1-MB-limited canary area, without creating or replacing the office vault.
No device names, employee records, request headers, or credentials are logged.

Run local protocol and persistence tests:

```sh
python -m unittest discover -s tests -v
```

The initial cost proposal is one `0.5c-512mb` service and one 1-GB disk.
No resource should be created until the owner approves the actual planned cost.
After deployment, verify HTTPS, authentication, conditional writes, and persistence
across a service restart using synthetic ciphertext before uploading office data.
