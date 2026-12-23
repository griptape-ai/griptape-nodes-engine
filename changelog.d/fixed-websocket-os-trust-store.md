- The engine's connection to the editor now trusts the same certificates as its HTTPS requests: the
  operating system's certificate store, or `SSL_CERT_FILE` / `SSL_CERT_DIR` when set. On macOS, a
  corporate CA installed in the Keychain for a TLS-inspecting proxy no longer fails that connection
  with `CERTIFICATE_VERIFY_FAILED`, and `gtn doctor`'s Cloud Connection check agrees with it.
  [#6490](https://github.com/griptape-ai/griptape-nodes-engine/issues/6490)
