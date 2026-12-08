# Internet Search Lite credentials on Linux

Internet Search Lite reads its dedicated Search API key from the systemd
credential directory exposed to the Averon process as `CREDENTIALS_DIRECTORY`.
The credential name is `yandex-search-api-key`. The reader is read-only and
accepts only a protected regular file up to 4 KiB. It does not read the general
plaintext fallback store, and the credential is not shared with Vision/OCR,
Qwen, or other suppliers.

The application does not modify a systemd unit or install a credential. A
future rollout must be reviewed and applied by the server operator. For a
service using systemd's encrypted credential store, the unit configuration
will need an explicit credential mapping such as:

```ini
[Service]
LoadCredentialEncrypted=yandex-search-api-key:/etc/credstore.encrypted/averon-yandex-search-api-key
```

The source file and its encryption key must be provisioned through the
operator's approved secret-management process. Do not put the API key in the
unit file, environment variables, application settings, repository, or
plaintext `secrets.insecure.json`. The service manager creates a protected
credential file under `CREDENTIALS_DIRECTORY` for the process.

On Linux, the settings page does not accept or remove this read-only
credential. Readiness reports `search_api_key_source: "systemd-credential"`
when that source is available, `search_api_key_missing` when its file is
absent, and `search_api_key_backend_unsupported` when only the plaintext
fallback is available. The feature remains unavailable until its existing
local and server gates are explicitly enabled.

Changing a systemd credential takes effect on the next service start, when
systemd creates the process credential directory. A coordinated rollout must
restart the service and re-check the value-free readiness status; it must not
enable the internet source as part of this credential-only step.
